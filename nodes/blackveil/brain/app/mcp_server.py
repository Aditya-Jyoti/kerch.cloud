import json
from datetime import date

import sqlite_vec
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from common import *

mcp = MCPServer("brain")


@mcp.tool()
def search(query: str, k: int = 8) -> list[dict]:
    """Semantic search across my notes. Returns matching passages with their note path and summary."""
    con = db(); v = embed([query])[0]
    rows = con.execute("""SELECT c.path, c.heading, c.text, v.distance, n.summary
                          FROM vec v JOIN chunks c ON c.id=v.rowid LEFT JOIN notes n ON n.path=c.path
                          WHERE v.embedding MATCH ? AND k=? ORDER BY v.distance""",
                       (sqlite_vec.serialize_float32(v), k)).fetchall()
    return [{"path": p, "heading": h, "text": t[:1500], "distance": d, "summary": s} for p, h, t, d, s in rows]


@mcp.tool()
def read(path: str) -> str:
    """Read a full note by its vault-relative path."""
    return inside_vault(path).read_text()


@mcp.tool()
def recent(n: int = 10) -> list[dict]:
    """Most recently indexed notes with their one-line summaries."""
    rows = db().execute("SELECT path, summary, tags, updated FROM notes ORDER BY updated DESC LIMIT ?", (n,))
    return [{"path": p, "summary": s, "tags": json.loads(t), "updated": u} for p, s, t, u in rows]


@mcp.tool()
def todos() -> dict:
    """My todos, read live from the daily notes. `open`: the current list (latest daily note), each with
    `since` (first daily note it appeared in) and `days_open` (how long it has been rolling over, i.e. backlog).
    `done`: ticked in the latest note. `dropped`: open in an earlier note, gone from the latest without being ticked."""
    notes = daily_notes()
    if not notes: return {"error": "no daily notes found"}
    first, done_ever = {}, set()
    for d, p in notes:
        for t in todos_in(p.read_text(errors="ignore")):
            k = (t["parent"], t["text"]); first.setdefault(k, d)
            if t["done"]: done_ever.add(k)
    day, latest = notes[-1]
    cur = todos_in(latest.read_text(errors="ignore")); cur_keys = {(t["parent"], t["text"]) for t in cur}

    def item(k):
        return {"text": k[1], "parent": k[0], "since": first[k].isoformat(), "days_open": (date.today() - first[k]).days}
    return {"note": str(latest.relative_to(VAULT)), "date": day.isoformat(),
            "open": [item((t["parent"], t["text"])) for t in cur if not t["done"]],
            "done": [{"text": t["text"], "parent": t["parent"]} for t in cur if t["done"]],
            "dropped": sorted((item(k) for k in first if k not in cur_keys and k not in done_ever),
                              key=lambda i: i["since"])}


def _note(path: str):
    p = inside_vault(path if path.endswith(".md") else path + ".md")
    if SKIP.intersection(p.relative_to(VAULT.resolve()).parts): raise ToolError("not a notes folder")
    return p


@mcp.tool()
def list_folder(path: str = "") -> dict:
    """Folders and notes in a vault folder ('' = the top). Use it to find where something belongs
    (a journal, a places/restaurants note, ...) before writing; if nothing fits, ask me where."""
    d = inside_vault(path) if path else VAULT.resolve()
    if not d.is_dir(): raise ToolError("no such folder")
    kids = sorted(c for c in d.iterdir() if not c.name.startswith(".") and c.name not in SKIP)
    return {"folders": [c.name for c in kids if c.is_dir()], "notes": [c.name for c in kids if c.suffix == ".md"]}


@mcp.tool()
def append_to_note(path: str, content: str) -> str:
    """Add markdown to the end of a note, e.g. a journal entry. Creates the note (and folders) if it
    doesn't exist. path is vault-relative, e.g. 'Brain Dump/Journal/2026-12.md'. Existing text is never changed."""
    p = _note(path); p.parent.mkdir(parents=True, exist_ok=True)
    old = p.read_text() if p.exists() else ""
    with open(p, "a") as f: f.write(("\n" if old and not old.endswith("\n") else "") + ("\n" if old else "") + content.rstrip() + "\n")
    return str(p.relative_to(VAULT.resolve()))


@mcp.tool()
def edit_note(path: str, old_text: str, new_text: str) -> str:
    """Replace one exact piece of text in an existing note, e.g. tick a todo ('- [ ] Gym' -> '- [x] Gym')
    or fix a line. old_text must appear exactly once; read the note first to copy it exactly."""
    p = _note(path)
    if not p.is_file(): raise ToolError("no such note")
    text = p.read_text()
    n = text.count(old_text)
    if n != 1: raise ToolError(f"old_text found {n} times, it must be exactly once")
    p.write_text(text.replace(old_text, new_text))
    return str(p.relative_to(VAULT.resolve()))


@mcp.tool()
def save_note(folder: str, title: str, content: str) -> str:
    """Save a new markdown note into the vault (e.g. folder='Brain Dump/Ideas'). Never overwrites an existing note."""
    p = inside_vault(f"{folder}/{title}.md")
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "x") as f: f.write(content)  # "x" fails if the note already exists
    return str(p.relative_to(VAULT.resolve()))


if __name__ == "__main__":
    mcp.run("streamable-http", host="0.0.0.0", port=8765)
