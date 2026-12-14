# Contributing to cc·search

Thanks for your interest in contributing! This project is deliberately small and
dependency-free, which keeps the bar to contribute low.

## Ground rules

- **Zero runtime dependencies.** Everything runs on the Python standard library
  (SQLite FTS5 included). PRs adding third-party runtime dependencies will not
  be merged — that constraint is the product.
- **Privacy first.** The server must only ever bind to `127.0.0.1`, must
  never make outbound network requests, and must not return transcripts to a
  request that does not carry the per-run secret.
- Python 3.9+ compatibility (no syntax or stdlib APIs newer than 3.9).

## Development setup

```bash
git clone https://github.com/aleducode/cc-search
cd cc-search
./run.sh            # runs the app from the repo (no install needed)
```

There is nothing to build: the UI is a single static HTML file served by the
stdlib HTTP server, and the package is pure Python.

## Running the tests

```bash
python3 -m unittest discover -s tests -v
```

Tests run against a synthetic session fixture in a temp directory — they never
touch your real `~/.claude/projects/` or `~/.cc-search/` data.

## Submitting changes

1. Fork and create a feature branch.
2. Add or update tests for any behavior change.
3. Make sure `python3 -m unittest discover -s tests` passes.
4. Open a pull request with a clear description of the problem and solution.

For larger changes, please open an issue first to discuss the approach.

## Release process (maintainers)

1. Bump `version` in `pyproject.toml` and `cc_search/__init__.py`.
2. Move the `[Unreleased]` entries in `CHANGELOG.md` under the new version.
3. Commit, then tag and push: `git tag vX.Y.Z && git push origin vX.Y.Z`.
4. The `publish.yml` workflow builds and publishes to PyPI via Trusted
   Publishing (no tokens involved).
