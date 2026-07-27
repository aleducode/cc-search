# Security Policy

## Scope

cc·search is a strictly local tool. By design it:

- binds only to `127.0.0.1` (never exposed to the network),
- makes zero outbound requests,
- reads only `~/.claude/projects/` and writes only `~/.cc-search/`.

Anything that violates one of those three properties is a security bug.

## Supported versions

Only the latest release published on PyPI receives security fixes.

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Instead, use
[GitHub private vulnerability reporting](https://github.com/aleducode/cc-search/security/advisories/new).
You can expect an initial response within a week.
