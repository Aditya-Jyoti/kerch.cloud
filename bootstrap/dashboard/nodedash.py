#!/usr/bin/env python3
"""nodedash: one-screen TUI for every node on the tailnet.

Nodes are discovered from `tailscale status`: this machine, every tagged peer,
and any peer named in LAYOUT. Each node runs nodestat-agent on
<tailscale-ip>:9123. Other peers (phones, personal laptops) are listed in the
footer with their online state.
"""
import json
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
PEAK_WINDOW = 600  # seconds of history used for the peak values

# Screen grid, top to bottom. None is a free slot: the first discovered node not
# named here goes into it.
LAYOUT = [
    ["blackveil", "crowclub", None],
    ["dregs", "slat"],
]
PINNED = {name for row in LAYOUT for name in row if name}

LABEL_W, VALUE_W = 6, 19
ACCENT = "bold #5fd7ff"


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


def short_os(s):
    return s.replace("GNU/Linux ", "").split(" (")[0]


def temp_style(t, warn=70, hot=85):
    return "bold red" if t and t >= hot else ("yellow" if t and t >= warn else "grey85")


# ---------------------------------------------------------------- data

class Node:
    def __init__(self, name, ip, is_self, online=True):
        self.name, self.ip, self.is_self, self.online = name, ip, is_self, online
        self.data = None
        self.ok_at = 0.0
        self.err = "connecting"
        self.rtt = None
        self.last_ts = None
        self.cpu_hist = deque(maxlen=int(PEAK_WINDOW / POLL))
        self.mem_hist = deque(maxlen=int(PEAK_WINDOW / POLL))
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
                    self.cpu_hist.append(data.get("cpu", 0.0))
                    m = data.get("mem") or {}
                    self.mem_hist.append(100 * m.get("used", 0) / max(1, m.get("total", 1)))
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
            found.append((ts_name(me), me["TailscaleIPs"][0], True, True))
        for p in (st.get("Peer") or {}).values():
            if not p.get("TailscaleIPs"):
                continue
            name, online = ts_name(p), bool(p.get("Online"))
            if p.get("Tags") or name in PINNED:
                found.append((name, p["TailscaleIPs"][0], False, online))
            else:
                others.append((name, online, p.get("OS", "")))
        for name, ip, is_self, online in found:
            n = self.nodes.get(name)
            if n is None:
                self.nodes[name] = Node(name, ip, is_self, online)
            else:
                n.ip, n.online = ip, online
        self.others = sorted(others)

    def discover_loop(self):
        while True:
            self.discover()
            time.sleep(DISCOVER_EVERY)

    def ordered(self):
        # this machine first, then alphabetical
        return sorted(self.nodes.values(), key=lambda n: (not n.is_self, n.name))

    def grid(self):
        """LAYOUT with names resolved to Nodes. A pinned name not on the tailnet
        stays a string; free slots take unpinned nodes, extra ones get new rows."""
        extra = [n for n in self.ordered() if n.name not in PINNED]
        rows = []
        for row in LAYOUT:
            cells = []
            for name in row:
                if name is None:
                    cells.append(extra.pop(0) if extra else None)
                else:
                    cells.append(self.nodes.get(name, name))
            rows.append(cells)
        while extra:
            rows.append(extra[:3])
            extra = extra[3:]
        return rows


# ---------------------------------------------------------------- node stats

def stat_row(label, b, value, vstyle=""):
    t = Text().append(f"{label:<{LABEL_W}}", style=ACCENT)
    t.append_text(b)
    v = value if isinstance(value, Text) else Text(value, style=vstyle)
    t.append(" " * max(2, VALUE_W + 2 - len(v.plain)))
    t.append_text(v)
    return t


def node_lines(node, inner):
    """Stat lines (one renderable per line) shown above a node's containers."""
    if not node.online:
        return [Text("offline on the tailnet", style="bold red")]
    d = node.data
    if d is None:
        return [Text(f"no stats from :{PORT}: {node.err}"[:inner], style="bold red")]
    bw = max(6, inner - LABEL_W - VALUE_W - 2)
    lines = []
    if not node.up:
        lines.append(Text(f"stale {time.time() - node.ok_at:.0f}s: {node.err}"[:inner], style="bold red"))

    meta = Text(f"{short_os(d.get('os', ''))} · {d.get('kernel', '').split('-')[0]} · {d.get('cpus')} cpu",
                style="grey62")
    if node.rtt is not None and not node.is_self:
        meta.append(f" · {node.rtt:.0f}ms", style="grey62")
    up = f"up {duration(d.get('uptime', 0))}"
    meta.truncate(max(0, inner - len(up) - 2))
    meta.append(" " * (inner - len(meta.plain) - len(up)))
    meta.append(up, style="bold white")
    lines.append(meta)

    def peak(hist):
        p = max(hist, default=0)
        return Text().append(" ↑", style="grey42").append(f"{p:.0f}%", style=level(p))

    cpu = d.get("cpu", 0.0)
    temp = d.get("temp")
    v = Text()
    if temp is not None:
        v.append(f"{temp:.0f}°C ", style=temp_style(temp))
    v.append(f"{cpu:.1f}%", style=level(cpu)).append_text(peak(node.cpu_hist))
    lines.append(stat_row("CPU", bar(cpu, bw), v))

    m = d.get("mem", {})
    mp = 100 * m.get("used", 0) / max(1, m.get("total", 1))
    v = Text(f"{human(m.get('used'))} / {human(m.get('total'))}", style=level(mp)).append_text(peak(node.mem_hist))
    lines.append(stat_row("RAM", bar(mp, bw), v))
    if m.get("swap_used"):
        sp = 100 * m["swap_used"] / m["swap_total"]
        lines.append(stat_row("SWAP", bar(sp, bw), f"{human(m['swap_used'])} / {human(m['swap_total'])}", level(sp)))

    for fs in d.get("fs", [])[:3]:
        fp = 100 * fs["used"] / max(1, fs["total"])
        mnt = fs["mount"] if len(fs["mount"]) <= LABEL_W - 1 else "…" + fs["mount"][-(LABEL_W - 2):]
        lines.append(stat_row("DISK" if mnt == "/" else mnt, bar(fp, bw),
                              f"{human(fs['used'])} / {human(fs['total'])}", level(fp)))

    for g in (d.get("gpu") or [])[:1]:
        if "error" in g:
            lines.append(Text(f"nvidia-smi: {g['error']}"[:inner], style="red"))
            continue
        util = g.get("util") or 0.0
        gv = Text()
        if g.get("temp") is not None:
            gv.append(f"{g['temp']:.0f}°C ", style=temp_style(g["temp"], 75))
        if g.get("power") is not None:
            gv.append(f"{g['power']:.0f}W ", style="grey62")
        gv.append(f"{util:5.1f}%", style=level(util))
        lines.append(stat_row("GPU", bar(util, bw), gv))
        vp = 100 * g["mem_used"] / max(1, g["mem_total"])
        lines.append(stat_row("VRAM", bar(vp, bw), f"{human(g['mem_used'])} / {human(g['mem_total'])}", level(vp)))

    bat = d.get("battery")
    if bat:
        bp = bat.get("percent") or 0
        st = bat.get("status", "?")
        style = "bold red" if bp < 20 else ("yellow" if bp < 50 or st == "Discharging" else "green")
        lines.append(stat_row("BAT", bar(bp, bw, style), f"{st[:11]} {bp}%", style))

    if d.get("error"):
        lines.append(Text(f"agent: {d['error']}"[:inner], style="red"))
    return lines


# ---------------------------------------------------------------- containers

def container_rows(state):
    rows = []
    for node in state.ordered():
        d = node.data
        if not d or not d.get("containers"):
            continue
        for c in d["containers"]:
            rows.append((node, c))
    return rows


def is_bad(c):
    return c["health"] == "unhealthy" or c["state"] in ("restarting", "dead")


def short_status(st):
    return st.replace("Up ", "up ").replace("About ", "~").replace(" seconds", "s") \
        .replace(" minutes", "m").replace(" hours", "h").replace(" days", "d").replace(" weeks", "w") \
        .replace("an hour", "1h").replace("a minute", "1m") \
        .replace(" (healthy)", " ✓").replace("(health: starting)", "(starting)")


def dot_for(c):
    if is_bad(c):
        return Text("●", style="bold red"), "red"
    if c["state"] != "running":
        return Text("○", style="grey62"), "grey62"
    if c["health"] == "starting":
        return Text("●", style="yellow"), ""
    return Text("●", style="green"), ""


def strip_prefix(name, prefixes):
    """`name` without the first of `prefixes` it starts with (plus - or _), if anything is left."""
    for p in prefixes:
        for sep in ("-", "_"):
            if p and name.startswith(p + sep) and len(name) > len(p) + 1:
                return name[len(p) + 1:]
    return name


def entries(node):
    """Display rows for one node's containers, grouped by compose project, worst
    first: ("group", project, members) / ("child", c, last) / ("single", c)."""
    groups = {}
    for c in (node.data or {}).get("containers") or []:
        key = c.get("project") or "\0" + c["name"]
        groups.setdefault(key, (c.get("project"), []))[1].append(c)
    blocks = []
    for project, members in groups.values():
        members.sort(key=lambda c: c["name"])
        if project and len(members) > 1:
            block = [("group", project, members)]
            block += [("child", c, i == len(members) - 1) for i, c in enumerate(members)]
        else:
            block = [("single", members[0])]
        bad = any(is_bad(c) for c in members)
        stopped = all(c["state"] != "running" for c in members)
        rank = 0 if bad else (2 if stopped else 1)
        blocks.append(((rank, project or members[0]["name"]), block))
    return [b for _, b in sorted(blocks, key=lambda x: x[0])]


def cpu_text(cpu):
    if cpu is None:
        return Text("-", style="grey62")
    return Text(f"{cpu:.1f}%", style=level(min(cpu, 100)))


def container_table(rows, show_image):
    t = Table(box=None, expand=True, padding=(0, 1), show_edge=False,
              header_style=ACCENT, pad_edge=False, border_style="grey35")
    t.add_column("", width=1, no_wrap=True)
    t.add_column("CONTAINER", no_wrap=True, ratio=3, overflow="ellipsis")
    t.add_column("CPU", justify="right", no_wrap=True, width=6)
    t.add_column("MEM", justify="right", no_wrap=True, width=7)
    t.add_column("STATUS", no_wrap=True, ratio=2, overflow="ellipsis")
    if show_image:
        t.add_column("IMAGE", no_wrap=True, ratio=3, overflow="ellipsis", style="grey58")

    for row in rows:
        kind = row[0]
        if kind == "group":
            members = row[2]
            worst = next((c for c in members if is_bad(c)), None) or \
                next((c for c in members if c["state"] != "running"), None) or members[0]
            dot, style = dot_for(worst)
            run = sum(1 for c in members if c["state"] == "running")
            cpus = [c["cpu"] for c in members if c.get("cpu") is not None]
            mems = [c["mem"] for c in members if c.get("mem") is not None]
            bad = sum(1 for c in members if is_bad(c))
            status = Text(f"{run}/{len(members)} up", style="red" if bad else ("yellow" if run < len(members) else "white"))
            if bad:
                status.append(f" · {bad} unhealthy", style="bold red")
            cells = [dot, Text(row[1], style="bold " + (style or "white")),
                     cpu_text(sum(cpus) if cpus else None),
                     Text(human(sum(mems)) if mems else "-", style="bold white"),
                     status] + ([Text("compose", style="grey58")] if show_image else [])
        else:
            c = row[1]
            dot, style = dot_for(c)
            if kind == "child":
                proj = c.get("project") or ""
                name = c.get("service") or strip_prefix(c["name"], [proj])
                label = Text().append("└─ " if row[2] else "├─ ", style="grey42").append(name, style=style or "grey93")
            else:
                label = Text(c["name"], style="bold " + (style or "white"))
            cells = [dot, label, cpu_text(c.get("cpu")),
                     Text(human(c.get("mem")) if c.get("mem") is not None else "-", style="grey85"),
                     Text(short_status(c["status"]), style=style or "grey85")]
            if show_image:
                cells.append(c.get("image", "").split("@")[0])
        t.add_row(*cells)
    return t


def containers_body(node, room, width):
    """Container table that fits in `room` lines, and how many were left out."""
    cts = (node.data or {}).get("containers")
    if node.data is None:
        return Text("no data", style="grey50"), 0
    if cts is None:
        return Text("docker not available", style="grey50"), 0
    if not cts:
        return Text("no containers", style="grey50"), 0
    fit = max(1, room - 1)  # table header
    blocks = entries(node)
    # every project on one line first, then expand (problems first) while it fits
    shown = []
    for b in blocks:
        sick = [r[1] for r in b[1:] if is_bad(r[1]) or r[1]["state"] != "running"]
        shown.append(b[:1] + [("child", c, i == len(sick) - 1) for i, c in enumerate(sick)])
    used = sum(len(b) for b in shown)
    order = sorted(range(len(blocks)), key=lambda i: len(shown[i]) == 1)
    for i in order:
        more = len(blocks[i]) - len(shown[i])
        if more and used + more <= fit:
            shown[i] = blocks[i]
            used += more
    rows, counted = [], 0
    for b in shown:
        if len(rows) + len(b) > fit:
            break
        rows.extend(b)
        counted += len(b[0][2]) if b[0][0] == "group" else 1
    return container_table(rows, width >= 100), len(cts) - counted


def container_need(node):
    if not node.data or not node.data.get("containers"):
        return 1
    return 1 + len(entries(node))


# ---------------------------------------------------------------- panels

def node_panel(node, width, height, stat_rows):
    inner = width - 4
    lines = node_lines(node, inner)
    lines += [Text("")] * max(0, stat_rows - len(lines))
    room = height - 2 - stat_rows - 1
    body, hidden = containers_body(node, room, width)

    cts = (node.data or {}).get("containers") or []
    run = sum(1 for c in cts if c["state"] == "running")
    bad = sum(1 for c in cts if is_bad(c))
    alive = node.up and node.online
    title = Text(" ")
    title.append("● " if alive else "○ ", style="bold green" if alive else "bold red")
    title.append(node.name.upper(), style="bold white")
    if node.is_self:
        title.append("  this", style="grey50")
    title.append(" ")
    sub = Text(" ")
    if cts:
        sub.append(f"{run}/{len(cts)} running", style="grey70")
    if bad:
        sub.append(f" · {bad} need attention", style="bold red")
    if hidden > 0:
        sub.append(f" · {hidden} not shown", style="yellow")
    sub.append(" ")

    border = "grey42" if alive else "red"
    if bad:
        border = "red"
    return Panel(Group(*lines, Rule(style="grey27"), body), title=title, title_align="left",
                 subtitle=sub if len(sub.plain) > 2 else None, subtitle_align="right",
                 height=height, width=width, border_style=border, box=box.ROUNDED, padding=(0, 1))


def placeholder_panel(name, width, height):
    if name is None:
        body, title, border = Text("free slot", style="grey35"), None, "grey23"
    else:
        body = Text("not on the tailnet", style="grey50")
        title = Text(" ").append("○ ", style="bold red").append(name.upper(), style="bold grey70").append(" ")
        border = "grey35"
    return Panel(Align.center(body, vertical="middle"), title=title, title_align="left",
                 height=height, width=width, border_style=border, box=box.ROUNDED)


# ---------------------------------------------------------------- screen

def header(state, width):
    nodes = list(state.nodes.values())
    up = sum(1 for n in nodes if n.up and n.online)
    rows = container_rows(state)
    running = sum(1 for _, c in rows if c["state"] == "running")
    bad = sum(1 for _, c in rows if is_bad(c))
    left = Text().append(" KERCH ", style="bold black on #5fd7ff")
    left.append(f"  nodes {up}/{len(nodes)} up", style="bold green" if up == len(nodes) else "bold red")
    left.append(f"   containers {running} running", style="grey85")
    if bad:
        left.append(f"   {bad} need attention", style="bold red")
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


def split_heights(total, bases, wants):
    """Give each row its base height, then share what is left by how much more
    each row could use; spare lines go to every row evenly."""
    spare = total - sum(bases)
    if spare < 0:
        return [total // len(bases)] * (len(bases) - 1) + [total - total // len(bases) * (len(bases) - 1)]
    extra = [0] * len(bases)
    want = sum(wants)
    if spare > 0 and want:
        for i, w in enumerate(wants):
            extra[i] = min(w, spare * w // want)
    left = spare - sum(extra)
    if left > 0:
        for i in range(len(bases)):
            extra[i] += left // len(bases) + (1 if i < left % len(bases) else 0)
    return [b + e for b, e in zip(bases, extra)]


def render(state, console):
    w, h = console.size
    grid = state.grid()
    widths = []
    for row in grid:
        n = len(row)
        ws = [w // n] * n
        ws[-1] += w - sum(ws)
        widths.append(ws)

    stat_rows, bases, wants = [], [], []
    for row, ws in zip(grid, widths):
        nodes = [(c, cw) for c, cw in zip(row, ws) if isinstance(c, Node)]
        sr = max([len(node_lines(c, cw - 4)) for c, cw in nodes] + [1])
        need = max([container_need(c) for c, _ in nodes] + [1])
        stat_rows.append(sr)
        bases.append(2 + sr + 1 + 3)
        wants.append(max(0, need - 3))

    avail = h - TOP_MARGIN - 2
    heights = split_heights(avail, bases, wants)

    parts = [Text("")] * TOP_MARGIN + [header(state, w)]
    for row, ws, sr, rh in zip(grid, widths, stat_rows, heights):
        g = Table.grid(padding=0)
        for cw in ws:
            g.add_column(width=cw)
        g.add_row(*[node_panel(c, cw, rh, sr) if isinstance(c, Node) else placeholder_panel(c, cw, rh)
                    for c, cw in zip(row, ws)])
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
