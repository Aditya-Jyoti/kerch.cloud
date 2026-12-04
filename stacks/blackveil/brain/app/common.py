import json, os, sqlite3
from pathlib import Path

import httpx, sqlite_vec

VAULT   = Path(os.environ.get("VAULT", "/vault"))
OLLAMA  = os.environ.get("OLLAMA_URL", "http://slat.tail44f27b.ts.net:11434")
CHAT_M  = os.environ.get("CHAT_MODEL", "qwen3:4b")
EMB_M   = os.environ.get("EMBED_MODEL", "nomic-embed-text")
DB_PATH = os.environ.get("DB_PATH", "/data/brain.db")
SKIP    = {"summaries", ".stfolder", ".stversions", ".obsidian", ".trash"}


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
    if VAULT.resolve() not in p.parents: raise ValueError("outside vault")
    return p
