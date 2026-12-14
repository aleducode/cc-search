# cc·search

**Blazing-fast local full-text search for your [Claude Code](https://claude.com/claude-code) sessions.**

Every conversation you've ever had with Claude Code — your prompts, Claude's answers, its internal thinking, every tool call and its output, even subagent transcripts — indexed and searchable in milliseconds.

[![PyPI](https://img.shields.io/pypi/v/claude-session-search)](https://pypi.org/project/claude-session-search/)
[![CI](https://github.com/aleducode/cc-search/actions/workflows/ci.yml/badge.svg)](https://github.com/aleducode/cc-search/actions/workflows/ci.yml)
![Python](https://img.shields.io/pypi/pyversions/claude-session-search)
![Dependencies](https://img.shields.io/badge/dependencies-0-brightgreen)
[![License](https://img.shields.io/badge/license-MIT-black)](LICENSE)

![cc·search — searching "deadlock" across sessions, with matches in user prompts, Claude's thinking and responses](.github/assets/screenshot.png)

- **Zero dependencies** — pure Python standard library (SQLite FTS5 is built in)
- **100% local & private** — binds to `127.0.0.1` only, makes zero network requests, nothing ever leaves your machine
- **Fast** — indexes ~200k messages (1.8 GB of transcripts) in under 10 seconds; incremental after that

## Installation

Run it instantly with [uv](https://docs.astral.sh/uv/) (nothing installed permanently):

```bash
uvx claude-session-search
```

Install it with [pipx](https://pipx.pypa.io/) (recommended for permanent installs — it puts the command on your PATH automatically):

```bash
pipx install claude-session-search
cc-search
```

Plain `pip` works too:

```bash
pip install claude-session-search
python3 -m cc_search        # always works, even if pip's script dir isn't on your PATH
```

> **`zsh: command not found: cc-search` after `pip install`?** That's pip doing a
> `--user` install to a bin directory that isn't on your PATH (e.g.
> `~/Library/Python/3.x/bin` on macOS). Either use `python3 -m cc_search` (no PATH
> needed), switch to `pipx`/`uvx`, or add that directory to your PATH.

Or straight from GitHub:

```bash
uvx --from git+https://github.com/aleducode/cc-search cc-search
```

Or clone and run:

```bash
git clone https://github.com/aleducode/cc-search && cd cc-search
./run.sh
```

Any of the above indexes your sessions and opens a private link on
http://localhost:7777 (the terminal prints the same link). The first run takes a few seconds; subsequent runs only process files that changed.

```
cc-search --port 8080     # use a different port
cc-search --no-open       # don't open the browser
cc-search --reindex       # rebuild the index and exit
cc-search --max-tool-text 20000   # index up to 20k chars per tool call/output (0 = no limit)
```

The index lives at `~/.cc-search/index.db`, readable only by your user. `--max-tool-text`
is remembered in the index; changing it triggers a full reindex automatically.

## Search from the terminal

```bash
cc-search migration deadlock                # numbered hits, best match first
cc-search '"connection refused"' --recent   # exact phrase, newest first
cc-search deploy -p hacku/hacku -r user,thinking -n 20
cc-search resume 2                          # cd into hit 2's project and run `claude --resume`
```

`cc-search search --help` lists every option; `--json` prints raw results for scripts.

## Let Claude Code search your history (MCP)

cc·search ships a [Model Context Protocol](https://modelcontextprotocol.io) server, so
Claude itself can look up how you solved something before:

```bash
claude mcp add cc-search -- cc-search mcp                      # if cc-search is on your PATH
claude mcp add cc-search -- uvx claude-session-search mcp      # or run it through uv
```

Then just ask, e.g. *"how did we fix the migration deadlock last time?"*. Claude gets
three read-only tools: `search_sessions`, `get_session` (the conversation around a hit,
plus the command to resume it) and `list_projects`.

The server still runs only on your machine and makes no network requests. What it returns
goes to the Claude model you are already talking to, like any file Claude reads.

## What gets indexed

Everything inside every session under `~/.claude/projects/`:

| Role | Content |
|---|---|
| `user` | Your prompts |
| `assistant` | Claude's responses |
| `thinking` | The model's internal reasoning |
| `tool_use` | Every tool invocation and its arguments |
| `tool_result` | Tool output (truncated to 4,000 characters per message by default; see `--max-tool-text`) |

Subagent transcripts (`<session>/subagents/*.jsonl`) are included too — tagged with `⑂` and attributed to their parent session.

## Search features

- **SQLite FTS5** full-text engine with **BM25** relevance ranking
- **Diacritic-insensitive**: `migracion` matches `migración`
- **Automatic prefix matching**: `index` matches `indexer`, `indexing`, …
- **Exact phrases** with quotes: `"connection refused"`
- **Filters**: project (sidebar), message role (chips), date range, sort by relevance or recency
- **Full-context view**: click any result to open the entire conversation with the matching message centered and highlighted
- **Shareable URLs**: the query and role filters live in `?q=` / `?roles=`
- **Export to Markdown**: the loaded results, or a whole conversation from its panel
- **Light and dark themes**: follows your OS, with a toggle in the header
- **Keyboard-first**: `/` focuses the search box, `Esc` closes panels

## How it works

```
cc_search/indexer.py     JSONL parser → SQLite (~/.cc-search/index.db) with an FTS5 virtual table
cc_search/server.py      stdlib HTTP server + JSON API: /api/search, /api/sessions,
                         /api/session/<id>, /api/projects, /api/stats, /api/reindex
cc_search/static/        single-page UI, no build step
```

The indexer tracks each file's mtime and size, so reindexing (on startup or via the **⟳ Reindex** button) only reprocesses sessions that changed.

## Privacy

Everything is strictly local. The server listens on `127.0.0.1` only and performs no outbound requests of any kind. Each run mints a secret and puts it only in the link it prints and opens. The browser exchanges that secret for an HttpOnly cookie; pages and the API refuse every request that arrives without it, so another account on the same machine cannot read your transcripts by calling loopback. Browser requests from another site or another loopback port are refused as well. The server also refuses requests whose `Host` is not the local server (so a website cannot reach it through DNS rebinding), refuses cross-site writes, and serves the page with a strict Content-Security-Policy. Your transcripts never leave your machine. See [SECURITY.md](SECURITY.md).

## Contributing

Contributions are welcome — see [CONTRIBUTING.md](CONTRIBUTING.md). The one hard rule: **zero runtime dependencies**. Run the tests with:

```bash
python3 -m unittest discover -s tests -v
```

Release history lives in the [CHANGELOG](CHANGELOG.md).

## License

[MIT](LICENSE)
