"""End-to-end tests: index a fixture session tree, then search it through the API layer."""
import json
import os
import tempfile
import unittest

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

        cls._orig = (indexer.CLAUDE_PROJECTS, indexer.DB_PATH)
        indexer.CLAUDE_PROJECTS = projects
        indexer.DB_PATH = os.path.join(cls.tmp.name, "index.db")
        cls.stats = indexer.reindex()

    @classmethod
    def tearDownClass(cls):
        indexer.CLAUDE_PROJECTS, indexer.DB_PATH = cls._orig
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


if __name__ == "__main__":
    unittest.main()
