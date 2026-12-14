#!/usr/bin/env python3
"""Local web server for searching Claude Code sessions. Zero dependencies."""
import argparse
import hmac
import json
import os
import re
import secrets
import sqlite3
import sys
import threading
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import TCPServer

try:
    from . import indexer
except ImportError:
    import indexer

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")

_reindex_state = {"running": False, "done": 0, "total": 0, "last_stats": None}
_reindex_lock = threading.Lock()

LOCAL_HOSTNAMES = ("127.0.0.1", "localhost")

# The page only needs its own inline code and same-origin API calls; anything
# else (remote scripts, images, form posts, framing) is refused by the browser.
CSP = (
    "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
    "connect-src 'self'; img-src 'self' data: blob:; base-uri 'none'; "
    "form-action 'none'; frame-ancestors 'none'"
)


def get_db():
    db = indexer.open_private_db()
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
    if params.get("full"):
        rows = db.execute(
            "SELECT id, role, ts, seq, text FROM messages WHERE session_id=? ORDER BY seq",
            (session_id,),
        ).fetchall()
    elif center:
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


def run_reindex_bg(max_tool_text=None):
    def progress(done, total, _path):
        _reindex_state["done"] = done
        _reindex_state["total"] = total

    def worker():
        try:
            stats = indexer.reindex(progress=progress, max_tool_text=max_tool_text)
            _reindex_state["last_stats"] = stats
        finally:
            _reindex_state["running"] = False

    with _reindex_lock:
        if _reindex_state["running"]:
            return {"started": False, "reason": "already running"}
        _reindex_state.update({"running": True, "done": 0, "total": 0})
        threading.Thread(target=worker, daemon=True).start()
        return {"started": True}


def is_local_host(host, port):
    """True if a Host header names this server on loopback (blocks DNS rebinding)."""
    allowed = {f"{name}:{port}" for name in LOCAL_HOSTNAMES}
    if port == 80:
        allowed |= set(LOCAL_HOSTNAMES)
    return host in allowed


def is_local_origin(origin, port):
    """True if an Origin header is absent or this same local server."""
    if origin is None:
        return True
    return origin in {f"http://{name}:{port}" for name in LOCAL_HOSTNAMES}


def is_allowed_fetch_site(site):
    """True if Sec-Fetch-Site is absent (curl, tests) or this server's own page.

    Browsers set the header and will not let script spoof it. `same-site` is
    rejected on purpose: every port on 127.0.0.1 is one site, so a page on
    another loopback port would otherwise be sent this server's cookie.
    """
    return site is None or site in ("same-origin", "none")


# One secret per process. The startup link carries it once; the browser then
# sends it back as a cookie. CLI and MCP never see it: they call the search
# functions in-process. Request logging stays off so /?k=<secret> is not written
# anywhere except the terminal line the operator uses to open the app.
AUTH_TOKEN = secrets.token_urlsafe(32)
AUTH_COOKIE_PREFIX = "ccsearch_"


def auth_cookie_name(port):
    """Per-port name. Cookies ignore ports, so two local servers would otherwise share one."""
    return f"{AUTH_COOKIE_PREFIX}{port}"


def read_cookie(header, name):
    """Return one cookie's value, or '' when it is missing or the header is absurdly large."""
    if not header or len(header) > 8192:
        return ""
    prefix = name + "="
    for part in header.split(";"):
        item = part.strip()
        if item.startswith(prefix):
            return item[len(prefix):]
    return ""


def token_matches(presented):
    """Constant-time check of the per-run secret. Rejects a different length first."""
    if not isinstance(presented, str) or len(presented) != len(AUTH_TOKEN):
        return False
    return hmac.compare_digest(presented, AUTH_TOKEN)


class LocalServer(ThreadingHTTPServer):
    """Loopback server that does not reverse-resolve its bind address.

    HTTPServer.server_bind calls socket.getfqdn(127.0.0.1). On some macOS
    resolvers that lookup does not return for tens of seconds, so the process
    cannot print its startup link until it finishes. The name is only used by
    the stdlib access log, which this server does not write.
    """

    def server_bind(self):
        TCPServer.server_bind(self)
        self.server_name = "localhost"
        self.server_port = self.server_address[1]


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        # Silent on purpose: an access log would record /?k=<secret>.
        pass

    def _security_headers(self):
        self.send_header("Content-Security-Policy", CSP)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Cache-Control", "no-store")

    def _trusted(self):
        """Refuse requests not addressed to this loopback server.

        A malicious page can point its own domain at 127.0.0.1 (DNS rebinding)
        and read the API as same-origin; its requests still carry the
        attacker's Host header, so the Host check stops it. The Origin and
        Sec-Fetch-Site checks stop other pages — including another loopback
        port, which shares a cookie site with this one — from reading along.
        """
        port = self.server.server_address[1]
        ok = (
            is_local_host(self.headers.get("Host", ""), port)
            and is_local_origin(self.headers.get("Origin"), port)
            and is_allowed_fetch_site(self.headers.get("Sec-Fetch-Site"))
        )
        if not ok:
            self._json({"error": "forbidden"}, 403)
        return ok

    def _authorized(self):
        """True when the request carries this run's cookie.

        401 with no WWW-Authenticate header, so a browser does not pop a
        basic-auth dialog for a missing cookie.
        """
        port = self.server.server_address[1]
        presented = read_cookie(self.headers.get("Cookie"), auth_cookie_name(port))
        if token_matches(presented):
            return True
        self._json({"error": "unauthorized"}, 401)
        return False

    def _grant_session(self, parsed):
        """Exchange ?k=<secret> for an HttpOnly cookie, then leave the secret behind.

        The redirect keeps every other query parameter (shareable ?q= / ?roles=
        links) and never echoes the secret in Location.
        """
        pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
        presented = ""
        for key, value in pairs:
            if key == "k":
                presented = value
                break
        if not token_matches(presented):
            self._json({"error": "unauthorized"}, 401)
            return
        kept = [(key, value) for key, value in pairs if key != "k"]
        location = "/"
        if kept:
            location += "?" + urllib.parse.urlencode(kept)
        if "\n" in location or "\r" in location:
            location = "/"
        port = self.server.server_address[1]
        # The value is the process secret, not the caller-supplied string.
        cookie = f"{auth_cookie_name(port)}={AUTH_TOKEN}; HttpOnly; SameSite=Strict; Path=/"
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Set-Cookie", cookie)
        self.send_header("Content-Length", "0")
        self._security_headers()
        self.end_headers()

    def _json(self, obj, code=200):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._security_headers()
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
        self._security_headers()
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._trusted():
            return
        # http.server decodes the request line as latin-1; recover raw UTF-8
        try:
            path = self.path.encode("latin-1").decode("utf-8")
        except (UnicodeDecodeError, UnicodeEncodeError):
            path = self.path
        parsed = urllib.parse.urlparse(path)
        params = {k: v[0] for k, v in urllib.parse.parse_qs(parsed.query).items()}
        route = parsed.path
        try:
            # Only the startup page accepts the secret, and only to set the cookie.
            # Data routes ignore ?k= so the secret is not a URL credential.
            if route in ("/", "/index.html") and "k" in params:
                self._grant_session(parsed)
                return
            if not self._authorized():
                return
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
        if not self._trusted():
            return
        if not self._authorized():
            return
        if urllib.parse.urlparse(self.path).path == "/api/reindex":
            self._json(run_reindex_bg())
        else:
            self.send_error(404)


USAGE = """cc-search [--port PORT] [--no-open] [--reindex] [--max-tool-text CHARS]
       cc-search <query…>        search from the terminal (see: cc-search search --help)
       cc-search resume <n>      resume result <n> of your last terminal search
       cc-search mcp             run as an MCP server for Claude Code"""


def main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if argv and not argv[0].startswith("-"):
        from . import cli, mcp
        command, rest = argv[0], argv[1:]
        if command == "mcp":
            sys.exit(mcp.serve())
        if command == "resume":
            sys.exit(cli.resume(rest))
        if command == "search":
            sys.exit(cli.search(rest))
        sys.exit(cli.search(argv))

    parser = argparse.ArgumentParser(prog="cc-search", usage=USAGE, description="Local full-text search for your Claude Code sessions")
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "7777")))
    parser.add_argument("--no-open", action="store_true", help="do not open the browser automatically")
    parser.add_argument("--reindex", action="store_true", help="rebuild the index and exit")
    parser.add_argument(
        "--max-tool-text", type=int, metavar="CHARS",
        help=f"truncate each tool call/output to CHARS characters in the index "
             f"(default {indexer.DEFAULT_MAX_TOOL_TEXT}, 0 = no limit). The value is "
             f"remembered; changing it triggers a full reindex.",
    )
    args = parser.parse_args(argv)
    if args.max_tool_text is not None and args.max_tool_text < 0:
        parser.error("--max-tool-text must be 0 or greater")

    if args.reindex:
        stats = indexer.reindex(
            progress=lambda i, n, s: print(f"\r[{i}/{n}] {s[:44]:<44}", end="", flush=True),
            max_tool_text=args.max_tool_text,
        )
        print("\n" + json.dumps(stats, indent=2))
        return

    run_reindex_bg(args.max_tool_text)  # index new/changed sessions on startup
    server = LocalServer(("127.0.0.1", args.port), Handler)
    # Print the bound port (so --port 0 still reports the real one) and the
    # secret. This line is the credential; nothing else in the process logs it.
    url = f"http://localhost:{server.server_address[1]}/?k={AUTH_TOKEN}"
    print(f"► cc-search running at {url}  (Ctrl+C to stop)", flush=True)
    if not args.no_open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
