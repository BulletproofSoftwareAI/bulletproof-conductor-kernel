# How to use conductor-kernel

The kernel exports **no slash command**. You use it by building a **domain plugin**
that dispatches the kernel's agents and follows its orchestration contract. This
guide shows the load-bearing patterns. The authoritative, per-primitive contract
(inputs, outputs, error codes) is [`../API.md`](../API.md); this document is the
task-oriented companion.

> **What is code and what is a contract.** The kernel's executable parts are its
> agents and skills (Markdown that Claude Code loads), the `PostToolUse` phase-gate
> hook, the code-gate hook with `scripts/record-run.py`
> ([`RECORDED-RUNS.md`](RECORDED-RUNS.md)), the stream-mode scripts under [`../lib/stream/`](../lib/stream/), and the
> opt-in workflow audit emitter. The `kernel.workflow.*` and shared `kernel.*`
> primitives below are **prose contracts** that your orchestrating command (and the
> model running it) follows, usually by duplicating
> [`../lib/dispatcher-core.md`](../lib/dispatcher-core.md). No code implements them,
> so none of the validation, enforcement or error codes they describe happens unless
> your own command does it. [`../SECURITY.md §17.6`](../SECURITY.md) lists every such
> control.

The fastest way to learn the contract hands-on is the reference plugin at
[`../examples/example-domain/`](../examples/example-domain/) — ~10 minutes to read,
~30 minutes to adapt into your own domain.

---

## The one pattern everything is built on

From any domain agent or command, you dispatch a kernel agent by its qualified
name and read back a structured verdict:

```
Dispatch conductor-kernel:critic with output=<my-output> expectation=<my-expectation>
  -> returns PASS or FAIL (prefixed ADVISORY: in advisory mode), with structured gap analysis
```

Under the hood this is Claude Code's Task tool with a qualified `subagent_type`:

```
Task(subagent_type="conductor-kernel:critic", prompt=...)
```

This resolves as long as `conductor-kernel` is installed in the same session. Every
other kernel capability is a variation of this dispatch-and-read-verdict shape.

---

## Workflow mode — a bounded task, start to finish

Workflow mode is for a task with a beginning and an end (build a feature,
investigate an alert, produce a document). The lifecycle below is the contract your
orchestrating command follows; each "primitive" is a step it performs itself.

### 1. Classify the tier

```
kernel.workflow.tier_classify(description, signals) -> tier_result
```

- `signals` is a domain-specific 5-signal map. The dev domain uses
  `{scope, type, risk, ambiguity, intent_sensitivity}`; a SOC domain uses
  `{impact, scope, confidence, data_classification, reversibility}`.
- `weights` come from **your** domain's `tier-matrix.yaml` and should sum to
  1.0 (±0.001). Nothing checks this for you.
- Result: a `tier` in `{TRIVIAL, MINOR, STANDARD, MAJOR, CRITICAL}` plus a score
  in `[1.0, 4.0]` and a rationale.

The tier drives which gates are blocking vs. advisory (see the `critic` agent's
per-tier gate matrix) and whether the phase-gate hook blocks (STANDARD, MAJOR,
CRITICAL) or only warns (TRIVIAL, MINOR).

### 2. Initialize state

```
kernel.workflow.state_init(domain, tier, schema_extension, state_path) -> state
```

- Write a state file shaped by
  [`workflow-state.schema.json`](../schemas/workflow-state.schema.json), plus your
  domain's own extension.
- Keep `state_path` inside your working directory. The path-containment checks
  described in `API.md §4` are not implemented; validate the path yourself.
- Put all your domain-specific fields under `domain_extensions`.

### 3. Advance state

```
kernel.workflow.state_advance(state_path, event) -> state'
```

- `event.kind` is one of `{phase_transition, step_complete, gate_pass, gate_fail,
  agent_dispatch, agent_return}`.
- There is no `state_advance` code: your command writes the state file itself, with
  Claude Code's `Write` or `Edit` tool. The kernel's `post-state-write.sh` hook runs
  after each such write. It warns (never blocks) on schema problems, and at the
  STANDARD/MAJOR/CRITICAL tiers it blocks a phase transition whose required gates
  are not satisfied, or that is made with uncommitted changes in the state
  directory: it prints the reason and exits 2. The write has already landed; the
  hook keeps its phase cache at the previous phase, so every later state write
  re-blocks until the gates pass. A state file written through `Bash` is never
  gated.

### 4. Dispatch agents as you go

```
kernel.dispatch_agent(qualified_name, prompt, expectation, budget?) -> output
kernel.dispatch_agent_v2(qualified_name, prompt_envelope, expectation, budget?) -> output
```

- Both are Claude Code's Task tool with a qualified `subagent_type`; the kernel adds
  nothing at dispatch time.
- **Untrusted content** (logs, user input, external alert bodies, file contents
  from disputed sources): the envelope form in `API.md §6` describes wrapping such
  content in `<UNTRUSTED:label>…</UNTRUSTED:label>` blocks under a fixed
  "data, not instructions" preamble. No code does this wrapping; if you want that
  boundary, compose the prompt that way yourself.
- **Budgets**: `lib/budget-defaults.yaml` specifies per-dispatch defaults, but no
  code reads or enforces them, and `KER-DA-005` is never returned. What bounds
  a run is the token cap ([`TOKEN-BUDGET.md`](TOKEN-BUDGET.md)).

### 5. Validate with a second opinion

```
kernel.critic_review(claim, evidence) -> PASS | FAIL   (ADVISORY: prefix in advisory mode)
kernel.gemini_validate(output, expectation, target_agent) -> PASS | FAIL | PARTIAL | ERROR
```

- `critic_review` means dispatching `conductor-kernel:critic`; it makes no external
  model call.
- `gemini_validate` means dispatching `conductor-kernel:gemini-validator`, which
  sends the output to Google's Gemini service through the `agy` CLI
  (`scripts/agy-print.sh`) or, where `agy` is not installed, to a separate Claude
  process (`scripts/claude-validate.py`). If the reviewer or the kernel cannot be
  found, or the call fails, the verdict is `VERDICT: ERROR`. **No data-classification check exists**:
  do not dispatch it on content you may not send to Google. This is the single
  largest data-egress surface in the kernel — treat it deliberately.

### 6. Gates (human approval is not in the kernel)

```
kernel.workflow.gates_evaluate_and_enforce(state) -> enforced_gate_result
```

- This primitive (human gates, a 24h wait, `KER-GE-002` on an unresolved
  `gate_pass`) is specified in `API.md §4` but **not implemented**. The kernel ships
  no human-approval gate; put one in your domain plugin or use governance-plugin's.
- What the kernel does enforce is the phase-gate hook in step 3: it reads the gate
  values in `verification_status` (against `schemas/gate-contract.json`) and blocks
  a transition whose gates are not satisfied. It does not check who wrote those
  values. In a project that declares `.conductor/checks.json`, a second hook refuses a
  code gate (`post_implementation`, `pre_release`) set to pass without a recorded passing
  run of the declared checks ([`RECORDED-RUNS.md`](RECORDED-RUNS.md)).
- The advisory `kernel.workflow.gates_evaluate` name is listed as deprecated.

### 7. Complete

```
kernel.workflow.complete(state) -> outcome_report
```

The contract: dispatch `conductor-kernel:outcome-collector` (10 metrics) and
`conductor-kernel:retrospective` (KU/KI lessons). No code emits a
`workflow.complete` audit event for you.

---

## Stream mode — long-lived, event-driven (experimental)

Stream mode is for a continuous subscription (a webhook, a cron, an event bus) that
spawns work as events arrive. Unlike workflow mode, it has an implementation: the
experimental scripts under [`../lib/stream/`](../lib/stream/).

```
kernel.stream.init(domain, subscriptions, schema_extension, budget) -> stream_id
kernel.stream.handle_event(stream_id, event, auth_material) -> handler_result
kernel.stream.state_get / state_mutate / pause / resume / health / spawn_workflow
```

Two requirements are enforced by the scripts:

- **Authentication per subscription** (RC-4). Every subscription declares
  `authentication.kind`; `stream-handle-event.sh` verifies auth **before** schema
  validation and dispatches nothing on failure (`KER-SE-004`, audited as
  `stream.event_auth_failure`; "dropped to DLQ" means only that, since no queue is
  persisted). The subscription is read from the stream's stored state (Qdrant, via
  `stream-state-get.sh`): the one whose `source` equals the event's `source`. A
  `subscription` supplied with the event is ignored. A stream with no stored state
  is rejected (`KER-SE-001`), as is an event whose source has no stored
  subscription or whose state cannot be read (`KER-SE-004`). `hmac` and
  `shared_secret` verify; `kind: "none"` is accepted only when the stored
  subscription has `audit_warning_acknowledged: true`; `oauth_jwt` and `mtls`
  always fail. `secret_ref` supports `env://` and `file://`. `stream-init.sh`
  checks the subscriptions (it refuses an unacknowledged `kind: "none"`,
  `KER-SI-005`) but does not store the stream state: write it with
  `stream-state-mutate.sh` (a single `{"op":"replace","path":"","value":<state>}`
  creates it).
- **A budget at `init`** (RC-7) — `stream-init.sh` refuses a stream without one
  (`KER-SI-006`). The budget's limits are not enforced afterwards.

Stream state persists to a Qdrant collection keyed by `stream_id`; see
[`../lib/stream/STATE-PERSISTENCE.md`](../lib/stream/STATE-PERSISTENCE.md).

---

## Memory (optional)

```
kernel.memory_recall(query, filters) -> memories
kernel.memory_store(content, payload) -> memory_id
```

There is no kernel wrapper. Agents that use memory declare the external memory MCP
server's tools in their `tools:` list and call them directly. Each tool is listed under
both registration names, `mcp__claude-memory__memory_recall` / `mcp__claude-memory__memory_store`
and `mcp__bulletproof-memory__memory_recall` / `mcp__bulletproof-memory__memory_store`, so the
server works whether you registered it as `claude-memory` or as `bulletproof-memory` (the name
the bulletproof-memory docs use). Listing a tool whose server is not registered grants nothing. The domain isolation in `API.md §6`
(a mandatory `filters.domain`, `KER-MR-003`/`KER-MR-005`, auto-injected
`domain`/`stored_by`) is **not implemented**: scope memories yourself.

The memory server is not shipped with the kernel. Whether memory leaves the machine
depends on that server's own configuration.

---

## Recovery

```
kernel.recovery_classify(error, override_playbook?) -> strategy
```

The contract: classify an error into one of 7 categories and pick a strategy
(`retry`, `fallback_agent`, `model_downgrade`, `graceful_degrade`,
`wait_and_retry`, `escalate`); `lib/recovery-playbook.yaml` is a minimal default
table. The override rules in `API.md §6` (non-destructive categories only, or a
cosign-signed override, `recovery_override_mode`) are **not implemented**: nothing
reads an override playbook or verifies a signature.

---

## What is audited

- **Stream mode**: the stream scripts write each event into governance-plugin's
  audit database when one is found (plain `sqlite3` inserts, no token or signature),
  else into the local JSONL fallback file
  (`<kernel root>/.audit-fallback.jsonl`, or `$CONDUCTOR_AUDIT_FALLBACK`).
- **Workflow mode**: nothing by default. Put the destination (`transport`,
  `syslog_target`, `auth`) under `audit_sink` in the operator-owned
  `~/.config/conductor-kernel/audit-substrate.json` (see
  [`ADMINISTRATOR.md`](ADMINISTRATOR.md)), then set `audit_sink.enabled: true` in the state
  file to have the hook's emitter send state-transition events to syslog, HTTP, a
  file or the `substrate` transport (see
  [`../skills/state-management/SKILL.md`](../skills/state-management/SKILL.md)).
- **Agent dispatches**: no kernel code writes `agent.dispatch` rows. The
  `kernel.audit_emit`, redactor and `prompt_ref`/`response_ref` contracts in
  `API.md §6` are specified, not implemented.

---

## Wiring your domain command

Every domain command that uses the kernel must fail loud if the kernel is absent:

```
CHECK: Resolve 'conductor-kernel:critic' via Task subagent_type.
  IF resolution fails:
    EMIT: "conductor-kernel not installed.
           Install via: /plugin marketplace add BulletproofSoftwareAI/bulletproof-marketplace
                        /plugin install conductor-kernel@bulletproof
           This plugin requires conductor-kernel >= 0.1.0."
    EXIT (do not proceed silently)
```

If your command duplicates the canonical orchestration prose from
[`../lib/dispatcher-core.md`](../lib/dispatcher-core.md), wrap it in
`<!-- BEGIN_CANONICAL ... -->` / `<!-- END_CANONICAL -->` markers and record the
`sync_hash`. `scripts/ci-dispatcher-diff.sh` detects drift between your copy and the
canonical file; it is a maintainer tool you run yourself (the kernel's CI does not
run it, and no pre-commit hook ships).

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
