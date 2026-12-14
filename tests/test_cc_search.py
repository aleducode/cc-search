"""End-to-end tests: index a fixture session tree, then search it through the API layer."""
import http.client
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse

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
    """The API must only answer the local operator, on the loopback server itself."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        projects = os.path.join(cls.tmp.name, "projects")
        proj_dir = os.path.join(projects, "-Users-test-Desktop-myapp")
        os.makedirs(proj_dir)
        with open(os.path.join(proj_dir, f"{SESSION_ID}.jsonl"), "w") as f:
            for entry in FIXTURE_ENTRIES:
                f.write(json.dumps(entry) + "\n")
        cls._orig = (indexer.CLAUDE_PROJECTS, indexer.DATA_DIR, indexer.DB_PATH)
        indexer.CLAUDE_PROJECTS = projects
        indexer.DATA_DIR = os.path.join(cls.tmp.name, "data")
        indexer.DB_PATH = os.path.join(indexer.DATA_DIR, "index.db")
        indexer.reindex()
        cls.httpd = server.LocalServer(("127.0.0.1", 0), server.Handler)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        indexer.CLAUDE_PROJECTS, indexer.DATA_DIR, indexer.DB_PATH = cls._orig
        cls.tmp.cleanup()

    def headers(self, extra=None, cookie=None):
        """cookie=None sends this run's secret; False sends none; a string is used raw."""
        base = {"Host": f"127.0.0.1:{self.port}"}
        if extra:
            base.update(extra)
        if cookie is False:
            return base
        if cookie is None:
            name = server.auth_cookie_name(self.port)
            base["Cookie"] = f"{name}={server.AUTH_TOKEN}"
        else:
            base["Cookie"] = cookie
        return base

    def request(self, method, path, headers):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest(method, path, skip_host=True)
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        resp = conn.getresponse()
        resp.payload = resp.read()
        conn.close()
        return resp

    def test_secret_comparison(self):
        token = server.AUTH_TOKEN
        self.assertRegex(token, r"^[A-Za-z0-9_-]{20,}$")
        self.assertTrue(server.token_matches(token))
        self.assertFalse(server.token_matches(""))
        self.assertFalse(server.token_matches(None))
        self.assertFalse(server.token_matches(token[:-1]))
        self.assertFalse(server.token_matches(token + "a"))
        self.assertFalse(server.token_matches("a" * len(token)))
        name = server.auth_cookie_name(self.port)
        self.assertEqual(server.read_cookie(f"a=1; {name}={token}; b=2", name), token)
        self.assertEqual(server.read_cookie(None, name), "")
        self.assertEqual(server.read_cookie("x" * 9000, name), "")

    def test_local_host_is_served(self):
        for host in (f"localhost:{self.port}", f"127.0.0.1:{self.port}"):
            resp = self.request("GET", "/api/stats", self.headers({"Host": host}))
            self.assertEqual(resp.status, 200, host)
            self.assertIn("connect-src 'self'", resp.getheader("Content-Security-Policy"))
            self.assertNotIn(server.AUTH_TOKEN.encode(), resp.payload)

    def test_rebound_host_is_refused(self):
        for host in (f"evil.example:{self.port}", "evil.example", "", f"localhost:{self.port + 1}"):
            for path in ("/", "/api/stats", "/api/search?q=x"):
                # A valid cookie must not bypass the Host check from 0.3.0.
                resp = self.request("GET", path, self.headers({"Host": host}))
                self.assertEqual(resp.status, 403, (host, path))
                self.assertIsNone(resp.getheader("Set-Cookie"))

    def test_rebound_host_does_not_receive_a_session_cookie(self):
        resp = self.request(
            "GET", f"/?k={server.AUTH_TOKEN}",
            {"Host": f"evil.example:{self.port}"},
        )
        self.assertEqual(resp.status, 403)
        self.assertIsNone(resp.getheader("Set-Cookie"))
        self.assertNotIn(server.AUTH_TOKEN.encode(), resp.payload)

    def test_cross_site_reindex_is_refused(self):
        host = {"Host": f"localhost:{self.port}"}
        # Origin is checked before the cookie, so a cross-site POST is still 403
        # with or without the secret (the 0.3.0 behavior).
        for cookie in (False, None):
            resp = self.request(
                "POST", "/api/reindex",
                self.headers({**host, "Origin": "https://evil.example"}, cookie=cookie),
            )
            self.assertEqual(resp.status, 403)
        resp = self.request(
            "POST", "/api/reindex",
            self.headers({**host, "Origin": f"http://localhost:{self.port}"}),
        )
        self.assertEqual(resp.status, 200)
        # The browser's own fetch: same origin, fetch metadata says so.
        resp = self.request(
            "GET", "/api/search?q=crash",
            self.headers({
                "Origin": f"http://127.0.0.1:{self.port}",
                "Sec-Fetch-Site": "same-origin",
                "Sec-Fetch-Mode": "cors",
                "Sec-Fetch-Dest": "empty",
            }),
        )
        self.assertEqual(resp.status, 200)
        self.assertEqual(json.loads(resp.payload)["results"][0]["session_id"], SESSION_ID)
        # Opening the printed link is a top-level navigation.
        resp = self.request(
            "GET", "/",
            self.headers({"Sec-Fetch-Site": "none", "Sec-Fetch-Mode": "navigate", "Sec-Fetch-Dest": "document"}),
        )
        self.assertEqual(resp.status, 200)

    def test_other_loopback_page_cannot_use_the_cookie(self):
        """Another port on 127.0.0.1 is same-site, so the browser would send the cookie."""
        other = self.port + 1
        for site, origin in (
            ("same-site", f"http://127.0.0.1:{other}"),
            ("cross-site", "https://evil.example"),
        ):
            resp = self.request(
                "GET", "/api/search?q=password",
                self.headers({"Origin": origin, "Sec-Fetch-Site": site}),
            )
            self.assertEqual(resp.status, 403, site)
            self.assertNotIn(SESSION_ID.encode(), resp.payload)
            self.assertEqual(json.loads(resp.payload), {"error": "forbidden"})

    def test_curl_as_another_local_client_is_blocked(self):
        """Reproduce: curl -s 'http://127.0.0.1:<port>/api/search?q=password'.

        Another account on the machine can open loopback and send a loopback
        Host header. Without this run's cookie the response is an error and
        contains none of the indexed transcript.
        """
        paths = [
            "/api/search?q=password",
            "/api/search?q=crash",
            "/api/projects",
            "/api/sessions",
            f"/api/session/{SESSION_ID}",
            f"/api/session/{SESSION_ID}?full=1",
            "/api/stats",
            "/",
            "/index.html",
        ]
        for path in paths:
            resp = self.request("GET", path, self.headers(cookie=False))
            self.assertEqual(resp.status, 401, path)
            self.assertEqual(json.loads(resp.payload), {"error": "unauthorized"})
            self.assertNotIn(SESSION_ID.encode(), resp.payload)
            self.assertIn("nosniff", resp.getheader("X-Content-Type-Options"))
            self.assertIsNone(resp.getheader("WWW-Authenticate"))
        # The secret in the query string is not a credential on data routes.
        leaked = f"/api/search?q=password&k={server.AUTH_TOKEN}"
        resp = self.request("GET", leaked, self.headers(cookie=False))
        self.assertEqual(resp.status, 401)
        self.assertNotIn(SESSION_ID.encode(), resp.payload)
        resp = self.request("POST", "/api/reindex", self.headers(cookie=False))
        self.assertEqual(resp.status, 401)
        self.assertEqual(json.loads(resp.payload), {"error": "unauthorized"})

    def test_wrong_cookie_is_refused(self):
        name = server.auth_cookie_name(self.port)
        other = server.auth_cookie_name(self.port + 1)
        for cookie in (f"{name}=nope", f"{name}={server.AUTH_TOKEN[:-1]}x",
                       f"{other}={server.AUTH_TOKEN}", f"{name}="):
            resp = self.request("GET", "/api/search?q=password", self.headers(cookie=cookie))
            self.assertEqual(resp.status, 401, cookie.split("=", 1)[0])
            self.assertNotIn(SESSION_ID.encode(), resp.payload)

    def test_token_exchange_sets_cookie_and_strips_secret(self):
        token = server.AUTH_TOKEN
        resp = self.request(
            "GET", f"/index.html?q=missing%20column&k={token}&roles=user",
            self.headers(cookie=False),
        )
        self.assertEqual(resp.status, 303)
        self.assertEqual(resp.payload, b"")
        location = resp.getheader("Location")
        self.assertNotIn(token, location)
        self.assertNotIn("\n", location)
        query = urllib.parse.parse_qs(urllib.parse.urlparse(location).query)
        self.assertEqual(query["q"], ["missing column"])
        self.assertEqual(query["roles"], ["user"])
        self.assertNotIn("k", query)
        self.assertTrue(location.startswith("/?"))
        cookie = resp.getheader("Set-Cookie")
        self.assertIn(f"{server.auth_cookie_name(self.port)}={token}", cookie)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Path=/", cookie)
        self.assertEqual(resp.getheader("Referrer-Policy"), "no-referrer")
        self.assertIn("no-store", resp.getheader("Cache-Control"))
        # The cookie the redirect set is what unlocks the API.
        resp = self.request(
            "GET", "/api/search?q=crash",
            self.headers(cookie=cookie.split(";", 1)[0]),
        )
        self.assertEqual(resp.status, 200)
        data = json.loads(resp.payload)
        self.assertGreater(data["total"], 0)
        self.assertEqual(data["results"][0]["session_id"], SESSION_ID)
        self.assertNotIn(token.encode(), resp.payload)

    def test_bad_secret_does_not_set_a_cookie(self):
        resp = self.request("GET", "/?k=not-the-secret", self.headers(cookie=False))
        self.assertEqual(resp.status, 401)
        self.assertIsNone(resp.getheader("Set-Cookie"))
        self.assertEqual(json.loads(resp.payload), {"error": "unauthorized"})

    def test_cookie_serves_the_page_without_embedding_the_secret(self):
        resp = self.request("GET", "/?q=crash&roles=user", self.headers())
        self.assertEqual(resp.status, 200)
        self.assertIn(b"cc-search", resp.payload)
        self.assertNotIn(server.AUTH_TOKEN.encode(), resp.payload)
        self.assertIn("default-src 'none'", resp.getheader("Content-Security-Policy"))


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


class ServerStartupTest(SubprocessTest):
    """The real entry point: the printed link works, a bare loopback request does not."""

    def http(self, port, method, path, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        conn.request(method, path, headers=headers or {})
        resp = conn.getresponse()
        body = resp.read()
        fields = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, body, fields

    def test_printed_link_unlocks_api_and_bare_curl_does_not(self):
        # Same request another local user can make: curl -s http://127.0.0.1:<port>/api/search?q=password
        proc = subprocess.Popen(
            [sys.executable, "-m", "cc_search", "--no-open", "--port", "0"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            env={**self.env, "PYTHONUNBUFFERED": "1"}, start_new_session=True,
        )
        reader = None
        try:
            holder = {}

            def read_line():
                holder["line"] = proc.stdout.readline()

            reader = threading.Thread(target=read_line, daemon=True)
            reader.start()
            reader.join(20)
            timed_out = reader.is_alive()
            line = holder.get("line", "")
            shown = re.sub(r"k=[A-Za-z0-9_-]+", "k=<redacted>", line)
            match = re.search(r"http://localhost:(\d+)/\?k=([A-Za-z0-9_-]+)", line)
            if match is None:
                detail = "timed out" if timed_out else f"exit {proc.poll()}"
                self.fail(f"startup line missing private link ({detail}): {shown!r}")
            port, token = int(match.group(1)), match.group(2)

            status, body, _ = self.http(port, "GET", "/api/search?q=password")
            self.assertEqual(status, 401)
            self.assertEqual(json.loads(body), {"error": "unauthorized"})
            self.assertNotIn(SESSION_ID.encode(), body)
            self.assertNotIn(token.encode(), body)

            status, body, fields = self.http(port, "GET", f"/?k={token}&q=crash")
            self.assertEqual(status, 303)
            self.assertNotIn(token, fields["location"])
            self.assertIn("httponly", fields["set-cookie"].lower())
            self.assertIn("samesite=strict", fields["set-cookie"].lower())
            query = urllib.parse.parse_qs(urllib.parse.urlparse(fields["location"]).query)
            self.assertEqual(query.get("q"), ["crash"])
            self.assertNotIn("k", query)

            cookie = fields["set-cookie"].split(";", 1)[0]
            deadline = time.time() + 10
            data = {}
            while time.time() < deadline:
                status, body, _ = self.http(
                    port, "GET", "/api/search?q=crash", {"Cookie": cookie})
                self.assertEqual(status, 200)
                data = json.loads(body)
                if data.get("total"):
                    break
                time.sleep(0.05)
            self.assertGreater(data.get("total", 0), 0)
            self.assertEqual(data["results"][0]["session_id"], SESSION_ID)
            self.assertNotIn(token, body.decode())

            status, page, _ = self.http(port, "GET", "/", {"Cookie": cookie})
            self.assertEqual(status, 200)
            self.assertIn(b"Claude Code Sessions", page)
            self.assertNotIn(token.encode(), page)
        finally:
            if proc.poll() is None:
                proc.terminate()
            try:
                proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            if reader is not None:
                reader.join(2)
            try:
                proc.communicate(timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.communicate()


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
