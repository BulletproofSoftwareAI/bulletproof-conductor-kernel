# Briefing Document: Bulletproof Conductor Kernel 0.2.10

This document describes bulletproof-conductor-kernel 0.2.10 in Bulletproof suite v1.0.0, released 2026-11-28, public at github.com/BulletproofSoftwareAI/bulletproof-conductor-kernel, open for anyone to install.

---

## Executive Summary

**bulletproof-conductor-kernel** is a domain-agnostic orchestration kernel designed for multi-agent workflows operating within Claude Code. Shipped as a Claude Code plugin, the kernel provides standardized agent definitions, skills, state contracts, verification scripts, and security hooks. Downstream domain plugins (such as software development or SOC investigation plugins) integrate with the kernel to run tier-classified, gate-enforced, and audit-logged multi-agent workflows without re-implementing core orchestration mechanics.

The kernel exports **no slash commands of its own**. Instead, domain plugins invoke the kernel via qualified subagent dispatch (`conductor-kernel:<agent>`) and follow kernel-defined workflow primitives. Built with absolute source fidelity and a zero-dependency model, the kernel bundles no third-party package dependencies into its core distribution.

Version **0.2.10** (tagged 2026-11-14 as part of Bulletproof suite v1.0.0) introduces critical security hardening and fail-closed controls. Key updates in 0.2.10 include mandatory environment-driven URL validation for n8n endpoints, strict fail-closed schema checks on stream state mutations, tight confinement of skill patch application targets, enhanced prompt injection sanitization, and updated CI runner configurations.

---

## Detailed Analysis of Key Themes

### 1. What bulletproof-conductor-kernel Is

The kernel serves as the underlying orchestration foundation for multi-agent applications in Claude Code. It standardizes five fundamental orchestration requirements that agent setups frequently duplicate:

*   **Dispatch Contracts**: Structured standards governing how agents dispatch subagents and track token usage.
*   **Validation Loops**: Secondary validation mechanisms where a secondary agent or external model evaluates primary outputs before acceptance.
*   **Audit Trails**: Standardized logging mechanisms for tracking workflow execution across stream and workflow modes.
*   **State Persistence**: Formalized state machine schemas that persist workflow execution across session resets.
*   **Gate Enforcement**: Hook-level controls that halt workflow progression if phase entry/exit criteria are unmet.

#### Component Inventory
The repository ships the following core assets:
*   **19 Domain-Agnostic Agents**: Including `critic`, `gemini-validator`, `ciso`, `recovery-engine`, `pentest-coordinator`, `retrospective`, `analyze-codebase`, and `bug-find`.
*   **14 Domain-Agnostic Skills**: Standard guidance modules including `context-management`, `state-management`, `self-healing`, `retry-policy`, `process-knowledge`, and `agent-interop`.
*   **2 Base State Schemas**: `workflow-state.schema.json` (v3.0) and `stream-state.schema.json` (v3.0).
*   **3 Event Envelope Schemas**: Covering webhook, cron, and baseline audit event structures.
*   **Stream-Mode Scripts**: Experimental Bash implementations under `lib/stream/` for continuous event-driven subscriptions.
*   **Canonical Orchestration Prose**: `lib/dispatcher-core.md`, which defines the mandatory execution logic for domain orchestrators.

#### Zero-Dependency Model
The kernel carries zero bundled direct or transitive third-party package dependencies. Its machine-readable CycloneDX 1.5 Software Bill of Materials (`sbom.cdx.json`) declares the kernel as a complete library composition. Runtime execution relies exclusively on operator-provided system utilities (`bash`, `python3`, `jq`, `sqlite3`, `curl`, `uuidgen`) and optional environment tools.

---

### 2. Architecture & How It Works

The kernel operates in a layered architecture beneath downstream domain plugins and above optional auditing infrastructure:

```
+-------------------------------------------------------+
|                 Domain Plugin                         |
|      (Exports custom slash commands & workflows)      |
+-------------------------------------------------------+
                           |
                           v
+-------------------------------------------------------+
|             bulletproof-conductor-kernel              |
|  - 19 Security/Validation Agents                      |
|  - Phase-Gate Hooks (PostToolUse)                     |
|  - State Schemas & Stream Scripts                     |
+-------------------------------------------------------+
                           |
                           v
+-------------------------------------------------------+
|          governance-plugin (Optional)                 |
|  (Central audit database & human approval gates)     |
+-------------------------------------------------------+
```

#### Orchestration Modes
The kernel supports two distinct execution patterns:

1.  **Workflow Mode (Bounded Tasks)**: Designed for finite tasks (e.g., feature building or incident investigation). Workflows are risk-classified into tiers (`TRIVIAL`, `MINOR`, `STANDARD`, `MAJOR`, `CRITICAL`), state is persisted locally to a JSON state file matching `workflow-state.schema.json`, and phase transitions are evaluated by the PostToolUse hook (`hooks/scripts/post-state-write.sh`).
2.  **Stream Mode (Continuous Subscriptions)**: Designed for long-lived, event-driven operations (webhooks, cron tasks, message buses). Stream state persists to a Qdrant vector database collection keyed by `stream_id`, managed by scripts in `lib/stream/`.

#### Inter-Agent Dispatch Pattern
Domain plugins interface with kernel agents using Claude Code's `Task` tool with a qualified subagent type:

`Task(subagent_type="conductor-kernel:critic", prompt=...)`

This single pattern allows domain commands to request structured reviews, security scans, or codebase analyses, receiving standardized verdicts (such as `PASS` or `FAIL`).

---

### 3. Design and Safety Properties

#### Explicit Agent Tool Declarations
Every kernel agent explicitly defines a `tools:` list in its Markdown frontmatter. Claude Code strictly enforces `tools:`, ignoring the legacy `allowed-tools:` key. 

While tool lists are broad (most agents include `Bash` and `Write`, and `analyze-codebase` and `recovery-engine` include `Task`), explicit declaration prevents agents from operating completely unrestricted.

#### Fail-Closed Controls
The kernel implements fail-closed design patterns across its execution hooks and scripts:
*   **Gate Enforcement Hook**: The `post-state-write.sh` hook intercepts state file modifications. At `STANDARD`, `MAJOR`, and `CRITICAL` tiers, it blocks invalid phase transitions or writes attempted with uncommitted changes in the state directory, exiting with status code `2` and outputting a structured JSON block.
*   **Schema Mutation Rejection**: Stream mutations strictly require the Python `jsonschema` library. If missing or invalid, mutations fail closed with exit code `2` (`KER-SS-002`).
*   **Stream Event Authentication**: Stream events must authenticate against stored subscriptions. Unauthenticated or mismatched requests fail closed (`KER-SE-004`, exit code `5`).
*   **External Validation Safeguard**: `scripts/agy-print.sh` wraps calls to the Antigravity (`agy`) CLI for Gemini validations. If `agy` fails or times out, it explicitly emits `VERDICT: ERROR` (non-zero exit) rather than failing open.

#### Prose Contracts vs. Executable Code
A vital design distinction exists within the kernel contract surface:
*   **Executable Surface**: Agents, skills, state schemas, hook scripts, stream scripts (`lib/stream/`), and verification scripts.
*   **Prose Contracts**: Primitives such as `kernel.workflow.tier_classify`, `kernel.workflow.state_init`, `kernel.dispatch_agent`, `kernel.workflow.gates_evaluate_and_enforce`, and token budget tracking are prose specifications documented in `API.md` and `lib/dispatcher-core.md`. Downstream orchestrators must implement these steps natively; no background kernel daemon enforces them automatically.

#### Media & Documentation Authority Notice
Documentation notes that accompanying visual and audio media assets (such as slide decks or explainer videos) predate version 0.2.2. Where media materials conflict with repository specifications, `SECURITY.md` stands as the sole authoritative truth regarding implemented security controls.

---

### 4. Installation, Usage, Configuration, and Administration

#### Installation Steps
Installation consists of registering the plugin within Claude Code:

1.  **Add Marketplace Source**:
    `/plugin marketplace add BulletproofSoftwareAI/bulletproof-marketplace`
2.  **Install Plugin**:
    `/plugin install conductor-kernel@bulletproof` (or `/plugin install conductor-dev@bulletproof`, which pulls in the kernel)
3.  **Verify Status**:
    `/plugin list` (Confirms `conductor-kernel 0.2.10 enabled`)

#### Prerequisites & System Dependencies
*   **Required**: Claude Code >= 1.0.0, `bash`, `python3`.
*   **Recommended**: `jq` (required for PostToolUse gate enforcement; without it, gate enforcement is disabled with a warning).
*   **Optional**: 
    *   `governance-plugin` >= 0.1.0 (provides central `audit.db`).
    *   Python `jsonschema` package (enables full schema checks and stream state mutations).
    *   `sqlite3`, `curl`, `uuidgen`.
    *   Antigravity CLI (`agy`) for Gemini validator workflows.
    *   Qdrant instance (default `http://localhost:6333`) for stream state storage.

#### Configuration Environment Variables

| Variable | Purpose | Default When Unset |
| :--- | :--- | :--- |
| `AUDIT_DB_OVERRIDE` | Explicit file path override for governance audit database | Unset (falls through resolution chain) |
| `CONDUCTOR_AUDIT_SUBSTRATE_CONFIG` | Absolute path to operator config defining audit transport destinations and substrate settings | `~/.config/conductor-kernel/audit-substrate.json` |
| `CONDUCTOR_AUDIT_FALLBACK` | Path to local JSONL fallback file for stream audit events | `<kernel root>/.audit-fallback.jsonl` |
| `N8N_URL` | Target n8n host URL for stream init workflows | `http://localhost:5679` |
| `QDRANT_URL` | REST endpoint for Qdrant storage | `http://localhost:6333` |
| `CONDUCTOR_STATE_DIR` | Directory override for kernel-owned state data | `${XDG_STATE_HOME:-~/.local/state}/conductor-kernel` |
| `CONDUCTOR_KERNEL_ROOT` | Manual root override for kernel installation path | Resolved via `CLAUDE_PLUGIN_ROOT` or plugin cache |

#### Verification Tools
Operators verify kernel health using built-in scripts:
*   `bash scripts/verify-agent-tools.sh`: Confirms all 19 agents declare explicit `tools:` keys.
*   `bash scripts/verify-audit-emission.sh`: Validates reachability and `0600` file permissions of `audit.db` (exits `77` SKIP if `governance-plugin` is absent, which represents a valid supported state).
*   `bash scripts/verify-cross-plugin-dispatch.sh`: Scaffolds a temporary plugin to verify cross-plugin agent dispatch functionality.

---

### 5. What Is New in Version 0.2.10

Version 0.2.10 resolves five security finding rows identified during the 2026-11-13 security triage across Pull Requests #3, #4, and #5.

#### Behaviour Changes & Security Fixes

1.  **Strict n8n Host Environment Binding (Row 34)**:
    `lib/stream/stream-init.sh` previously accepted an `n8n_url` parameter from unvalidated init configuration payloads, potentially leaking API keys to remote endpoints. In 0.2.10, the n8n endpoint is strictly pulled from the `N8N_URL` environment variable (default `http://localhost:5679`). If an init config supplies an `n8n_url` that differs from `N8N_URL`, initialization is refused with error `KER-SI-002` (even during `--dry-run`).

2.  **Fail-Closed Stream State Mutations (Row 42)**:
    `lib/stream/stream-state-mutate.sh` formerly allowed unvalidated state mutations if schema checking libraries were missing. In 0.2.10, state mutations strictly fail closed with error `KER-SS-002` (exit code `2`) whenever the `jsonschema` Python module is not installed or `schemas/stream-state.schema.json` cannot be loaded.

3.  **Confined Skill Patch Application Targets (Row 39)**:
    `scripts/skill-promote-patch.sh` previously accepted target file headers without verifying directory boundaries. In 0.2.10, patches are refused (exit code `1`) unless the patch header resolves strictly to an existing installed skill at `~/.claude/skills/<slug>/SKILL.md`. Traversal attempts (absolute paths, relative paths, nested subdirectories, or symlinks pointing outside the skills directory) are blocked.

4.  **Strengthened Skill Sanitizer & Preview Transparency (Row 36)**:
    The skill promotion sanitizer now rejects prompt injection patterns containing "ignore all previous/prior instructions/prompts". Furthermore, sanitization previews no longer strip zero-width or bidirectional-override characters; previews render them explicitly as `<U+XXXX>` and log their presence in a `WARNING` output line.

5.  **Secure Temporary File Creation (Row 40)**:
    `skill-promote.sh` and `skill-promote-patch.sh` were updated to replace predictable temporary filenames (`/tmp/.skill-promote-sanit.$$`) with secure `mktemp` operations and script-owned `mktemp -d` temporary directories.

#### CI & Test Suite Enhancements
*   **Self-Hosted CI Runner Migration (#3)**: Linux jobs in `ci.yml` and CodeQL gate jobs in `codeql.yml` execute on self-hosted runners when `BP_RUNNER_LINUX` is defined, falling back to GitHub-hosted `ubuntu-latest` when unset.
*   **Pseudo-Terminal Test Expansion (#5)**: Added `tests/test-skill-promote-pty-known-limit.py` to test and document approval prompt behaviors when driven through pseudo-terminals.
*   **New Security Test Modules**: Added regression tests including `test-stream-init-n8n-url.sh`, `test-skill-sanitize-preview.sh`, `test-skill-patch-target.sh`, `test-skill-promote-tmpfile.sh`, and `test-stream-schema-fail-closed.sh`.

---

## Important Quotes with Context

> **Quote 1**: *"conductor-kernel is a Claude Code plugin that exports orchestration contracts, validators, security agents, and supporting skills that downstream domain plugins depend on to run tier-classified, gate-enforced, audit-logged multi-agent workflows."*
> 
> — **Context**: Defines the fundamental operational identity of the kernel from `README.md`. It emphasizes that the kernel acts as a core support framework for downstream domain plugins rather than a user-facing CLI tool.

> **Quote 2**: *"The kernel does not expose any slash command of its own. Domain plugins consume the kernel via the qualified-name agent dispatch contract (conductor-kernel:<agent>) and the kernel-defined primitives documented in API.md."*
> 
> — **Context**: Extracted from `README.md`, clarifying the interface model. Operators and developers must interact with the kernel through domain plugins or direct subagent invocation, not top-level slash commands.

> **Quote 3**: *"The kernel's executable parts are its agents and skills... The kernel.workflow.* and shared kernel.* primitives below are prose contracts that your orchestrating command (and the model running it) follows... No code implements them..."*
> 
> — **Context**: Highlighted in `docs/HOW-TO-USE.md`. This critical distinction reminds developers that high-level workflow primitives (like tier classification and prompt budget limits) are structural standards enforced by model discipline and orchestrator logic, rather than compiled background code.

> **Quote 4**: *"An init config that names its own n8n host is refused (row 34)... A setup that named its n8n host only in the config must set N8N_URL instead."*
> 
> — **Context**: From `CHANGELOG.md` under version 0.2.10 behavior changes. This explains the breaking security update preventing stream initialization configurations from pointing API keys to arbitrary external host URLs.

> **Quote 5**: *"Stream state is not mutated without a schema check (row 42)... lib/stream/stream-state-mutate.sh refuses every mutation (KER-SS-002, exit 2) when the Python module jsonschema is not installed or schemas/stream-state.schema.json cannot be loaded."*
> 
> — **Context**: From `CHANGELOG.md` detailing the fail-closed schema validation requirement added in 0.2.10 for stream mode state changes.

---

## Actionable Insights

### Operational & Administrative Recommendations

1.  **Install Required Python Schema Dependencies**:
    *   *Action*: Ensure the `jsonschema` Python module is installed in the system environment hosting Claude Code.
    *   *Rationale*: In version 0.2.10, stream state mutations fail closed (`exit 2`, `KER-SS-002`) if `jsonschema` cannot be loaded by `python3`.

2.  **Export Mandatory Endpoint Variables Prior to Stream Init**:
    *   *Action*: Set `export N8N_URL="http://localhost:5679"` (or the appropriate internal endpoint) in the environment before executing stream initialization workflows.
    *   *Rationale*: Init payloads providing an `n8n_url` field that differs from the `N8N_URL` environment variable will be blocked under row 34 security rules.

3.  **Isolate Audit Substrate Configurations**:
    *   *Action*: Maintain operator audit settings strictly in `~/.config/conductor-kernel/audit-substrate.json` with file permissions set to `0600` (directory `0700`).
    *   *Rationale*: The audit emitter ignores audit destination paths supplied inside `conductor-state.json` to prevent malicious agents from hijacking the audit stream.

4.  **Audit System Utilities and Permissions**:
    *   *Action*: Verify that system dependencies (`jq`, `bash`, `python3`, `sqlite3`) are installed on the local PATH, and run `bash scripts/verify-agent-tools.sh`.
    *   *Rationale*: PostToolUse phase-gate enforcement relies on `jq` to parse state verification structures; if missing, gate enforcement degrades to warn-only mode.

5.  **Review Subagent Tool Permissions**:
    *   *Action*: System administrators must review agent frontmatter tool lists. Note that agents such as `analyze-codebase` and `recovery-engine` declare the `Task` tool and can spawn secondary agents, while almost all agents include `Bash`.
    *   *Rationale*: Agents run with the permissions of the invoking user account; proper sandboxing of execution environments remains an operator responsibility.

---
*Document published by Bulletproof Software. Reference release: bulletproof-conductor-kernel 0.2.10 (Bulletproof suite v1.0.0).*