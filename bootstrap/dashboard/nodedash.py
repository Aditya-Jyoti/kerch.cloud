#!/usr/bin/env python3
"""nodedash: one-screen TUI for every node on the tailnet.

Nodes are discovered from `tailscale status`: this machine plus every tagged
peer. Each node runs nodestat-agent on <tailscale-ip>:9123. Untagged peers
(laptops, phones) are listed in the footer with their online state.
"""
import json
import subprocess
import threading
import time
import urllib.request
from collections import deque
from datetime import datetime

from rich import box
from rich.console import Console, Group
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

PORT = 9123
POLL = 2.0
STALE = 10.0
DISCOVER_EVERY = 30.0
TOP_MARGIN = 2  # blank rows above the top bar (top edge of the monitor is covered)
PEAK_WINDOW = 600  # seconds of history used for the peak values
SPARK = " ▁▂▃▄▅▆▇█"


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
        return "red"
    if pct >= 60:
        return "yellow"
    return "green"


def bar(pct, width, style=None):
    width = max(4, width)
    pct = max(0.0, min(100.0, pct or 0.0))
    filled = round(pct / 100 * width)
    t = Text().append("▆" * filled, style=style or level(pct))
    t.append("▆" * (width - filled), style="grey19")
    return t


def short_os(s):
    return s.replace("GNU/Linux ", "").split(" (")[0]


# ---------------------------------------------------------------- data

class Node:
    def __init__(self, name, ip, is_self):
        self.name, self.ip, self.is_self = name, ip, is_self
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
            found.append((ts_name(me), me["TailscaleIPs"][0], True))
        for p in (st.get("Peer") or {}).values():
            if not p.get("TailscaleIPs"):
                continue
            if p.get("Tags"):
                found.append((ts_name(p), p["TailscaleIPs"][0], False))
            else:
                others.append((ts_name(p), bool(p.get("Online")), p.get("OS", "")))
        for name, ip, is_self in found:
            n = self.nodes.get(name)
            if n is None:
                self.nodes[name] = Node(name, ip, is_self)
            else:
                n.ip = ip
        self.others = sorted(others)

    def discover_loop(self):
        while True:
            self.discover()
            time.sleep(DISCOVER_EVERY)

    def ordered(self):
        # this machine first, then alphabetical
        return sorted(self.nodes.values(), key=lambda n: (not n.is_self, n.name))


# ---------------------------------------------------------------- rendering

def node_lines(node, inner):
    """Return list of renderables (one line each) for a node panel."""
    d = node.data
    if d is None:
        return [Text(f"unreachable: {node.err}", style="red")]
    label_w, value_w = 5, 17
    bw = max(6, inner - label_w - value_w - 2)

    def row(label, b, value, vstyle=""):
        t = Text().append(f"{label:<{label_w}}", style="bold cyan")
        t.append_text(b)
        t.append(f"  {value:>{value_w}}", style=vstyle)
        return t

    lines = []
    meta = f"{short_os(d.get('os', ''))} · {d.get('kernel', '').split('-')[0]} · {d.get('cpus')} cpu"
    if node.rtt is not None and not node.is_self:
        meta += f" · {node.rtt:.0f}ms"
    lines.append(Text(meta[:inner], style="grey74"))

    up = Text().append(f"{'UP':<{label_w}}", style="bold cyan")
    up.append(f"{duration(d.get('uptime', 0)):<12}", style="bold")
    pk_cpu, pk_ram = max(node.cpu_hist, default=0), max(node.mem_hist, default=0)
    up.append("PEAK ", style="bold cyan")
    up.append("cpu ")
    up.append(f"{pk_cpu:.0f}%", style=level(pk_cpu))
    up.append("  ram ")
    up.append(f"{pk_ram:.0f}%", style=level(pk_ram))
    span = min(len(node.cpu_hist) * POLL, PEAK_WINDOW)
    up.append(f"  (last {duration(span)})", style="grey62")
    lines.append(up)

    cpu = d.get("cpu", 0.0)
    temp = d.get("temp")
    tstr = f"{temp:.0f}°C " if temp is not None else ""
    tstyle = "red" if temp and temp >= 85 else ("yellow" if temp and temp >= 70 else "")
    v = Text().append(f"{tstr}", style=tstyle)
    v.append(f"{cpu:5.1f}%", style=level(cpu))
    line = Text().append(f"{'CPU':<{label_w}}", style="bold cyan")
    line.append_text(bar(cpu, bw))
    pad = value_w + 2 - len(v.plain)
    line.append(" " * max(1, pad))
    line.append_text(v)
    lines.append(line)

    load = d.get("load", [0, 0, 0])
    cores = d.get("cores") or []
    c = Text()
    for p in cores[:bw]:
        idx = min(len(SPARK) - 1, max(1, round(p / 100 * (len(SPARK) - 1))))
        c.append(SPARK[idx], style=level(p))
    c.append(" " * max(0, bw - len(cores) - 16))
    c.append(f"iowait {d.get('iowait', 0):4.1f}%"[:max(0, bw - len(cores))].rjust(min(16, max(0, bw - len(cores)))), style="grey74")
    lines.append(row("core", c, f"ld {load[0]:.2f} {load[1]:.2f} {load[2]:.2f}", "grey62"))

    m = d.get("mem", {})
    mp = 100 * m.get("used", 0) / max(1, m.get("total", 1))
    lines.append(row("RAM", bar(mp, bw), f"{human(m.get('used'))}/{human(m.get('total'))}", level(mp)))
    if m.get("swap_total"):
        sp = 100 * m["swap_used"] / m["swap_total"]
        lines.append(row("SWAP", bar(sp, bw), f"{human(m['swap_used'])}/{human(m['swap_total'])}", level(sp)))

    for fs in d.get("fs", [])[:3]:
        fp = 100 * fs["used"] / max(1, fs["total"])
        mnt = fs["mount"] if len(fs["mount"]) <= label_w - 1 else "…" + fs["mount"][-(label_w - 2):]
        lines.append(row("DISK" if mnt == "/" else mnt, bar(fp, bw),
                         f"{human(fs['used'])}/{human(fs['total'])}", level(fp)))

    net, io = d.get("net", {}), d.get("disk_io", {})
    t = Text().append(f"{'NET':<{label_w}}", style="bold cyan")
    t.append(f"↓{human(net.get('rx'), '/s'):>8}  ↑{human(net.get('tx'), '/s'):>8}")
    t.append("   IO ", style="bold cyan")
    t.append(f"r{human(io.get('read'), '/s'):>8}  w{human(io.get('write'), '/s'):>8}")
    lines.append(t)

    bat = d.get("battery")
    if bat:
        bp = bat.get("percent") or 0
        st = bat.get("status", "?")
        style = "red" if bp < 20 else ("yellow" if bp < 50 or st == "Discharging" else "green")
        lines.append(row("BAT", bar(bp, bw, style), f"{st[:11]} {bp}%", style))

    cts = d.get("containers")
    t = Text().append(f"{'DOCK':<{label_w}}", style="bold cyan")
    if cts is None:
        t.append("docker not available", style="grey62")
    else:
        run = sum(1 for c in cts if c["state"] == "running")
        bad = sum(1 for c in cts if c["health"] == "unhealthy")
        t.append(f"{run} running", style="green" if run else "grey62")
        if len(cts) - run:
            t.append(f" · {len(cts) - run} stopped", style="yellow")
        if bad:
            t.append(f" · {bad} unhealthy", style="bold red")
    lines.append(t)

    if d.get("error"):
        lines.append(Text(f"agent: {d['error']}"[:inner], style="red"))
    return lines



def node_panel(node, width, height, info_rows):
    inner = width - 4
    lines = node_lines(node, inner)
    if not node.up and node.data is not None:
        lines.insert(0, Text(f"stale {time.time() - node.ok_at:.0f}s: {node.err}"[:inner], style="bold red"))
    lines += [Text("")] * max(0, info_rows - len(lines))
    title = Text()
    title.append("● " if node.up else "○ ", style="green" if node.up else "red")
    title.append(node.name, style="bold white")
    if node.is_self:
        title.append(" (this)", style="grey62")
    return Panel(Group(*lines), title=title, title_align="left", height=height, width=width,
                 border_style="grey58" if node.up else "red", box=box.ROUNDED, padding=(0, 1))


def container_rows(state):
    rows = []
    for node in state.ordered():
        d = node.data
        if not d or not d.get("containers"):
            continue
        for c in d["containers"]:
            rows.append((node, c))

    def rank(item):
        node, c = item
        bad = c["health"] == "unhealthy" or c["state"] in ("restarting", "dead")
        stopped = c["state"] != "running"
        return (0 if bad else (2 if stopped else 1), node.name, c["name"])
    return sorted(rows, key=rank)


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
        return Text("○", style="grey74"), "grey62"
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


def project_label(project, node):
    """Display name of a compose project: Arcane names them <node>-<stack>, show just <stack>."""
    return strip_prefix(project, [node.name]) if project else project


def entries(state, only=None):
    """Group containers by (node, compose project). Returns list of display blocks,
    each a list of rows: ("group", node, project, members) / ("child", node, c, last) / ("single", node, c).
    With `only`, just that node's containers."""
    groups = {}
    for node, c in container_rows(state):
        if only is not None and node is not only:
            continue
        key = (node.name, c.get("project") or "\0" + c["name"])
        groups.setdefault(key, (node, c.get("project"), []))[2].append(c)
    blocks = []
    for (_, _), (node, project, members) in groups.items():
        members.sort(key=lambda c: c["name"])
        if project and len(members) > 1:
            block = [("group", node, project_label(project, node), members)]
            block += [("child", node, c, i == len(members) - 1) for i, c in enumerate(members)]
        else:
            block = [("single", node, members[0])]
        bad = any(is_bad(c) for c in members)
        stopped = all(c["state"] != "running" for c in members)
        rank = 0 if bad else (2 if stopped else 1)
        blocks.append(((rank, node.name, project_label(project, node) or members[0]["name"]), block))
    return [b for _, b in sorted(blocks, key=lambda x: x[0])]


def container_table(rows, show_node, show_image=True):
    t = Table(box=box.SIMPLE_HEAD, expand=True, padding=(0, 1), show_edge=False,
              header_style="bold cyan", pad_edge=False, border_style="grey58")
    t.add_column("", width=1, no_wrap=True)
    if show_node:
        t.add_column("NODE", no_wrap=True, max_width=10, style="grey74")
    t.add_column("CONTAINER", no_wrap=True, ratio=3, overflow="ellipsis")
    t.add_column("CPU", justify="right", no_wrap=True, width=6)
    t.add_column("MEM", justify="right", no_wrap=True, width=7)
    t.add_column("STATUS", no_wrap=True, ratio=2, overflow="ellipsis")
    if show_image:
        t.add_column("IMAGE", no_wrap=True, ratio=3, overflow="ellipsis", style="grey66")

    def cpu_text(cpu):
        if cpu is None:
            return Text("-", style="grey74")
        return Text(f"{cpu:.1f}%", style=level(min(cpu, 100)))

    for row in rows:
        kind, node = row[0], row[1]
        if kind == "group":
            members = row[3]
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
            cells = [dot] + ([node.name] if show_node else []) + [
                Text(row[2], style="bold " + (style or "white")),
                cpu_text(sum(cpus) if cpus else None),
                Text(human(sum(mems)) if mems else "-", style="bold white"),
                status] + ([Text("compose", style="grey74")] if show_image else [])
        else:
            c = row[2]
            dot, style = dot_for(c)
            if kind == "child":
                # the compose service (api, webserver, broker); older agents don't send
                # it, so fall back to dropping the group's name: open-gym-api -> api
                proj = c.get("project") or ""
                name = c.get("service") or strip_prefix(c["name"], [project_label(proj, node), proj])
                label = Text().append("└─ " if row[3] else "├─ ", style="grey58").append(name, style=style or "white")
                cells = [dot] + ([""] if show_node else [])
            else:
                label = Text(c["name"], style="bold " + (style or "white"))
                cells = [dot] + ([node.name] if show_node else [])
            cells += [label, cpu_text(c.get("cpu")),
                      Text(human(c.get("mem")) if c.get("mem") is not None else "-", style="grey85"),
                      Text(short_status(c["status"]), style=style or "grey85")]
            if show_image:
                cells.append(c.get("image", "").split("@")[0])
        t.add_row(*cells)
    return t


def node_containers_panel(state, node, width, height):
    """One node's containers, in a panel lined up under that node's stats panel."""
    mine = [c for nd, c in container_rows(state) if nd is node]
    run = sum(1 for c in mine if c["state"] == "running")
    bad = sum(1 for c in mine if is_bad(c))
    title = Text()
    title.append("● " if node.up else "○ ", style="green" if node.up else "red")
    title.append(node.name, style="bold white")
    title.append(f"  {run}/{len(mine)} running", style="grey74")
    if bad:
        title.append(f" · {bad} need attention", style="bold red")

    room = max(1, height - 2 - 2)  # panel border, table header + rule
    cts = (node.data or {}).get("containers")
    if node.data is None:
        body = Text("no data", style="grey62")
    elif cts is None:
        body = Text("docker not available", style="grey62")
    elif not cts:
        body = Text("no containers", style="grey62")
    else:
        rows = []
        for b in entries(state, node):
            if rows and len(rows) + len(b) > room:
                break
            rows.extend(b)
        rows = rows[:room]
        hidden = len(mine) - sum(1 for r in rows if r[0] != "group")
        if hidden > 0:
            title.append(f" · {hidden} not shown", style="yellow")
        body = container_table(rows, False, show_image=width >= 90)
    return Panel(body, title=title, title_align="left", height=height, width=width,
                 border_style="grey58" if node.up else "red", box=box.ROUNDED, padding=(0, 1))


GPU_PANEL_H = 5  # 3 lines + border


def gpu_panel(node, width):
    """GPU utilisation, VRAM, temperature and power, for nodes that report a GPU."""
    inner = width - 4
    label_w, value_w = 5, 17
    bw = max(6, inner - label_w - value_w - 2)
    g = node.data["gpu"][0]

    def row(label, b, value, vstyle=""):
        t = Text().append(f"{label:<{label_w}}", style="bold cyan")
        t.append_text(b)
        t.append(f"  {value:>{value_w}}", style=vstyle)
        return t

    if "error" in g:
        lines = [Text(f"nvidia-smi: {g['error']}"[:inner], style="red")]
    else:
        util = g.get("util") or 0.0
        vp = 100 * g["mem_used"] / max(1, g["mem_total"])
        temp, power = g.get("temp"), g.get("power")
        tstyle = "red" if temp and temp >= 85 else ("yellow" if temp and temp >= 75 else "")
        extra = Text().append(f"{temp:.0f}°C" if temp is not None else "", style=tstyle)
        if power is not None:
            extra.append(f"   {power:.0f} W", style="grey74")
        lines = [
            row("GPU", bar(util, bw), f"{util:5.1f}%", level(util)),
            row("VRAM", bar(vp, bw), f"{human(g['mem_used'])}/{human(g['mem_total'])}", level(vp)),
            Text().append(f"{'TEMP':<{label_w}}", style="bold cyan").append_text(extra),
        ]
    title = Text().append("● " if node.up else "○ ", style="green" if node.up else "red")
    title.append(f"{node.name} GPU", style="bold white")
    if "name" in g:
        title.append(f"  {g['name'].replace('NVIDIA ', '')}", style="grey74")
    return Panel(Group(*lines), title=title, title_align="left", height=GPU_PANEL_H, width=width,
                 border_style="grey58" if node.up else "red", box=box.ROUNDED, padding=(0, 1))


def containers_section(state, nodes_rows, pw, height):
    """Container panels per node, in the same columns as the node panels above.
    A node with a GPU (slat) gets a GPU panel above its containers."""
    each = max(5, height // max(1, len(nodes_rows)))
    grids = []
    for chunk in nodes_rows:
        grid = Table.grid(padding=0)
        for _ in chunk:
            grid.add_column(width=pw)
        cells = []
        for nd in chunk:
            if nd.data and nd.data.get("gpu"):
                cells.append(Group(gpu_panel(nd, pw),
                                   node_containers_panel(state, nd, pw, max(5, each - GPU_PANEL_H))))
            else:
                cells.append(node_containers_panel(state, nd, pw, each))
        grid.add_row(*cells)
        grids.append(grid)
    return Group(*grids)


def header(state, width):
    nodes = list(state.nodes.values())
    up = sum(1 for n in nodes if n.up)
    rows = container_rows(state)
    running = sum(1 for _, c in rows if c["state"] == "running")
    bad = sum(1 for _, c in rows if c["health"] == "unhealthy" or c["state"] in ("restarting", "dead"))
    left = Text().append(" NODES ", style="bold black on cyan")
    left.append(f"  {up}/{len(nodes)} up", style="green" if up == len(nodes) else "bold red")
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


def render(state, console):
    w, h = console.size
    nodes = state.ordered()
    n = max(1, len(nodes))
    per_row = n if w // n >= 52 else max(1, w // 52)
    rows_of_nodes = [nodes[i:i + per_row] for i in range(0, len(nodes), per_row)]
    pw = w // per_row
    info_rows = max([len(node_lines(nd, pw - 4)) + (0 if nd.up or nd.data is None else 1) for nd in nodes] + [1])
    panel_h = info_rows + 2

    parts = [Text("")] * TOP_MARGIN + [header(state, w)]
    for chunk in rows_of_nodes:
        grid = Table.grid(padding=0)
        for _ in chunk:
            grid.add_column(width=pw)
        grid.add_row(*[node_panel(nd, pw, panel_h, info_rows) for nd in chunk])
        parts.append(grid)
    used = TOP_MARGIN + 1 + panel_h * len(rows_of_nodes) + 1
    parts.append(containers_section(state, rows_of_nodes, pw, max(5, h - used)))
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
