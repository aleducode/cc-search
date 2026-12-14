# Security Policy

## Scope

cc·search is a strictly local tool. By design it:

- binds only to `127.0.0.1` (never exposed to the network),
- makes zero outbound requests,
- reads only `~/.claude/projects/` and writes only `~/.cc-search/`,
- serves pages and the API only to a client holding this run's secret. The
  link printed at startup (`/?k=…`) is exchanged for an HttpOnly,
  SameSite=Strict cookie and then removed from the address bar. Treat that
  link like a password for the run: other users on the machine cannot read
  the index through loopback without it. A browser request whose `Origin`
  or `Sec-Fetch-Site` is not this server — including a page on another
  loopback port — is refused even with the cookie.

Anything that violates one of those properties is a security bug.

## Supported versions

Only the latest release published on PyPI receives security fixes.

## Reporting a vulnerability

Please **do not open a public issue** for security problems. Instead, use
[GitHub private vulnerability reporting](https://github.com/aleducode/cc-search/security/advisories/new).
You can expect an initial response within a week.
