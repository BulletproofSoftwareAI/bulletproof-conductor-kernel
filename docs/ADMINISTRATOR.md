# conductor-kernel — Administrator Guide

This guide covers operating and hardening the kernel: the agent/tool surface, the
hooks, the audit trail, verification scripts, and the deployment preconditions an
operator is responsible for. For the security threat model see
[`../SECURITY.md`](../SECURITY.md).

---

## Agent & tool surface (RC-12 / F-15)

Every one of the 19 kernel agents declares an explicit `tools:` list in its
frontmatter. `tools:` is the key Claude Code enforces for subagents; it ignores
`allowed-tools:` in agent frontmatter. `scripts/verify-agent-tools.sh` checks that
every agent declares `tools:` and none declares `allowed-tools:`; it does not check
what the lists contain. The lists are broad, not minimal, and two agents
(`analyze-codebase`, `recovery-engine`) include `Task`, so they can dispatch other
agents. The table below is copied from the frontmatter (`grep '^tools:' agents/*.md`).

| Agent | Model | tools |
|---|---|---|
| `critic` | opus[1m] | Read, Bash, Grep, Glob, Write, Skill |
| `gemini-validator` | sonnet | Read, Grep, Bash, Write, Edit |
| `completeness-validator` | opus[1m] | Read, Grep, Glob, Write, Edit, Bash, WebFetch |
| `checkpoint` | haiku | Read, Write, Edit, Bash |
| `event-router` | haiku | Read, Write, Edit, Bash |
| `outcome-collector` | haiku | Read, Grep, Glob, Write |
| `retrospective` | sonnet | Read, Write, Edit, Grep, Glob, Bash, Skill, mcp__claude-memory__memory_recall, mcp__bulletproof-memory__memory_recall, mcp__claude-memory__memory_store, mcp__bulletproof-memory__memory_store |
| `prediction-engine` | haiku | Read, Bash, mcp__claude-memory__memory_recall, mcp__bulletproof-memory__memory_recall |
| `research` | opus[1m] | Read, Bash, WebFetch, WebSearch, Write, Edit |
| `ciso` | opus[1m] | Read, Bash, Grep, Glob, Write |
| `llm-security` | sonnet | Read, Grep, Glob, Write, Edit, Bash |
| `pentest-coordinator` | opus[1m] | Read, Bash, Write, Edit, mcp__claude-memory__memory_recall, mcp__bulletproof-memory__memory_recall |
| `secrets-lifecycle` | sonnet | Read, Bash, Write, Edit, Grep, Glob, mcp__claude-memory__memory_recall, mcp__bulletproof-memory__memory_recall |
| `supply-chain-security` | sonnet | Read, Bash, Write, Grep, Glob, mcp__claude-memory__memory_recall, mcp__bulletproof-memory__memory_recall |
| `compliance` | opus[1m] | Read, Grep, Glob, Write, Bash |
| `compliance-overview` | sonnet | Read, Grep, Glob, Write, Bash |
| `recovery-engine` | sonnet | Read, Write, Edit, Bash, Task |
| `bug-find` | sonnet | Read, Grep, Glob, Bash, Write, Edit |
| `analyze-codebase` | sonnet | Read, Bash, Grep, Glob, Write, Task |

Every agent except `outcome-collector` has `Bash`, and agent frontmatter offers no
per-command Bash restriction, so treat each of them as able to run arbitrary
commands with your permissions. The narrower lists in
[`../API.md §13.5`](../API.md) are the original design target, not what ships. The
`mcp__claude-memory__*` and `mcp__bulletproof-memory__*` tools belong to an optional
external memory MCP server that the kernel does not ship. Each memory tool is listed
under both prefixes, so the agents can use the server whether you registered it as
`claude-memory` or as `bulletproof-memory` (the name the
[bulletproof-memory](https://github.com/BulletproofSoftwareAI/bulletproof-memory) docs use).

---

## Hooks

Declared in [`../hooks/hooks.json`](../hooks/hooks.json):

| Event | Script | Purpose |
|---|---|---|
| `SessionStart` | `hooks/scripts/session-start.sh` | If an active workflow state file is found, writes its status summary to `conductor-last-status.txt` next to it. Prints nothing else. |
| `PostToolUse` (matcher `Write\|Edit`) | `hooks/scripts/post-state-write.sh` | Validates state-file writes against the schema (warn-only), blocks gated phase transitions, and runs the opt-in audit emitter. |
| `PreToolUse` and `PostToolUse` (`Write`, `Edit`, `MultiEdit`) | `hooks/scripts/code-gate-runs.sh` | Judges a code gate newly set to pass against the recorded runs of the project's declared checks. Blocks at the STANDARD, MAJOR and CRITICAL tiers in a project that declares `.conductor/checks.json`; otherwise only a message. See [`RECORDED-RUNS.md`](RECORDED-RUNS.md). |
| `PreToolUse` (`Agent`, `Task`) and `PostToolUse` (`AskUserQuestion`) | `hooks/scripts/code-gate-runs.sh` | Design gate: judges the start of a builder agent, and keeps the operator's `Drop <finding>` answer. See [`DESIGN-GATE.md`](DESIGN-GATE.md). |
| `PreToolUse` (matchers `Agent\|Task`, `Bash` and `SendMessage`) | `scripts/efficiency-guard.py` | Saves tokens, inside a conductor workflow only: runs agents in the foreground in a headless session and refuses `SendMessage` from its main session there, and refuses a shell command of the main session that only sleeps (10 seconds or more) and looks. Denies no dispatch; not a security control; on an internal error the call goes through unchanged. See [`EFFICIENCY.md`](EFFICIENCY.md). |
| `Stop`, `SessionEnd` | `scripts/run-end.py` | In a headless session whose unattended workflow is not finished and has no `run_mode.stopped`: asks once to go on or to record why not, then records `run_mode.abnormal_end`. Never holds up the end of a session. |

**When a hook's script is gone** (a plugin update removed the running version in the middle of a session): the hooks that only help do nothing, and a gate prints `NOT CHECKED` with its script's name. Restart Claude Code before you go on. **Known limit:** a gate whose script is gone is reported in the session, but the release gate does not know it.

The `post-state-write.sh` hook checks a written state file's schema (with `jsonschema` if
installed, else a `jq` required-field check) and only warns on problems; malformed
JSON is a warning too. At the STANDARD, MAJOR and CRITICAL tiers it blocks a phase
transition whose required gates (per `schemas/gate-contract.json`) are not
satisfied, or that is made with uncommitted changes in the state directory
(`conductor-state.json`, `workflow-state.json`, `.conductor-cache/`,
`.conductor/change-log.jsonl` and the audit outbox fallback files
`.conductor-audit-outbox.json`, `.conductor-audit-outbox.lock`,
`.conductor-audit-outbox.spill-<32 hex>.json`, their `<name>.<8 chars>.tmp`
temp files and `<name>.corrupt-<time>-<pid>` copies are excluded from that check;
each excluded name is compared whole, as a file, so a directory of that name or
any other name with that prefix is not; a rename or copy is judged by its source
as well, so moving a tracked file onto an excluded name still blocks): it prints
`{"decision":"block","reason":…}` on stdout and the reason on stderr and exits 2.
The write has already landed; the hook keeps its phase cache at the previous phase,
so every later state write re-blocks until the gates pass. It checks gate values
only, not who wrote them, and there is no `state_advance` code to go through.

**One run per folder.** A project has one state file, `conductor-state.json` or
`workflow-state.json`. When both name a run, nothing shows whose last phase and
records count, so no gate passes, and every write of a state file is refused
unless it leaves only one that names a run. It does not matter whether a run is
finished. A file names a run when it has a value for one of `workflow_id`,
`initiated_at`, `session_started_at`, `current_phase`, `tier`, `review_budget`; one
that cannot be read counts too, and another tool's `workflow-state.json` without
these is ignored. The way out: move the state file of the finished run out of the
project and commit that. When both go on, finish one first and keep the other's
file outside the project until then. Without Python the hook cannot tell: it says
`NOT CHECKED` and goes on.

Two commands still write with two runs: `record-run.py exec`, whose record no gate
accepts, and `review-budget.py`, which works on the state file named in its call.

**Whose phase is on record.** The hook keeps the last phase, its tier and its domain in
`.conductor-cache/conductor_run_phase`, with the run they belong to: `initiated_at`
(else `session_started_at`) and `workflow_id` of the state. Two runs in which all of
these are the same count as one, so give every run its own `initiated_at`.

One rule decides whether the record counts: **it has to be whole, name this run, and no
save may have failed since.** With any doubt nothing of it is used. That is so in a new
clone, after the file was deleted or damaged, when the record names another run or none,
and after a failed save. The write is then judged from phase 1 on:

- Every gate of the phases before has to be satisfied, and everything has to be committed.
- The gates of STANDARD are asked at every tier, and a run outside the dev domain is
  blocked, because nothing shows whether the tier or the domain was changed just now. A
  run of tier MINOR or TRIVIAL, or of another domain, writes its state once in phase 1 and
  then goes on in its phase.
- A write that passes over phase 6 is asked for `post_deployment`, because nothing shows
  whether the run was there. If it never was, write its state once in phase 5 and then go
  on; the hook reports `OPTIONAL PHASE SKIPPED`.

That lasts until one write has passed and is saved. A state without any of the three
fields is judged so on every write; the block names `initiated_at` as the way out.

A block names every missing gate at once. **At the STANDARD, MAJOR and CRITICAL
tiers there is no way to pass one gate by hand**: deleting the record, which used to
skip one check, no longer does. What stays is a lower tier for the whole run: an
operator who decides that writes it without changing the phase, and the hook reports
it as `RECLASSIFIED` (audit event `tier_reclassified`). It cannot see who decided.

**Every write of the state ends in one of four ways:**

| End | What you see |
|---|---|
| Saved | The phase is on record; no message about it. |
| Not on record | The hook says so and puts the empty file `.conductor-phase-not-saved` beside the state file. |
| Blocked | The message says why. The record stays as it was. |
| Not checked | The hook says so: a state that nothing can read, or without a phase number. The record stays as it was. |

**Phase numbers** go from 0 to 8 (8 is what follows phase 7), with sub-steps such as 3.5. Any other number is blocked at
every tier, and so is one longer than 16 characters. The exceptions are `-0` and a number written as text with a sign or
an exponent, such as `"-1"` or `"1e1"`: that write passes, and the hook says GATES NOT ENFORCED.

**Which writes are checked:** those of `conductor-state.json` and `workflow-state.json`, also under another spelling on a
disk that ignores case, through a symbolic link, and through a second name of the same file in the same folder. A file that
only has a similar name is left alone. When the state file is a link to a file in another folder, a write made directly to
that other file is not checked, and the hook says nothing.

"Not on record" happens when the folder or the file cannot be written, the disk is full, a
linked folder is away, or the state file changed to another phase, tier, domain or run while
it was checked. An older, higher phase must not count after that, so while
`.conductor-phase-not-saved` is there no record counts, nor does the design gate use it. The next
successful save removes it. It is no uncommitted work for the hook, and it does not belong in
a commit. Other changes of the file during the check, for example by the audit emitter or a
formatter, do not matter.

When `.conductor-phase-not-saved` cannot be put there, the hook deletes the record instead.
When that is not possible either, the write is blocked, and the block says to delete the
record as part of the repair: a record that is kept there counts again. Repair the folder
first: until then no write of the state gets a run past a missing gate.

**A state that `jq` cannot read.** The hook reads the state with `jq`. When `jq` refuses a
file that names a run and other tools can read it, the write is blocked. Usual causes are half
of a surrogate pair (a cut emoji, `"\ud83d"`) and a very deep nesting: write the state without
it. A half-written or broken file, which nothing can read, is not blocked. The hook says that
the gates were not checked, and the next readable write is judged from the phase on record.

`SESSION_DIR` has no effect on the record: there is one per project.

**What this does not stop:** a run in phase 6 whose record folder is deleted and whose
state is then written once in phase 5 passes over `post_deployment`. And a run of a
higher tier whose record is deleted, or replaced by another run's, and whose state is
then written once in phase 1 as MINOR goes on without its phase gates. That
is the same step as for a real MINOR run, and with no earlier tier on record it is
not reported as `RECLASSIFIED`. You can notice it afterwards:

- The hook prints `ADVISORY` with every unchecked gate when such a run changes phase.
- When the state file is committed, `git log -p -G'"tier"' -- conductor-state.json`
  shows each commit that changed the tier.

In a project with `.conductor/checks.json` or `.conductor/design.json` the code gates
and the design gate still hold: they keep the higher tier they saw, in
`.conductor/runs/gate-status.json`, as long as that file is there.

Update `conductor-dev` together with the kernel. An older copy of it runs the same hook
without these rules and with a record of its own, `.conductor-cache/conductor_last_phase`.
The kernel's hook does not judge by that file, so the older copy opens nothing in the
kernel. What stays:

- The older copy judges by its own rules and may print messages that do not fit, for
  example a `COLD START`, or block a write that the kernel lets pass. For a write to
  pass, both have to let it.
- Without the kernel's hook, the older copy alone gives none of these guarantees.
- Before the kernel's first save in a project, the older record is read for two things: a
  phase 6 in it adds the gate `post_deployment`, and a whole record of Phase 3 or later is
  the design gate's sign of a run that started before that gate (`docs/DESIGN-GATE.md`).

Limits:

- The hook does not run for state files written through `Bash`. A hard link to the state file from another folder is not
  recognised.
- A write whose hook input neither `jq` nor Python can read is blocked when that input names the state file itself. When
  it names a link to the state file, the write passes and the hook says nothing.
- Without `jq`, gate enforcement is disabled with a warning. Without Python, a state that `jq` cannot read is reported
  and not blocked.
- Claude Code stops the hook after 60 seconds. Then nothing is judged, saved or said. Audit events are sent after the
  save, and a block waits at most 5 seconds for them, so a slow sink does not cause this; a very busy machine can. Write
  the state again. With a slow sink the messages of a write that passed can get lost; its record or
  `.conductor-phase-not-saved` is there all the same.
- When something other than the hook puts an older record back (a backup, a volume mounted over `.conductor-cache`), it
  counts if it names the run.
- A `workflow_id` that is added or changed during a run makes it another run for the record. The next write is then judged
  from phase 1: a run whose gates are in the state goes on, a MINOR or TRIVIAL one is blocked once and writes its state once
  in phase 1. Set the field at the start.
- Two copies of this version side by side with different gate tables: each judges the same write by its own table. Measured
  with a gate that only the second copy has, and that is missing. Without an audit sink the second copy blocks. With one,
  when the copies run one after the other, the second passes and **its extra gate is not asked**: the first copy's audit
  result has changed the state file, so the second takes the phase as saved by an earlier write. Started together, it blocked
  in 5 of 5 tries. The same can happen when `shasum` or `stat` fails. With equal tables nothing is lost.
- The hook reads its input in one piece. 10 MB took well under a second with `cat`, and about 4 seconds when `cat` fails.
- When `git` fails, the hook says `NOT CHECKED whether everything is committed` and goes on.

---

## The audit trail (RC-5 / F-03)

`governance-plugin` is an **optional** dependency of the kernel. Its source is at
[`BulletproofSoftwareAI/bulletproof-governance-plugin`](https://github.com/BulletproofSoftwareAI/bulletproof-governance-plugin),
a public repository. Leaving it out does not block using the kernel.

- **Location**: resolved by `scripts/lib/paths.sh` (`kernel_audit_db_path`; mirrored
  in `scripts/code-mode-audit-mcp.py` and used by the `critic` agent), in this order.
  `<config>` is `$CLAUDE_CONFIG_DIR`, else `~/.claude`.
  1. `$AUDIT_DB_OVERRIDE` — explicit path, if set.
  2. `$GOVERNANCE_AUDIT_DB` — governance-plugin's own override, if set.
  3. `$GOVERNANCE_DATA_DIR/audit.db` — if `GOVERNANCE_DATA_DIR` is set.
  4. `$GOVERNANCE_PLUGIN_ROOT/state/audit.db` — legacy layout; only if that file exists.
  5. `<config>/plugins/data/governance-*/audit.db` — the first that exists
     (governance-plugin's marketplace-install data directory).
  6. `<config>/governance/audit.db` — governance-plugin's non-marketplace default.
  When none exists, the resolver returns step 6's path; callers test for existence.
  - If governance-plugin is not installed, none of these paths exist.
    All seven event-emitting stream-mode scripts (`lib/stream/`) then append to a
    local JSONL fallback file instead (also when the database exists but the
    `INSERT` fails: no `audit_events` table, a read-only file, a lock held past
    2 s; the error is printed on stderr; see
    `kernel_audit_fallback_path`, default `<kernel root>/.audit-fallback.jsonl`,
    overridable via `$CONDUCTOR_AUDIT_FALLBACK`). This is a supported
    configuration, not an error. Workflow-mode emission by the
    `post-state-write.sh` hook does NOT use this fallback: it is opt-in via
    `audit_sink` (default OFF). The state file switches it on and picks event
    types; the destination comes only from the operator-owned file named by
    `CONDUCTOR_AUDIT_SUBSTRATE_CONFIG` (below).
- **How the kernel writes**: the stream scripts insert rows with plain `sqlite3`
  `INSERT`s. There is no token, signature or HMAC; any local process that can write
  the file can add rows. Before each write the database and its side files (`-wal`,
  `-shm`, `-journal`) are closed to group and others. If that fails, the event goes
  to the JSONL fallback. A reader that runs as another user loses access: run it as
  the owner. Integrity is governance-plugin's and the operator's concern.
- `kernel.audit_emit`, HMAC-token gated writes, per-row Ed25519 signatures and the
  `kernel.audit_verify` integrity checker are specified but **not implemented**
  (see [`../SECURITY.md §17.6`](../SECURITY.md)).

Verify the trail:

```bash
bash scripts/verify-audit-emission.sh
# Confirms audit.db exists at the resolved path and is mode 0600 (exit 0),
# or reports a genuine misconfiguration (exit 1 / advisory exit 3).
# Exit 77 = SKIP: no audit database at the resolved path. Without
# governance-plugin this is a PASS-equivalent, supported configuration; with it,
# set GOVERNANCE_AUDIT_DB or AUDIT_DB_OVERRIDE to its audit.db.
```

---

## Environment variables

All external paths are resolved by `scripts/lib/paths.sh`; nothing in the kernel
assumes a particular checkout layout (e.g. `~/Code/...`). The table below is the
complete set of environment variables an operator can set.

| Variable | Purpose | Default when unset |
|---|---|---|
| `AUDIT_DB_OVERRIDE` | Explicit path to the governance-plugin audit database. Takes priority over every other source. | Not set — falls through the resolution order above. |
| `GOVERNANCE_AUDIT_DB` | governance-plugin's own audit-DB override; honoured by the kernel too. | Not set — falls through. |
| `GOVERNANCE_DATA_DIR` | governance-plugin's data-directory override; the kernel reads `$GOVERNANCE_DATA_DIR/audit.db`. | Not set — falls through. |
| `GOVERNANCE_PLUGIN_ROOT` | Legacy: root of a governance-plugin checkout; `$GOVERNANCE_PLUGIN_ROOT/state/audit.db` is used only if that file exists. | Not set — falls through to `<config>/plugins/data/governance-*/audit.db`, then `<config>/governance/audit.db`. |
| `CONDUCTOR_STATE_DIR` | Where the kernel keeps data it owns (the `verify-cross-plugin-dispatch.sh` scaffold and the fallback skill-index path), overriding the whole state directory at once. The audit fallback file is NOT here (see `CONDUCTOR_AUDIT_FALLBACK`). | `${XDG_STATE_HOME:-~/.local/state}/conductor-kernel` |
| `CONDUCTOR_AUDIT_FALLBACK` | Path to the local JSONL file the stream-mode scripts append audit events to when no governance-plugin audit DB is found or its `INSERT` fails. | `<kernel root>/.audit-fallback.jsonl` (inside the plugin install directory) |
| `QDRANT_URL` | REST endpoint for Qdrant, used by memory and stream-state primitives. | `http://localhost:6333` (Qdrant's documented default port; use a different value only if you remapped the host port) |
| `CONDUCTOR_SKILL_DIRS` | Colon-separated list of additional directories to scan when building the skill index — how a sibling domain plugin's skills get indexed. | Not set — only `~/.claude/skills`, the kernel's own `skills/`, and discovered marketplace/local plugin dirs are scanned. |
| `CONDUCTOR_SKILL_INDEX` | Output path for the generated skill index. | `~/.claude/skill-index.json` (or `--output` if passed to `build-skill-index.sh`) |
| `CONDUCTOR_AUDIT_EMITTER` | Path to the audit emitter (`hooks/scripts/lib/audit_emitter.py`) for `scripts/code-mode-audit-mcp.py`. | Not set. Set or unset, the code-mode audit tool `conductor_audit_emit` currently **always fails closed** with `audit_emit_unavailable`: the shipped emitter has neither the `emit_event_to_audit_db` function nor the `--emit-direct` mode it calls. |
| `CONDUCTOR_DOC_SYNC_HOOK` | Path to an executable invoked with a generated document's path, used by the `compliance-overview` agent to publish docs to an operator-chosen destination (e.g. a personal notes tool). | Not set (default) — no sync is attempted; this is expected behavior, not a warning. |
| `CONDUCTOR_NOTIFY_HOOK` | Path to an executable invoked with a message string, used by the `retrospective` agent to notify the operator out-of-band (e.g. a chat bot script). | Not set (default) — no notification is attempted; this is expected behavior, not a warning. |
| `TEST_PLUGIN_DIR` | Where `scripts/verify-cross-plugin-dispatch.sh` scaffolds its throwaway test plugin. | `$(kernel_state_dir)/kernel-dispatch-test` |
| `XDG_STATE_HOME` | Standard XDG base-directory variable; used only as the parent of the kernel's own state dir. | `~/.local/state` |
| `CONDUCTOR_KERNEL_ROOT` | Directory of the installed kernel. `scripts/gemini-validate.sh` (the `gemini-validator` agent) takes `agy-print.sh`, `claude-validate.py` and `review-budget.py` from it when it is set; the maintainer instruments (`check-gate-contract.sh`, `tests/test-audit-emitter-parity.py`) use it as the `kernel` root override. | Not set: the script uses the kernel it is part of. The agents call the helpers of the kernel they were loaded from (Claude Code fills in `${CLAUDE_PLUGIN_ROOT}`). If the reviewer's helper is not found the validator reports `VERDICT: ERROR` (never a silent pass). |
| `CLAUDE_CONFIG_DIR` | Claude Code's own config directory; used to locate the governance audit DB (`<config>` in the resolution order). The maintainer instruments do not use it: `check-copies.sh` reads the install registry from the manifest's fixed `~/.claude/plugins/installed_plugins.json`, and `build-skill-index.sh` scans `~/.claude/skills` and `~/.claude/plugins/local`. | `~/.claude` |
| `CONDUCTOR_AUDIT_SUBSTRATE_CONFIG` | Absolute path of the operator-owned JSON file that names the interpreter and working directory for the `substrate` audit transport (`{"substrate_python": "/abs/.venv/bin/python", "substrate_cwd": "/abs/dir"}`). The file, interpreter and cwd must be outside the project and `/tmp`, owned by you or root, and not group/world-writable. `conductor-state.json` is never consulted for these values. The same file's `audit_sink` object is the ONLY place the destination of the `file`, `http` and `syslog-*` transports is read from: `{"audit_sink": {"enabled": true, "transport": "file", "syslog_target": "/abs/path/audit.jsonl"}}` (also `syslog_facility`, `syslog_app_name`, `auth`, `events_to_emit`). A sink sends only when both this file and the state file set `enabled: true`. `"trust_state_sink": true` restores the pre-fix behaviour (state file decides the destination) and is unsafe outside migration and tests. | `~/.config/conductor-kernel/audit-substrate.json`. If it is absent, a `substrate` sink records `last_error` and executes nothing. |
| `CONDUCTOR_VALIDATOR` | Who does the independent validation of the `gemini-validator` agent (`scripts/gemini-validate.sh`): `agy` (Google's Gemini) or `claude` (a separate Claude process with the existing subscription sign-in; same model family as the builder, and reported as such). Set it to `claude` when `agy` is installed but does not work, or when nothing may go to Google. Any other value is `VERDICT: ERROR`. | Not set: `agy` if it is installed (`AGY_BIN`, `PATH` or `~/.local/bin/agy`), else `claude`. An installed `agy` that fails is an ERROR; nothing changes over by itself. |
| `CONDUCTOR_REVIEW_MAX_ROUNDS` | Review rounds per review gate (critic, CISO, QA review, Gemini re-validation of one gate) in every phase, 1-20. Read by `scripts/review-budget.py`; when a gate reaches it with blocking findings left, the findings become open items in the final report and the phase continues, or the run stops if one is CRITICAL (any category) or security-critical (`stop_severities` and `security_stop_severities` in the same section). Either way the loop is escalated to the operator (`review_budget.escalations`); only an operator answer (`review-budget.py answer --decision authorize_extra_round`, with the operator's words) gives a carried-forward gate one more round, at most `review_budget.max_authorized_extra_rounds` (default 1) per gate, never in an unattended run. An unattended run in the domain `dev` gets one repair round per gate before Phase 3 instead, and a security finding that stays open then blocks the release, not the run ([`UNATTENDED.md`](UNATTENDED.md)). Overrides the file's per-phase values. | `review_budget.max_review_rounds` in `lib/budget-defaults.yaml`: 2 (3 in phases 3, 3.5 and 4). |
| `CONDUCTOR_REVIEW_MAX_ROUNDS_P<phase>` | The same cap for one phase; a `.` in the phase becomes `_` (`CONDUCTOR_REVIEW_MAX_ROUNDS_P3`, `CONDUCTOR_REVIEW_MAX_ROUNDS_P2_5`). Wins over the global variable. | `review_budget.max_review_rounds_by_phase` in `lib/budget-defaults.yaml`. |
| `CONDUCTOR_REVIEW_BACKLOG_SEVERITIES` | Severities whose review findings go to the review backlog instead of back to the producing agent: a comma list from `MEDIUM`, `LOW`, `INFO`, or `none` (every finding re-dispatches, the behaviour before 0.2.16). At spec alignment a backlogged MEDIUM keeps Phase 3 closed until the reviewer confirms it fixed. Read by `scripts/review-budget.py`; a backlog finding costs no re-dispatch and is fixed in one batch before the Phase-4 exit (the orchestrator step is in `lib/dispatcher-core.md` §2.5), which waits until `review-budget.py backlog check` is CLEAR. `CRITICAL` and `HIGH` are refused, and a stop-level finding is never backlogged. An empty value means `none`. MEDIUM security findings are backlogged unless `security_stop_severities` lists MEDIUM. | `review_budget.backlog_severities` in `lib/budget-defaults.yaml`: MEDIUM, LOW, INFO. |
| `CONDUCTOR_VALIDATION_BUDGET_SECONDS` | Wall-clock budget of one external validation, 1-3600 s. `scripts/review-budget.py run` kills the validator there (whole process group) and records a cap hit; `scripts/claude-validate.py` uses it as its time limit; `scripts/agy-print.sh` uses it as its outer kill (budget) and agy print timeout (budget - 10 s), with its own watchdog when `timeout`/`gtimeout` is missing. Inside `agy-print.sh` an explicit `AGY_OUTER_TIMEOUT` can only shorten the outer kill (0, a negative or non-numeric value, or one above the budget is replaced by the budget, with a stderr note); an explicit `AGY_PRINT_TIMEOUT` still wins. | `review_budget.validation_budget_seconds`: 300. |
| `CONDUCTOR_DEV_ROOT`, `CONDUCTOR_BP_KERNEL_ROOT`, `CONDUCTOR_BP_DEV_ROOT`, `CONDUCTOR_CLUE_SOC_ROOT` | Maintainer-only: override a checkout root declared in `scripts/copies-manifest.json` for the cross-repo consistency instruments (`check-gate-contract.sh`, `tests/test-audit-emitter-parity.py`). `check-copies.sh` reads only the manifest (or `--manifest <path>`). | The manifest's `~/`-relative `.roots` values. An unresolved root is a visible SKIP; under `STRICT=1` it is a FAIL only when the root is required (below). |
| `CONDUCTOR_REQUIRED_ROOTS` | Maintainer-only, `check-gate-contract.sh`: space- or comma-separated copies-manifest root names this run requires. An absent required root FAILS under `STRICT=1`; every other declared root is optional, and when absent its assertions are skipped with a `::notice::` that does not fail the run. Repos are identified by their `plugin.json` name, never by directory name, so a checkout at `.kernel-pinned` still counts as conductor-kernel. | The roots set through `CONDUCTOR_<NAME>_ROOT`, plus the root that is the current checkout. |
| `STRICT` | `1` turns every SKIP in the maintainer instruments into a FAIL, except a skip caused only by an absent optional root (`check-gate-contract.sh`). | `0` |

A missing or failing optional hook (`CONDUCTOR_DOC_SYNC_HOOK`, `CONDUCTOR_NOTIFY_HOOK`) never blocks the primary work of the agent that consults it — each degrades to a no-op with a one-line log message. `CONDUCTOR_AUDIT_EMITTER` is different: the code-mode audit tool fails closed (above).

---

## Data egress — what leaves the machine

| Path | Egress | Control |
|---|---|---|
| Stream-mode audit (`audit.db` / JSONL fallback) | **None** — local files. | The kernel takes all access of group and others off them when it writes. Exception: the target of a symbolic link keeps its mode. A database behind a link is written only when it is closed already, otherwise the event goes to the fallback; a fallback file that is a link still takes the event. The operator verifies the modes post-deploy. |
| Workflow-mode `audit_sink` | **Yes, when enabled** with a network transport (`syslog-udp` default, `syslog-tcp`, `syslog-tls`, `http`/`https`). | Off by default. Prefer `syslog-tls` or `https` with `auth.hmac_secret_env`; UDP/TCP syslog is cleartext. |
| `gemini-validator`, `research`, `pentest-coordinator` (via `agy`) | **Yes** — content goes to Google's Gemini service. | No classification check exists. Do not dispatch these agents on content you may not send to Google. `gemini-validator` sends nothing to Google where `agy` is not installed or with `CONDUCTOR_VALIDATOR=claude`. |
| Memory (`mcp__claude-memory__*` / `mcp__bulletproof-memory__*` tools) | Depends on the external memory server's configuration. | Operator-controlled. |
| Stream-mode state (Qdrant) | Per `QDRANT_URL` (default `http://localhost:6333`). | Operator-controlled. |
| Stream-mode n8n calls | Per the operator's own n8n instance (`N8N_URL`, default `http://localhost:5679`). | Operator-controlled; kernel introduces no hosted n8n. |

The Gemini-calling agents are the largest egress surface. Treat dispatching them on
regulated data as requiring a data-processing agreement with Google.

---

## Operator deployment preconditions

The kernel surfaces failures clearly but cannot fix operator misconfiguration.
Before deploying (especially in regulated environments), work through the
hardening checklist in [`../SECURITY.md §17.5`](../SECURITY.md). The load-bearing
items:

1. **Audit file permissions** — verify the resolved `audit.db` (and the JSONL
   fallback file) is `0600`; `bash scripts/verify-audit-emission.sh` checks the DB
   and its side files. The kernel closes them only when a stream script writes.
2. **n8n credentials** live in the `n8n-mcp` MCP server config, never in kernel
   config. Scope the n8n API token to `create_workflow`, `trigger_webhook`,
   `list_executions`, `get_workflow_details` (RC-9). The kernel never stores, logs,
   or accepts inline n8n credentials; `stream-init.sh` strips inline credential
   fields and reports `stream.inline_credential_rejected`. The stream scripts do
   read `N8N_API_KEY` from the environment, when set, for a direct n8n fallback;
   scope that key the same way.
3. **Subscription secrets** — `secret_ref` supports `env://VAR` and `file:///path`
   only; `vault://` always fails and anything else (including an inline value) is
   rejected.
4. **Stream authentication** — use `hmac` or `shared_secret`; `oauth_jwt` and
   `mtls` always fail, and `kind: "none"` needs explicit acknowledgment (RC-4).
5. **Gate hook limits** — the phase-gate hook covers only Claude Code `Write`/`Edit`
   writes of the state file; protect state files from other writers yourself.

The redactor hook, `recovery_override_mode` and `state_init` path validation that
earlier versions of this list mentioned are not implemented
([`../SECURITY.md §17.6`](../SECURITY.md)).

---

## Verification scripts

| Script | Checks |
|---|---|
| `scripts/verify-agent-tools.sh` | Every agent under `agents/` declares a `tools:` list and none declares `allowed-tools:` (which Claude Code ignores for agents). It does not check the list contents. |
| `scripts/verify-audit-emission.sh` | `audit.db` present at the resolved path and mode `0600`; exits 77 (SKIP) if there is none, which is a PASS-equivalent when governance-plugin is not installed. |
| `scripts/verify-cross-plugin-dispatch.sh` | Scaffolds and validates a sibling test plugin, then exits 77 and prints the manual steps (inside Claude Code) that check it can dispatch `conductor-kernel:critic`. No `agent.dispatch` audit row is written by any kernel code. |
| `scripts/ci-dispatcher-diff.sh` | Drift detector — fails if a domain command's duplicated canonical prose (`BEGIN_CANONICAL`/`END_CANONICAL`) drifts from `lib/dispatcher-core.md` (RC-16 hash gate first, then block diff). A maintainer tool: the kernel's CI does not run it, and no pre-commit hook ships. |

Additional scripts under `scripts/` support code-mode dispatch
(`code-mode-dispatch.sh`, `code-mode-audit-mcp.py`, which needs the `mcp` Python
package and whose audit tool currently always fails closed), the change-log attribution
system (`change-log-query.sh`), and skill mining/promotion
(`skill-promote.sh`, `skill-promote-patch.sh`, `skill-publish.sh`,
`build-skill-index.sh`). These are consumed by the agents (notably `critic` and
`retrospective`) and by domain workflows; they are not entry points an operator
runs directly in normal operation.

---

## State schemas

| Schema | Version | Required fields |
|---|---|---|
| [`workflow-state.schema.json`](../schemas/workflow-state.schema.json) | 3.0 | None enforced — see note below. `schema_version` accepts `1.0`–`3.0` for backward compatibility. |
| [`stream-state.schema.json`](../schemas/stream-state.schema.json) | 3.0 | `schema_version`, `domain`, `stream_id`, `subscriptions` (each subscription requires `source`, `kind`, `authentication`). |

**Workflow-state required-field note**: the required list is intentionally empty. A
survey of 29 live state files found 14 missing one or more of the originally
"required" fields at any given time (completed workflows without a `task_queue`,
early-phase workflows without a `current_step`, recovery-session files without a
`project_name`). The schema documents the structure of declared fields when
present; it does not enforce phase-dependent presence. Domain-specific structure
belongs under `domain_extensions`.

The workflow-state schema's top level is `additionalProperties: true`, and the hook's
schema check is warn-only. The stream-state schema is stricter
(`additionalProperties: false` at the top level and inside subscriptions), so
`stream-state-mutate.sh` rejects a mutation that produces a polluted stream-state
document (`KER-SS-002`).

---

## CI

[`../.github/workflows/ci.yml`](../.github/workflows/ci.yml) runs on push and PR to
`main`: a `changes` job that lets a pull request touching only `docs/` or `media/` skip most
checks, and three check jobs: `shellcheck` (error severity, warn-only, over all `*.sh` files),
`gate-contract` (the gate-enforcement behavioural suite plus
`scripts/check-gate-contract.sh`), and `kernel-tests` (version sync, `agy-print`,
skill-promote headings, audit-emitter substrate trust, parity and retry,
`verify-agent-tools.sh`, the CI-layout gate-contract check, the hook/script
injection tests, the stream-mode tests, the audit-DB path test, and the review-budget,
recorded-run, unattended ask-point and efficiency tests, among others; the workflow file
is the full list).
`scripts/ci-dispatcher-diff.sh` is not run by CI. The `actions/checkout` action is
pinned to a commit SHA. The workflow has `permissions: contents: read` (the `changes` job also reads pull requests) and
interpolates no untrusted `github.event.*` input into `run:` steps.

---

## Spec alignment: what opens Phase 3

`spec_alignment.verdict` counts as ALIGNED only when the last recorded Phase 2 round of the gate `spec_alignment`
(`review-budget.py round --gate spec_alignment --verdict ...`) is by the critic and says ALIGNED. A MEDIUM or
higher finding is DRIFT. STANDARD, MAJOR and CRITICAL block; MINOR and TRIVIAL warn.

- **Limit:** the conductor records the round. It shows that a review was recorded, not who wrote it.
- **After an upgrade:** a run that is already past Phase 2 goes on. A run still in Phase 2 without such a round is
  refused at the exit, and the message says to have the critic review the current architecture and record its answer.
  A round that an older version recorded does not count: it does not say what the reviewer answered.
- **Update conductor-dev too:** 1.13.0 and earlier do not record the verdict. With them, every STANDARD, MAJOR or
  CRITICAL run stops at this exit until the review is recorded as the message says. 1.13.1 and later record it.

## Upgrades & versioning

The kernel follows semver per [`../API.md §11`](../API.md). While `0.y.z`, breaking
changes are allowed in minor bumps but discouraged; once `1.0.0` ships, strict
semver applies to the `stability.v0.1.0.stable` surface in
[`../plugin.json`](../plugin.json); the names under `specified` there are prose
contracts with no implementation. Reserved namespaces
(`memory_recall_cross_domain`, `audit_verify`, `local_validate`) and experimental
stream-mode primitives may gain implementations additively without a major bump.

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
