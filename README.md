# conductor-kernel

**Domain-agnostic orchestration kernel for multi-agent workflows in Claude Code.**

![bulletproof-conductor-kernel — overview](docs/media/infographic.png)

*The infographic predates v0.2.2 and is wrong in three places: audit writes are not HMAC-token-protected, the agents' tool lists are broad rather than minimal (two can dispatch other agents), and the audit DB is not at `governance-plugin/state/audit.db`. See [`SECURITY.md`](SECURITY.md) and [`docs/ADMINISTRATOR.md`](docs/ADMINISTRATOR.md).*

`conductor-kernel` is a Claude Code plugin that exports orchestration contracts, validators, security agents, and supporting skills that downstream **domain plugins** depend on to run tier-classified, gate-enforced, audit-logged multi-agent workflows.

> **Media & docs:** a system-overview [slide deck](media/), [explainer video](media/), and [briefing document](media/system-overview.md) accompany this repo (generated with NotebookLM; raster text may contain minor spelling artifacts). The deck and video were generated from an earlier version of these docs and overstate several security controls; where they differ, [`SECURITY.md`](SECURITY.md) is authoritative. Full docs live in [`docs/`](docs/).

The kernel does **not** expose any slash command of its own. Domain plugins consume the kernel via the qualified-name agent dispatch contract (`conductor-kernel:<agent>`) and the kernel-defined primitives documented in [`API.md`](API.md).

---

## Why it exists

Most multi-agent Claude Code setups end up reinventing the same five things:

1. **Dispatch contract** — how one agent calls another and how retries work. Per-dispatch budget defaults are *specified* (`lib/budget-defaults.yaml`, `API.md §6`) but no shipped script reads or enforces them yet.
2. **Validation loop** — how a second model checks a first model's output before accepting it (`gemini-validator`, which needs the `agy` Antigravity CLI; dispatch is instructed by the domain command, not hook-enforced).
3. **Audit trail** — how every action is recorded so security and compliance teams can reconstruct what happened.
4. **State machine** — how a workflow's progress is persisted across the inevitable conversation restart.
5. **Gate enforcement** — how a workflow is stopped from advancing past a phase whose gates have not passed (the kernel's PostToolUse hook blocks at the STANDARD/MAJOR/CRITICAL tiers). Human approval before destructive actions is a domain-plugin / governance-plugin concern; the kernel ships no hook for it. See **Known issues** in [`CHANGELOG.md`](CHANGELOG.md).

`conductor-kernel` ships these five concerns as agents, skills, schemas, one gate-enforcing hook and the canonical orchestration prose (`lib/dispatcher-core.md`). The `kernel.*` workflow and shared primitives in `API.md` are prose contracts the orchestrating model follows, not callable code. Build your domain plugin against it; do not re-implement.

---

## Quick start (30 seconds)

```bash
# 1. Add the marketplace and install the kernel
/plugin marketplace add BulletproofSoftwareAI/bulletproof-conductor-kernel
/plugin install conductor-kernel@conductor-kernel

# 2. Confirm it's loaded
/plugin list
```

`governance-plugin` is an **optional** dependency (see below); everything else works without it.
Stream-mode scripts (`lib/stream/`) append their audit events to a local JSONL file
(`<kernel root>/.audit-fallback.jsonl`) when no governance-plugin audit DB is reachable. Workflow-mode emission by the
`post-state-write.sh` hook is opt-in (`audit_sink`, default OFF, see
`skills/state-management/SKILL.md`) and has **no** automatic file fallback.
If you want the full audit trail, its source (not guaranteed publicly reachable to
every reader) is at
[`BulletproofSoftwareAI/bulletproof-governance-plugin`](https://github.com/BulletproofSoftwareAI/bulletproof-governance-plugin).

For a deeper walkthrough, read [`examples/example-domain/README.md`](examples/example-domain/README.md) — total reading time 10 minutes, total integration time ~30 minutes for a new contributor. That walkthrough uses the bundled example domain plugin — there is nothing further to install.

---

## Cross-plugin dispatch — the one-line example

This is the load-bearing pattern downstream consumers care about. From a domain agent:

```
Dispatch conductor-kernel:critic with output=<my-output> expectation=<my-expectation>
  -> returns PASS or FAIL (prefixed ADVISORY: in advisory mode)
```

That's it. Every other primitive is some variation of this pattern. See [`API.md §6`](API.md) for the full dispatch contract.

---

## What this plugin exports

- **19 domain-agnostic agents** — critic, gemini-validator, recovery-engine, outcome-collector, checkpoint, event-router, ciso, llm-security, pentest-coordinator, secrets-lifecycle, supply-chain-security, research, retrospective, compliance, compliance-overview, prediction-engine, completeness-validator, bug-find, analyze-codebase.
- **14 domain-agnostic skills** — context-management, retry-policy, self-healing, state-management, event-automation, outcome-measurement, predictive-scaling, process-knowledge, sbr, dashboard-integration, brd-tracking, workflow-reference, agent-capabilities, agent-interop.
- **Stream-mode scripts** — eight experimental Bash implementations of `kernel.stream.*` under `lib/stream/`.
- **Workflow-mode and shared primitive contracts** — `dispatch_agent`, `dispatch_agent_v2`, `gates_evaluate_and_enforce`, `audit_emit`, `memory_recall`, `gemini_validate`, `state_init`, `state_advance`, `recovery_classify` and the rest of `API.md §4`/`§6`. These are **prose contracts** the orchestrating model follows (`lib/dispatcher-core.md`); none has an executable implementation, and the enforcement and error codes they describe are not provided by any shipped code (see `SECURITY.md §17.6`).
- **Base state schemas** — `workflow-state.schema.json` (v3.0, backward-compatible with v1.0/v2.0 per REQ-CDV-002) and `stream-state.schema.json` (v3.0).
- **Verification scripts** — `verify-cross-plugin-dispatch.sh`, `verify-audit-emission.sh`, `verify-agent-tools.sh`.

---

## Architecture overview

The kernel sits beneath domain plugins and above the (optional) governance-plugin audit trail:

```
   domain plugin (your code)
            |
            v
       conductor-kernel  <---- kernel-provided agents, a phase-gate hook,
            |                  stream-mode scripts, opt-in audit emitter
            v
       governance-plugin (OPTIONAL — audit trail, approval gates, manifests)
                               absent: stream-mode audit falls back to a local
                               JSONL file; workflow-mode audit is opt-in
```

Full architecture details, primitive signatures, error codes, schemas, and stability commitments are in [`API.md`](API.md). Read that file before integrating.

For the threat model, coordinated disclosure policy, data-flow boundaries, and hardening recommendations, see [`SECURITY.md`](SECURITY.md).

---

## Documentation

| File | Purpose |
|------|---------|
| [`API.md`](API.md) | Public API contract. Its opening status table says which parts are code and which are prose contracts. Read this before integrating. |
| [`SECURITY.md`](SECURITY.md) | Threat model, coordinated disclosure, supported versions, data flows, hardening recommendations, known limitations. |
| [`CHANGELOG.md`](CHANGELOG.md) | Release notes per semver. |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | How to contribute — PR process, code style, signing requirements, scope guidance. |
| [`lib/dispatcher-core.md`](lib/dispatcher-core.md) | Canonical orchestration prose duplicated by domain command files via BEGIN_CANONICAL / END_CANONICAL markers. |
| [`examples/example-domain/`](examples/example-domain/) | Reference domain plugin demonstrating the integration contract end-to-end. |

---

## Installation

```
/plugin marketplace add BulletproofSoftwareAI/bulletproof-conductor-kernel
/plugin install conductor-kernel@conductor-kernel
```

Then confirm with `/plugin list`. See [`docs/INSTALL.md`](docs/INSTALL.md) for prerequisites, verification steps, and troubleshooting.

---

## Status

**v0.2.8** — a patch release on v0.2.7 (see the CHANGELOG). v0.2.0 added the gate-contract enforcement work, declared agent tool allow-lists, a fail-closed Gemini validator path, and the audit-emitter substrate-trust fix. See [`CHANGELOG.md`](CHANGELOG.md), including its **Known issues** section, before upgrading. Stream-mode primitives remain experimental.

See [`API.md §11 Versioning Rules`](API.md) for how semver applies to each part of the surface.

---

## Known issues in this release

- **The first spawn of a stream is not recorded when `jsonpatch` is installed.** `lib/stream/stream-state-mutate.sh` falls back to its built-in patcher only on `ImportError`. With `jsonpatch` installed, which `lib/stream/STATE-PERSISTENCE.md` recommends for production, appending to `/spawned_workflow_ids/-` on a stream state that has no `spawned_workflow_ids` yet raises `JsonPointerException`: the script exits 1 with a traceback, and neither the state change nor its `stream.state_mutate` audit event is written, to the database or to the JSONL fallback. `stream-spawn-workflow.sh` ignores that exit status and still prints `{"ok":true}`, so the spawned workflow is missing from the parent's `spawned_workflow_ids`, and every later spawn fails the same way. Without `jsonpatch` the built-in patcher creates the list and the append works. This is why `tests/test-stream-audit-fallback.sh` fails 8 of 60 checks on GitHub's ubuntu runner, which ships `python3-jsonpatch`; it passes 60 of 60 where `jsonpatch` is absent. **Fixed after the release, not yet in a tagged version:** `stream-state-mutate.sh` now creates the missing list before an append on the `jsonpatch` path too, and `tests/test-stream-audit-fallback.sh` checks the first append with either patcher. Still open: `stream-spawn-workflow.sh` ignores a failed mutate and prints `{"ok":true}`.

## Security

Security issues: see [`SECURITY.md §17.2`](SECURITY.md) for the coordinated disclosure policy. Do **not** open public issues or PRs for vulnerabilities.

---

## License

[Apache-2.0](LICENSE). The kernel bundles no third-party packages, so the SBOM ([`sbom.cdx.json`](sbom.cdx.json)) lists the kernel as its single root component with no bundled dependencies. At run time its scripts use operator-provided tools (`bash`, `python3`, `jq`, `sqlite3`, `curl`, `uuidgen`; the optional `mcp` Python package for `scripts/code-mode-audit-mcp.py`); see [`docs/SBOM.md`](docs/SBOM.md).

---

## Acknowledgments

The kernel is extracted from a private orchestration system that powered tier-classified multi-agent development workflows since 2024. The OSS release is the canonical home of the orchestration contract; the originating system continues as one of several domain-plugin consumers.
