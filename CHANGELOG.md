# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.4.1] — 2026-12-14

### Security
- The local server requires a per-run secret before it serves pages or the
  API. `cc-search` prints and opens `http://localhost:<port>/?k=…`; that link
  sets an HttpOnly, SameSite=Strict cookie and redirects to `/`. A request
  without the cookie is rejected, so another user on the machine can no
  longer read the transcript index through loopback. Browser requests from
  another site, or from another port on loopback, are refused even if they
  carry the cookie. Terminal search and the MCP server are unchanged: they
  read the index in-process.

### Fixed
- Starting the server no longer reverse-resolves `127.0.0.1`. On some macOS
  resolvers that lookup delayed the startup link by tens of seconds.

## [0.4.0] — 2026-12-08

### Added
- `cc-search <query>`: search from the terminal, with `--project`, `--roles`,
  `--limit`, `--recent` and `--json`.
- `cc-search resume <n>`: jump into hit `<n>` of the last terminal search
  (`cd` to its project, then `claude --resume`).
- `cc-search mcp`: an MCP server (stdio, standard library only) that lets
  Claude Code search and read your past sessions with `search_sessions`,
  `get_session` and `list_projects`.

## [0.3.0] — 2026-12-08

### Security
- The server now refuses requests whose `Host` header is not the local server.
  Before, a malicious website could use DNS rebinding to read the indexed
  transcripts through the API.
- Cross-site `POST /api/reindex` requests are refused (Origin check).
- Strict Content-Security-Policy and `nosniff` headers on every response.
- HTML attributes are fully escaped: a crafted directory or session name could
  inject markup into the page.
- `~/.cc-search/` is now `0700` and `index.db` `0600`, so other users on the
  same machine cannot read the index.

### Added
- Shareable search URLs: the query and role filters sync to `?q=` / `?roles=`
  parameters, so a search can be bookmarked or opened directly.
- Light theme that follows the OS preference, with a toggle in the header (#1).
- Export the loaded search results, or a whole conversation, as Markdown (#2).
- `--max-tool-text` sets how much of each tool call/output is indexed
  (0 = no limit); it is remembered and triggers a full reindex when changed (#3).

### Changed
- Interface refresh: neutral graphite surfaces with Claude's coral as the only
  accent, drawn line icons instead of Unicode glyphs, a dot per message type
  instead of uppercase badges, one date format (`11 Nov 2026 · 16:07`),
  an empty state that teaches the search syntax, loading and error states,
  and a layout that works on phones.

### Fixed
- The `resume` command is correctly shell-quoted for directories that
  contain a single quote.
- Role filters were read from the URL but never written to it.
- "Most recent" sort now lists the hits inside each session newest first.
  Before, hits that shared a session came back in index order: oldest first,
  with subagent messages after the main transcript.

## [0.2.0] — 2026-07-26

### Added
- **Resume button**: every search result and the conversation view now have a
  `⧉ resume` button that copies `cd '<project dir>' && claude --resume <session-id>`
  to the clipboard, so you can jump back into any session from your terminal.
- Sessions now store their working directory (`cwd`); existing databases are
  migrated and fully reindexed automatically on first run.
- Test suite (`tests/`) covering indexing, search, filters, diacritics,
  phrase queries, subagent attribution and FTS query sanitization.
- CI workflow running the tests on Linux/macOS across Python 3.9–3.13.

### Fixed
- Project labels no longer assume a hardcoded home directory; they are derived
  from the current user's home path, so labels render correctly for everyone.

## [0.1.0] — 2026-07-26

### Added
- First public release, published to PyPI as `claude-session-search`.
- Incremental JSONL indexer for `~/.claude/projects/` → SQLite FTS5
  (`~/.cc-search/index.db`), including subagent transcripts.
- Zero-dependency HTTP server (stdlib only) with JSON API:
  `/api/search`, `/api/sessions`, `/api/session/<id>`, `/api/projects`,
  `/api/stats`, `/api/reindex`.
- Single-page web UI: BM25-ranked search with highlighted snippets,
  project/role/date filters, full-conversation context view,
  keyboard shortcuts (`/`, `Esc`).
- Diacritic-insensitive matching, automatic prefix search, exact phrases.
- CLI: `cc-search` / `claude-session-search` with `--port`, `--no-open`,
  `--reindex`.
- Trusted Publishing release pipeline (GitHub Actions → PyPI, no tokens).

[Unreleased]: https://github.com/aleducode/cc-search/compare/v0.4.1...HEAD
[0.4.1]: https://github.com/aleducode/cc-search/compare/v0.4.0...v0.4.1
[0.4.0]: https://github.com/aleducode/cc-search/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/aleducode/cc-search/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/aleducode/cc-search/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/aleducode/cc-search/releases/tag/v0.1.0
