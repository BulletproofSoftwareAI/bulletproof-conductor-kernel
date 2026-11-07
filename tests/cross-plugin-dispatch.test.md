# Test — Cross-Plugin Dispatch (Phase 1 Exit Gate (b))

**Implements**: kernel-api.md §13.2 — REQ-KER-005 cross-plugin agent dispatch.

## Goal

Verify that a sibling Claude Code plugin can dispatch a kernel agent via the qualified `<plugin>:<agent>` Task subagent_type mechanism and gets back a critic verdict.

This test does not assume any particular checkout layout — the scaffold is
written under the kernel's own state directory (or `$TEST_PLUGIN_DIR`, if set),
never under a sibling checkout path.

`governance-plugin` is not needed. No kernel code writes an `agent.dispatch`
audit row for a Task dispatch (the `kernel.dispatch_agent` audit emission in
`API.md §6` is specified, not implemented), so this test has no audit step.

## Procedure

### Step 1 — Scaffold (automated)

```bash
bash scripts/verify-cross-plugin-dispatch.sh
```

Expected: exit 77 (scaffold-green, MANUAL completion required). Scaffolds a
throwaway test plugin under `$TEST_PLUGIN_DIR` if set, else under the kernel's
own state directory (`$(kernel_state_dir)/kernel-dispatch-test`, resolved by
`scripts/lib/paths.sh` — typically `${XDG_STATE_HOME:-~/.local/state}/conductor-kernel/kernel-dispatch-test`),
with a single `/kdt-test` command. The script prints the resolved scaffold path.

### Step 2 — Install plugins (manual, inside Claude Code)

If the kernel is not yet installed:

```
/plugin marketplace add bulletproofsoftware-ai/bulletproof-conductor-kernel
/plugin install conductor-kernel@conductor-kernel
```

Then install the scaffolded test plugin at the path printed by Step 1:

```
/plugin install <scaffold-path-from-step-1>
/plugin list
```

Expected: both plugins enabled.

### Step 3 — Dispatch (manual)

```
/kdt-test
```

The command issues `Task(subagent_type="conductor-kernel:critic", prompt=..., description=...)` with a known claim+evidence pair.

### Step 4 — Verify response

Assert the response carries a critic verdict, one of:
- `PASS`
- `FAIL`

(prefixed `ADVISORY:` when the critic runs in advisory mode), per `agents/critic.md`.
Per the critic invariant in API.md §2.1, the response is a structured gap analysis.

## Failure modes

- `conductor-kernel not installed` → install the kernel via `/plugin marketplace add bulletproofsoftware-ai/bulletproof-conductor-kernel` then `/plugin install conductor-kernel@conductor-kernel`; the runtime check in API.md §8.2 should surface this directly.
- The dispatch reaches an agent other than the kernel's critic → another installed plugin may declare a conflicting name. Uninstall the conflicting plugin and retry. (The `KER-DA-006 namespace_collision` check in API.md §6 is specified, not implemented, so nothing reports this for you.)

## Pass criteria

All four steps complete; the critic returns `PASS` or `FAIL` with a structured gap analysis; no errors surfaced.
