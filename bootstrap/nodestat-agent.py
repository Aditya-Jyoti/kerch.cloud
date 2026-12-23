#!/usr/bin/env python3
"""nodestat-agent: serve this node's system and container stats as JSON.

Stdlib only. Samples every INTERVAL seconds in a background thread and
serves the latest snapshot at GET /stats. Bind it to the Tailscale IP.
"""
import http.client
import http.server
import json
import os
import shutil
import socket
import subprocess
import threading
import time

BIND = os.environ.get("NODESTAT_BIND", "127.0.0.1")
PORT = int(os.environ.get("NODESTAT_PORT", "9123"))
INTERVAL = float(os.environ.get("NODESTAT_INTERVAL", "2"))
DOCKER_SOCK = "/var/run/docker.sock"

REAL_FS = {"ext2", "ext3", "ext4", "xfs", "btrfs", "zfs", "f2fs", "vfat", "exfat", "ntfs", "ntfs3", "fuseblk"}
VIRT_NET = ("lo", "docker", "br-", "veth", "tailscale", "virbr", "vnet", "flannel", "cni", "kube")
TEMP_SENSORS = ("coretemp", "k10temp", "zenpower", "cpu_thermal", "soc_thermal", "acpitz")


def read(path, default=None):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return default


def cpu_times():
    out = {}
    for line in read("/proc/stat", "").splitlines():
        if line.startswith("cpu"):
            name, *vals = line.split()
            vals = [int(v) for v in vals[:8]]
            idle = vals[3] + vals[4]  # idle + iowait
            out[name] = (sum(vals), idle, vals[4])
    return out


def meminfo():
    m = {}
    for line in read("/proc/meminfo", "").splitlines():
        k, v = line.split(":", 1)
        m[k] = int(v.split()[0]) * 1024
    total, avail = m.get("MemTotal", 0), m.get("MemAvailable", 0)
    return {
        "total": total,
        "used": total - avail,
        "swap_total": m.get("SwapTotal", 0),
        "swap_used": m.get("SwapTotal", 0) - m.get("SwapFree", 0),
    }


def filesystems():
    seen, out = set(), []
    for line in read("/proc/mounts", "").splitlines():
        dev, mnt, fstype = line.split()[:3]
        if fstype not in REAL_FS or not dev.startswith("/dev/"):
            continue
        mnt = mnt.replace("\\040", " ")
        if mnt.startswith(("/var/lib/docker", "/snap", "/run", "/boot")):
            continue
        try:
            st = os.statvfs(mnt)
            key = os.stat(mnt).st_dev
        except OSError:
            continue
        if key in seen:
            continue
        seen.add(key)
        total = st.f_blocks * st.f_frsize
        if total < 512 * 1024 * 1024:  # skip tiny /boot/efi style partitions
            continue
        out.append({"mount": mnt, "total": total, "used": total - st.f_bfree * st.f_frsize})
    return sorted(out, key=lambda f: f["mount"])


def net_bytes():
    rx = tx = 0
    for line in read("/proc/net/dev", "").splitlines()[2:]:
        name, data = line.split(":", 1)
        name = name.strip()
        if name.startswith(VIRT_NET):
            continue
        f = data.split()
        rx += int(f[0])
        tx += int(f[8])
    return rx, tx


def disk_bytes():
    rd = wr = 0
    for line in read("/proc/diskstats", "").splitlines():
        f = line.split()
        name = f[2]
        if not os.path.exists(f"/sys/block/{name}/device"):
            continue  # whole physical disks only, not partitions/loop/dm
        rd += int(f[5]) * 512
        wr += int(f[9]) * 512
    return rd, wr


def cpu_temp():
    base = "/sys/class/hwmon"
    found = {}
    try:
        for h in os.listdir(base):
            name = read(f"{base}/{h}/name")
            if name in TEMP_SENSORS and name not in found:
                t = read(f"{base}/{h}/temp1_input")
                if t and t.lstrip("-").isdigit():
                    found[name] = int(t) / 1000
    except OSError:
        pass
    for name in TEMP_SENSORS:
        if name in found:
            return found[name]
    return None


def battery():
    base = "/sys/class/power_supply"
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return None
    for n in names:
        if read(f"{base}/{n}/type") == "Battery":
            cap = read(f"{base}/{n}/capacity")
            return {"percent": int(cap) if cap and cap.isdigit() else None, "status": read(f"{base}/{n}/status", "?")}
    return None


def gpus():
    """NVIDIA GPUs via nvidia-smi, or None on nodes without one."""
    if not shutil.which("nvidia-smi"):
        return None
    fields = "name,utilization.gpu,memory.used,memory.total,temperature.gpu,power.draw"
    try:
        out = subprocess.run(["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=5, check=True).stdout
    except (subprocess.SubprocessError, OSError) as e:
        return [{"error": repr(e)[:120]}]

    def num(s):
        try:
            return float(s)
        except ValueError:  # "[N/A]" on some laptop GPUs (e.g. power draw)
            return None
    result = []
    for line in out.strip().splitlines():
        name, util, used, total, temp, power = [x.strip() for x in line.split(",")]
        result.append({"name": name, "util": num(util), "mem_used": (num(used) or 0) * 2**20,
                       "mem_total": (num(total) or 0) * 2**20, "temp": num(temp), "power": num(power)})
    return result


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=5)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(5)
        self.sock.connect(self.path)


def docker_containers():
    if not os.path.exists(DOCKER_SOCK):
        return None
    try:
        c = UnixHTTPConnection(DOCKER_SOCK)
        c.request("GET", "/containers/json?all=1")
        r = c.getresponse()
        data = json.loads(r.read())
        c.close()
        return data if r.status == 200 else None
    except (OSError, ValueError, http.client.HTTPException):
        return None


def cgroup_dir(cid):
    for p in (f"/sys/fs/cgroup/system.slice/docker-{cid}.scope", f"/sys/fs/cgroup/docker/{cid}"):
        if os.path.isdir(p):
            return p
    return None


def cgroup_usage(cid):
    d = cgroup_dir(cid)
    if not d:
        return None, None
    usec = None
    for line in read(f"{d}/cpu.stat", "").splitlines():
        if line.startswith("usage_usec"):
            usec = int(line.split()[1])
    mem = read(f"{d}/memory.current")
    mem = int(mem) if mem and mem.isdigit() else None
    if mem is not None:  # match `docker stats`: exclude inactive page cache
        for line in read(f"{d}/memory.stat", "").splitlines():
            if line.startswith("inactive_file "):
                mem -= int(line.split()[1])
                break
    return usec, mem


def health_of(status):
    s = status.lower()
    if "(unhealthy)" in s:
        return "unhealthy"
    if "(healthy)" in s:
        return "healthy"
    if "health: starting" in s:
        return "starting"
    return None


class Sampler:
    def __init__(self):
        self.lock = threading.Lock()
        self.snapshot = {}
        self.prev = None
        self.ncpu = os.cpu_count() or 1
        uname = os.uname()
        osname = "linux"
        for line in read("/etc/os-release", "").splitlines():
            if line.startswith("PRETTY_NAME="):
                osname = line.split("=", 1)[1].strip('"')
        self.static = {"hostname": socket.gethostname(), "os": osname, "kernel": uname.release, "cpus": self.ncpu}

    def take(self):
        now = time.monotonic()
        cpu = cpu_times()
        net = net_bytes()
        dsk = disk_bytes()
        containers = docker_containers()
        cusage = {}
        if containers:
            for ct in containers:
                if ct.get("State") == "running":
                    cusage[ct["Id"]] = cgroup_usage(ct["Id"])
        cur = {"t": now, "cpu": cpu, "net": net, "dsk": dsk, "cusage": cusage}

        snap = dict(self.static)
        load = read("/proc/loadavg", "0 0 0").split()[:3]
        snap["load"] = [float(x) for x in load]
        snap["uptime"] = float(read("/proc/uptime", "0").split()[0])
        snap["mem"] = meminfo()
        snap["fs"] = filesystems()
        snap["temp"] = cpu_temp()
        snap["battery"] = battery()
        snap["gpu"] = gpus()

        p = self.prev
        dt = (now - p["t"]) if p else 0
        if p and dt > 0:
            def pct(name):
                a, b = cpu.get(name), p["cpu"].get(name)
                if not a or not b or a[0] == b[0]:
                    return 0.0
                return max(0.0, 100.0 * (1 - (a[1] - b[1]) / (a[0] - b[0])))
            snap["cpu"] = pct("cpu")
            snap["cores"] = [round(pct(f"cpu{i}"), 1) for i in range(self.ncpu)]
            a, b = cpu["cpu"], p["cpu"]["cpu"]
            snap["iowait"] = 100.0 * (a[2] - b[2]) / max(1, a[0] - b[0])
            snap["net"] = {"rx": (net[0] - p["net"][0]) / dt, "tx": (net[1] - p["net"][1]) / dt}
            snap["disk_io"] = {"read": (dsk[0] - p["dsk"][0]) / dt, "write": (dsk[1] - p["dsk"][1]) / dt}
        else:
            snap.update(cpu=0.0, cores=[0.0] * self.ncpu, iowait=0.0,
                        net={"rx": 0, "tx": 0}, disk_io={"read": 0, "write": 0})

        snap["net_total"] = {"rx": net[0], "tx": net[1]}

        if containers is None:
            snap["containers"] = None
        else:
            out = []
            for ct in containers:
                cid = ct["Id"]
                usec, mem = cusage.get(cid, (None, None))
                cpu_pct = None
                if p and usec is not None and cid in p["cusage"] and p["cusage"][cid][0] is not None and dt > 0:
                    cpu_pct = max(0.0, (usec - p["cusage"][cid][0]) / 1e6 / dt * 100)
                status = ct.get("Status", "")
                out.append({
                    "name": (ct.get("Names") or ["/" + cid[:12]])[0].lstrip("/"),
                    "image": ct.get("Image", ""),
                    "state": ct.get("State", ""),
                    "status": status,
                    "health": health_of(status),
                    "cpu": cpu_pct,
                    "mem": mem,
                    "project": (ct.get("Labels") or {}).get("com.docker.compose.project"),
                    "service": (ct.get("Labels") or {}).get("com.docker.compose.service"),
                })
            snap["containers"] = out

        snap["ts"] = time.time()
        self.prev = cur
        with self.lock:
            self.snapshot = snap

    def run(self):
        while True:
            try:
                self.take()
            except Exception as e:  # keep serving the last good snapshot
                with self.lock:
                    self.snapshot = dict(self.snapshot, error=repr(e))
            time.sleep(INTERVAL)

    def get(self):
        with self.lock:
            return json.dumps(self.snapshot).encode()


sampler = Sampler()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/stats":
            self.send_error(404)
            return
        body = sampler.get()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


def main():
    sampler.take()
    threading.Thread(target=sampler.run, daemon=True).start()
    srv = http.server.ThreadingHTTPServer((BIND, PORT), Handler)
    srv.serve_forever()


if __name__ == "__main__":
    main()
