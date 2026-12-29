---
name: conductor-state-management
description: |
  conductor-state.json lifecycle management including creation, validation, updates, and recovery. Use when creating or validating conductor-state.json, checking workflow position, or recovering from state corruption.
---

# State Management

## conductor-state.json Overview

The `conductor-state.json` file is the single source of truth for workflow orchestration state. It tracks:

- Current phase and step position
- Tier classification and scoring
- Task queue with dependencies
- Completed/blocked/failed tasks
- Verification gate status
- Agent handoff history
- Checkpoint records
- Circuit breaker state

## Schema

The canonical schema is at `schemas/conductor-state.schema.json` in the plugin root. Key required fields:

```json
{
  "project_name": "string (required)",
  "initiated_at": "ISO-8601 (required)",
  "last_updated": "ISO-8601 (required)",
  "current_phase": { "number": 0, "name": "string", "started_at": "ISO-8601" },
  "current_step": { "number": 0, "name": "string", "status": "pending|in_progress|awaiting_input|blocked|completed" },
  "task_queue": [],
  "completed_tasks": [],
  "verification_status": {}
}
```

## Lifecycle

### Creation (Phase 0 / Session Start)

When no state file exists:

```json
{
  "project_name": "[from user]",
  "initiated_at": "[now]",
  "last_updated": "[now]",
  "workflow_type": "new|existing|ui-heavy|brd-provided",
  "tier": "[classified tier]",
  "tier_score": 0.0,
  "tier_override": false,
  "tier_signals": { "scope": 0, "type": 0, "risk": 0, "ambiguity": 0 },
  "current_phase": { "number": 0, "name": "Project Initialization", "started_at": "[now]" },
  "current_step": { "number": 0, "name": "Initialize", "status": "pending" },
  "phases_planned": { "0": "Project Initialization", "1": "Requirements", "2": "Architecture" },
  "task_queue": [],
  "completed_tasks": [],
  "blocked_tasks": [],
  "failed_tasks": [],
  "checkpoints": [],
  "handoff_history": [],
  "remediation_loops": 0,
  "total_critic_rejections": 0,
  "agents_invoked": [],
  "verification_status": {
    "post_ciso": null,
    "post_extraction": null,
    "post_architect": null,
    "post_qa": null,
    "post_implementation": null,
    "post_pentest": null,
    "pre_release": null,
    "advisory_findings": []
  },
  "audit_sink": {
    "enabled": false,
    "transport": "substrate",
    "events_to_emit": [
      "phase_transition", "gate_pass", "gate_block", "gate_decision",
      "nhi_spawn", "nhi_terminate", "handoff", "gemini_validation",
      "escalation", "workflow_complete"
    ],
    "emit_count": 0,
    "last_error": null
  }
}
```

**`audit_sink` (default OFF).** Seeded into every new state so the durable-audit wiring is one
flag away, never a from-scratch addition. The PostToolUse hook (`audit_emitter.py`) is a no-op
while `enabled` is false. To record each state-transition as a row on an external, operator-installed
audit chain (the `substrate` transport), set `enabled: true`:

```json
"audit_sink": {
  "enabled": true,
  "transport": "substrate",
  "events_to_emit": ["phase_transition", "gate_pass", "gate_block", "gate_decision", "workflow_complete"]
}
```

**The interpreter and working directory are NOT set in state.** The hook executes them, so a
state writer must not choose them: `substrate_python` / `substrate_cwd` in `audit_sink` are ignored.
The operator sets them once, outside every project, in `~/.config/conductor-kernel/audit-substrate.json`
(or the path in `$CONDUCTOR_AUDIT_SUBSTRATE_CONFIG`):

```json
{"substrate_python": "/abs/path/to/your-substrate/.venv/bin/python",
 "substrate_cwd": "/abs/path/to/an/operator-owned/dir"}
```

The config file, the interpreter and the cwd must each be absolute, resolve outside the project
(the state file's directory and its git root) and outside `/tmp`, be owned by you or root, and not
be group- or world-writable; the interpreter must be executable and the cwd a directory. The CLI
runs as `python -I`; the substrate locates its `.env` from the installed package's own location,
not from the cwd. If any check fails, nothing is executed and the reason lands in
`audit_sink.last_error`.

**The substrate is not part of the kernel.** The `substrate` transport runs
`<substrate_python> -I -m substrate_orchestrator.conduct_audit`, a CLI from a separate Python package
that is not shipped with or published alongside the kernel; without it, the transport records
`last_error` and nothing else. Any hash-chaining or HMAC anchoring is that package's behaviour,
configured in its own environment. A
substrate that is down NEVER blocks the conductor state write (the emitter is fail-open, recording
the failure in `audit_sink.last_error`). Other transports (`syslog`/`http`/`file`) use
`syslog_target` instead — see `audit_emitter.py`.

### What a status page reads

A status page shows progress only from what the state says. Write these when they happen:

```json
{
  "phases_planned": { "1": "Requirements", "2": "Architecture", "3": "Implementation" },
  "task_queue": [
    { "step": 4, "name": "Pay by card", "agent": "builder", "status": "in_progress",
      "area": "Payments", "estimate_hours": 6, "started_at": "2026-12-02T08:00:00Z" }],
  "completed_tasks": [
    { "step": 3, "name": "Sign in", "agent": "builder", "outcome": "success", "area": "Accounts", "estimate_hours": 3,
      "started_at": "2026-12-01T08:00:00Z", "completed_at": "2026-12-01T11:30:00Z" }],
  "blocked_tasks": [
    { "step": 5, "name": "Refunds", "blocked_reason": "No provider chosen",
      "blocked_since": "2026-12-02T09:00:00Z", "waiting_for": "D-7", "area": "Payments", "estimate_hours": 2 }],
  "open_decisions": [ { "id": "D-7", "question": "Which provider?" } ],
  "decisions": {
    "D-5": { "question": "Send text messages?", "date": "2026-12-01", "choice": "Not in version 1", "decided_by": "owner" } },
  "releases": [ { "version": "0.1", "released_at": "2026-12-01T16:00:00Z", "summary": "Sign in" }, { "version": "1.0" } ],
  "skipped_gates": [ { "gate": "dast", "status": "skipped", "reason": "no running target", "phase": 5 } ]
}
```

- `phases_planned` holds the milestones: each phase of the tier with its name, and no phase that the tier leaves out.
- `area` is the part of the product in the user's words, the same spelling for every task of it. `estimate_hours` is a guess of the hours a person would need.
- `waiting_for` is the id of an open decision, a name, or `owner`.
- `skipped_gates` is a record for the final report. It satisfies no gate.

### Updates

Update `last_updated` on EVERY write. Key update triggers:

| Event | Fields Updated |
|-------|---------------|
| Phase transition | `current_phase`, `current_step`, `task_queue` |
| Step start | the task's `status` and `started_at` |
| Step completion | `completed_tasks` (append with `completed_at`, and `area`, `estimate_hours` and `started_at` copied), `task_queue` (remove), `current_step` |
| Decision answered | `open_decisions` (remove), `decisions` (add under the same id) |
| Release | `releases` |
| Gate did not run | `skipped_gates` (append with the reason) |
| Agent handoff | `handoff_history` (append), `agents_invoked` (add) |
| Critic checkpoint | `verification_status.[checkpoint]`, `total_critic_rejections` |
| Task failure | `failed_tasks` (append), `remediation_loops` |
| Checkpoint created | `checkpoints` (append) |

### Validation

After every write, validate against the schema. The PostToolUse hook automatically validates writes to `conductor-state.json`.

### Recovery

If state file is corrupted:
1. Check `checkpoints[]` for last valid checkpoint
2. Restore from checkpoint's `git_sha`
3. Rebuild state from git log if needed
4. Never proceed with corrupted state

For detailed examples per phase, see `references/state-examples.md`.
For full schema documentation, see `references/state-schema.md`.
