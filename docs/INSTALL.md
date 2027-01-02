# Installing conductor-kernel

`conductor-kernel` is a Claude Code plugin. It is **not** an npm package, a Python
package, a container image, or a standalone binary — there is nothing to build and
nothing to compile. Installation is registering the plugin with Claude Code.

---

## Prerequisites

| Requirement | Why | Required? |
|---|---|---|
| [Claude Code](https://docs.claude.com/en/docs/claude-code) `>= 1.0.0` | The runtime that loads the plugin, resolves qualified agent names, and runs hooks. | **Yes** |
| `bash`, `python3` | Verification scripts, hooks, and stream-mode scripts are Bash; several embed Python (the audit emitter and schema checks are Python). | **Yes** (present on macOS/Linux by default) |
| [`governance-plugin`](https://github.com/BulletproofSoftwareAI/bulletproof-governance-plugin) `>= 0.1.0` | Provides the audit database (`audit.db`) that the stream-mode scripts write to and `verify-audit-emission.sh` checks, and an approval step for the actions it guards (not for conductor gates). | **Optional** — the rest of the kernel works unchanged without it. Stream-mode audit events fall back to a local JSONL file; workflow-mode audit emission is opt-in (`audit_sink`) and has no file fallback. Its repository is public; leaving it out does not block using this kernel. |
| An external memory MCP server exposing `memory_recall` / `memory_store` tools (not shipped with the kernel), and Qdrant (default REST port `6333`) | The memory server only for the agents that declare `mcp__claude-memory__*` / `mcp__bulletproof-memory__*` tools (either registration name works); Qdrant only for stream-mode state persistence. | Optional |
| `agy` (Antigravity CLI) on `PATH` | Gemini as the second reviewer (`gemini-validator`) and in the `research` agents; they call it through `scripts/agy-print.sh`. Without it, `gemini-validator` uses a separate Claude process, which needs `claude` 2.1.248 or later on `PATH` and a Claude subscription sign-in. | Optional |
| `jq`, `sqlite3`, `curl`, `uuidgen` | `jq` is needed by the phase-gate hook (without it gate enforcement is disabled, with a warning); the `sqlite3` CLI by the audit-emission verifier and by `stream-health.sh`'s metrics (stream-mode audit writes use Python's `sqlite3` module); `curl` by the stream-mode n8n/Qdrant calls. Operator-provided; not bundled. | Optional (`jq` strongly recommended) |
| Python package `mcp` | Only for `scripts/code-mode-audit-mcp.py`, whose `conductor_audit_emit` tool currently always fails closed. | Optional |

The kernel bundles **no third-party packages** of its own — see
[`SBOM.md`](SBOM.md).

---

## Install

Install from the **bulletproof** marketplace, the same one conductor-dev uses:

```bash
# 1. Add the bulletproof marketplace (once)
claude plugin marketplace add BulletproofSoftwareAI/bulletproof-marketplace

# 2. Install the kernel only ...
claude plugin install conductor-kernel@bulletproof
#    ... or conductor-dev, which pulls in the kernel as a dependency
claude plugin install conductor-dev@bulletproof

# 3. Confirm the plugin is loaded
claude plugin list
# Expected entry: conductor-kernel@bulletproof, Status: enabled
```

Inside a Claude Code session the same steps are `/plugin marketplace add …` and `/plugin install …`.
Installing conductor-dev after the kernel (or the other way round) from `bulletproof` leaves one
kernel. Do not also install `conductor-kernel@conductor-kernel` from this repository's own
single-plugin marketplace: that is a second, separate copy. If you have it, remove it with
`claude plugin uninstall conductor-kernel@conductor-kernel`.

`governance-plugin` is an **optional** dependency — install it separately only if
you want the full audit trail and an approval step for the actions it guards, not for
conductor gates (see Prerequisites above).
Its repository lives at
[`BulletproofSoftwareAI/bulletproof-governance-plugin`](https://github.com/BulletproofSoftwareAI/bulletproof-governance-plugin)
(public). Without it, stream-mode audit events are appended to a local JSONL file
(`<kernel root>/.audit-fallback.jsonl`) instead of a database; workflow-mode audit
emission stays opt-in (`audit_sink`).

The example domain plugin bundled at `examples/example-domain/` requires no
separate install step — it ships inside this repository and is described in
[`examples/example-domain/README.md`](../examples/example-domain/README.md).

---

## Verify the installation

The kernel exports **no slash command**, so you verify it indirectly — by
confirming it loads, that its agents resolve, and that its verification scripts
pass.

### 1. Plugin is loaded

```bash
/plugin list | grep conductor-kernel
# Expected: conductor-kernel  0.7.2  enabled
```

### 2. Every agent declares a tool list (RC-12)

```bash
bash scripts/verify-agent-tools.sh
# Expected: PASS: all 19 kernel agents declare tools:
```

### 3. The audit trail is reachable and hardened, if governance-plugin is installed (RC-5)

```bash
bash scripts/verify-audit-emission.sh
# If governance-plugin is installed: confirms audit.db exists and is mode 0600
#   (exit 0 = PASS, exit 1 = present but misconfigured, exit 3 = advisory PASS).
# If governance-plugin is NOT installed: exit 77 (SKIP). This is a PASS-equivalent,
#   supported configuration — stream-mode audit falls back to a local JSONL file.
```

### 4. Cross-plugin dispatch scaffold (REQ-KER-005)

```bash
bash scripts/verify-cross-plugin-dispatch.sh
# Scaffolds a tiny sibling test plugin and validates it, then prints the
# manual steps to finish the check inside Claude Code.
# Expected: "PASS (scaffold): ..." and exit 77 (scaffold green, MANUAL step
# required). Finish by installing the test plugin, running /kdt-test, and
# confirming conductor-kernel:critic returns PASS or FAIL.
```

### 5. End-to-end smoke test via the reference example

The example domain plugin ships inside this repository at `examples/example-domain/`;
to run its command, install that directory as a plugin (see
[its README](../examples/example-domain/README.md)):

```
/example hello
```

Expected: a validated greeting from `example-agent` and a `PASS` from
`conductor-kernel:critic`. If that round-trip works, your kernel is wired
correctly. (No kernel code writes an `agent.dispatch` audit row for this
dispatch.)

---

## What gets installed

Registering the plugin makes the following available to any sibling plugin in the
same Claude Code session:

- **19 agents** addressable as `conductor-kernel:<name>` via the Task tool's
  qualified `subagent_type`.
- **14 skills** addressable as `conductor-kernel:<name>`.
- **State schemas** under `schemas/` for domain plugins to extend.
- **Hooks** (`hooks/hooks.json`): a `SessionStart` hook that writes a workflow status
  summary to `conductor-last-status.txt` next to an active state file, a
  `PostToolUse` hook that warns on state-file schema problems and blocks gated phase
  transitions, a `PreToolUse` and `PostToolUse` hook that checks code gates against recorded
  runs ([`RECORDED-RUNS.md`](RECORDED-RUNS.md)), and a `PreToolUse` hook that saves tokens (foreground agents when headless) inside
  a workflow ([`EFFICIENCY.md`](EFFICIENCY.md)).

No files are written outside the plugin directory at install time. Runtime state
(workflow-state JSON files, audit rows, the JSONL audit fallback inside the plugin
directory) is written when a domain plugin's workflow or the stream-mode scripts
run — see [`ADMINISTRATOR.md`](ADMINISTRATOR.md).

---

## Uninstall

```bash
/plugin uninstall conductor-kernel
```

Uninstalling removes the plugin registration. It does **not** delete any
workflow-state files you created, the local audit fallback JSONL, or (if
governance-plugin is installed) any audit rows it holds — those are owned by
their respective locations and are removed separately if desired.

---

## Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| A domain command errors with "conductor-kernel not installed" | Kernel not registered in this session | Run `/plugin marketplace add BulletproofSoftwareAI/bulletproof-marketplace` then `/plugin install conductor-kernel@bulletproof`, then re-run `/plugin list`. |
| `verify-audit-emission.sh` exits 77 | No governance audit DB at the resolved path (governance-plugin not installed, or installed somewhere the resolver does not look) | If governance-plugin is not installed, this is expected and supported: stream-mode audit uses the local JSONL fallback. If it is installed, point `GOVERNANCE_AUDIT_DB` or `AUDIT_DB_OVERRIDE` at its `audit.db` (resolution order: [`ADMINISTRATOR.md`](ADMINISTRATOR.md)). |
| `verify-audit-emission.sh` exits 1 | Audit DB present but wrong file mode or unreadable | `chmod 600` the resolved DB path, or check `$AUDIT_DB_OVERRIDE` / `$GOVERNANCE_AUDIT_DB` / `$GOVERNANCE_DATA_DIR`. |
| `gemini-validator` returns `VERDICT: ERROR` | `agy` is installed but its call failed; or there is no `agy` and `claude` is not signed in with a subscription, timed out or gave no usable answer; `CONDUCTOR_KERNEL_ROOT` naming a folder without the helpers; or a hook that refused the command | The `SUMMARY:` line gives the reason. Sign in (`agy`, or `claude auth login`), correct or unset `CONDUCTOR_KERNEL_ROOT`, or start Claude Code with `CONDUCTOR_VALIDATOR=claude` to let a separate Claude validate in place of `agy`. |
| A stream event fails with `KER-SE-004` and a "not implemented" reason | The subscription uses `oauth_jwt` or `mtls` authentication, or a `vault://` `secret_ref`; none is implemented | Use `hmac` or `shared_secret` with an `env://` or `file://` `secret_ref`. See [`../API.md §5`](../API.md). |

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
