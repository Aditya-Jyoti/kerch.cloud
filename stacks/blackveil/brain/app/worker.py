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


def related(con, rel, n=3):  # notes whose chunks sit closest to this note's chunks
    best = {}
    for (v,) in con.execute("SELECT v.embedding FROM vec v JOIN chunks c ON c.id=v.rowid WHERE c.path=?", (rel,)):
        for p, d in con.execute("""SELECT c.path, v.distance FROM vec v JOIN chunks c ON c.id=v.rowid
                                   WHERE v.embedding MATCH ? AND k=10""", (v,)):
            if p != rel: best[p] = min(d, best.get(p, d))
    return sorted(best, key=best.get)[:n]


def process(con, path):
    rel = str(path.relative_to(VAULT)); text = path.read_text(errors="ignore")
    h = hashlib.sha256(text.encode()).hexdigest()
    row = con.execute("SELECT hash FROM notes WHERE path=?", (rel,)).fetchone()
    if row and row[0] == h: return
    meta = chat_json(PROMPT.format(title=path.stem, body=text[:24000]))
    forget(con, rel)
    cs = chunks(text); vecs = embed([c[1][:4000] for c in cs]) if cs else []
    for (heading, body), v in zip(cs, vecs):
        cid = con.execute("INSERT INTO chunks(path,heading,text) VALUES(?,?,?)", (rel, heading, body)).lastrowid
        con.execute("INSERT INTO vec(rowid, embedding) VALUES(?,?)", (cid, sqlite_vec.serialize_float32(v)))
    con.execute("REPLACE INTO notes VALUES(?,?,?,?,?)",
                (rel, h, meta.get("summary", ""), json.dumps(meta.get("tags", [])), datetime.now().isoformat()))
    con.commit()
    out = VAULT / "summaries" / rel; out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("---\nsource: \"[[" + rel[:-3] + "]]\"\ntags: " + json.dumps(meta.get("tags", [])) + "\n---\n\n"
                   + meta.get("summary", "") + "\n\n" + "\n".join(f"- {k}" for k in meta.get("key_points", []))
                   + "\n\n## Related\n" + "\n".join(f"- [[{r[:-3]}]]" for r in related(con, rel)) + "\n")
    print("indexed", rel, flush=True)


if __name__ == "__main__":
    con = db()
    while True:
        seen = set()
        for p in vault_notes():
            seen.add(str(p.relative_to(VAULT)))
            try: process(con, p)
            except Exception as e: print("failed", p, e, flush=True)
        for (rel,) in con.execute("SELECT path FROM notes").fetchall():  # deleted notes
            if rel not in seen:
                forget(con, rel); con.execute("DELETE FROM notes WHERE path=?", (rel,)); con.commit()
                (VAULT / "summaries" / rel).unlink(missing_ok=True)
                print("deleted", rel, flush=True)
        time.sleep(int(os.environ.get("INTERVAL", "120")))
