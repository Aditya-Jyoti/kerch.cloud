# Takes doco-cd's Apprise-style POST {urls, title, body, type} and publishes it
# to ntfy with a priority from the type. urls is ntfy(s)://<token>@<host>/<topic>.
import json, urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

NTFY = "http://ntfy"
PRIORITY = {"failure": 4, "error": 4, "warning": 3, "success": 2, "info": 2}

class Relay(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200 if self.path == "/health" else 404); self.end_headers()

    def do_POST(self):
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))))
            for url in filter(None, req["urls"].split(",")):
                u = urlsplit(url.strip())
                msg = {"topic": u.path.strip("/"), "title": req.get("title", ""),
                       "message": req.get("body", ""), "priority": PRIORITY.get(req.get("type"), 3)}
                r = urllib.request.Request(NTFY, json.dumps(msg).encode(), method="POST",
                    headers={"Authorization": f"Bearer {u.username}", "Content-Type": "application/json"})
                urllib.request.urlopen(r, timeout=10)
            self.send_response(200)
        except Exception as e:
            print("relay failed:", type(e).__name__, e, flush=True)
            self.send_response(502)
        self.end_headers()

    def log_message(self, *a): pass

ThreadingHTTPServer(("", 8000), Relay).serve_forever()
