"""End-to-end tests: index a fixture session tree, then search it through the API layer."""
import http.client
import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer

from cc_search import indexer, server

SESSION_ID = "11111111-2222-3333-4444-555555555555"

FIXTURE_ENTRIES = [
    {"type": "ai-title", "aiTitle": "Fix database migración bug", "sessionId": SESSION_ID},
    {
        "type": "user",
        "uuid": "u1",
        "timestamp": "2026-01-01T10:00:00.000Z",
        "promptSource": "typed",
        "cwd": "/Users/test/Desktop/myapp",
        "message": {"role": "user", "content": "why does the migración script crash?"},
    },
    {
        "type": "assistant",
        "uuid": "a1",
        "timestamp": "2026-01-01T10:00:05.000Z",
        "message": {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "The stacktrace points to a missing column."},
                {"type": "text", "text": "The crash happens because the users table lacks an index."},
                {"type": "tool_use", "name": "Bash", "input": {"command": "grep -r ALTER TABLE"}},
            ],
        },
    },
    {
        "type": "user",
        "uuid": "t1",
        "timestamp": "2026-01-01T10:00:07.000Z",
        "message": {
            "role": "user",
            "content": [
                {
                    "type": "tool_result",
                    "content": [{"type": "text", "text": "ALTER TABLE users ADD COLUMN email;"}],
                }
            ],
        },
    },
]


class CcSearchTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        projects = os.path.join(cls.tmp.name, "projects")
        # mimic how Claude Code encodes the cwd of a real user's project
        home_encoded = "-".join(p for p in os.path.expanduser("~").split(os.sep) if p)
        proj_dir = os.path.join(projects, f"-{home_encoded}-Desktop-myapp")
        subagents = os.path.join(proj_dir, SESSION_ID, "subagents")
        os.makedirs(subagents)

        with open(os.path.join(proj_dir, f"{SESSION_ID}.jsonl"), "w") as f:
            for entry in FIXTURE_ENTRIES:
                f.write(json.dumps(entry) + "\n")

        with open(os.path.join(subagents, "agent-abc123.jsonl"), "w") as f:
            f.write(json.dumps({
                "type": "assistant",
                "uuid": "sa1",
                "timestamp": "2026-01-01T10:01:00.000Z",
                "message": {"role": "assistant",
                            "content": [{"type": "text", "text": "subagent exploring the codebase"}]},
            }) + "\n")

        cls._orig = (indexer.CLAUDE_PROJECTS, indexer.DATA_DIR, indexer.DB_PATH)
        indexer.CLAUDE_PROJECTS = projects
        indexer.DATA_DIR = os.path.join(cls.tmp.name, "data")
        indexer.DB_PATH = os.path.join(indexer.DATA_DIR, "index.db")
        cls.stats = indexer.reindex()

    @classmethod
    def tearDownClass(cls):
        indexer.CLAUDE_PROJECTS, indexer.DATA_DIR, indexer.DB_PATH = cls._orig
        cls.tmp.cleanup()

    def search(self, q, **params):
        return server.api_search({"q": q, **params})

    def test_indexing_stats(self):
        self.assertEqual(self.stats["total_sessions"], 1)
        self.assertEqual(self.stats["total_messages"], 6)

    def test_session_metadata(self):
        detail = server.api_session_detail(SESSION_ID, {})
        self.assertEqual(detail["session"]["title"], "Fix database migración bug")
        self.assertEqual(detail["session"]["project"], "myapp")
        self.assertTrue(detail["session"]["first_prompt"].startswith("why does"))
        self.assertEqual(detail["session"]["cwd"], "/Users/test/Desktop/myapp")

    def test_search_results_include_cwd(self):
        result = self.search("crash")
        self.assertEqual(result["results"][0]["cwd"], "/Users/test/Desktop/myapp")

    def test_basic_search(self):
        result = self.search("crash")
        self.assertEqual(result["total"], 2)  # user question + assistant answer

    def test_diacritic_insensitive(self):
        self.assertEqual(self.search("migracion")["total"], self.search("migración")["total"])
        self.assertGreater(self.search("migracion")["total"], 0)

    def test_prefix_match(self):
        self.assertGreater(self.search("stacktr")["total"], 0)  # matches "stacktrace"

    def test_exact_phrase(self):
        self.assertEqual(self.search('"missing column"')["total"], 1)
        self.assertEqual(self.search('"column missing"')["total"], 0)

    def test_role_filter(self):
        self.assertEqual(self.search("crash", roles="user")["total"], 1)
        self.assertEqual(self.search("stacktrace", roles="thinking")["total"], 1)
        self.assertEqual(self.search("ALTER", roles="tool_result")["total"], 1)

    def test_recent_sort_orders_hits_within_a_session(self):
        timestamps = [r["ts"] for r in self.search("crash", sort="recent")["results"]]
        self.assertEqual(timestamps, sorted(timestamps, reverse=True))

    def test_subagent_indexed_with_prefix(self):
        result = self.search("subagent exploring")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["results"][0]["role"], "agent:assistant")
        self.assertEqual(result["results"][0]["session_id"], SESSION_ID)

    def test_snippet_highlighting(self):
        snip = self.search("crash")["results"][0]["snip"]
        self.assertIn("\x02", snip)  # highlight sentinels present
        self.assertIn("\x03", snip)

    def test_malicious_query_is_safe(self):
        for q in ['", "', "AND OR NOT", "col*n (", '"""', "a NEAR/3 b"]:
            result = self.search(q)
            self.assertNotIn("error", result, f"query {q!r} raised an FTS error")

    def test_incremental_reindex_is_noop(self):
        stats = indexer.reindex()
        self.assertEqual(stats["files_indexed"], 0)

    def test_index_is_private_to_the_user(self):
        self.assertEqual(stat.S_IMODE(os.stat(indexer.DATA_DIR).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.stat(indexer.DB_PATH).st_mode), 0o600)

    def test_full_session_detail_returns_every_message(self):
        detail = server.api_session_detail(SESSION_ID, {"full": "1", "window": "1"})
        self.assertEqual(len(detail["messages"]), 6)

    def test_max_tool_text_change_forces_full_reindex(self):
        try:
            stats = indexer.reindex(max_tool_text=5)
            self.assertEqual(stats["files_indexed"], 1)  # the session is rebuilt
            self.assertEqual(self.search("ALTER", roles="tool_result")["total"], 1)
            self.assertEqual(self.search("email", roles="tool_result")["total"], 0)  # cut off
            self.assertEqual(indexer.reindex()["max_tool_text"], 5)  # remembered
        finally:
            stats = indexer.reindex(max_tool_text=indexer.DEFAULT_MAX_TOOL_TEXT)
        self.assertEqual(self.search("email", roles="tool_result")["total"], 1)


class HttpSecurityTest(unittest.TestCase):
    """The API must only answer requests addressed to the loopback server itself."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls._orig = (indexer.CLAUDE_PROJECTS, indexer.DATA_DIR, indexer.DB_PATH)
        indexer.CLAUDE_PROJECTS = os.path.join(cls.tmp.name, "projects")
        indexer.DATA_DIR = os.path.join(cls.tmp.name, "data")
        indexer.DB_PATH = os.path.join(indexer.DATA_DIR, "index.db")
        indexer.reindex()
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        indexer.CLAUDE_PROJECTS, indexer.DATA_DIR, indexer.DB_PATH = cls._orig
        cls.tmp.cleanup()

    def request(self, method, path, headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest(method, path, skip_host=True)
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return resp

    def test_local_host_is_served(self):
        for host in (f"localhost:{self.port}", f"127.0.0.1:{self.port}"):
            resp = self.request("GET", "/api/stats", {"Host": host})
            self.assertEqual(resp.status, 200, host)
            self.assertIn("connect-src 'self'", resp.getheader("Content-Security-Policy"))

    def test_bundled_fonts_are_served_and_nothing_else(self):
        host = {"Host": f"localhost:{self.port}"}
        for name in ("geist-latin", "geist-latin-ext", "geist-mono-latin", "geist-mono-latin-ext"):
            resp = self.request("GET", f"/fonts/{name}.woff2", host)
            self.assertEqual(resp.status, 200, name)
            self.assertEqual(resp.getheader("Content-Type"), "font/woff2")
        for path in ("/fonts/OFL.txt", "/fonts/../server.py", "/fonts/%2e%2e/index.html", "/static/index.html"):
            self.assertEqual(self.request("GET", path, host).status, 404, path)

    def test_rebound_host_is_refused(self):
        for host in (f"evil.example:{self.port}", "evil.example", "", f"localhost:{self.port + 1}"):
            for path in ("/", "/api/stats", "/api/search?q=x"):
                self.assertEqual(self.request("GET", path, {"Host": host}).status, 403, (host, path))

    def test_cross_site_reindex_is_refused(self):
        host = {"Host": f"localhost:{self.port}"}
        resp = self.request("POST", "/api/reindex", {**host, "Origin": "https://evil.example"})
        self.assertEqual(resp.status, 403)
        resp = self.request("POST", "/api/reindex", {**host, "Origin": f"http://localhost:{self.port}"})
        self.assertEqual(resp.status, 200)


def write_fixture_home(home):
    """Create <home>/.claude/projects with the fixture session; return the project dir."""
    proj_dir = os.path.join(home, ".claude", "projects", "-Users-test-Desktop-myapp")
    os.makedirs(proj_dir)
    with open(os.path.join(proj_dir, f"{SESSION_ID}.jsonl"), "w") as f:
        for entry in FIXTURE_ENTRIES:
            f.write(json.dumps(entry) + "\n")
    return proj_dir


class SubprocessTest(unittest.TestCase):
    """Run the installed entry point against a throwaway HOME."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.home = self.tmp.name
        write_fixture_home(self.home)
        repo = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        self.env = {**os.environ, "HOME": self.home, "PYTHONPATH": repo, "NO_COLOR": "1"}

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, stdin=None, env=None):
        return subprocess.run(
            [sys.executable, "-m", "cc_search", *args], input=stdin, capture_output=True,
            text=True, env=env or self.env, timeout=30)


class CliTest(SubprocessTest):
    def test_terminal_search_lists_numbered_hits(self):
        out = self.run_cli("crash")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("1  User · test/myapp", out.stdout)
        self.assertIn("2 results", out.stdout)

    def test_resume_runs_claude_in_the_session_directory(self):
        self.run_cli("crash")
        # a fake `claude` that reports where and how it was started
        bindir = os.path.join(self.home, "bin")
        os.makedirs(bindir)
        fake = os.path.join(bindir, "claude")
        with open(fake, "w") as f:
            f.write('#!/bin/sh\necho "cwd=$(pwd) args=$*"\n')
        os.chmod(fake, 0o755)
        cwd = os.path.join(self.home, "work")
        os.makedirs(cwd)
        # point the cached hit at a directory that exists on this machine
        cache = os.path.join(self.home, ".cc-search", "last_search.json")
        with open(cache) as f:
            hits = json.load(f)
        self.assertEqual(stat.S_IMODE(os.stat(cache).st_mode), 0o600)
        hits[0]["cwd"] = cwd
        with open(cache, "w") as f:
            json.dump(hits, f)
        env = {**self.env, "PATH": bindir + os.pathsep + self.env.get("PATH", "")}
        out = self.run_cli("resume", "1", env=env)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn(f"args=--resume {SESSION_ID}", out.stdout)
        self.assertIn(f"cwd={os.path.realpath(cwd)} ", out.stdout)

    def test_resume_out_of_range(self):
        self.run_cli("crash")
        out = self.run_cli("resume", "9")
        self.assertEqual(out.returncode, 1)
        self.assertIn("between 1 and 2", out.stderr)


class McpTest(SubprocessTest):
    def rpc(self, *messages):
        out = self.run_cli("mcp", stdin="".join(json.dumps(m) + "\n" for m in messages))
        self.assertEqual(out.returncode, 0, out.stderr)
        return {r.get("id"): r for r in map(json.loads, out.stdout.splitlines())}

    def test_handshake_list_and_search(self):
        replies = self.rpc(
            {"jsonrpc": "2.0", "id": 1, "method": "initialize",
             "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "search_sessions", "arguments": {"query": "migracion"}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call",
             "params": {"name": "get_session", "arguments": {"session_id": SESSION_ID, "around_seq": 2}}},
        )
        self.assertEqual(len(replies), 4)  # the notification gets no reply
        self.assertEqual(replies[1]["result"]["protocolVersion"], "2025-06-18")
        names = [t["name"] for t in replies[2]["result"]["tools"]]
        self.assertEqual(names, ["search_sessions", "get_session", "list_projects"])
        search = replies[3]["result"]
        self.assertFalse(search["isError"])
        self.assertIn(f"session_id={SESSION_ID}", search["content"][0]["text"])
        detail = replies[4]["result"]["content"][0]["text"]
        self.assertIn("Resume: cd /Users/test/Desktop/myapp && claude --resume", detail)
        self.assertIn("users table lacks an index", detail)

    def test_errors_do_not_kill_the_server(self):
        out = self.run_cli("mcp", stdin="not json\n" + json.dumps(
            {"jsonrpc": "2.0", "id": 7, "method": "tools/call",
             "params": {"name": "search_sessions", "arguments": {"query": ""}}}) + "\n" + json.dumps(
            {"jsonrpc": "2.0", "id": 8, "method": "nope"}) + "\n")
        replies = [json.loads(l) for l in out.stdout.splitlines()]
        self.assertEqual(replies[0]["error"]["code"], -32700)
        self.assertTrue(replies[1]["result"]["isError"])
        self.assertEqual(replies[2]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
