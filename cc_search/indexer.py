#!/usr/bin/env python3
"""Incremental indexer for Claude Code session JSONL files -> SQLite FTS5."""
import json
import os
import re
import sqlite3
import sys
import time

CLAUDE_PROJECTS = os.path.expanduser("~/.claude/projects")
DATA_DIR = os.path.expanduser("~/.cc-search")
DB_PATH = os.path.join(DATA_DIR, "index.db")

# Truncate huge tool inputs/outputs so the index stays lean. Overridable with
# --max-tool-text; the chosen value is stored in the index (0 = no limit).
DEFAULT_MAX_TOOL_TEXT = 4000

SCHEMA = """
PRAGMA journal_mode=WAL;

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY,
    mtime REAL NOT NULL,
    size INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    session_id TEXT PRIMARY KEY,
    project TEXT NOT NULL,
    project_dir TEXT NOT NULL,
    path TEXT NOT NULL,
    cwd TEXT,
    title TEXT,
    first_prompt TEXT,
    started_at TEXT,
    last_at TEXT,
    msg_count INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY,
    session_id TEXT NOT NULL,
    uuid TEXT,
    role TEXT NOT NULL,          -- user | assistant | thinking | tool_result
    ts TEXT,
    seq INTEGER NOT NULL,        -- order within the session
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages(session_id, seq);

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    text,
    content='messages',
    content_rowid='id',
    tokenize="unicode61 remove_diacritics 2"
);
"""


def project_label(dirname):
    """'-Users-jane-Desktop-acme-webapp' -> readable tail ('acme/webapp')."""
    parts = [p for p in dirname.split("-") if p]
    # drop home-path components (Users/<user>/...) and common workspace folders
    skip = {p for p in os.path.expanduser("~").split(os.sep) if p}
    skip |= {"Users", "home", "Desktop", "desktop", "Documents", "projects", "dev", "src"}
    tail = [p for p in parts if p not in skip]
    return "/".join(tail) if tail else dirname


def truncate(text, limit):
    return text[:limit] if limit else text


def extract_texts(entry, max_tool_text=DEFAULT_MAX_TOOL_TEXT):
    """Yield (role, text) pairs worth indexing from one JSONL entry."""
    etype = entry.get("type")
    if etype not in ("user", "assistant"):
        return
    if entry.get("isSidechain"):
        role_prefix = "agent:"
    else:
        role_prefix = ""
    msg = entry.get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        if content.strip():
            yield role_prefix + etype, content
        return
    if not isinstance(content, list):
        return
    for block in content:
        if not isinstance(block, dict):
            continue
        btype = block.get("type")
        if btype == "text":
            t = block.get("text", "")
            if t.strip():
                yield role_prefix + etype, t
        elif btype == "thinking":
            t = block.get("thinking", "")
            if t.strip():
                yield role_prefix + "thinking", t
        elif btype == "tool_use":
            name = block.get("name", "")
            inp = block.get("input")
            try:
                inp_s = truncate(json.dumps(inp, ensure_ascii=False), max_tool_text)
            except (TypeError, ValueError):
                inp_s = truncate(str(inp), max_tool_text)
            yield role_prefix + "tool_use", f"{name} {inp_s}"
        elif btype == "tool_result":
            c = block.get("content")
            texts = []
            if isinstance(c, str):
                texts.append(c)
            elif isinstance(c, list):
                for sub in c:
                    if isinstance(sub, dict) and sub.get("type") == "text":
                        texts.append(sub.get("text", ""))
            t = "\n".join(texts).strip()
            if t:
                yield role_prefix + "tool_result", truncate(t, max_tool_text)


def index_session(db, project_dir, session_id, main_path, subagent_paths, max_tool_text=DEFAULT_MAX_TOOL_TEXT):
    label = project_label(project_dir)

    # wipe previous data for this session (re-index)
    old = db.execute("SELECT id FROM messages WHERE session_id=?", (session_id,)).fetchall()
    if old:
        db.executemany(
            "INSERT INTO messages_fts(messages_fts, rowid, text) "
            "SELECT 'delete', id, text FROM messages WHERE id=?",
            [(r[0],) for r in old],
        )
        db.execute("DELETE FROM messages WHERE session_id=?", (session_id,))
    db.execute("DELETE FROM sessions WHERE session_id=?", (session_id,))

    title = None
    first_prompt = None
    started_at = None
    last_at = None
    cwd = None
    seq = 0
    rows = []

    def parse(path, force_agent):
        nonlocal title, first_prompt, started_at, last_at, cwd, seq
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except json.JSONDecodeError:
                    continue
                etype = entry.get("type")
                if etype == "ai-title":
                    title = entry.get("aiTitle") or entry.get("title") or title
                if cwd is None and not force_agent and entry.get("cwd"):
                    cwd = entry["cwd"]
                ts = entry.get("timestamp")
                if ts:
                    if started_at is None or ts < started_at:
                        started_at = ts
                    if last_at is None or ts > last_at:
                        last_at = ts
                for role, text in extract_texts(entry, max_tool_text):
                    if force_agent and not role.startswith("agent:"):
                        role = "agent:" + role
                    if first_prompt is None and role == "user" and entry.get("promptSource") in ("typed", None):
                        first_prompt = text[:300]
                    seq += 1
                    rows.append((session_id, entry.get("uuid"), role, ts, seq, text))

    if main_path:
        parse(main_path, force_agent=False)
    for sub in sorted(subagent_paths):
        parse(sub, force_agent=True)

    if not rows and title is None:
        return 0

    db.executemany(
        "INSERT INTO messages(session_id, uuid, role, ts, seq, text) VALUES (?,?,?,?,?,?)",
        rows,
    )
    # keep FTS in sync via content table triggers-by-hand
    db.execute(
        "INSERT INTO messages_fts(rowid, text) "
        "SELECT id, text FROM messages WHERE session_id=?",
        (session_id,),
    )
    db.execute(
        "INSERT INTO sessions(session_id, project, project_dir, path, cwd, title, first_prompt, "
        "started_at, last_at, msg_count) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (session_id, label, project_dir, main_path or "", cwd, title, first_prompt, started_at, last_at, len(rows)),
    )
    return len(rows)


def open_private_db():
    """Connect to the index, keeping it readable by the current user only."""
    os.makedirs(DATA_DIR, mode=0o700, exist_ok=True)
    os.chmod(DATA_DIR, 0o700)
    db = sqlite3.connect(DB_PATH)
    os.chmod(DB_PATH, 0o600)
    return db


def reindex(progress=None, max_tool_text=None):
    """Index new/changed session files. Returns stats dict.

    max_tool_text: new truncation limit for tool text (0 = no limit). None keeps
    the limit stored in the index. Changing it forces a full reindex.
    """
    db = open_private_db()
    db.executescript(SCHEMA)
    try:
        # migrate pre-0.2 databases; force a full reindex to backfill the new column
        db.execute("ALTER TABLE sessions ADD COLUMN cwd TEXT")
        db.execute("DELETE FROM files")
    except sqlite3.OperationalError:
        pass  # column already exists
    row = db.execute("SELECT value FROM settings WHERE key='max_tool_text'").fetchone()
    stored_limit = int(row[0]) if row else DEFAULT_MAX_TOOL_TEXT
    limit = stored_limit if max_tool_text is None else max_tool_text
    if limit != stored_limit:
        db.execute("DELETE FROM files")  # every session must be re-truncated
    db.execute(
        "INSERT OR REPLACE INTO settings(key, value) VALUES ('max_tool_text', ?)", (str(limit),))
    db.commit()
    known = {p: (m, s) for p, m, s in db.execute("SELECT path, mtime, size FROM files")}

    # discover sessions: <project>/<sid>.jsonl + <project>/<sid>/subagents/*.jsonl
    groups = {}  # (project_dir, sid) -> {"main": path|None, "subs": [paths]}
    seen = set()
    if os.path.isdir(CLAUDE_PROJECTS):
        for project_dir in sorted(os.listdir(CLAUDE_PROJECTS)):
            full_dir = os.path.join(CLAUDE_PROJECTS, project_dir)
            if not os.path.isdir(full_dir):
                continue
            for name in os.listdir(full_dir):
                full = os.path.join(full_dir, name)
                if name.endswith(".jsonl") and os.path.isfile(full):
                    sid = name[:-6]
                    groups.setdefault((project_dir, sid), {"main": None, "subs": []})["main"] = full
                elif os.path.isdir(full):
                    subdir = os.path.join(full, "subagents")
                    if os.path.isdir(subdir):
                        subs = [
                            os.path.join(subdir, s)
                            for s in os.listdir(subdir)
                            if s.endswith(".jsonl")
                        ]
                        if subs:
                            groups.setdefault((project_dir, name), {"main": None, "subs": []})["subs"] = subs

    todo = []
    for (project_dir, sid), g in groups.items():
        paths = ([g["main"]] if g["main"] else []) + g["subs"]
        stats_now = {}
        changed = False
        for p in paths:
            try:
                st = os.stat(p)
            except OSError:
                continue
            seen.add(p)
            stats_now[p] = (st.st_mtime, st.st_size)
            if known.get(p) != (st.st_mtime, st.st_size):
                changed = True
        if changed:
            todo.append((project_dir, sid, g, stats_now))

    # remove sessions whose files disappeared entirely
    gone_paths = set(known) - seen
    live_sids = {sid for (_, sid) in groups}
    for path in gone_paths:
        db.execute("DELETE FROM files WHERE path=?", (path,))
    for (sid,) in db.execute("SELECT session_id FROM sessions").fetchall():
        if sid not in live_sids:
            for (rid,) in db.execute("SELECT id FROM messages WHERE session_id=?", (sid,)):
                db.execute(
                    "INSERT INTO messages_fts(messages_fts, rowid, text) "
                    "SELECT 'delete', id, text FROM messages WHERE id=?", (rid,))
            db.execute("DELETE FROM messages WHERE session_id=?", (sid,))
            db.execute("DELETE FROM sessions WHERE session_id=?", (sid,))

    total_msgs = 0
    t0 = time.time()
    for i, (project_dir, sid, g, stats_now) in enumerate(todo):
        n = index_session(db, project_dir, sid, g["main"], g["subs"], limit)
        total_msgs += n
        for p, (mt, sz) in stats_now.items():
            db.execute("INSERT OR REPLACE INTO files(path, mtime, size) VALUES (?,?,?)", (p, mt, sz))
        db.commit()
        if progress:
            progress(i + 1, len(todo), sid)

    db.commit()
    stats = {
        "files_indexed": len(todo),
        "messages_indexed": total_msgs,
        "seconds": round(time.time() - t0, 1),
        "total_sessions": db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
        "total_messages": db.execute("SELECT COUNT(*) FROM messages").fetchone()[0],
        "max_tool_text": limit,
    }
    db.close()
    return stats


if __name__ == "__main__":
    def show(i, n, path):
        sys.stdout.write(f"\r[{i}/{n}] {os.path.basename(path)[:40]:<40}")
        sys.stdout.flush()

    stats = reindex(progress=show)
    print()
    print(json.dumps(stats, indent=2))
