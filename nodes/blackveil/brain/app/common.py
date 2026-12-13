import json, os, re, sqlite3
from datetime import datetime
from pathlib import Path

import httpx, sqlite_vec
from mcp.server.mcpserver.exceptions import ToolError

VAULT   = Path(os.environ.get("VAULT", "/vault"))
OLLAMA  = os.environ.get("OLLAMA_URL", "http://slat.tail44f27b.ts.net:11434")
CHAT_M  = os.environ.get("CHAT_MODEL", "qwen3:4b")
EMB_M   = os.environ.get("EMBED_MODEL", "nomic-embed-text")
DB_PATH = os.environ.get("DB_PATH", "/data/brain.db")
SKIP    = {"summaries", ".stfolder", ".stversions", ".obsidian", ".trash", "Templates", "_template"}
DONE    = set("xX-")  # checkbox markers that count as done (rollover plugin's doneStatusMarkers)


def db():
    con = sqlite3.connect(DB_PATH, timeout=30)  # worker and MCP server share the file
    con.enable_load_extension(True); sqlite_vec.load(con)
    con.executescript("""
      PRAGMA journal_mode=WAL;
      CREATE TABLE IF NOT EXISTS notes(path TEXT PRIMARY KEY, hash TEXT, summary TEXT, tags TEXT, updated TEXT);
      CREATE TABLE IF NOT EXISTS chunks(id INTEGER PRIMARY KEY, path TEXT, heading TEXT, text TEXT);
      CREATE VIRTUAL TABLE IF NOT EXISTS vec USING vec0(embedding float[768]);
    """)
    return con


def embed(texts: list[str]) -> list[list[float]]:
    r = httpx.post(f"{OLLAMA}/api/embed", json={"model": EMB_M, "input": texts}, timeout=120)
    r.raise_for_status(); return r.json()["embeddings"]


def chat_json(prompt: str) -> dict:
    r = httpx.post(f"{OLLAMA}/api/chat", timeout=300, json={
        "model": CHAT_M, "stream": False, "think": False, "format": "json",
        "messages": [{"role": "user", "content": prompt}]})
    r.raise_for_status(); return json.loads(r.json()["message"]["content"])


def vault_notes():
    for p in VAULT.rglob("*.md"):
        if not SKIP.intersection(p.relative_to(VAULT).parts):
            yield p


def inside_vault(rel: str) -> Path:
    """Resolve a vault-relative path; refuse ../../etc/passwd and symlinks out."""
    p = (VAULT / rel).resolve()
    if VAULT.resolve() not in p.parents: raise ToolError("outside vault")
    return p


def daily_cfg():
    """(folder, strptime format) of the daily notes. Obsidian's own config isn't synced, so env."""
    fmt = os.environ.get("DAILY_FORMAT", "YYYY-MM-DD")
    fmt = fmt.replace("YYYY", "%Y").replace("YY", "%y").replace("MM", "%m").replace("DD", "%d")
    return VAULT / os.environ.get("DAILY_DIR", "Daily"), fmt


def daily_notes():
    """[(date, path)] of the daily notes, oldest first."""
    folder, fmt = daily_cfg(); out = []
    for p in folder.glob("*.md"):
        try: out.append((datetime.strptime(p.stem, fmt).date(), p))
        except ValueError: pass
    return sorted(out)


TODO = re.compile(r"^(\s*)[-*+] \[(.)\] (.*\S)")


def todos_in(text):
    """Checkbox items in a note: [{text, parent, done}]; parent is the item it is nested under."""
    out, stack = [], []
    for line in text.splitlines():
        m = TODO.match(line)
        if not m: continue
        ind = len(m[1].expandtabs(4))
        while stack and stack[-1][0] >= ind: stack.pop()
        out.append({"text": m[3].strip(), "parent": stack[-1][1] if stack else None, "done": m[2] in DONE})
        stack.append((ind, m[3].strip()))
    return out
