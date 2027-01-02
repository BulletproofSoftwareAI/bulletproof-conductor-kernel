# conductor-kernel — Overview

`conductor-kernel` is a **domain-agnostic orchestration kernel** for multi-agent
workflows in [Claude Code](https://docs.claude.com/en/docs/claude-code). It ships
as a Claude Code **plugin** — a collection of Markdown agent/skill definitions,
JSON Schema state contracts, Bash and Python scripts, and hook scripts. It bundles
**no third-party packages** (its scripts use operator-provided `bash`, `python3`,
`jq`, `sqlite3`, `curl`; see [`SBOM.md`](SBOM.md)), and has no CLI binary, no HTTP
server, and (deliberately) **no slash command of its own**.

The kernel exists so that downstream **domain plugins** (e.g. a dev-workflow
plugin, or a SOC investigation plugin) do not each re-invent the same five
orchestration concerns:

1. **Dispatch contract** — how one agent calls another, how token/cost budgets are
   recorded (specified, not enforced), how retries work.
2. **Validation loop** — how a second model checks a first model's output before
   it is accepted.
3. **Audit trail** — how every action is recorded so security and compliance teams
   can reconstruct what happened.
4. **State machine** — how a workflow's progress is persisted across the inevitable
   conversation restart.
5. **Gate enforcement** — how a workflow is stopped from advancing past a phase
   whose gates have not passed (the kernel's PostToolUse hook, at the
   STANDARD/MAJOR/CRITICAL tiers), and how a code gate is tied to a recorded run of
   the project's declared checks ([`RECORDED-RUNS.md`](RECORDED-RUNS.md)). Human approval before destructive actions is a
   domain-plugin / governance-plugin concern; the kernel ships no hook for it.

Domain plugins consume the kernel via the qualified-name dispatch contract
(`conductor-kernel:<agent>`) and the kernel-defined primitives documented in
[`../API.md`](../API.md).

---

## Where the kernel sits

```
   domain plugin (your code — exports the slash command)
            |
            v
       conductor-kernel   <-- kernel agents, gate hooks, stream-mode
            |                  scripts, opt-in workflow audit emitter
            v
       governance-plugin  (OPTIONAL: audit trail, NHI manifests, an approval step
                           for the actions it guards, not for conductor gates)
```

The kernel is **beneath** domain plugins and **above** the governance-plugin audit
trail. A domain plugin declares a `requires` clause on `conductor-kernel` and calls
into it. The kernel's stream-mode scripts write their audit events into
`governance-plugin`'s audit database when one is found (plain `sqlite3` inserts),
and into a local JSONL fallback file otherwise.

---

## What ships in this repository

| Surface | Count | Location | Notes |
|---|---|---|---|
| Domain-agnostic **agents** | 19 | [`agents/`](../agents/) | Addressed as `conductor-kernel:<name>`. Each declares an explicit `tools:` frontmatter list. |
| Domain-agnostic **skills** | 14 | [`skills/`](../skills/) | Addressed as `conductor-kernel:<name>`. |
| **Workflow-mode** primitives | 6 | [`../API.md §4`](../API.md) | `tier_classify`, `state_init`, `state_advance`, `gates_evaluate_and_enforce`, `complete`, plus deprecated `gates_evaluate`. Prose contracts only; no executable implementation. |
| **Stream-mode** primitives | 8 | [`lib/stream/`](../lib/stream/) | Continuous, event-driven orchestration. Experimental. |
| **Shared** primitives | — | [`../API.md §6`](../API.md) | `dispatch_agent(_v2)`, `gemini_validate`, `critic_review`, `audit_emit`, `memory_recall/store`, `recovery_classify`. Prose contracts only; no executable implementation. |
| **State schemas** | 2 | [`schemas/`](../schemas/) | `workflow-state.schema.json`, `stream-state.schema.json` (both v3.0). |
| **Event schemas** | 3 | [`schemas/events/`](../schemas/events/) | `webhook`, `cron`, `audit` baseline envelopes. |
| **Verification scripts** | 3 | [`scripts/`](../scripts/) | `verify-cross-plugin-dispatch.sh`, `verify-audit-emission.sh`, `verify-agent-tools.sh`. |
| **Hooks** | 5 | [`hooks/`](../hooks/), [`scripts/`](../scripts/) | `session-start.sh` (`SessionStart`: writes a workflow status summary to `conductor-last-status.txt`), `post-state-write.sh` (`PostToolUse`: warn-only schema check; blocks gated phase transitions), `code-gate-runs.sh` (`PreToolUse` + `PostToolUse`: checks code gates against recorded runs, [`RECORDED-RUNS.md`](RECORDED-RUNS.md)), `efficiency-guard.py` (`PreToolUse`: foreground agents when headless, [`EFFICIENCY.md`](EFFICIENCY.md)), `run-end.py` (`Stop` + `SessionEnd`: records an unattended run that ends unfinished, [`UNATTENDED.md`](UNATTENDED.md)). |

The full per-export API contract is [`../API.md`](../API.md); its opening status
table says which exports are code and which are prose contracts. Read that before
integrating.

---

## The 19 agents at a glance

| Group | Agents |
|---|---|
| **Workflow & validation** | `critic`, `gemini-validator`, `completeness-validator`, `checkpoint`, `event-router` |
| **Outcome & reflection** | `outcome-collector`, `retrospective`, `prediction-engine`, `research` |
| **Security & compliance** | `ciso`, `llm-security`, `pentest-coordinator`, `secrets-lifecycle`, `supply-chain-security`, `compliance`, `compliance-overview` |
| **Recovery & robustness** | `recovery-engine` |
| **Code investigation** | `bug-find`, `analyze-codebase` |

Every agent declares an explicit `tools:` list. The lists are broad: most include
`Write` and `Bash`, and `analyze-codebase` and `recovery-engine` include `Task`. See
[`ADMINISTRATOR.md`](ADMINISTRATOR.md) for the full agent/tool matrix.

---

## The 14 skills at a glance

`context-management`, `retry-policy`, `self-healing`, `state-management`,
`event-automation`, `outcome-measurement`, `predictive-scaling`,
`process-knowledge`, `sbr`, `dashboard-integration`, `brd-tracking`,
`workflow-reference`, `agent-capabilities`, `agent-interop`.

Skills are prose guidance surfaces that Claude Code loads on demand; they encode
tier-appropriate patterns rather than executable code.

---

## Two orchestration modes

- **Workflow mode** — a bounded task with a start and an end. Tier-classified,
  advanced through a state machine, gated, and completed with an outcome report.
  State persists to a working-directory JSON file validated against
  [`workflow-state.schema.json`](../schemas/workflow-state.schema.json).
- **Stream mode** — a long-lived, event-driven subscription (webhook, cron, event
  bus). State persists to a Qdrant collection keyed by `stream_id`. The stream-mode
  implementation scripts live under [`lib/stream/`](../lib/stream/) and are
  **experimental** (`plugin.json`).

---

## Status

**v0.8.0.** The agents/skills surface, the schemas and `lib/dispatcher-core.md` are
the stable surface. The workflow and shared primitives are specified prose
contracts with no executable implementation; the stream-mode scripts are
experimental; the reserved names (`memory_recall_cross_domain`, `audit_verify`,
`local_validate`) have no implementation. See
[`../CHANGELOG.md`](../CHANGELOG.md) and [`../API.md §11`](../API.md) for how semver
applies to each part of the surface.

---

## Where to go next

- Install it: [`INSTALL.md`](INSTALL.md)
- Operate / administer it: [`ADMINISTRATOR.md`](ADMINISTRATOR.md)
- Use it from a domain plugin: [`HOW-TO-USE.md`](HOW-TO-USE.md)
- Code gates and recorded runs: [`RECORDED-RUNS.md`](RECORDED-RUNS.md)
- Token use: [`EFFICIENCY.md`](EFFICIENCY.md)
- Unattended runs: [`UNATTENDED.md`](UNATTENDED.md)
- Dependency inventory: [`SBOM.md`](SBOM.md)
- Security posture: [`../SECURITY.md`](../SECURITY.md)
- Latest security scan: [`scan/scan-report.md`](scan/scan-report.md)

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
