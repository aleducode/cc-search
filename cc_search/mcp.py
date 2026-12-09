"""Model Context Protocol server over stdio, so Claude Code can search past sessions.

Register it with:  claude mcp add cc-search -- cc-search mcp

Speaks JSON-RPC 2.0, one message per line. stdout carries protocol messages
only; everything else goes to stderr. Standard library only.
"""
import json
import shlex
import sys
import threading

from . import __version__, indexer, server

SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
MAX_MESSAGE_CHARS = 2000  # per message returned by get_session, to keep replies readable
ROLE_VALUES = ["user", "assistant", "thinking", "tool_use", "tool_result"]

TOOLS = [
    {
        "name": "search_sessions",
        "title": "Search past Claude Code sessions",
        "description": (
            "Full-text search (SQLite FTS5, BM25) over every past Claude Code session on this "
            "machine: the user's prompts, Claude's answers and thinking, tool calls and their "
            "output, including subagents. Use it to recall how something was solved before, "
            "find a past decision, command or error, or locate the session to resume. Words "
            "match by prefix and ignore accents; wrap words in double quotes for an exact phrase. "
            "Each hit has a session_id and seq; pass them to get_session for full context."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": 'Words to find, e.g. migration deadlock or "connection refused"'},
                "project": {"type": "string", "description": "Only this project label, as returned by list_projects"},
                "roles": {
                    "type": "array", "items": {"type": "string", "enum": ROLE_VALUES},
                    "description": "Message types to search. Default: user and assistant",
                },
                "sort": {"type": "string", "enum": ["relevance", "recent"], "description": "Default: relevance"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "description": "Default: 10"},
            },
            "required": ["query"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "get_session",
        "title": "Read a past session",
        "description": (
            "Read the messages of one past Claude Code session, in order. Give around_seq (from a "
            "search_sessions hit) to read the conversation around that message; otherwise it reads "
            "from the start. Also returns the project, working directory and the command to resume it."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "around_seq": {"type": "integer", "description": "Center the window on this message"},
                "window": {"type": "integer", "minimum": 1, "maximum": 200, "description": "Messages to return. Default: 40"},
            },
            "required": ["session_id"],
        },
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
    {
        "name": "list_projects",
        "title": "List projects with sessions",
        "description": "List the projects that have Claude Code sessions, with session counts and last activity, newest first.",
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": {"readOnlyHint": True, "openWorldHint": False},
    },
]


class ToolError(Exception):
    pass


INDEX_READY = threading.Event()
INDEX_WAIT_SECONDS = 60  # first-ever index of a large history can take a while


def refresh_index():
    try:
        indexer.reindex()
    except Exception as e:  # searching a slightly stale index beats failing
        print(f"cc-search mcp: reindex failed: {e!r}", file=sys.stderr)
    finally:
        INDEX_READY.set()


def role_label(role):
    names = {"user": "User", "assistant": "Claude", "thinking": "Thinking",
             "tool_use": "Tool call", "tool_result": "Tool output"}
    base = role.replace("agent:", "")
    return ("Subagent " if role.startswith("agent:") else "") + names.get(base, base)


def tool_search_sessions(args):
    query = str(args.get("query") or "").strip()
    if not query:
        raise ToolError("query is required")
    roles = args.get("roles") or ["user", "assistant"]
    bad = [r for r in roles if r not in ROLE_VALUES]
    if bad:
        raise ToolError(f"unknown roles: {', '.join(bad)}")
    limit = max(1, min(int(args.get("limit") or 10), 50))
    params = {"q": query, "roles": ",".join(roles), "limit": str(limit),
              "sort": "recent" if args.get("sort") == "recent" else "rank"}
    if args.get("project"):
        params["project"] = args["project"]
    data = server.api_search(params)
    if data.get("error"):
        raise ToolError(data["error"])
    if not data["results"]:
        return f'No matches for "{query}".'
    lines = [f'{data["total"]} matches for "{query}", showing {len(data["results"])}:', ""]
    for i, r in enumerate(data["results"], 1):
        snip = " ".join(r["snip"].split()).replace("\x02", "**").replace("\x03", "**")
        lines += [
            f"{i}. {role_label(r['role'])} · project {r['project']} · {r['ts'] or 'no date'}",
            f"   session: {r['title'] or r['first_prompt'] or ''}".rstrip(),
            f"   session_id={r['session_id']} seq={r['seq']}",
            f"   {snip}",
            "",
        ]
    return "\n".join(lines).rstrip()


def tool_get_session(args):
    sid = str(args.get("session_id") or "").strip()
    if not sid:
        raise ToolError("session_id is required")
    window = max(1, min(int(args.get("window") or 40), 200))
    params = {"window": str(window)}
    if args.get("around_seq") is not None:
        params["center_seq"] = str(int(args["around_seq"]))
    data = server.api_session_detail(sid, params)
    if data.get("error"):
        raise ToolError(f"{data['error']}: {sid}")
    s = data["session"]
    resume = f"claude --resume {sid}"
    if s.get("cwd"):
        resume = f"cd {shlex.quote(s['cwd'])} && {resume}"
    lines = [
        f"Session: {s['title'] or s['first_prompt'] or sid}",
        f"Project: {s['project']} · cwd: {s.get('cwd') or 'unknown'}",
        f"From {s['started_at']} to {s['last_at']} · {s['msg_count']} messages",
        f"Resume: {resume}",
        "",
    ]
    for m in data["messages"]:
        text = m["text"]
        if len(text) > MAX_MESSAGE_CHARS:
            text = text[:MAX_MESSAGE_CHARS] + f"\n[… {len(m['text']) - MAX_MESSAGE_CHARS} more characters]"
        lines += [f"--- [{m['seq']}] {role_label(m['role'])} · {m['ts'] or ''}", text, ""]
    return "\n".join(lines).rstrip()


def tool_list_projects(_args):
    projects = server.api_projects()["projects"]
    if not projects:
        return "No sessions indexed yet."
    return "\n".join(
        f"{p['project']} · {p['sessions']} sessions · last {p['last_at'] or 'unknown'}" for p in projects)


HANDLERS = {
    "search_sessions": tool_search_sessions,
    "get_session": tool_get_session,
    "list_projects": tool_list_projects,
}


def handle(msg):
    """Return the JSON-RPC response for one request, or None for a notification."""
    method = msg.get("method")
    if "id" not in msg:
        return None  # notifications (initialized, cancelled, …) need no reply
    rid = msg["id"]

    def ok(result):
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    if method == "initialize":
        asked = (msg.get("params") or {}).get("protocolVersion")
        return ok({
            "protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "cc-search", "title": "cc·search", "version": __version__},
            "instructions": (
                "Search the user's past Claude Code sessions on this machine. Use search_sessions "
                "when the user refers to earlier work, then get_session for the surrounding context."
            ),
        })
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        params = msg.get("params") or {}
        name = params.get("name")
        if name not in HANDLERS:
            return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32602, "message": f"Unknown tool: {name}"}}
        INDEX_READY.wait(INDEX_WAIT_SECONDS)  # answer from an up-to-date index
        try:
            text = HANDLERS[name](params.get("arguments") or {})
            return ok({"content": [{"type": "text", "text": text}], "isError": False})
        except (ToolError, ValueError, TypeError) as e:
            return ok({"content": [{"type": "text", "text": f"Error: {e}"}], "isError": True})
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {method}"}}


def serve(stdin=None, stdout=None):
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    db = indexer.open_private_db()  # make sure the tables exist before the first search
    db.executescript(indexer.SCHEMA)
    db.close()
    # bring the index up to date without delaying the handshake
    threading.Thread(target=refresh_index, daemon=True).start()
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
        else:
            if not isinstance(msg, dict):
                reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid request"}}
            else:
                try:
                    reply = handle(msg)
                except Exception as e:  # never let one bad request kill the server
                    print(f"cc-search mcp: {e!r}", file=sys.stderr)
                    reply = {"jsonrpc": "2.0", "id": msg.get("id"),
                             "error": {"code": -32603, "message": "Internal error"}}
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0
