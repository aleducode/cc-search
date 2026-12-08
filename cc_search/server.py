#!/usr/bin/env python3
"""Local web server for searching Claude Code sessions. Zero dependencies."""
import argparse
import json
import os
import re
import sqlite3
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

try:
    from . import indexer
except ImportError:
    import indexer

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")

_reindex_state = {"running": False, "done": 0, "total": 0, "last_stats": None}
_reindex_lock = threading.Lock()


def get_db():
    db = sqlite3.connect(indexer.DB_PATH)
    db.row_factory = sqlite3.Row
    return db


def fts_query(raw):
    """Turn free text into a safe FTS5 query: quoted phrases kept, words get prefix match."""
    phrases = re.findall(r'"([^"]+)"', raw)
    rest = re.sub(r'"[^"]*"', " ", raw)
    words = re.findall(r"[^\s]+", rest)
    parts = ['"%s"' % p.replace('"', "") for p in phrases]
    parts += ['"%s"*' % w.replace('"', "") for w in words if w]
    return " ".join(parts)


def api_search(params):
    q = (params.get("q") or "").strip()
    if not q:
        return {"results": [], "total": 0}
    match = fts_query(q)
    if not match:
        return {"results": [], "total": 0}

    where = ["messages_fts MATCH ?"]
    args = [match]
    if params.get("project"):
        where.append("s.project = ?")
        args.append(params["project"])
    roles = [r for r in (params.get("roles") or "").split(",") if r]
    if roles:
        placeholders = ",".join("?" for _ in roles)
        where.append(f"replace(m.role, 'agent:', '') IN ({placeholders})")
        args += roles
    if params.get("from"):
        where.append("m.ts >= ?")
        args.append(params["from"])
    if params.get("to"):
        where.append("m.ts <= ?")
        args.append(params["to"] + "￿")
    if params.get("session"):
        where.append("m.session_id = ?")
        args.append(params["session"])

    limit = min(int(params.get("limit", 50)), 200)
    offset = int(params.get("offset", 0))
    order = "s.last_at DESC, m.ts DESC" if params.get("sort") == "recent" else "bm25(messages_fts)"

    db = get_db()
    try:
        wsql = " AND ".join(where)
        total = db.execute(
            f"SELECT COUNT(*) FROM messages_fts "
            f"JOIN messages m ON m.id = messages_fts.rowid "
            f"JOIN sessions s ON s.session_id = m.session_id WHERE {wsql}",
            args,
        ).fetchone()[0]
        rows = db.execute(
            f"SELECT m.id, m.session_id, m.role, m.ts, m.seq, "
            f"snippet(messages_fts, 0, '\x02', '\x03', ' … ', 32) AS snip, "
            f"s.project, s.title, s.first_prompt, s.cwd "
            f"FROM messages_fts "
            f"JOIN messages m ON m.id = messages_fts.rowid "
            f"JOIN sessions s ON s.session_id = m.session_id "
            f"WHERE {wsql} ORDER BY {order} LIMIT ? OFFSET ?",
            args + [limit, offset],
        ).fetchall()
    except sqlite3.OperationalError as e:
        return {"results": [], "total": 0, "error": str(e)}
    finally:
        db.close()
    return {"results": [dict(r) for r in rows], "total": total}


def api_projects():
    db = get_db()
    rows = db.execute(
        "SELECT project, COUNT(*) AS sessions, SUM(msg_count) AS messages, MAX(last_at) AS last_at "
        "FROM sessions GROUP BY project ORDER BY last_at DESC"
    ).fetchall()
    db.close()
    return {"projects": [dict(r) for r in rows]}


def api_sessions(params):
    db = get_db()
    where, args = [], []
    if params.get("project"):
        where.append("project = ?")
        args.append(params["project"])
    wsql = ("WHERE " + " AND ".join(where)) if where else ""
    rows = db.execute(
        f"SELECT session_id, project, title, first_prompt, started_at, last_at, msg_count "
        f"FROM sessions {wsql} ORDER BY last_at DESC LIMIT 500",
        args,
    ).fetchall()
    db.close()
    return {"sessions": [dict(r) for r in rows]}


def api_session_detail(session_id, params):
    db = get_db()
    meta = db.execute("SELECT * FROM sessions WHERE session_id=?", (session_id,)).fetchone()
    if not meta:
        db.close()
        return {"error": "session not found"}
    center = params.get("center_seq")
    window = min(int(params.get("window", 400)), 2000)
    if center:
        c = int(center)
        lo, hi = c - window // 2, c + window // 2
        rows = db.execute(
            "SELECT id, role, ts, seq, text FROM messages "
            "WHERE session_id=? AND seq BETWEEN ? AND ? ORDER BY seq",
            (session_id, lo, hi),
        ).fetchall()
    else:
        rows = db.execute(
            "SELECT id, role, ts, seq, text FROM messages "
            "WHERE session_id=? ORDER BY seq LIMIT ?",
            (session_id, window),
        ).fetchall()
    db.close()
    return {"session": dict(meta), "messages": [dict(r) for r in rows]}


def api_stats():
    db = get_db()
    try:
        sessions = db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        messages = db.execute("SELECT COUNT(*) FROM messages").fetchone()[0]
        projects = db.execute("SELECT COUNT(DISTINCT project) FROM sessions").fetchone()[0]
    except sqlite3.OperationalError:
        sessions = messages = projects = 0
    db.close()
    return {
        "sessions": sessions,
        "messages": messages,
        "projects": projects,
        "reindex": dict(_reindex_state),
    }


def run_reindex_bg():
    def progress(done, total, _path):
        _reindex_state["done"] = done
        _reindex_state["total"] = total

    def worker():
        try:
            stats = indexer.reindex(progress=progress)
            _reindex_state["last_stats"] = stats
        finally:
            _reindex_state["running"] = False

    with _reindex_lock:
        if _reindex_state["running"]:
            return {"started": False, "reason": "already running"}
        _reindex_state.update({"running": True, "done": 0, "total": 0})
        threading.Thread(target=worker, daemon=True).start()
        return {"started": True}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _static(self, name, ctype):
        path = os.path.join(STATIC, name)
        if not os.path.isfile(path):
            self.send_error(404)
            return
        with open(path, "rb") as f:
            body = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        # http.server decodes the request line as latin-1; recover raw UTF-8
        try:
            path = self.path.encode("latin-1").decode("utf-8")
        except (UnicodeDecodeError, UnicodeEncodeError):
            path = self.path
        parsed = urllib.parse.urlparse(path)
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        route = parsed.path
        try:
            if route == "/" or route == "/index.html":
                self._static("index.html", "text/html; charset=utf-8")
            elif route == "/api/search":
                self._json(api_search(params))
            elif route == "/api/projects":
                self._json(api_projects())
            elif route == "/api/sessions":
                self._json(api_sessions(params))
            elif route.startswith("/api/session/"):
                sid = route.rsplit("/", 1)[1]
                self._json(api_session_detail(sid, params))
            elif route == "/api/stats":
                self._json(api_stats())
            else:
                self.send_error(404)
        except BrokenPipeError:
            pass
        except Exception as e:
            self._json({"error": str(e)}, 500)

    def do_POST(self):
        if urllib.parse.urlparse(self.path).path == "/api/reindex":
            self._json(run_reindex_bg())
        else:
            self.send_error(404)


def main():
    parser = argparse.ArgumentParser(prog="cc-search", description="Local full-text search for your Claude Code sessions")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "7777")))
    parser.add_argument("--no-open", action="store_true", help="do not open the browser automatically")
    parser.add_argument("--reindex", action="store_true", help="rebuild the index and exit")
    args = parser.parse_args()

    if args.reindex:
        stats = indexer.reindex(progress=lambda i, n, s: print(f"\r[{i}/{n}] {s[:44]:<44}", end="", flush=True))
        print("\n" + json.dumps(stats, indent=2))
        return

    run_reindex_bg()  # index new/changed sessions on startup
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    url = f"http://localhost:{args.port}"
    print(f"► cc-search running at {url}  (Ctrl+C to stop)")
    if not args.no_open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
