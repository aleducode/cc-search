"""Terminal commands: `cc-search <query>` and `cc-search resume <n>`."""
import argparse
import json
import os
import shlex
import shutil
import sys
from datetime import datetime

from . import indexer, server

LAST_SEARCH = "last_search.json"
DEFAULT_ROLES = "user,assistant"


def last_search_path():
    return os.path.join(indexer.DATA_DIR, LAST_SEARCH)


def role_label(role):
    names = {"user": "User", "assistant": "Claude", "thinking": "Thinking",
             "tool_use": "Tool", "tool_result": "Output"}
    base = role.replace("agent:", "")
    return ("Subagent " if role.startswith("agent:") else "") + names.get(base, base)


def short_date(ts):
    """ISO timestamp (UTC, as stored) -> local "2026-10-05 15:18", like the web UI."""
    if not ts:
        return ""
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).astimezone().strftime("%Y-%m-%d %H:%M")
    except ValueError:
        return ts[:16].replace("T", " ")


def render_snippet(snip, color):
    on, off = ("\x1b[1;33m", "\x1b[0m") if color else ("", "")
    text = " ".join(snip.split())  # one line per hit
    return text.replace("\x02", on).replace("\x03", off)


def resume_command(session_id, cwd):
    cmd = f"claude --resume {session_id}"
    return f"cd {shlex.quote(cwd)} && {cmd}" if cwd else cmd


def search(argv):
    parser = argparse.ArgumentParser(
        prog="cc-search", description="Search your Claude Code sessions from the terminal.")
    parser.add_argument("query", nargs="+", help='words to search; use "quotes" for an exact phrase')
    parser.add_argument("-p", "--project", help="only this project (as shown in the web sidebar)")
    parser.add_argument("-r", "--roles", default=DEFAULT_ROLES,
                        help="comma-separated: user,assistant,thinking,tool_use,tool_result "
                             f"(default {DEFAULT_ROLES})")
    parser.add_argument("-n", "--limit", type=int, default=10, help="results to show (default 10)")
    parser.add_argument("--recent", action="store_true", help="newest first instead of best match")
    parser.add_argument("--json", action="store_true", help="print raw JSON results")
    args = parser.parse_args(argv)

    indexer.reindex()  # incremental: only sessions that changed since last run
    params = {"q": " ".join(args.query), "roles": args.roles, "limit": str(args.limit),
              "sort": "recent" if args.recent else "rank"}
    if args.project:
        params["project"] = args.project
    data = server.api_search(params)
    if data.get("error"):
        print(f"cc-search: {data['error']}", file=sys.stderr)
        return 1
    results = data["results"]

    with open(last_search_path(), "w") as f:
        json.dump([{"session_id": r["session_id"], "cwd": r["cwd"]} for r in results], f)
    os.chmod(last_search_path(), 0o600)

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
        return 0
    if not results:
        print("No results")
        return 0

    color = sys.stdout.isatty() and not os.environ.get("NO_COLOR")
    dim, bold, reset = ("\x1b[2m", "\x1b[1m", "\x1b[0m") if color else ("", "", "")
    width = len(str(len(results)))
    for i, r in enumerate(results, 1):
        title = r["title"] or r["first_prompt"] or r["session_id"][:8]
        print(f"{bold}{i:>{width}}{reset}  {role_label(r['role'])} · {r['project']} · "
              f"{dim}{short_date(r['ts'])}{reset}")
        print(f"{' ' * width}  {dim}{' '.join(title.split())[:100]}{reset}")
        print(f"{' ' * width}  {render_snippet(r['snip'], color)}\n")
    shown = len(results)
    more = f" of {data['total']}" if data["total"] > shown else ""
    print(f"{dim}{shown}{more} results · resume one with: cc-search resume <number>{reset}")
    return 0


def resume(argv):
    parser = argparse.ArgumentParser(
        prog="cc-search resume", description="Resume a session from your last terminal search.")
    parser.add_argument("number", type=int, help="result number from the last `cc-search <query>`")
    args = parser.parse_args(argv)
    try:
        with open(last_search_path()) as f:
            results = json.load(f)
    except (OSError, ValueError):
        print("cc-search: no previous search; run `cc-search <query>` first", file=sys.stderr)
        return 1
    if not 1 <= args.number <= len(results):
        print(f"cc-search: pick a number between 1 and {len(results)}", file=sys.stderr)
        return 1
    hit = results[args.number - 1]
    claude = shutil.which("claude")
    if not claude:
        print("cc-search: `claude` is not on your PATH. Run this instead:", file=sys.stderr)
        print(resume_command(hit["session_id"], hit["cwd"]))
        return 1
    if hit["cwd"] and os.path.isdir(hit["cwd"]):
        os.chdir(hit["cwd"])
    os.execv(claude, [claude, "--resume", hit["session_id"]])
