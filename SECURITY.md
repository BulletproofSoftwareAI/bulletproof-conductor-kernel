# Security Policy — conductor-kernel

This document is the canonical security policy and threat model summary for `conductor-kernel`. Its structure is prescribed by `API.md §17` (RC-14 / F-21). Six sections follow in order.

It describes **what the shipped code does**. Controls that the design specifies but no shipped code implements are listed separately in §17.6, in the table **"Specified, not implemented"**. Do not rely on anything in that table.

---

## 17.1 Threat Model Summary

`conductor-kernel` is a Claude Code plugin. It ships Markdown agent and skill definitions, JSON Schema state contracts, `SessionStart`, `PreToolUse` and `PostToolUse` hooks, the stream-mode shell scripts under `lib/stream/`, an opt-in workflow-mode audit emitter (`hooks/scripts/lib/audit_emitter.py`), and maintainer/verification scripts under `scripts/`. Domain plugins (for example `conductor-dev`) dispatch the kernel's agents with Claude Code's own Task tool; the kernel does not mediate dispatch, memory recall or validation. The `kernel.*` workflow and shared "primitives" named in `API.md §4` and `§6` are prose contracts that the orchestrating model follows (`lib/dispatcher-core.md`); they have no executable implementation.

The threat model was developed using **STRIDE**, **OWASP LLM Top 10 (2025)**, **MITRE ATLAS**, **SLSA v1.0**, and **NIST SSDF (SP 800-218 v1.1)**, evaluating the public API surface for identity, dispatch, gate-enforcement, and audit risks.

### Controls that ship

- **Phase-gate hook.** `hooks/scripts/post-state-write.sh` runs after every `Write`/`Edit` of a workflow state file. At the STANDARD, MAJOR and CRITICAL tiers, a phase transition whose required gates are not satisfied (per `schemas/gate-contract.json`), or that is attempted with uncommitted changes in the state directory, is reported as a block: the hook prints `{"decision":"block","reason":…}` on stdout and the reason on stderr and exits 2. It is a PostToolUse hook, so the write has **already landed**; the hook reports the block to Claude and keeps its phase cache at the previous phase, so every later state write re-blocks until the gates pass. MINOR and TRIVIAL tiers get advisory warnings only. Schema validation in the same hook is warn-only.
- **Code-gate hook.** `hooks/scripts/code-gate-runs.sh` runs before and after a `Write`, `Edit` or `MultiEdit` of a state file. In a project that declares `.conductor/checks.json`, at the STANDARD, MAJOR and CRITICAL tiers, it refuses a code gate (`gates.yaml`) set to pass without a recorded passing run of the declared checks on the current code. A project that declares no checks gets a message only. What it does not close is listed in `docs/RECORDED-RUNS.md`.
- **Stream event authentication (F-10).** `subscriptions[].authentication` is REQUIRED in `stream-state.schema.json`. `lib/stream/stream-handle-event.sh` verifies authentication BEFORE schema validation and dispatches nothing on failure (`KER-SE-004`, audited as `stream.event_auth_failure`). The subscription is the one in the stream's stored state (`stream-state-get.sh`) whose `source` matches the event; a subscription supplied by the caller is ignored, a stream with no stored state is rejected (`KER-SE-001`), and an event with no matching subscription or unreadable state is rejected (`KER-SE-004`). The `hmac` (hmac-sha256) and `shared_secret` kinds verify; `kind: "none"` is accepted only when the stored subscription has `audit_warning_acknowledged: true` (`stream-init.sh` refuses it otherwise, `KER-SI-005`); `oauth_jwt` and `mtls` always fail.
- **Stream budget presence (RC-7).** `lib/stream/stream-init.sh` refuses a stream with no budget (`KER-SI-006`). Nothing enforces the budget's limits afterwards.
- **Inline n8n credential stripping (RC-9).** `stream-init.sh` strips credential-like fields (`n8n_api_token`, `api_key`, `password`, `secret`, `token`) from its config and reports `stream.inline_credential_rejected`.
- **Gemini validator fails closed.** The `gemini-validator` agent reaches Gemini only through `scripts/agy-print.sh` (the `agy` CLI). If the reviewer or the kernel cannot be found, or the call fails, the verdict is `VERDICT: ERROR`, never a silent pass.
- **The Claude reviewer has no tools.** Where `agy` is not installed, `scripts/claude-validate.py` starts `claude -p` without tools, a saved session or the user's own settings, plugins, hooks and memory, in an empty folder. Settings that an administrator manages for the computer still apply: their hooks run, receive the review's prompt and can add text to it. The material goes in as data between marker lines with a random name, the answer must fit a schema, and what it writes cannot start a line of its own in the output. It accepts only a Claude subscription sign-in. An API key or a switch to another provider in the environment is left unused; one that Claude Code reports from its settings or its stored sign-in is refused. A gateway address or a token in administrator-managed settings is not detected. Text in the material can still try to sway a model's judgement: the same model family as the builder is a weaker second opinion than another vendor's model, and every report names it.
- **Audit destination trust.** Where audit events go is decided only by an operator-owned config file outside the project (`CONDUCTOR_AUDIT_SUBSTRATE_CONFIG`, default `~/.config/conductor-kernel/audit-substrate.json`; see `docs/ADMINISTRATOR.md`). The file must be absolute, outside the project and `/tmp`, owned by you or root, and not group/world-writable. From its `audit_sink` object the emitter takes `transport`, `syslog_target`, `syslog_facility`, `syslog_app_name` and `auth`; the same keys in the state file are ignored, because any agent that can write the state file could otherwise point the audit trail at a file or host of its choosing. The sink sends only when BOTH the trusted file and the state file say `enabled: true`; `events_to_emit` is the union of the two lists, so the state file can add event types but cannot remove one the operator listed. The `substrate` transport takes its interpreter and working directory from the same file. A state file that still carries a destination gets a one-time notice (stderr, shown by the hook, and `audit_sink.last_error`) naming the file to move it to, and sends nothing until then. `"trust_state_sink": true` in the trusted file restores the old behaviour (state file decides everything); it exists for migration and for the test suite and removes this control (`tests/test-audit-sink-trust.py`).
- **Sub-phase exits are gated.** A transition out of a fractional phase that crosses an integer boundary (`3.5 -> 4`) enforces the exit gates of every integer phase it leaves, exactly as `3 -> 4` does. A move between sub-steps of one phase (`3.5 -> 3.7`) enforces nothing (`tests/test-gate-contract.py`, S6).
- **Skill promotion needs a terminal.** `scripts/skill-promote.sh` and `scripts/skill-promote-patch.sh` read APPROVE/REJECT only from an interactive terminal on stdin. The `SKILL_PROMOTE_NONINTERACTIVE_DECISION` / `SKILL_PATCH_NONINTERACTIVE_DECISION` variables can only CANCEL; they can no longer approve or reject, and piped input is refused. An agent's Bash tool has no terminal on stdin, so an agent cannot approve its own proposal by setting a variable or piping text. This is not a boundary against a process that allocates a pseudo-terminal (`script`, `expect`); pair it with a permission rule that prompts for those scripts.
- **Skill publish output directory.** `scripts/skill-publish.sh --output DIR` refuses `/`, the home directory, any ancestor of the home or skill directory, a symlink, a non-directory, and any non-empty directory that does not hold a `manifest.json` written by this script (`tests/test-skill-publish-output.sh`).
- **Code-mode program rendering.** `scripts/code-mode-dispatch.sh` refuses a task whose `steps[].tool` is not an identifier (`^[A-Za-z_][A-Za-z0-9_]*$`) that is also in `--tool-surface` (exit 2). Trajectory id, agent name, step arguments and schema keys are emitted as JSON string/object literals; intent text has line breaks removed and `*/` broken so it cannot leave the ACTIVE CONSTRAINTS comment; `envelope_hash` must be `sha256:` plus 64 hex characters (exit 3); placeholders are substituted in one pass (`tests/test-code-mode-dispatch.py`).
- **No shell value becomes Python source.** Hook and script values are passed to Python through argv/env (`tests/test-hook-injection.sh`, `tests/test-script-injection.py`).
- **Agent tool lists.** Every agent declares a `tools:` list, the frontmatter key Claude Code enforces for subagents (`scripts/verify-agent-tools.sh`). The lists are broad (several include `Write`, `Edit` and `Bash`; `analyze-codebase` and `recovery-engine` include `Task`); see `docs/ADMINISTRATOR.md`.

### Critical findings

Four CRITICAL findings drove the API design. Only F-10 is implemented:

- **F-10 — Unauthenticated stream event ingestion.** Implemented as described above.
- **F-02 — Indirect prompt injection on agent dispatch** (envelope form `dispatch_agent_v2`), **F-05 — Cross-domain memory leakage** (mandatory domain filter, `KER-MR-005`), and **F-07 — HUMAN_GATE bypass** (`gates_evaluate_and_enforce`, `KER-GE-002`): the mitigations are specified in `API.md §4`/`§6` but **not implemented** — see §17.6. The kernel ships no human-approval gate; that is a domain-plugin / governance-plugin concern.

### High and medium findings

Eight HIGH and seven MEDIUM findings produced further specified controls (per-trace dispatch budgets, HMAC-token gated audit writes, the audit redactor hook, data classification on Gemini validation, recovery override scoping, `state_init` path validation, workflow-state `additionalProperties: false`). Except where §17.6 says otherwise, these are **not implemented**. The `prompt_ref`/`response_ref` audit form exists only as fields in `schemas/events/audit-event.schema.json`.

### Residual risks

The residual risks and every unimplemented control are enumerated in `§17.6 Known Limitations`. `plugin.json` lists the names `kernel.memory_recall_cross_domain`, `kernel.audit_verify` and `kernel.local_validate` as reserved; nothing implements them.

---

## 17.2 Coordinated Disclosure

```
Report security issues privately via: GitHub private vulnerability reporting
                                      https://github.com/BulletproofSoftwareAI/bulletproof-conductor-kernel/security/advisories/new
GPG key fingerprint:                  6931 BF66 8102 203A 51A1  48C7 FB57 C3EF 125A 0BCE
GPG long key id:                      FB57C3EF125A0BCE
GPG key (armored public block):       docs/security-pgp-public-key.asc
Key algorithm / expiry:               ed25519 (cert+sign) / cv25519 (encrypt) — expires 2028-05-13
Auto-acknowledgment SLA:              24 hours
Triage SLA:                           14 days (severity classification + remediation plan)
Public disclosure SLA:                90 days (responsible-disclosure window; mutual agreement may extend)
Safe-harbor language:                 Researchers who follow this policy receive a non-prosecution commitment for good-faith research that does not exfiltrate user data, degrade availability, or violate the privacy of third parties.
Hall of fame:                         not maintained — researchers credited inline in the public advisory issued for each fix
```

GitHub private vulnerability reporting must be enabled and the GPG key published before a public release tag is cut (per the Phase 8 OSS-release pre-flight in `API.md §12.3`).

Do **not** open a public GitHub issue or pull request for a vulnerability. Use the GitHub private vulnerability reporting link above; we will coordinate a private fix and a public advisory after a fix is available.

---

## 17.3 Supported Versions

| Version    | Support status                | Until           |
|------------|-------------------------------|-----------------|
| 0.8.x      | Active (current: 0.8.0)       | 0.9.0 release   |
| < 0.8.0    | Not supported                 | n/a             |

This table is updated on every release. The current 0.8.x line receives security fixes as patch releases. The 0.7.x line ends with the conductor-dev release that accepts 0.8.0. The 0.6.x line ends with conductor-dev 1.13.0, which accepts 0.7.0. The 0.5.x line ended with conductor-dev 1.11.0, which accepts 0.6.0. The 0.4.x line ended with conductor-dev 1.9.0, which accepts 0.5.0. Earlier versions are unsupported.

---

## 17.4 Data Flow & Classifications

This section describes the known data flows that cross a trust boundary in `conductor-kernel`. It is kept by hand, except for the parts of the diagram that a test compares with the code (named there). An agent with the `Bash` tool can reach any host the machine can; such commands are not listed. Operators are responsible for verifying each flow matches their compliance posture before deployment.

- **Stream-mode audit: local.** The seven event-emitting stream scripts (`lib/stream/stream-{init,handle-event,pause,resume,health,spawn-workflow,state-mutate}.sh`) write each event through `kernel_audit_emit` (`scripts/lib/paths.sh`): a plain `INSERT` (Python `sqlite3`, bound parameters, up to 2 s wait on a lock) into the governance-plugin audit database at the path `kernel_audit_db_path` resolves. There is no token, signature or HMAC on these writes. Before each write the kernel takes all access of group and others off the database and its side files (`-wal`, `-shm`, `-journal`); when it cannot (another owner, a side file that is a link, an open database behind a symbolic link, whose target's mode is never changed), it does not write the database and the event takes the fallback below. The fallback file is made owner-only as well, but when that fails, or when it is a symbolic link, it keeps its mode and still takes the event. When the database is absent, or it exists but the `INSERT` fails (no `audit_events` table or a different schema, a read-only file, a lock held past the wait), the event is appended to the JSONL fallback file (`$CONDUCTOR_AUDIT_FALLBACK`, default `<kernel root>/.audit-fallback.jsonl`, inside the plugin install directory) and the database error is printed on stderr. When the fallback cannot be written either, the script prints `AUDIT EVENT LOST` on stderr and the emit returns non-zero (pause, resume, health, spawn-workflow and state-mutate then exit non-zero; init and handle-event keep their own exit code).
- **Workflow-mode audit: opt-in, may leave the machine.** `hooks/scripts/lib/audit_emitter.py` sends nothing unless `audit_sink.enabled` is true in the state file and, for every transport except `substrate`, in the operator's trusted config file, which alone names the destination (see "Audit destination trust" above). When enabled it sends over the configured transport: `syslog-udp` (the default when `transport` is omitted) and `syslog-tcp` (both cleartext), `syslog-tls`, `http`/`https` (an `X-Conductor-Signature` HMAC-SHA256 header is added only when `auth.hmac_secret_env` names a set variable), `file`, or `substrate` (runs an operator-supplied external CLI, `substrate_orchestrator.conduct_audit`, which is not shipped with the kernel). Network transports egress audit content to the configured target. Every event the emitter computes is queued in an outbox together with the prior-state snapshot it was derived from, so the snapshot never advances past events that are not saved. The outbox lives in `<state-dir>/.conductor-cache/audit-outbox.json`; when that cannot be written (a read-only cache, a non-file in the way, an unreadable outbox left in place), the queue and its snapshot go to `<state-dir>/.conductor-audit-outbox.json` instead. That fallback is on the same filesystem as the cache, so it does not help on a full disk. It is sent oldest first and stops at the first failed send; a record leaves it only once sent. So a failed event is sent on a later state write, in order and before newer events, even if the state has moved on in between (a gate that failed then passed still reports its `gate_block`). Delivery is at least once: each record carries a stable `event_id`, and delivered ids are remembered so a re-derived event is not sent again; the cases that can send one twice are listed below. Parallel emitters on one state file serialise on an exclusive lock (`audit-outbox.lock`, waited on for at most 3 s). After taking it, and before each outbox write, an emitter checks that the lock file is still the one it locked; if it was deleted or replaced, the emitter writes its queue to a spill file instead of over the outbox and stops sending. An emitter that times out keeps the state it read in a uniquely named spill file, which the next emitter diffs in order; when no spill file can be written either, it diffs from the snapshot on disk and sends at once, possibly ahead of older queued events, rather than drop them. Files are fsynced before the atomic rename and the directory after it, so a queue survives a killed process and, on filesystems that honour fsync, a power loss. Limits: when neither outbox location can be written, the queue and the state writes it came from go to a spill file (in the cache, else beside the state file), which is sent from and read like an outbox, and `audit_sink.last_error` starts with `AUDIT OUTBOX NOT SAVED`. When no spill file can be written either (a full disk defeats all three, since they share a filesystem), the events of that write exist only in memory: they are sent if the sink is up; otherwise they are not kept and the snapshot stays where it was. When the state directory itself is read-only, the state file cannot be rewritten either, so `last_error` is not updated at all: the emitter prints an `audit_emitter: ALERT:` line on stderr and the hook shows it to the operator as its `systemMessage` (`AUDIT EVENTS AT RISK: ...`), which is then the only record. An outbox, fallback or spill file that cannot be read (mode 000, another owner) is left in place, never written over or deleted, and read again on every write, so its events are sent once it becomes readable (after the events sent while it was unreadable: order across that period is not kept). Queued records from every home and spill file are merged by `event_id` and each is sent once; sent ids are remembered in the queue file's `delivered` list: the last 2,000, and every older one that a queue file still present (unreadable, or impossible to remove) held when it was last read, up to 20,000 more. Order depends neither on the clock nor on file identity (inode, size, mtime): each emitter that holds the lock takes the next value of a counter kept in the lock file before it reads the state file, every snapshot is saved with the counter of the write it came from, and the lock file names the home that holds the newest one. When that snapshot cannot be read, or a state write taken since it is missing while some queue file cannot be read, no events are derived: each state write is held, with its counter, in whichever home can be written, and the held writes are diffed in counter order once everything needed can be read. As tested, with the lock file intact and the `.conductor-cache` directory readable: no event is lost under any sequence of either outbox, `prior_state.json` or a spill file being unreadable or impossible to remove, for up to 100 distinct held state writes, with the clock stepped an hour back or forward between writes and with 8 emitters per write; and a record sent while a copy of it stays behind in such a file is not sent again after more than 2,000 further events. Duplicates are possible: a crash between a send and the outbox rewrite re-sends that record with the same `event_id`; a state kept by an emitter that timed out on the lock is diffed after the snapshot that is current when it is read, so when it is older than that snapshot its transitions are sent again (with new ids); a crash while a queue is being saved, a deleted `prior_state.json` (the next write derives from an older snapshot, and `last_error` says so) and giving up the wait (below) derive transitions again; and past 20,000 pinned older ids `last_error` says the others may be sent twice; and a record already sent can be sent again, with the same `event_id`, while the cache outbox (which holds the list of delivered ids) cannot be read and a copy of that record remains in a fallback or spill file that could not be removed (the same applies to the `audit_events_lost` record of a file that becomes unreadable again). Known limitation, not reported: write order is kept in a counter inside `.conductor-cache/audit-outbox.lock`. If that file is deleted, torn, replaced by an older copy or cannot be opened (including a `.conductor-cache` directory at mode 000) while the cache outbox, `prior_state.json` or the fallback outbox cannot be read, gate transitions written in that period can be lost with no `audit_events_lost` record, and `last_error` is then cleared. Apart from that, losses are possible in two cases, each reported to the sink as an `audit_events_lost` record (payload `reason`, `count`, `first_seq`, `last_seq`) as well as in `last_error` and on stderr: after 100 distinct held state writes the emitter stops waiting for the unreadable snapshot and diffs from the newest one it can read, so transitions kept only in the unreadable file are not derived; and held state writes whose file was deleted, or torn and moved aside, before it could be read. An HTTP sink's error is reported as its status code, and any other HTTP-layer failure (a malformed status line, a dropped connection, a refused redirect) as the exception's class name only; text the sink sent (reason phrase, body, status line, redirect target) is never reported, and alert text is reduced to printable ASCII. A torn file is moved aside (`<name>.corrupt-<time>-<pid>`); its complete records are re-sent and `last_error` says how many were recovered and how many were lost. Either kind of loss also queues one `audit_events_lost` record (severity `error`; payload `file`, `reason`, `recovered`, `lost` (null when unknown), `moved_to`, `left_in_place`), sent whether or not it is listed in `events_to_emit`, so a later clean write that clears `last_error` does not hide it. `last_error` is not cleared while any event is still queued. The outbox holds at most 1,000 records: past that the oldest are dropped and replaced by one `audit_events_dropped` record (severity `error`, with the count per event type), the drop is written to `audit_sink.last_error` and logged on stderr. Ad-hoc events (`gate_cold_start` and the enforcement-visibility events) go through the same outbox. The enforcement-visibility events `gate_shed`, `domain_initiator_mismatch` and `phase_unparseable` are sent whenever the sink is enabled, even if not listed in `events_to_emit`.
- **Gemini egress: `gemini-validator`, `research`, `pentest-coordinator` agents.** These agents call the `agy` CLI through `scripts/agy-print.sh` with a prompt that includes the content under review. **This egresses that content to Google's Gemini service.** `gemini-validator` does so only when `agy` is its reviewer; without `agy`, or with `CONDUCTOR_VALIDATOR=claude`, the content goes to Claude through the existing sign-in. No code checks a data classification before the call: do not dispatch these agents on content you may not send to Google.
- **Memory egress: depends on your memory server.** Agents that declare `mcp__claude-memory__*` or `mcp__bulletproof-memory__*` tools (e.g. `retrospective`, `prediction-engine`) call an optional, external memory MCP server that the kernel does not ship. Where that server stores data is its own configuration. Stream-mode state is read and written directly over Qdrant's REST API at `QDRANT_URL` (default `http://localhost:6333`, optional `QDRANT_API_KEY`). Pointing either at a remote host creates egress.
- **n8n egress: the operator's `N8N_URL`.** Stream-mode scripts call the n8n REST API at the `N8N_URL` environment variable (default `http://localhost:5679`). `stream-handle-event.sh` sends the full body of the event there when `N8N_API_KEY` is set. `stream-init.sh` refuses an init config whose `n8n_url` differs from it (`KER-SI-002`), so a config cannot choose the host that receives `N8N_API_KEY`. The kernel does not store n8n credentials, but `stream-init.sh`, `stream-handle-event.sh`, `stream-pause.sh`, `stream-resume.sh` and `stream-health.sh` read `N8N_API_KEY` from the environment, when it is set, to call n8n directly. Stream `subscriptions[].authentication.kind == "none"` requires explicit operator acknowledgment (RC-4 / F-10).
- **Prompt content in audit rows.** No kernel code emits `agent.dispatch` audit rows. `schemas/events/audit-event.schema.json` defines literal `prompt`/`response` and `prompt_ref`/`response_ref` fields for producers that do; `templates/n8n-audit-emitter.json` rejects a payload that mixes the two forms (`KER-AE-004`).

- **Web access: `research`, `completeness-validator` agents.** `research` has Claude Code's `WebFetch` and `WebSearch` tools, `completeness-validator` has `WebFetch`. The addresses and search terms they use leave the machine, and what comes back is untrusted text.
- **Skill mining: Qdrant, and Ollama when switched on.** `scripts/lib/skill-mining-helpers.sh` reads past trajectories from Qdrant at `QDRANT_URL`. With `SM_USE_OLLAMA_SIM=1` it also sends skill descriptions to `OLLAMA_URL` (default `http://localhost:11434`).

### Data-flow diagram

The box is the trust boundary: your machine and your user account. Everything outside it is a service you choose and run or subscribe to; n8n, Qdrant, Ollama and the memory server may be on the same machine. Dashed lines are off until you switch them on. `tests/test-data-flow-diagram.py` compares the stream scripts and their destinations, the audit transports, the Gemini agents and the agents with web tools shown here with the code. The other lines and all labels on the lines are kept by hand.

```mermaid
flowchart LR
  subgraph machine["Trust boundary: your machine, your user account"]
    state[("workflow state file<br/>and audit outbox")]
    hook["post-state-write.sh<br/>audit_emitter.py"]
    s_n8n["stream-handle-event.sh<br/>stream-health.sh<br/>stream-init.sh<br/>stream-pause.sh<br/>stream-resume.sh"]
    s_spawn["stream-spawn-workflow.sh"]
    s_mutate["stream-state-mutate.sh"]
    s_get["stream-state-get.sh"]
    audit[("governance audit database,<br/>else the JSONL fallback<br/>owner-only")]
    agy_agents["gemini-validator<br/>pentest-coordinator<br/>research"]
    web_agents["completeness-validator<br/>research"]
    mem_agents["agents with memory tools"]
    mining["skill-mining-helpers.sh"]
    reviewer["claude-validate.py"]
  end
  sink["audit sink<br/>syslog-udp, syslog-tcp, syslog-tls,<br/>http, file, substrate"]
  n8n["n8n<br/>N8N_URL"]
  qdrant[("Qdrant<br/>QDRANT_URL")]
  gemini["Google Gemini"]
  claude["Anthropic Claude"]
  web["web sites and web search"]
  memory["memory MCP server"]
  ollama["Ollama<br/>OLLAMA_URL"]

  state --> hook
  hook -.->|"audit events, when audit_sink is on"| sink
  s_n8n -->|"audit events"| audit
  s_spawn -->|"audit events"| audit
  s_mutate -->|"audit events"| audit
  s_n8n -->|"stream control and the full event body, when N8N_API_KEY is set"| n8n
  s_mutate -->|"stream state"| qdrant
  s_get -->|"reads stream state"| qdrant
  agy_agents -->|"prompt and content under review, through agy"| gemini
  web_agents -->|"addresses and search terms, through WebFetch and WebSearch"| web
  reviewer -->|"prompt and content under review"| claude
  mem_agents -->|"memories"| memory
  mining -->|"reads past trajectories"| qdrant
  mining -.->|"skill descriptions, with SM_USE_OLLAMA_SIM=1"| ollama
```

Claude Code itself sends the prompts of every agent to Anthropic; that is its own data flow and not drawn. The `file` and `substrate` sinks stay on the machine unless the file or the program you name leads elsewhere.

---

## 17.5 Hardening Recommendations

For consumers planning to deploy `conductor-kernel` in regulated, multi-tenant, or otherwise high-assurance environments, work through this checklist before production rollout:

1. **Audit file permissions.** The audit database belongs to governance-plugin; the kernel does not create it. The stream scripts close it to group and others at each write, so until the first write, or without stream mode, it has the mode its creator gave it. A hard link shares the mode of its file, so closing one name closes all; between the check and the change of a mode another process of the same user can swap the file. File modes do not stop another process of the same user, root, or an access-control list (ACL), and copies and backups keep their own mode. Verify it is mode `0600` and owned by the intended identity: `bash scripts/verify-audit-emission.sh` checks the mode of the database and its side files, or use `stat -f '%Mp%Lp' <path>` (macOS) / `stat -c '%a' <path>` (Linux). Treat the JSONL fallback file the same way.
2. **Secret management.** Stream-mode subscriptions reference secrets via `secret_ref`. Only `env://VAR` and `file:///path` resolve today; `vault://` always fails and any other value (including an inline secret) is rejected. Keep the referenced variable or file readable only by the operator. Rotate secrets per operator policy.
3. **n8n credential scope.** Limit the n8n API token to the four capabilities listed in `API.md §5.0`: `create_workflow`, `trigger_webhook` (or `trigger_webhook_workflow`), `list_executions`, `get_workflow_details`. If you set `N8N_API_KEY` for the direct fallback, scope that key the same way.
4. **Stream authentication.** Use `hmac` or `shared_secret` for every `subscriptions[].authentication.kind`; they are the only kinds that verify. `kind: "none"` is permitted only with explicit `audit_warning_acknowledged: true` and is contraindicated outside dev / lab environments (RC-4 / F-10).
5. **Network audit sinks.** The destination is set in the operator-owned config file, not the state file (§17.1). If you enable `audit_sink` with a network transport, prefer `syslog-tls` or `https` with `auth.hmac_secret_env` set; `syslog-udp` and `syslog-tcp` send audit content in cleartext.
6. **Gemini egress.** Do not dispatch `gemini-validator`, `research` or `pentest-coordinator` on regulated content without an executed data-processing agreement covering Google's Gemini service. If regulated data must be validated, set `CONDUCTOR_VALIDATOR=claude`, use `conductor-kernel:critic` (neither sends anything to Google), or use a local validator of your own.
7. **Gate hook limits.** The phase-gate hook runs only on Claude Code `Write`/`Edit` tool calls: a state file written through `Bash` or by another process is never gated. Deleting `<state-dir>/.conductor-cache/conductor_run_phase` skips no gate by itself, but the next writes can then declare a lower tier or an earlier phase (`docs/ADMINISTRATOR.md`, "What this does not stop"). Where that matters, protect state files outside Claude Code (file permissions, immutability flags, or an append-only store). The hook has to be able to replace its phase record: while it cannot, every write is judged from phase 1.
8. **OSS-readiness gate.** Before any public release tag, run the standard pre-release checks: gitleaks secret scan, SBOM regeneration, license audit, and signed-release verification.

---

## 17.6 Known Limitations

Items below are tracked for transparency. Where one exists, each cites the originating CISO finding (F-XX) and the deferred-hardening item (OH-X) so downstream consumers can track resolution.

- **Phase gates report after the write.** The gate hook is PostToolUse: a blocked transition has already been written to disk; the block is reported to Claude and repeated on every later state write until the gates pass (§17.1, §17.5 item 7).
- **Workflow-mode state-file HMAC signature.** F-08 / A-08 (final adversarial review). The CISO F-08 recommendation was an HMAC `state_signature` over the state file so that direct filesystem edits would be detectable. It is not implemented and is accepted as a known risk. Compensating controls today: (a) workflow-mode state-file integrity is operator responsibility; (b) stream-mode state lives in Qdrant, where access is governed at the database boundary (`QDRANT_API_KEY`); (c) the `post-state-write.sh` hook warns (never blocks) on schema violations and blocks gated phase transitions for Claude-Code-driven writes. Consumers requiring tamper-evident workflow state should pin state files on filesystems with immutability flags (Linux `chattr +a`, macOS `chflags uimmutable`) or store state in an append-only object store.
- **Tier-aware Gemini ERROR handling.** A-01 (final adversarial review). `agents/gemini-validator.md` (the FAILURE HANDLING table, lines 340-352) instructs the orchestrator to treat `ERROR` as non-blocking only at TRIVIAL/MINOR, PAUSE at STANDARD and BLOCK at MAJOR/CRITICAL. This is a prose instruction to the orchestrating model; no hook enforces it.
- **Stream-mode audit integrity.** Stream scripts write audit rows with plain `sqlite3` INSERTs; any local process that can write the database can write rows the kernel would have written.
- **Code-mode audit tool always fails.** `scripts/code-mode-audit-mcp.py` (`conductor_audit_emit`) needs the `mcp` Python package and always fails closed with `audit_emit_unavailable`: the shipped `audit_emitter.py` has no `emit_event_to_audit_db` function and no `--emit-direct` mode.
- **Bundled dependency license audit.** F-20 / OH-4. The kernel ships under Apache-2.0 and bundles no third-party packages; it uses operator-provided `bash`, `python3`, `jq`, `sqlite3`, `curl` and `uuidgen`, plus the optional `mcp` Python package for `code-mode-audit-mcp.py`. A license audit is required before public release; any GPL/AGPL contamination would force a relicense decision.

### Specified, not implemented

Each control below is specified in `API.md`, `lib/dispatcher-core.md` or earlier versions of this document. **No shipped code implements it**, and no code returns the error codes listed.

| Control (finding) | Where specified | What exists today |
|---|---|---|
| `kernel.dispatch_agent_v2` prompt envelope; `<UNTRUSTED:…>` wrapping and isolation preamble (F-02 / RC-1) | `API.md §6` | Nothing. Dispatch is Claude Code's Task tool; prompts are passed as written. |
| Namespace-collision check `KER-DA-006`, `KER-DA-001..004/007/008` (F-01) | `API.md §6` | Nothing. |
| Per-dispatch token/cost budgets, `KER-DA-005`, `dispatch.budget_exceeded` (RC-7 / F-09) | `API.md §6`, `lib/budget-defaults.yaml` | No script reads `lib/budget-defaults.yaml`. Stream mode only checks that a budget is present at init (`KER-SI-006`); `stream.budget_exceeded` is never emitted. |
| Memory domain isolation `KER-MR-001..005`; auto-injected, unforgeable `domain`/`stored_by` (F-05 / RC-2, F-06 / RC-8) | `API.md §6` | Nothing. Agents call the external memory MCP tools directly. |
| `kernel.workflow.gates_evaluate_and_enforce`, human gates, `KER-GE-001..004` (F-07 / RC-3) | `API.md §4` | Nothing. The gate hook checks gate status values only, not who wrote them or whether a human approved. |
| `state_init` path containment via `realpath`/`commonpath`, `KER-SI-003`/`KER-SI-007` for state paths (F-19 / RC-11) | `API.md §4` | Nothing for workflow state. (`stream-init.sh` does reject an unsafe `workflow_template` path with its own `KER-SI-003`.) |
| HMAC service-token gated audit writes, `state/audit.token`, `AUDIT-001 unsigned_row`, `KER-AE-003` (F-03 / RC-5) | `API.md §6` | Kernel writes are unauthenticated `sqlite3` INSERTs. `templates/n8n-audit-emitter.json` computes an HMAC over its rows, but no receiver that verifies it ships with the kernel. |
| Audit redactor hook `kernel.audit_register_redactor` / `audit_unregister_redactor` (F-04 / RC-6) | `API.md §6` | Nothing. |
| `agent.dispatch` audit rows with prompt/response (F-04 / RC-6) | `API.md §6` | No kernel code emits `agent.dispatch`. |
| `data_classification` on Gemini validation; refusal of `regulated`, `KER-GV-001..004` (F-17 / RC-10) | `API.md §6` | Nothing; see §17.4. Failures surface as `VERDICT: ERROR`. |
| Recovery override scoping, `recovery_override_mode`, cosign-signed playbooks, `KER-RC-001..003` (F-13 / RC-15) | `API.md §6` | Nothing reads `recovery_override_mode` or `lib/recovery-playbook.yaml` (a minimal strategy table the orchestrator may consult). |
| Top-level `additionalProperties: false` on `workflow-state.schema.json` (F-18 / RC-13) | `API.md §7.1` | The workflow-state schema's top level is `additionalProperties: true`. (`stream-state.schema.json` is `false`.) |
| Workflow-state HMAC `state_signature` (F-08) | `API.md §7.1` | Nothing (see above). |
| Per-row Ed25519 audit signatures; `kernel.audit_verify`, `KER-AV-001/002` (F-03 / OH-6) | `API.md §6` | Nothing. |
| `kernel.memory_recall_cross_domain`, `KER-MR-006` (F-05 / OH-5) | `API.md §6` | Reserved name only. |
| `kernel.local_validate`, `KER-LV-001` (F-17 / OH-2) | `API.md §6` | Reserved name only. |
| OS-level chaining of rejected audit writes (`auditd` / `OSLogStore`) (F-03) | earlier SECURITY.md | Nothing. |
| `oauth_jwt` and `mtls` stream authentication; `vault://` secret references | `API.md §5` | All three always fail closed in `stream-handle-event.sh`. |
| `kernel.stream.init` creating the stream-state document in Qdrant (`kernel_stream_state`) | `API.md §5` | `stream-init.sh` validates the subscriptions and audits the attempt, but writes no stream state. The operator writes it with `stream-state-mutate.sh`; until then `stream-handle-event.sh` rejects the stream's events with `KER-SE-001`. |

---
