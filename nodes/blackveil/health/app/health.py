"""Health MCP: the Huawei band (Gadgetbridge export, synced by Syncthing) and Open Gym (feed from dregs).
Read-only. Times are local (TZ in compose)."""
import json, os, sqlite3, time
from datetime import date, datetime, timedelta

import httpx
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

GB_DB = os.environ.get("GADGETBRIDGE_DB", "/gadgetbridge/Gadgetbridge.db")
GYM_URL = os.environ.get("GYM_URL", "http://dregs.tail44f27b.ts.net:8790")
CACHE = os.environ.get("CACHE_DIR", "/data")
STAGES = {1: "light", 2: "rem", 3: "deep", 4: "awake", 5: "nap"}  # Gadgetbridge HuaweiSleepSessionProvider

mcp = MCPServer("health", instructions=(
    "The owner's health data: their Huawei band (sleep, steps, heart rate, stress, HRV, band workouts) "
    "and Open Gym (gym workouts with sets, bodyweight, routines). Times are India time. Start with "
    "overview. Band data is as fresh as the phone's last Gadgetbridge export; gym data is live."))


# ---------- band (Gadgetbridge) ----------

def gb():
    if not os.path.exists(GB_DB): raise ToolError("Gadgetbridge export not found; check auto-export on the phone")
    return sqlite3.connect(f"file:{GB_DB}?mode=ro", uri=True)


def day_range(days):
    start = datetime.combine(date.today() - timedelta(days=days - 1), datetime.min.time())
    return start.timestamp()


def hm(ms): return datetime.fromtimestamp(ms / 1000).strftime("%Y-%m-%d %H:%M")


def mins(n): return f"{n // 60}h{n % 60:02d}m"


def _sleep(con, since_s):
    out = []
    for ts, score, bed, rise, wake, lat, eff, hr, hrv, spo, br in con.execute(
            """SELECT TIMESTAMP, SLEEP_SCORE, BED_TIME, RISING_TIME, WAKEUP_TIME, SLEEP_LATENCY, SLEEP_EFFICIENCY,
                      AVG_HEART_RATE, AVG_HRV, AVG_OXYGEN_SATURATION, AVG_BREATH_RATE
               FROM HUAWEI_SLEEP_STATS_SAMPLE WHERE TIMESTAMP >= ? ORDER BY TIMESTAMP""", (since_s * 1000,)):
        nap = bed <= 0
        start, end = (ts, wake) if nap else (bed, rise)
        st = dict(con.execute("SELECT STAGE, count(*) FROM HUAWEI_SLEEP_STAGE_SAMPLE WHERE TIMESTAMP BETWEEN ? AND ? "
                              "GROUP BY STAGE", (start, end)).fetchall())
        stages = {STAGES.get(k, str(k)): mins(v) for k, v in sorted(st.items())}
        asleep = sum(v for k, v in st.items() if k in (1, 2, 3, 5))
        if nap:
            if asleep: out.append({"nap": True, "start": hm(start), "end": hm(end), "asleep": mins(asleep)})
            continue
        ok = lambda v: v if v is not None and v > 0 else None
        out.append({"night_of": hm(bed)[:10], "bed": hm(bed), "up": hm(rise), "in_bed": mins((rise - bed) // 60000),
                    "asleep": mins(asleep), "stages": stages, "score": ok(score), "efficiency_pct": ok(eff),
                    "fell_asleep_after_min": ok(lat), "avg_hr": ok(hr), "avg_hrv": ok(hrv), "avg_spo2": ok(spo),
                    "avg_breaths_per_min": ok(br)})
    return out


@mcp.tool()
def sleep(days: int = 7) -> list[dict]:
    """Nights (bed/up times, time asleep, light/deep/REM/awake, score, efficiency, avg HR/HRV/SpO2) and naps."""
    with gb() as con: return _sleep(con, day_range(days + 1))


def _days(con, days):
    rows = con.execute(
        """SELECT date(TIMESTAMP,'unixepoch','localtime') d,
                  sum(CASE WHEN STEPS>0 THEN STEPS END), sum(CASE WHEN DISTANCE>0 THEN DISTANCE END),
                  round(avg(CASE WHEN HEART_RATE BETWEEN 30 AND 230 THEN HEART_RATE END)),
                  min(CASE WHEN HEART_RATE BETWEEN 30 AND 230 THEN HEART_RATE END),
                  max(CASE WHEN HEART_RATE BETWEEN 30 AND 230 THEN HEART_RATE END),
                  round(avg(CASE WHEN SPO BETWEEN 70 AND 100 THEN SPO END))
           FROM HUAWEI_ACTIVITY_SAMPLE WHERE TIMESTAMP >= ? GROUP BY d ORDER BY d""", (day_range(days),)).fetchall()
    out = []
    for d, steps, dist, hr, hrmin, hrmax, spo in rows:
        rest = con.execute("""SELECT RESTING_HEART_RATE FROM HUAWEI_ACTIVITY_SAMPLE WHERE RESTING_HEART_RATE>0
                              AND date(TIMESTAMP,'unixepoch','localtime')=? ORDER BY TIMESTAMP DESC LIMIT 1""", (d,)).fetchone()
        stress = con.execute("""SELECT round(avg(STRESS)), max(STRESS) FROM HUAWEI_STRESS_SAMPLE WHERE STRESS>0
                                AND date(TIMESTAMP/1000,'unixepoch','localtime')=?""", (d,)).fetchone()
        hrv = con.execute("""SELECT round(avg(VALUE)) FROM HUAWEI_HRV_VALUE_SAMPLE WHERE VALUE>0
                             AND date(TIMESTAMP/1000,'unixepoch','localtime')=?""", (d,)).fetchone()
        out.append({"date": d, "steps": steps or 0, "distance_km": round((dist or 0) / 1000, 2),
                    "hr_avg": hr, "hr_min": hrmin, "hr_max": hrmax, "resting_hr": rest[0] if rest else None,
                    "spo2_avg": spo, "stress_avg": stress[0], "stress_max": stress[1], "hrv_avg": hrv[0]})
    return out


@mcp.tool()
def activity(days: int = 7) -> list[dict]:
    """Per day: steps, distance, heart rate (avg/min/max/resting), SpO2, stress (0-100) and HRV."""
    with gb() as con: return _days(con, days)


@mcp.tool()
def heart_rate(day: str = "") -> list[dict]:
    """Hourly heart rate (min/avg/max) for one day, YYYY-MM-DD (default today)."""
    d = day or date.today().isoformat()
    with gb() as con:
        rows = con.execute("""SELECT strftime('%H:00', TIMESTAMP,'unixepoch','localtime') h, min(HEART_RATE),
                                     round(avg(HEART_RATE)), max(HEART_RATE)
                              FROM HUAWEI_ACTIVITY_SAMPLE WHERE HEART_RATE BETWEEN 30 AND 230
                              AND date(TIMESTAMP,'unixepoch','localtime')=? GROUP BY h ORDER BY h""", (d,)).fetchall()
    return [{"hour": h, "min": a, "avg": b, "max": c} for h, a, b, c in rows]


def _band_workouts(con, days):
    out = []
    for name, start, end, summ in con.execute(
            "SELECT NAME, START_TIME, END_TIME, SUMMARY_DATA FROM BASE_ACTIVITY_SUMMARY WHERE START_TIME >= ? "
            "ORDER BY START_TIME", (day_range(days) * 1000,)):
        s = {k: v.get("value") for k, v in json.loads(summ or "{}").items() if isinstance(v, dict)}
        zones = {k[6:].lower(): mins(int(s[k]) // 60) for k in s if k.startswith("hrZone") and s[k]}
        out.append({"name": name, "start": hm(start), "minutes": round((end - start) / 60000),
                    "active_kcal": s.get("active_calories"), "steps": s.get("steps"),
                    "avg_hr": s.get("averageHR"), "max_hr": s.get("maxHR"), "hr_zones": zones})
    return out


@mcp.tool()
def band_workouts(days: int = 30) -> list[dict]:
    """Workouts recorded on the band: start, minutes, active kcal, steps, avg/max HR, time per HR zone."""
    with gb() as con: return _band_workouts(con, days)


# ---------- gym (Open Gym, via dregs's export feed) ----------

_gym = {}


def gym(what):
    """state or exercises from dregs, cached 2 min; falls back to the last copy if dregs is unreachable."""
    hit = _gym.get(what)
    if hit and time.time() - hit[0] < 120: return hit[1]
    path = os.path.join(CACHE, f"open-gym-{what}.json")
    try:
        data = httpx.get(f"{GYM_URL}/{what}", timeout=15).raise_for_status().json()
        with open(path + ".tmp", "w") as f: json.dump(data, f)
        os.replace(path + ".tmp", path)
    except Exception:
        if not os.path.exists(path): raise ToolError("Open Gym feed on dregs unreachable and no saved copy yet")
        data = json.load(open(path))
    _gym[what] = (time.time(), data); return data


def ex_name(eid, st):
    for c in st.get("customEx") or []:
        if str(c.get("id")) == eid: return c.get("name") or c.get("n") or eid
    return (gym("exercises").get(eid) or {}).get("n") or eid


def fmt_set(s, unit):
    if "w" in s or "r" in s:
        return (f"{s['w']}{unit}" if s.get("w") is not None else "bodyweight") + (f" x {s['r']}" if s.get("r") else "")
    bits = [f"{s['min']} min" if s.get("min") else "", f"speed {s['speed']}" if s.get("speed") else "",
            f"incline {s['incline']}" if s.get("incline") else "", f"{s['s']} s" if s.get("s") else ""]
    return ", ".join(b for b in bits if b) or json.dumps({k: v for k, v in s.items() if k not in ("sid", "at", "eat", "done")})


def workouts(st, days):
    gone = set((st.get("deleted") or {}).get("workouts") or {})
    since = (date.today() - timedelta(days=days - 1)).isoformat()
    return [w for w in st.get("workouts") or [] if w.get("id") not in gone and w.get("d", "") >= since]


@mcp.tool()
def gym_workouts(days: int = 14) -> list[dict]:
    """Gym sessions from Open Gym: date, name, minutes, each exercise with its done sets, volume and PRs."""
    st = gym("state"); unit = st.get("unit") or "kg"; out = []
    for w in sorted(workouts(st, days), key=lambda w: w.get("start") or 0):
        exs = []
        for e in w.get("entries") or []:
            sets = [fmt_set(s, unit) for s in e.get("sets") or [] if s.get("done")]
            if sets: exs.append({"exercise": ex_name(e["id"], st), "sets": sets})
        out.append({"date": w.get("d"), "name": w.get("name"),
                    "minutes": round((w["end"] - w["start"]) / 60000) if w.get("end") and w.get("start") else None,
                    "exercises": exs, "volume": w.get("vol"), "prs": [ex_name(p, st) for p in w.get("prs") or []]})
    return out


@mcp.tool()
def exercise_history(name: str, days: int = 365) -> list[dict]:
    """Every session of exercises whose name contains `name` (e.g. 'pulldown'): sets, top weight,
    best estimated 1-rep max (Epley)."""
    st = gym("state"); unit = st.get("unit") or "kg"; q = name.lower(); out = []
    for w in sorted(workouts(st, days), key=lambda w: w.get("start") or 0):
        for e in w.get("entries") or []:
            n = ex_name(e["id"], st)
            done = [s for s in e.get("sets") or [] if s.get("done")]
            if q not in n.lower() or not done: continue
            ws = [s for s in done if s.get("w") and s.get("r")]
            out.append({"date": w.get("d"), "exercise": n, "sets": [fmt_set(s, unit) for s in done],
                        "top_weight": max((s["w"] for s in ws), default=None),
                        "est_1rm": round(max((s["w"] * (1 + s["r"] / 30) for s in ws), default=0), 1) or None})
    if not out: raise ToolError(f"no sessions of an exercise matching '{name}'")
    return out


@mcp.tool()
def bodyweight(days: int = 90) -> list[dict]:
    """Bodyweight entries (date, weight) from Open Gym."""
    st = gym("state"); since = (date.today() - timedelta(days=days - 1)).isoformat()
    return [{"date": b["d"], "weight": b["w"], "unit": st.get("unit") or "kg"}
            for b in st.get("bodyweight") or [] if b.get("d", "") >= since]


@mcp.tool()
def routines() -> list[dict]:
    """Saved Open Gym routines with their planned exercises."""
    st = gym("state")
    return [{"name": r.get("name"), "exercises": [ex_name(e["id"], st) for e in r.get("ex") or []]}
            for r in st.get("routines") or []]


@mcp.tool()
def overview() -> dict:
    """Today at a glance: last night's sleep, today's activity, latest weight, last gym and band workouts."""
    out = {}
    try:
        with gb() as con:
            nights = [s for s in _sleep(con, day_range(3)) if not s.get("nap")]
            out["last_night"] = nights[-1] if nights else None
            out["today"] = (_days(con, 1) or [None])[-1]
            bw = _band_workouts(con, 30); out["last_band_workout"] = bw[-1] if bw else None
            last = con.execute("SELECT max(TIMESTAMP) FROM HUAWEI_ACTIVITY_SAMPLE").fetchone()[0]
            out["band_data_until"] = datetime.fromtimestamp(last).strftime("%Y-%m-%d %H:%M") if last else None
    except ToolError as e: out["band"] = str(e)
    try:
        gw = gym_workouts(60); out["last_gym_workout"] = gw[-1] if gw else None
        b = bodyweight(3650); out["latest_bodyweight"] = b[-1] if b else None
    except ToolError as e: out["gym"] = str(e)
    return out


if __name__ == "__main__":
    mcp.run("streamable-http", host="0.0.0.0", port=8767)
