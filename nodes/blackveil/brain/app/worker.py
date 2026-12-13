import hashlib, json, re, time
from datetime import datetime

import sqlite_vec

from common import *

PROMPT = """You are indexing a personal note. Return JSON:
{{"summary": "one sentence", "tags": ["3-5 lowercase tags"], "key_points": ["up to 5 short points"]}}
Note title: {title}
---
{body}"""


def chunks(text):  # split on ## headings, keep it simple
    parts = re.split(r"(?m)^(?=##\s)", text)
    return [(p.splitlines()[0].lstrip("# ").strip() if p.startswith("#") else "", p.strip())
            for p in parts if p.strip()]


def forget(con, rel):
    old = [r[0] for r in con.execute("SELECT id FROM chunks WHERE path=?", (rel,))]
    con.executemany("DELETE FROM vec WHERE rowid=?", [(i,) for i in old])
    con.execute("DELETE FROM chunks WHERE path=?", (rel,))


# A changed note is indexed once it has been quiet for SETTLE seconds, or once its changes have
# waited SETTLE seconds (so a note edited for an hour is re-indexed about every SETTLE, not only at the end).
SETTLE = int(os.environ.get("SETTLE", "600"))
pending = {}  # rel -> when we first saw changes not yet indexed


def process(con, path):
    rel = str(path.relative_to(VAULT)); text = path.read_text(errors="ignore")
    h = hashlib.sha256(text.encode()).hexdigest()
    row = con.execute("SELECT hash FROM notes WHERE path=?", (rel,)).fetchone()
    if row and row[0] == h: pending.pop(rel, None); return
    now = time.time(); waiting = now - pending.setdefault(rel, now)
    if now - path.stat().st_mtime < SETTLE and waiting < SETTLE: return  # still being written; next pass
    pending.pop(rel, None)
    daily = path.parent == daily_cfg()[0]  # daily notes: searchable, but no summary
    meta = {} if daily else chat_json(PROMPT.format(title=path.stem, body=text[:24000]))
    forget(con, rel)
    cs = chunks(text); vecs = embed([c[1][:4000] for c in cs]) if cs else []
    for (heading, body), v in zip(cs, vecs):
        cid = con.execute("INSERT INTO chunks(path,heading,text) VALUES(?,?,?)", (rel, heading, body)).lastrowid
        con.execute("INSERT INTO vec(rowid, embedding) VALUES(?,?)", (cid, sqlite_vec.serialize_float32(v)))
    summary = "\n".join([meta.get("summary", "")] + [f"- {k}" for k in meta.get("key_points", [])]).strip()
    con.execute("REPLACE INTO notes VALUES(?,?,?,?,?)",
                (rel, h, summary, json.dumps(meta.get("tags", [])), datetime.now().isoformat()))
    con.commit()
    print("indexed", rel, flush=True)


ALIVE = Path("/tmp/alive")  # healthcheck: touched every loop and note

if __name__ == "__main__":
    con = db()
    while True:
        seen = set()
        for p in vault_notes():
            ALIVE.touch()
            seen.add(str(p.relative_to(VAULT)))
            try: process(con, p)
            except Exception as e: print("failed", p, e, flush=True)
        for (rel,) in con.execute("SELECT path FROM notes").fetchall():  # deleted notes
            if rel not in seen:
                forget(con, rel); con.execute("DELETE FROM notes WHERE path=?", (rel,)); con.commit()
                print("deleted", rel, flush=True)
        ALIVE.touch()
        time.sleep(int(os.environ.get("INTERVAL", "120")))
