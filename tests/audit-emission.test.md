# Test — Audit Emission (Phase 1 Exit Gate (c))

**Implements**: kernel-api.md §13.3 — REQ-KER-018 audit trail.

## Goal

Verify that the kernel finds the governance-plugin audit database with the expected
file mode — or, if governance-plugin is not installed, confirm the check degrades
cleanly to a SKIP rather than a false failure.

`kernel.audit_emit` (API.md §6) is a prose contract with no executable
implementation, so there is no `audit_emit` round-trip to test. The kernel code
that writes audit rows is the stream-mode scripts in `lib/stream/` (plain `sqlite3`
inserts into the resolved database, else the JSONL fallback file); the automated
suites `tests/test-audit-db-path.sh` and `tests/test-stream-audit-fallback.sh` cover
path resolution and the fallback.

`governance-plugin` is an **optional** dependency. If it is not installed, this
whole test is expected to SKIP (exit 77) — that is a PASS-equivalent, supported
outcome, not a defect. Do not treat SKIP as something to "fix" by installing
governance-plugin unless you actually want the database-backed audit trail.

## Procedure

### Step 1 — Mechanical pre-checks (automated)

```bash
bash scripts/verify-audit-emission.sh
```

The database path is resolved by `scripts/lib/paths.sh` (`kernel_audit_db_path`):
`$AUDIT_DB_OVERRIDE`, else `$GOVERNANCE_AUDIT_DB`, else `$GOVERNANCE_DATA_DIR/audit.db`,
else `$GOVERNANCE_PLUGIN_ROOT/state/audit.db` (only if it exists), else the first
existing `<config>/plugins/data/governance-*/audit.db`, else
`<config>/governance/audit.db` (`<config>` = `$CLAUDE_CONFIG_DIR` or `~/.claude`).

Expected outcomes:

- **Exit 0 (PASS)** — governance-plugin is installed and its audit.db is present,
  is a regular file, is readable, and is mode `0600`.
- **Exit 3 (advisory PASS)** — audit.db present and readable, but file mode could
  not be determined (non-POSIX `stat`).
- **Exit 1 (FAIL)** — audit.db exists at the resolved path but is not a regular
  file, is unreadable, or has the wrong mode. This is a real defect — fix it
  (e.g. `chmod 600`) and re-run.
- **Exit 77 (SKIP)** — no audit database at the resolved path. If governance-plugin
  is not installed, treat this the same as a PASS: stream-mode audit uses the local
  JSONL fallback instead. If it is installed, set `GOVERNANCE_AUDIT_DB` or
  `AUDIT_DB_OVERRIDE` to its `audit.db` and re-run.

### Step 2 — Automated write-path suites

```bash
bash tests/test-audit-db-path.sh
bash tests/test-stream-audit-fallback.sh
```

Both must exit 0.

## Pass criteria

**Without governance-plugin installed**: `scripts/verify-audit-emission.sh` exits 77 (SKIP), and Step 2 passes.

**With governance-plugin installed**: `scripts/verify-audit-emission.sh` exits 0 (or advisory 3), and Step 2 passes.

## Not implemented

These checks were part of the original design and have no implementation to test:

- A `kernel.audit_emit` call returning an `event_id`, and its latency target (PRD §10 KPIs: p99 ≤ 100ms).
- HMAC service-token gated writes (RC-5) and the `KER-AE-001` / `KER-AE-003` errors.
- Per-row Ed25519 signatures and `prev_row_hash` chain integrity (see SECURITY.md §17.6).

## Failure modes

- Exit 77 although governance-plugin is installed — the resolver did not find its database; see Step 1.
- File mode != 0600 — `chmod 600` the resolved `audit.db` path and re-run.

## Example output

With governance-plugin installed and correctly configured, Step 1 produces
output shaped like this (path and row count will differ per install):

```
verify-audit-emission.sh — checking governance audit trail
  AUDIT_DB = <config>/plugins/data/governance-<marketplace>/audit.db
  audit.db row count (table=audit_events): <N>
PASS: audit.db present at <config>/plugins/data/governance-<marketplace>/audit.db, mode 0600, readable.
```

Without governance-plugin installed, Step 1 instead produces:

```
verify-audit-emission.sh — checking governance audit trail
  AUDIT_DB = <config>/governance/audit.db

SKIP (77): no governance audit database at the resolved path.
...
```

Treat the SKIP output as a PASS for this test.
