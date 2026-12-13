"""Read-only feed of Open Gym data for the health MCP on blackveil (tailnet only).

GET /state      your Open Gym state (workouts, bodyweight, routines, ...) as stored by the api
GET /exercises  {id: {n, bp, eq}} exercise names, taken from the web app's own catalogue

Runs as 1000:1000 with the data folder read-only: the state files are world-readable, while
db.json (passkeys), secret and vapid.json are 0600 root, so this process cannot read them.
"""
import glob, http.server, json, os, re, time, urllib.request

DATA = os.environ.get("DATA_DIR", "/data")
WEB = os.environ.get("WEB_URL", "http://web")
_cat = {"t": 0.0, "data": None}


def state_file():
    files = glob.glob(os.path.join(DATA, "state-*.json"))
    if not files: raise FileNotFoundError("no state-*.json in " + DATA)
    return max(files, key=os.path.getmtime)  # one person on this server: the newest is theirs


def exercises():
    if _cat["data"] is None or time.time() - _cat["t"] > 3600:
        get = lambda p: urllib.request.urlopen(WEB + p, timeout=20).read().decode()
        index = re.search(r"assets/index-[\w-]+\.js", get("/"))[0]      # page -> main script
        chunk = re.search(r"exercises-[\w-]+\.js", get("/" + index))[0]  # main script -> catalogue
        js = get("/assets/" + chunk)
        raw = js[js.index("JSON.parse(`") + 12:]
        raw = raw[:raw.index("`)")].replace("\\\\", "\\")               # undo the template literal
        _cat["data"] = {e["id"]: {k: e.get(k) for k in ("n", "bp", "eq")} for e in json.loads(raw)}
        _cat["t"] = time.time()
    return _cat["data"]


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        try:
            if self.path == "/state": body = open(state_file(), "rb").read()
            elif self.path == "/exercises": body = json.dumps(exercises()).encode()
            else: self.send_error(404); return
        except Exception as e:
            self.send_error(502, str(e)[:200]); return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers(); self.wfile.write(body)

    def log_message(self, *a): pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("0.0.0.0", 8790), Handler).serve_forever()
