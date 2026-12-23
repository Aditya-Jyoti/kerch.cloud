#!/usr/bin/env python3
"""nodedash: one-screen TUI for every node on the tailnet.

Nodes are discovered from `tailscale status`: this machine, every tagged peer,
and any peer named in LAYOUT. Each node runs nodestat-agent on
<tailscale-ip>:9123. Other peers (phones, personal laptops) are listed in the
footer with their online state.
"""
import json
import re
import subprocess
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime

from rich import box
from rich.align import Align
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.rule import Rule
from rich.table import Table
from rich.text import Text

PORT = 9123
POLL = 2.0
STALE = 10.0
DISCOVER_EVERY = 30.0
TOP_MARGIN = 2  # blank rows above the top bar (top edge of the monitor is covered)
NET_WINDOW = 300  # seconds of network history in the proxy sparkline

# Screen grid, top to bottom, as (style, cells). None is a free slot for the
# first unpinned node; MINI is a slot for a node tagged MINI_TAGS.
#   compact: stats + services as name chips (short rows)
#   full:    stats + services table with cpu/mem/uptime (gets the spare height)
#   mini:    one stats line + one line of services (fixed MINI_H rows)
MINI = "@mini"
LAYOUT = [
    ("compact", ["blackveil", "crowclub", None]),
    ("full", ["dregs", "slat"]),
    ("mini", [MINI, MINI]),
]
PINNED = {n for _, row in LAYOUT for n in row if n and n != MINI}
MINI_TAGS = {"tag:proxy", "tag:vpn"}

LABEL_W, VALUE_W = 5, 15
LABEL = "#5fd7ff"
INFRA = {"doco-cd", "beszel-agent", "traefik", "crowdsec"}


# ---------------------------------------------------------------- formatting

def ts_name(peer):
    """Tailnet name (what the admin console shows and renames), falling back to
    the hostname the device reports about itself."""
    dns = (peer.get("DNSName") or "").split(".")[0]
    return dns or peer.get("HostName", "?")


def human(n, suffix=""):
    if n is None:
        return "-"
    for unit in ("B", "K", "M", "G", "T"):
        if abs(n) < 1024 or unit == "T":
            if unit == "B":
                return f"{n:.0f}{unit}{suffix}"
            return f"{n:.1f}{unit}{suffix}"
        n /= 1024


def duration(sec):
    sec = int(sec)
    d, sec = divmod(sec, 86400)
    h, sec = divmod(sec, 3600)
    m = sec // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def level(pct):
    if pct is None:
        return "grey62"
    if pct >= 85:
        return "bold red"
    if pct >= 60:
        return "yellow"
    return "green"


def bar(pct, width, style=None):
    width = max(4, width)
    pct = max(0.0, min(100.0, pct or 0.0))
    filled = round(pct / 100 * width)
    t = Text().append("━" * filled, style=style or level(pct))
    t.append("━" * (width - filled), style="grey23")
    return t


def temp_style(t, warn=70, hot=85):
    return "bold red" if t and t >= hot else ("yellow" if t and t >= warn else "grey85")


# ---------------------------------------------------------------- data

class Node:
    def __init__(self, name, ip, is_self, online=True, tags=()):
        self.name, self.ip, self.is_self, self.online = name, ip, is_self, online
        self.mini = bool(MINI_TAGS & set(tags))
        self.data = None
        self.ok_at = 0.0
        self.err = "connecting"
        self.rtt = None
        self.last_ts = None
        self.net_hist = deque(maxlen=int(NET_WINDOW / POLL))
        self.thread = threading.Thread(target=self.loop, daemon=True)
        self.thread.start()

    def loop(self):
        while True:
            t0 = time.monotonic()
            try:
                with urllib.request.urlopen(f"http://{self.ip}:{PORT}/stats", timeout=3) as r:
                    data = json.loads(r.read())
                self.rtt = (time.monotonic() - t0) * 1000
                if data.get("ts") != self.last_ts:
                    n = data.get("net") or {}
                    self.net_hist.append(n.get("rx", 0) + n.get("tx", 0))
                    self.last_ts = data.get("ts")
                self.data, self.ok_at, self.err = data, time.time(), None
            except Exception as e:
                self.err = getattr(e, "reason", None) or str(e) or type(e).__name__
            time.sleep(max(0.2, POLL - (time.monotonic() - t0)))

    @property
    def up(self):
        return self.data is not None and time.time() - self.ok_at < STALE


class State:
    def __init__(self):
        self.nodes = {}
        self.others = []
        self.ts_err = None

    def discover(self):
        try:
            st = json.loads(subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                                           text=True, timeout=10).stdout)
        except Exception as e:
            self.ts_err = f"tailscale: {e}"
            return
        self.ts_err = None
        found, others = [], []
        me = st.get("Self") or {}
        if me.get("TailscaleIPs"):
            found.append((ts_name(me), me["TailscaleIPs"][0], True, True, me.get("Tags") or []))
        for p in (st.get("Peer") or {}).values():
            if not p.get("TailscaleIPs"):
                continue
            name, online = ts_name(p), bool(p.get("Online"))
            if p.get("Tags") or name in PINNED:
                found.append((name, p["TailscaleIPs"][0], False, online, p.get("Tags") or []))
            else:
                others.append((name, online, p.get("OS", "")))
        for name, ip, is_self, online, tags in found:
            n = self.nodes.get(name)
            if n is None:
                self.nodes[name] = Node(name, ip, is_self, online, tags)
            else:
                n.ip, n.online, n.mini = ip, online, bool(MINI_TAGS & set(tags))
        self.others = sorted(others)

    def discover_loop(self):
        while True:
            self.discover()
            time.sleep(DISCOVER_EVERY)

    def ordered(self):
        # this machine first, then alphabetical
        return sorted(self.nodes.values(), key=lambda n: (not n.is_self, n.name))

    def grid(self):
        """[(style, cells)] with names resolved to Nodes. A pinned name not on
        the tailnet stays a string; empty slots stay None / MINI; nodes that
        do not fit get extra rows."""
        rest = [n for n in self.ordered() if n.name not in PINNED]
        minis = [n for n in rest if n.mini]
        extra = [n for n in rest if not n.mini]
        rows = []
        for style, row in LAYOUT:
            cells = []
            for name in row:
                if name is None:
                    cells.append(extra.pop(0) if extra else None)
                elif name == MINI:
                    cells.append(minis.pop(0) if minis else MINI)
                else:
                    cells.append(self.nodes.get(name, name))
            rows.append((style, cells))
        while extra:
            rows.append(("compact", (extra[:3] + [None] * 3)[:3]))
            extra = extra[3:]
        while minis:
            rows.append(("mini", (minis[:2] + [MINI])[:2]))
            minis = minis[2:]
        return rows


# ---------------------------------------------------------------- node stats

def stat_row(label, pct, value, width, style=None):
    """LABEL ━━━━━━━━━━━━  value, exactly `width` cells."""
    v = value if isinstance(value, Text) else Text(value, style=style or level(pct))
    bw = max(4, width - LABEL_W - VALUE_W - 1)
    t = Text().append(f"{label:<{LABEL_W}}", style=LABEL)
    t.append_text(bar(pct, bw, style))
    t.append(" " * max(1, width - LABEL_W - bw - len(v.plain)))
    return t.append_text(v)


def mount_label(mount):
    return "DISK" if mount == "/" else mount.rstrip("/").rsplit("/", 1)[-1].upper()[:LABEL_W - 1]


def node_lines(node, inner):
    """Stat lines shown for a node, each `inner` cells wide or less."""
    if not node.online and not node.up:
        return [Text("offline on the tailnet", style="bold red")]
    d = node.data
    if d is None:
        return [Text(f"no stats from :{PORT}: {node.err}"[:inner], style="bold red")]
    lines = []
    if not node.up:
        lines.append(Text(f"stale {time.time() - node.ok_at:.0f}s: {node.err}"[:inner], style="bold red"))

    cpu = d.get("cpu", 0.0)
    v = Text()
    if d.get("temp") is not None:
        v.append(f"{d['temp']:.0f}°C  ", style=temp_style(d["temp"]))
    v.append(f"{cpu:3.0f}%", style=level(cpu))
    lines.append(stat_row("CPU", cpu, v, inner))

    m = d.get("mem", {})
    mp = 100 * m.get("used", 0) / max(1, m.get("total", 1))
    lines.append(stat_row("RAM", mp, f"{human(m.get('used'))} / {human(m.get('total'))}", inner))
    if m.get("swap_used"):
        sp = 100 * m["swap_used"] / m["swap_total"]
        lines.append(stat_row("SWAP", sp, f"{human(m['swap_used'])} / {human(m['swap_total'])}", inner))

    for fs in d.get("fs", [])[:3]:
        fp = 100 * fs["used"] / max(1, fs["total"])
        lines.append(stat_row(mount_label(fs["mount"]), fp, f"{human(fs['used'])} / {human(fs['total'])}", inner))

    for g in (d.get("gpu") or [])[:1]:
        if "error" in g:
            lines.append(Text(f"nvidia-smi: {g['error']}"[:inner], style="red"))
            continue
        util = g.get("util") or 0.0
        gv = Text()
        if g.get("temp") is not None:
            gv.append(f"{g['temp']:.0f}°C  ", style=temp_style(g["temp"], 75))
        gv.append(f"{util:3.0f}%", style=level(util))
        lines.append(stat_row("GPU", util, gv, inner))
        vp = 100 * g["mem_used"] / max(1, g["mem_total"])
        lines.append(stat_row("VRAM", vp, f"{human(g['mem_used'])} / {human(g['mem_total'])}", inner))

    bat = d.get("battery")
    if bat:
        bp = bat.get("percent") or 0
        st = bat.get("status", "?")
        style = "bold red" if bp < 20 else ("yellow" if bp < 50 or st == "Discharging" else "green")
        label = {"Full": "full", "Charging": "charging", "Discharging": "on battery",
                 "Not charging": "plugged"}.get(st, st.lower())
        lines.append(stat_row("BAT", bp, Text(f"{label}  {bp:3d}%", style=style), inner, style))

    if d.get("error"):
        lines.append(Text(f"agent: {d['error']}"[:inner], style="red"))
    return lines


# ---------------------------------------------------------------- containers

def container_rows(state):
    return [(n, c) for n in state.ordered() for c in (n.data or {}).get("containers") or []]


def is_bad(c):
    return c["health"] == "unhealthy" or c["state"] in ("restarting", "dead")


def is_done(c):
    """A one-shot job (migrate, init) that finished cleanly."""
    return c["state"] == "exited" and c["status"].startswith("Exited (0)")


def uptime_of(status):
    m = re.match(r"Up (.+?)(?: \(|$)", status or "")
    if not m:
        return ""
    s = m.group(1).lower()
    if "less than" in s:
        return "now"
    s = s.replace("about ", "").replace("an ", "1 ").replace("a ", "1 ")
    n, _, unit = s.partition(" ")
    return f"{n}{unit[:1]}" if n.isdigit() else s


def problem_text(c):
    if c["health"] == "unhealthy":
        return "sick"
    if c["state"] == "exited":
        m = re.match(r"Exited \((\d+)\)", c["status"])
        return f"exit {m.group(1)}" if m else "exited"
    return {"restarting": "restart"}.get(c["state"], c["state"])[:6]


class Service:
    """One compose project (or a lone container) as a single dashboard row."""

    def __init__(self, name, members):
        self.name = name
        self.members = [c for c in members if not (is_done(c) and len(members) > 1)]
        self.sick = [c for c in self.members if is_bad(c) or c["state"] != "running"]
        self.running = [c for c in self.members if c["state"] == "running"]
        self.bad = any(is_bad(c) for c in self.members)
        cpus = [c["cpu"] for c in self.running if c.get("cpu") is not None]
        mems = [c["mem"] for c in self.running if c.get("mem") is not None]
        self.cpu = sum(cpus) if cpus else None
        self.mem = sum(mems) if mems else None
        ups = [uptime_of(c["status"]) for c in self.running]
        self.up = min(ups, key=lambda u: uptime_seconds(u)) if ups else ""

    @property
    def rank(self):
        return 0 if self.bad else (1 if self.sick else 2)

    def dot(self):
        if self.bad:
            return Text("●", style="bold red")
        if not self.running:
            return Text("○", style="grey50")
        if self.sick:
            return Text("●", style="yellow")
        if any(c["health"] == "starting" for c in self.running):
            return Text("●", style="yellow")
        return Text("●", style="green")


def uptime_seconds(u):
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}
    if u == "now":
        return 0
    try:
        return int(u[:-1]) * mult.get(u[-1], 1)
    except ValueError:
        return 10 ** 9


def services(node):
    """(apps, infra) for a node, problems first, then by name."""
    groups = {}
    for c in (node.data or {}).get("containers") or []:
        groups.setdefault(c.get("project") or c["name"], []).append(c)
    svcs = sorted((Service(k, v) for k, v in groups.items()), key=lambda s: (s.rank, s.name))
    return [s for s in svcs if s.name not in INFRA], [s for s in svcs if s.name in INFRA]


def app_rows(svc):
    """Table rows for one service: the service, then any member that is down."""
    rows = [("svc", svc)]
    if len(svc.members) > 1:
        rows += [("sick", c, i == len(svc.sick) - 1) for i, c in enumerate(svc.sick)]
    return rows


def cpu_text(cpu):
    if cpu is None:
        return Text("-", style="grey42")
    return Text(f"{cpu:.1f}%" if cpu < 10 else f"{cpu:.0f}%", style=level(min(cpu, 100)) if cpu >= 60 else "grey85")


def app_table(rows):
    t = Table(box=None, expand=True, padding=(0, 1), collapse_padding=True, show_edge=False,
              pad_edge=False, header_style="grey50")
    t.add_column("", width=1, no_wrap=True)
    t.add_column("SERVICE", no_wrap=True, ratio=1, overflow="ellipsis")
    t.add_column("CPU", justify="right", no_wrap=True, width=5)
    t.add_column("MEM", justify="right", no_wrap=True, width=6)
    t.add_column("UP", justify="right", no_wrap=True, width=6)
    for row in rows:
        if row[0] == "svc":
            s = row[1]
            name = Text(s.name, style="bold red" if s.bad else ("grey58" if not s.running else "grey93"))
            if len(s.members) > 1:
                name.append(f" ×{len(s.members)}", style="#5fd7ff")
            if s.bad:
                up = Text("sick", style="bold red")
            elif not s.running:
                up = Text(problem_text(s.members[0]), style="grey58")
            else:
                up = Text(s.up, style="grey62")
            t.add_row(s.dot(), name, cpu_text(s.cpu), Text(human(s.mem) if s.mem else "-", style="grey85"), up)
        else:
            c = row[1]
            red = is_bad(c) or not c["status"].startswith("Exited (0)")
            label = Text("└ " if row[2] else "├ ", style="grey35")
            label.append(c.get("service") or c["name"], style="red" if red else "grey58")
            t.add_row(Text(""), label, Text(""), Text(""), Text(problem_text(c), style="red" if red else "grey58"))
    return t


def infra_lines(infra, width):
    """Infra containers as `● name` chips, wrapped to `width`."""
    if not infra:
        return []
    lines, cur = [], Text("infra ", style="grey42")
    for s in infra:
        dot = s.dot()
        chip_len = 2 + len(s.name) + 2
        if len(cur.plain) + chip_len > width and len(cur.plain) > 6:
            lines.append(cur)
            cur = Text("      ")
        cur.append_text(dot).append(f" {s.name}  ", style="grey70" if s.running else "grey42")
    lines.append(cur)
    return lines


def chip(svc):
    t = svc.dot().append(f" {svc.name}", style="bold red" if svc.bad else ("grey93" if svc.running else "grey50"))
    if len(svc.members) > 1:
        t.append(f" ×{len(svc.members)}", style=LABEL)
    for c in svc.sick if len(svc.members) > 1 else []:
        t.append(f" {c.get('service') or c['name']}:{problem_text(c)}", style="red")
    return t


def compact_lines(node, width):
    """Services as name chips, two per line, then the infra line."""
    apps, infra = services(node)
    col = width // 2
    lines = []
    for i in range(0, len(apps), 2):
        a = chip(apps[i])
        a.truncate(col - 1, overflow="ellipsis")
        t = a.append(" " * (col - len(a.plain)))
        if i + 1 < len(apps):
            b = chip(apps[i + 1])
            b.truncate(width - col, overflow="ellipsis")
            t.append_text(b)
        lines.append(t)
    return lines + infra_lines(infra, width)


def compact_body(node, room, width):
    cts = (node.data or {}).get("containers")
    if node.data is None:
        return Text("no data", style="grey50"), 0
    if not cts:
        return Text("docker not available" if cts is None else "no containers", style="grey50"), 0
    lines = compact_lines(node, width)
    chips = infra_lines(services(node)[1], width)
    apps = lines[:len(lines) - len(chips)]
    fit = max(0, room - len(chips))
    pad = [Text("")] * max(0, fit - len(apps))
    return Group(*apps[:fit], *pad, *chips[:room]), max(0, len(apps) - fit)


def containers_need(node, width):
    if not (node.data or {}).get("containers"):
        return 1
    apps, infra = services(node)
    chips = infra_lines(infra, width)
    return (1 + sum(len(app_rows(s)) for s in apps) if apps else 0) + len(chips)


def containers_body(node, room, width):
    """Services that fit in `room` lines, and how many services were left out."""
    cts = (node.data or {}).get("containers")
    if node.data is None:
        return Text("no data", style="grey50"), 0
    if cts is None:
        return Text("docker not available", style="grey50"), 0
    if not cts:
        return Text("no containers", style="grey50"), 0
    apps, infra = services(node)
    chips = infra_lines(infra, width)
    if len(chips) > max(0, room - 2):
        chips = chips[:max(0, room - 2)]
    fit = max(1, room - 1 - len(chips))
    rows, hidden = [], 0
    for s in apps:
        r = app_rows(s)
        if len(rows) + len(r) <= fit:
            rows += r
        else:
            hidden += 1
    parts = [app_table(rows)] if apps else []
    pad = [Text("")] * max(0, room - (1 + len(rows) if apps else 0) - len(chips))
    return Group(*parts, *pad, *chips), hidden


# ---------------------------------------------------------------- panels

def node_title(node):
    alive = node.up
    title = Text(" ")
    title.append("● " if alive else "○ ", style="bold green" if alive else "bold red")
    title.append(node.name.upper(), style="bold white")
    if node.is_self:
        title.append(" · here", style="grey50")
    d = node.data
    if d:
        title.append(f" · {d.get('cpus')} cpu · up {duration(d.get('uptime', 0))}", style="grey58")
        if node.rtt is not None and not node.is_self:
            title.append(f" · {node.rtt:.0f}ms", style="grey58")
    if node.up and not node.online:
        title.append(" · tailscale control lost", style="yellow")
    return title.append(" ")


def node_sub(node, hidden=0):
    live = [c for c in (node.data or {}).get("containers") or [] if not is_done(c)]
    run = sum(1 for c in live if c["state"] == "running")
    bad = sum(1 for c in live if is_bad(c))
    sub = Text(" ")
    if live:
        sub.append(f"{run}/{len(live)} up", style="grey58" if run == len(live) else "yellow")
    if bad:
        sub.append(f" · {bad} unhealthy", style="bold red")
    if hidden > 0:
        sub.append(f" · {hidden} more", style="yellow")
    sub.append(" ")
    border = "red" if bad or not node.up else "grey35"
    return (sub if len(sub.plain) > 2 else None), border


def node_panel(node, width, height, stat_rows, compact=False):
    inner = width - 4
    lines = node_lines(node, inner)
    lines += [Text("")] * max(0, stat_rows - len(lines))
    body, hidden = (compact_body if compact else containers_body)(node, height - 2 - stat_rows - 1, inner)
    sub, border = node_sub(node, hidden)
    return Panel(Group(*lines, Rule(style="grey23"), body), title=node_title(node), title_align="left",
                 subtitle=sub, subtitle_align="right",
                 height=height, width=width, border_style=border, box=box.ROUNDED, padding=(0, 1))


MINI_H = 2 + 5  # border + cpu, ram, disk, net, services

SPARK = " ▁▂▃▄▅▆▇█"


def sparkline(values, width):
    vals = list(values)[-width:]
    top = max(vals, default=0) or 1
    t = Text(" " * (width - len(vals)))
    for v in vals:
        t.append(SPARK[min(8, round(8 * v / top))], style="#5fd7ff")
    return t


def net_row(node, width):
    """NET  sparkline of rx+tx  ↓rx/s ↑tx/s  Σ↓total ↑total"""
    d = node.data
    n = d.get("net") or {}
    v = Text().append("↓", style="grey50").append(f"{human(n.get('rx', 0))}/s ", style="grey85")
    v.append("↑", style="grey50").append(f"{human(n.get('tx', 0))}/s", style="grey85")
    tot = d.get("net_total")
    if tot:
        v.append("  boot ", style="grey42").append(f"↓{human(tot['rx'])} ↑{human(tot['tx'])}", style="grey70")
    sw = max(4, width - LABEL_W - len(v.plain) - 1)
    t = Text().append(f"{'NET':<{LABEL_W}}", style=LABEL).append_text(sparkline(node.net_hist, sw))
    return t.append(" " * max(1, width - LABEL_W - sw - len(v.plain))).append_text(v)


def mini_panel(node, width):
    """Small node: cpu, ram, root disk and network, then its containers on one line."""
    inner = width - 4
    d = node.data
    if not node.online and not node.up:
        lines = [Text("offline on the tailnet", style="bold red")]
    elif d is None:
        lines = [Text(f"no stats from :{PORT}: {node.err}"[:inner], style="bold red")]
    else:
        lines = []
        if not node.up:
            lines.append(Text(f"stale {time.time() - node.ok_at:.0f}s: {node.err}"[:inner], style="bold red"))
        cpu = d.get("cpu", 0.0)
        v = Text()
        if d.get("temp") is not None:
            v.append(f"{d['temp']:.0f}°C  ", style=temp_style(d["temp"]))
        v.append(f"{cpu:3.0f}%", style=level(cpu))
        lines.append(stat_row("CPU", cpu, v, inner))
        m = d.get("mem", {})
        mp = 100 * m.get("used", 0) / max(1, m.get("total", 1))
        lines.append(stat_row("RAM", mp, f"{human(m.get('used'))} / {human(m.get('total'))}", inner))
        fs = (d.get("fs") or [{}])[0]
        if fs:
            fp = 100 * fs["used"] / max(1, fs["total"])
            lines.append(stat_row("DISK", fp, f"{human(fs['used'])} / {human(fs['total'])}", inner))
        lines.append(net_row(node, inner))
        cts = [c for c in d.get("containers") or [] if not is_done(c)]
        groups = {}
        for c in cts:
            groups.setdefault(c.get("project") or c["name"], []).append(c)
        chips = Text()
        for name, members in sorted(groups.items()):
            svc = Service(name, members)
            chips.append_text(svc.dot()).append(f" {name}  ", style="grey70" if svc.running else "grey42")
        if not cts:
            chips = Text("no containers", style="grey42")
        chips.truncate(inner, overflow="ellipsis")
        lines = lines[:MINI_H - 3] + [chips]
    sub, border = node_sub(node)
    return Panel(Group(*lines), title=node_title(node), title_align="left", subtitle=sub,
                 subtitle_align="right", height=MINI_H, width=width, border_style=border,
                 box=box.ROUNDED, padding=(0, 1))


def placeholder_panel(name, width, height, label="free slot"):
    if name is None:
        body, title, border = Text(label, style="grey30"), None, "grey19"
    else:
        body = Text("not on the tailnet", style="grey50")
        title = Text(" ").append("○ ", style="bold red").append(name.upper(), style="bold grey70").append(" ")
        border = "grey35"
    return Panel(Align.center(body, vertical="middle"), title=title, title_align="left",
                 height=height, width=width, border_style=border, box=box.ROUNDED)


# ---------------------------------------------------------------- screen

def header(state, width):
    nodes = list(state.nodes.values())
    up = sum(1 for n in nodes if n.up)
    rows = [c for _, c in container_rows(state) if not is_done(c)]
    running = sum(1 for c in rows if c["state"] == "running")
    bad = sum(1 for c in rows if is_bad(c))
    left = Text().append(" KERCH ", style="bold black on #5fd7ff")
    left.append(f"  nodes {up}/{len(nodes)} up", style="bold green" if up == len(nodes) else "bold red")
    left.append(f"   containers {running}/{len(rows)} up", style="grey85")
    if bad:
        left.append(f"   {bad} unhealthy", style="bold red")
    right = datetime.now().strftime("%a %d %b  %H:%M:%S ")
    pad = width - len(left.plain) - len(right)
    left.append(" " * max(1, pad))
    left.append(right, style="bold")
    return left


def footer(state, width):
    t = Text().append(" TAILNET ", style="bold black on grey85")
    t.append(" ")
    for name, online, os_ in state.others:
        t.append("● " if online else "○ ", style="green" if online else "grey42")
        t.append(f"{name}  ", style="" if online else "grey42")
    if state.ts_err:
        t.append(state.ts_err, style="red")
    t.truncate(width)
    return t


def render(state, console):
    w, h = console.size
    grid = state.grid()

    plan = []  # (style, cells, widths, stat_rows, need)
    for style, row in grid:
        ws = [w // len(row)] * len(row)
        ws[-1] += w - sum(ws)
        nodes = [(c, cw) for c, cw in zip(row, ws) if isinstance(c, Node)]
        sr = max([len(node_lines(c, cw - 4)) for c, cw in nodes] + [1])
        if style == "mini":
            need = MINI_H
        elif style == "compact":
            need = 2 + sr + 1 + max([len(compact_lines(c, cw - 4)) for c, cw in nodes] + [1])
        else:
            need = 2 + sr + 1 + max([containers_need(c, cw - 4) for c, cw in nodes] + [1])
        plan.append((style, row, ws, sr, need))

    # mini and compact rows get what they need, full rows share the rest
    avail = h - TOP_MARGIN - 2
    fixed = sum(n for st, *_, n in plan if st != "full")
    full = [p for p in plan if p[0] == "full"]
    spare = max(0, avail - fixed)
    full_h = [spare // len(full)] * len(full) if full else []
    if full_h:
        full_h[-1] += spare - sum(full_h)
    full_h = iter(full_h)

    parts = [Text("")] * TOP_MARGIN + [header(state, w)]
    for style, row, ws, sr, need in plan:
        rh = next(full_h) if style == "full" else need
        g = Table.grid(padding=0)
        for cw in ws:
            g.add_column(width=cw)
        cells = []
        for c, cw in zip(row, ws):
            if isinstance(c, Node):
                cells.append(mini_panel(c, cw) if style == "mini"
                             else node_panel(c, cw, rh, sr, compact=style == "compact"))
            elif c == MINI:
                cells.append(placeholder_panel(None, cw, rh, "proxy slot"))
            else:
                cells.append(placeholder_panel(c, cw, rh))
        g.add_row(*cells)
        parts.append(g)
    parts.append(footer(state, w))
    return Group(*parts)


def main():
    console = Console()
    state = State()
    state.discover()
    threading.Thread(target=state.discover_loop, daemon=True).start()
    with Live(console=console, screen=True, auto_refresh=False) as live:
        while True:
            live.update(render(state, console), refresh=True)
            time.sleep(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
