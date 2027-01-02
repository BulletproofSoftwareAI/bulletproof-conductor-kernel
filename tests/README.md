# Tests (`tests/`)

Per kernel-api.md §1, this directory holds kernel-level test prose and the executable test suites.

## Executable suites

The `test-*.sh` and `test-*.py` files are automated suites; `.github/workflows/ci.yml` lists the ones CI runs (gate-contract behaviour, version sync, `agy-print`, audit-emitter substrate trust / parity / retry, hook and script injection, stream-mode audit fallback, audit-DB path resolution, and others). `test-dispatcher-diff.sh` and `test-canonical-render.sh` test two maintainer scripts with fixtures; CI runs these suites, but not the scripts on the real copies.

## Prose test specifications

- `tests/cross-plugin-dispatch.test.md` — Phase 1 exit gate (b) procedure (kernel-api.md §13.2). The scaffold step is automated via `scripts/verify-cross-plugin-dispatch.sh`; the dispatch round-trip is MANUAL inside Claude Code.
- `tests/audit-emission.test.md` — Phase 1 exit gate (c) procedure (kernel-api.md §13.3). The audit.db existence + mode check is automated via `scripts/verify-audit-emission.sh`. There is no `kernel.audit_emit` code to round-trip.
- `tests/schema-validation.test.md` — Phase 1 schema validation procedure for `workflow-state.schema.json` and `stream-state.schema.json`.
- `tests/stream-mode-integration.test.md` — AUTO + MANUAL step matrix for the `lib/stream/` scripts.

## Not implemented

- A programmatic schema validation harness with a fixture corpus for both base schemas.
- A round-trip test of `kernel.audit_emit` (there is no `audit_emit` code, and no HMAC-token enforcement exists).
- A prompt-injection corpus for `kernel.dispatch_agent_v2` envelope-form validation (there is no envelope code).
