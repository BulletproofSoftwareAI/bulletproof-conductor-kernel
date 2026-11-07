# bulletproof-conductor-kernel

> **Note.** This briefing was corrected at v0.2.2 to match the shipped code. The slide
> deck (`bulletproof-conductor-kernel-deck.pdf`) and explainer video (`system-overview.mp4`)
> in this folder were generated from an earlier version of the docs and still describe
> several controls that were never implemented (prompt envelopes, HMAC-gated audit
> writes, memory domain isolation, human-approval gates, data classification on Gemini
> calls, minimal agent tool lists). Where they differ, this file and
> [`../SECURITY.md`](../SECURITY.md) are authoritative.

## Executive Summary

The bulletproof-conductor-kernel is a domain-agnostic orchestration kernel designed for multi-agent workflows within Claude Code. It is a foundational plugin covering five orchestration concerns: the dispatch contract, validation loops, audit trails, state machine management, and gate enforcement. Downstream domain plugins (such as development or security-operations plugins) build tier-classified, gate-enforced workflows on it instead of re-implementing that infrastructure.

At version 0.2.2, the kernel exports 19 agents, 14 skills, a phase-gate hook, eight experimental stream-mode scripts, and a set of workflow and shared "primitives". The primitives are prose contracts that the orchestrating model follows (`lib/dispatcher-core.md`); they have no executable implementation. The kernel deliberately exposes no slash commands.

## Core Components and Capabilities

### The 19 Domain-Agnostic Agents
Each agent declares an explicit `tools:` list in its frontmatter (the key Claude Code enforces for subagents). The lists are broad: most agents can use `Write` and `Bash`, and `analyze-codebase` and `recovery-engine` can use `Task`. See `docs/ADMINISTRATOR.md` for the full matrix.

| Category | Agents |
| :--- | :--- |
| **Workflow & Validation** | critic, gemini-validator, completeness-validator, checkpoint, event-router |
| **Outcome & Reflection** | outcome-collector, retrospective, prediction-engine, research |
| **Security & Compliance** | ciso, llm-security, pentest-coordinator, secrets-lifecycle, supply-chain-security, compliance, compliance-overview |
| **Recovery & Robustness** | recovery-engine |
| **Code Investigation** | bug-find, analyze-codebase |

### Domain-Agnostic Skills
The kernel provides 14 skills that offer prose guidance to Claude Code. These skills encode tier-appropriate patterns rather than executable code:
*   context-management, retry-policy, self-healing, state-management, event-automation, outcome-measurement, predictive-scaling, process-knowledge, sbr, dashboard-integration, brd-tracking, workflow-reference, agent-capabilities, agent-interop.

### Orchestration Modes
The kernel supports two distinct operational modes:
1.  **Workflow Mode:** Designed for bounded tasks with a defined start and end. Tier classification decides whether gates are blocking or advisory, and state persists to local JSON files.
2.  **Stream Mode (Experimental):** Designed for long-lived, event-driven subscriptions (webhooks, cron jobs). The scripts require per-subscription authentication and refuse to start a stream without a budget (the budget's limits are not enforced afterwards).

---

## Detailed Analysis of Key Themes

### 1. What is enforced
*   **Phase gates:** A `PostToolUse` hook runs after every `Write`/`Edit` of a workflow state file. At the STANDARD, MAJOR and CRITICAL tiers it blocks a phase transition whose gates have not passed, or that is made with uncommitted changes. The write has already landed when it reports the block; every later state write re-blocks until the gates pass. State written through `Bash` is not gated.
*   **Stream authentication:** Stream events are authenticated before schema validation (`hmac` or `shared_secret`); an unauthenticated or unmatched event is rejected and nothing is dispatched.
*   **Gemini fails closed:** The `gemini-validator` reaches Gemini only through `scripts/agy-print.sh`; any failure is `VERDICT: ERROR`, never a silent pass.

### 2. What is specified but not implemented
*   **Prompt-injection envelopes** (`dispatch_agent_v2`, `<UNTRUSTED:label>` blocks): no code wraps untrusted content.
*   **Memory domain isolation:** agents call an external memory MCP server directly; no domain filter is enforced.
*   **Human-approval gates** (`gates_evaluate_and_enforce`, the 24-hour wait, bypass prevention): the kernel ships none; human approval is a domain-plugin / governance-plugin concern.
*   **Dispatch budgets, data classification on Gemini calls, the audit redactor hook, recovery override scoping, HMAC-gated audit writes.**

`SECURITY.md §17.6` lists each one under "Specified, not implemented".

### 3. Audit Trail
`governance-plugin` is an **optional** dependency. The stream-mode scripts write their audit events into its audit database when one is found (plain `sqlite3` inserts, no token or signature), and into a local JSONL fallback file otherwise. Workflow-mode emission is opt-in via `audit_sink` and can send events to syslog, HTTP, a file or an external `substrate` CLI.

### 4. Data Egress
*   **Gemini Egress:** `gemini-validator`, `research` and `pentest-coordinator` send content to Google's Gemini service through `agy`. No classification check exists; do not dispatch them on content you may not send to Google.
*   **Audit sinks:** an enabled `audit_sink` with a network transport sends audit content to the configured target.
*   **Memory and stream state:** wherever the operator's memory server and Qdrant (`QDRANT_URL`) point.

---

## Important Quotes with Context

> **"The kernel exports no slash command. You use it by building a domain plugin that dispatches the kernel's agents and follows its orchestration contract."**
*   *Context:* From the user guide; the kernel is infrastructure for other plugins, not a standalone tool for end-users.

> **"Every one of the 19 kernel agents declares an explicit `tools:` list in its frontmatter."**
*   *Context:* From the administrator guide, which also lists each agent's tools.

> **"Authentication is mandatory per subscription (RC-4)... `kind: \"none\"` is accepted only when the operator acknowledged it at init."**
*   *Context:* From the stream-mode requirements; the scripts refuse unauthenticated external events by default.

---

## Actionable Insights for Administrators

### Deployment Preconditions
Operators should complete these steps before deploying in regulated environments:
*   **File Permissions:** Verify that the governance audit database and the JSONL fallback file are mode `0600`; the kernel sets no file modes.
*   **Credential Scoping:** Scope n8n API tokens strictly to `create_workflow`, `trigger_webhook`, `list_executions`, and `get_workflow_details`. The kernel never stores these credentials inline.
*   **Secrets Management:** Stream `secret_ref` values support `env://` and `file://` only.
*   **State-file protection:** The gate hook covers only Claude Code `Write`/`Edit` writes; protect state files from other writers.

### Verification and Monitoring
*   `scripts/verify-agent-tools.sh`: checks that every agent declares `tools:` (and none declares the ignored `allowed-tools:`). It does not check the list contents.
*   `scripts/verify-audit-emission.sh`: checks the presence and mode of the governance audit database.
*   `scripts/ci-dispatcher-diff.sh`: a drift detector maintainers run to check that domain commands have not diverged from the kernel's canonical orchestration prose (not run by CI).

### Data Handling
When processing regulated content, keep it away from the Gemini-calling agents and from network audit sinks; no redaction exists in the kernel.
