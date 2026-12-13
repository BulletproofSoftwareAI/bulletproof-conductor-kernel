# Vendored contracts

Copies of contracts other Bulletproof repositories publish, which the kernel's tests check
this repository against. Each directory is named for the publishing repository and holds the
file exactly as published plus a `pin.json` with its sha256, path and source commit.

| Directory | Contract | Test |
|---|---|---|
| `bulletproof-memory/` | memory MCP tool manifest, `mcp-tools-v1.json` | `tests/test-memory-mcp-manifest.py` |
| `bulletproof-event-router/` | events/v1, `events-v1.schema.json` | `tests/test-events-v1-audit-event.py` |

Never edit a vendored file. To pick up a new version, copy it from a commit of the publishing
repository and update `pin.json` in the same commit, then run the test.
