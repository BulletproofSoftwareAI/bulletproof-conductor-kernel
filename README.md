# conductor-kernel

**Domain-agnostic orchestration kernel for multi-agent workflows in Claude Code.**

![bulletproof-conductor-kernel — overview](docs/media/infographic.png)

*The infographic, the briefing and the deck describe 0.7.1. The video was made for 0.2.10, as shipped in Bulletproof suite v1.0.0 (2026-11-28). See [`SECURITY.md`](SECURITY.md) and [`docs/ADMINISTRATOR.md`](docs/ADMINISTRATOR.md) for the security model.*

`conductor-kernel` is a Claude Code plugin that exports orchestration contracts, validators, security agents, and supporting skills that downstream **domain plugins** depend on to run tier-classified, gate-enforced, audit-logged multi-agent workflows.

> **Media & docs:** a system-overview [slide deck](media/), [explainer video](media/), and [briefing document](media/system-overview.md) accompany this repo. The video was generated with NotebookLM for 0.2.10 and may contain minor spelling artifacts; the other two describe 0.7.1. Where they differ, [`SECURITY.md`](SECURITY.md) is authoritative. Full docs live in [`docs/`](docs/).

The kernel does **not** expose any slash command of its own. Domain plugins consume the kernel via the qualified-name agent dispatch contract (`conductor-kernel:<agent>`) and the kernel-defined primitives documented in [`API.md`](API.md).

---

## Why it exists

Most multi-agent Claude Code setups end up reinventing the same five things:

1. **Dispatch contract** — how one agent calls another and how retries work. Per-dispatch budget defaults are *specified* (`lib/budget-defaults.yaml`, `API.md §6`) but no shipped script reads or enforces them yet.
2. **Validation loop** — how a second model checks a first model's output before accepting it (`gemini-validator`: Gemini through the `agy` Antigravity CLI or, where that is not installed, a separate Claude process, which is of the same model family as the builder; dispatch is instructed by the domain command, not hook-enforced).
3. **Audit trail** — how every action is recorded so security and compliance teams can reconstruct what happened.
4. **State machine** — how a workflow's progress is persisted across the inevitable conversation restart.
5. **Gate enforcement** — how a workflow is stopped from advancing past a phase whose gates have not passed (the kernel's PostToolUse hook blocks at the STANDARD/MAJOR/CRITICAL tiers). Human approval before destructive actions is a domain-plugin / governance-plugin concern; the kernel ships no hook for it. See **Known issues** in [`CHANGELOG.md`](CHANGELOG.md).

`conductor-kernel` ships these five concerns as agents, skills, schemas, two gate-enforcing hook scripts (`post-state-write.sh` for phase transitions, `code-gate-runs.sh` for code gates, see [`docs/RECORDED-RUNS.md`](docs/RECORDED-RUNS.md)) and the canonical orchestration prose (`lib/dispatcher-core.md`). The `kernel.*` workflow and shared primitives in `API.md` are prose contracts the orchestrating model follows, not callable code. Build your domain plugin against it; do not re-implement.

---

## Quick start (30 seconds)

Install from the **bulletproof** marketplace, the same one [conductor-dev](https://github.com/BulletproofSoftwareAI/bulletproof-conductor-dev) uses:

```bash
# 1. Add the bulletproof marketplace (once)
claude plugin marketplace add BulletproofSoftwareAI/bulletproof-marketplace

# 2a. Most users: install conductor-dev; it pulls in the kernel as a dependency
claude plugin install conductor-dev@bulletproof

# 2b. Kernel only (to build your own domain plugin on it)
claude plugin install conductor-kernel@bulletproof

# 3. Confirm it's loaded
claude plugin list
```

Inside a Claude Code session the same steps are `/plugin marketplace add …` and `/plugin install …`.
Use only this route. This repository also carries its own single-plugin marketplace
(`conductor-kernel@conductor-kernel`), but a kernel installed from it is a second, separate copy
next to the one conductor-dev pulls from `bulletproof`. If you installed it that way earlier, remove it
with `claude plugin uninstall conductor-kernel@conductor-kernel`.

`governance-plugin` is an **optional** dependency (see below); everything else works without it.
Stream-mode scripts (`lib/stream/`) append their audit events to a local JSONL file
(`<kernel root>/.audit-fallback.jsonl`) when no governance-plugin audit DB is reachable. Workflow-mode emission by the
`post-state-write.sh` hook is opt-in (`audit_sink`, default OFF, see
`skills/state-management/SKILL.md`) and has **no** automatic file fallback.
If you want the full audit trail, its source (a public repository) is at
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
       conductor-kernel  <---- kernel-provided agents, gate hooks,
            |                  stream-mode scripts, opt-in audit emitter
            v
       governance-plugin (OPTIONAL — audit trail, manifests, an approval step for
                               the actions it guards, not for conductor gates)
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
| [`docs/INSTALL.md`](docs/INSTALL.md), [`docs/ADMINISTRATOR.md`](docs/ADMINISTRATOR.md), [`docs/HOW-TO-USE.md`](docs/HOW-TO-USE.md) | Installing, operating and building on the kernel. |
| [`docs/RECORDED-RUNS.md`](docs/RECORDED-RUNS.md) | Code gates backed by recorded runs of the project's declared checks. |
| [`docs/EFFICIENCY.md`](docs/EFFICIENCY.md) | Foreground agents and the context cap. |
| [`docs/UNATTENDED.md`](docs/UNATTENDED.md) | What each ask point does when nobody is at the keyboard. |
| [`lib/dispatcher-core.md`](lib/dispatcher-core.md) | Canonical orchestration prose duplicated by domain command files via BEGIN_CANONICAL / END_CANONICAL markers. |
| [`examples/example-domain/`](examples/example-domain/) | Reference domain plugin demonstrating the integration contract end-to-end. |

---

## Place in the Bulletproof suite

[bulletproofsoftware](https://github.com/BulletproofSoftwareAI/bulletproofsoftware) runs
the Bulletproof tools as one Docker Compose stack.
[Bulletproof suite v1.1.0](https://github.com/BulletproofSoftwareAI/bulletproofsoftware/releases/tag/v1.1.0)
records:

- **Pinned release.** `components.lock` pins this repo at tag `conductor-kernel--v0.7.1`, commit
  `0373c29d1863f327643669f830dde71bc0da14a2`, for the `workspace` image.
- **What goes into the image.** `build/components/conductor-kernel.files` lists the paths copied in:
  the plugin as Claude Code loads it, with its README, `API.md`, changelog, `SECURITY.md`,
  licence files, `sbom.cdx.json` and the documents in `docs/`. `tests/`, `media/`,
  `docs/media/` and `.github/` are left out.
- **How it is installed there.** `build/seed_marketplace.py` puts the seven suite plugins in the
  image's own `bulletproof` marketplace with conductor-kernel first, because
  [conductor-dev](https://github.com/BulletproofSoftwareAI/bulletproof-conductor-dev) declares
  it as a dependency. In the workspace container, `bp-claude-plugins` installs them from that
  marketplace in that order, with no network. The managed settings allow only the
  image's two local marketplaces (`strictKnownMarketplaces`): `bulletproof`, and
  `bulletproof-policy`, which supplies the managed `recheck` plugin.

The installation steps below are for using the kernel on its own, outside the suite.

---

## Installation

```bash
claude plugin marketplace add BulletproofSoftwareAI/bulletproof-marketplace
claude plugin install conductor-kernel@bulletproof      # kernel only
# or: claude plugin install conductor-dev@bulletproof   # conductor-dev, with the kernel as a dependency
```

Then confirm with `claude plugin list` (it shows `conductor-kernel@bulletproof`, enabled). Installing
conductor-dev later from the same marketplace reuses this kernel; it does not add a second one. See [`docs/INSTALL.md`](docs/INSTALL.md) for prerequisites, verification steps, and troubleshooting.

---

## Status

**v0.8.0** — fewer, broader design reviews for new runs that ask for them, and a closed audit database:

- With `"process_version": 2` in its state, a dev run has one design review in place of three checks; the separate check of the security plan stays. Without the field a run keeps its steps and gates.
- The gate check takes the last recorded review by its position, not by its time.
- A stream script closes the audit database to other users before it writes. A reader that runs as another user loses access. `CHANGELOG.md` has the details.

A domain plugin that pins `^0.7.x` does not accept this version: it needs its own release.

**v0.7.2** — less repeated review work, and clearer endings of unattended runs:

- A spec-alignment review with only LOW or INFO findings counts as aligned; they wait in the backlog.
- An unattended run that ends unfinished without a reason says so in its state file.
- One check shows whether the second-model reviewer answers. `CHANGELOG.md` has the details.

**v0.7.1** — a fix:

- A status page that runs as another user can see that a run is paused at its token cap.

**v0.7.0**:

- A token budget per phase, and a report of what a run did with its tokens and documents.
- A shell command that only polls is refused in a conductor workflow.
- The state file has fields for a status page. `CHANGELOG.md` has the details.

**v0.6.2** — fixes:

- The design gate tells a Python test in the project's root apart from one of the same name in another file, when the report gives only the name (`test_a`).
- A project with a design file and no checks file keeps the tier the hook saw. `CHANGELOG.md` says for which runs.

**v0.6.1** — fixes:

- Hooks and scripts no longer load Python modules from the project folder.
- A paused run keeps its token count and cap, however long it rests.
- A PASS from `agy` that its own answer contradicts counts as FAIL. `CHANGELOG.md` says what this check does not see.
- A must-fix that was closed and is reported again is a must-fix again.

**v0.6.0** — the independent validation works without Google's `agy`, and a lost stop is noticed:

- Where `agy` is not installed, a separate Claude process checks the work with the existing subscription sign-in. It is of the same model family as the builder, and the report says so. `CONDUCTOR_VALIDATOR` chooses the reviewer.
- If the state file of a run loses its stop, or a run that is not stopped loses review rounds or open items, `review-budget.py` refuses it, and `restore` puts them back. This needs an unchanged run id and start time and the mark in `.conductor/runs/`; `docs/UNATTENDED.md` says what is not covered.
- Only the reviewer that raised a must-fix can close it.
- A reference to a law that `record-run.py design --red` copies to a requirement stays on a list of proposed references until it is taken off that list. That is for a person to do; nothing checks who did it.

A domain plugin that pins `^0.5.x` does not accept this version: it needs its own release. The 0.5.x line ended with conductor-dev 1.11.0, which accepts 0.6.0. See `CHANGELOG.md`.

**v0.5.0** — an unattended run with a HIGH security finding still open builds the app, and the release waits:

- Before Phase 3, a review gate at its cap gets one repair round. A finding still open then blocks the release, not the run. A CRITICAL still stops the run.
- Only a closing review on the finished code, `review-budget.py round --closing`, closes such a finding. See `docs/UNATTENDED.md`.

A domain plugin that pins `^0.4.x` does not accept this version: it needs its own release. See `CHANGELOG.md`.

**v0.4.0** — a run shows a token estimate first, counts its tokens per phase, and pauses at a cap:

- Every run now has a cap by default (a STANDARD run 120M tokens). At the cap the run saves its state and pauses. It is not failed, no gate is skipped, and `resume --token-cap <n>` goes on.
- `--token-cap 60M` or `CONDUCTOR_TOKEN_CAP` sets another cap; `--token-cap none` turns it off. See `docs/TOKEN-BUDGET.md`.

A domain plugin that pins `^0.3.x` does not accept v0.4.0 or later: it needs its own release. See `CHANGELOG.md`.

**v0.3.1** — a fix release: a guard that reads commands no longer refuses the Gemini validation. Since v0.3.0, runs that passed before can be refused:

- On STANDARD, MAJOR and CRITICAL runs in the dev domain, the security, privacy and acceptance rules of the design are tests that are recorded failing before the code and passing after it (`docs/DESIGN-GATE.md`).
- A hook whose script is gone no longer blocks agents; a gate hook says that it was not checked.
- Recorded runs follow stricter rules (`docs/RECORDED-RUNS.md`).

A domain plugin that pins `^0.2.x` does not accept v0.3.0 or later: it needs its own release. See `CHANGELOG.md`.

**v0.2.17** — the release after v0.2.16. Fewer tokens per run:

- In headless runs (`claude -p`, unattended Agent SDK sessions), a workflow's agents now run in the foreground, so the orchestrator does not spend turns polling for them. Forks and runs in auto permission mode are left as they are. This does not change interactive sessions.
- What helps there is the context cap: every agent has a context window of 150,000 tokens (Claude Code compacts somewhat before it is full), and you cap your own session by starting it with `claude --autocompact 150k`.

No check was removed. See `CHANGELOG.md` and `docs/EFFICIENCY.md`.

**v0.2.16** — the release after v0.2.15. It ports the efficiency proposals and adds recorded runs for code gates:

- A review loop over its cap escalates. `review-budget.py answer` records an attended operator's answer, and an unattended run asks nobody.
- Only CRITICAL, HIGH, stop-level and still-tracked review findings are re-dispatched. Other MEDIUM, LOW and INFO findings wait in a review backlog that is fixed in one batch (`review-budget.py backlog`).
- The canonical dispatcher prose carries the review wave, spike, scope freeze, tests-as-plan, Gemini reviewer allowlist and phase timeline rules.
- In a project that declares `.conductor/checks.json`, a hook refuses a state write that sets a code gate to pass without a recorded run of the declared checks (`scripts/record-run.py`). It blocks on STANDARD tiers and above, warns on MINOR and TRIVIAL, and does not see shell writes.

Main behaviour changes:

- With the default `backlog_severities`, a round whose only findings are MEDIUM, LOW or INFO (none stop-level or still tracked) passes. `CONDUCTOR_REVIEW_BACKLOG_SEVERITIES=none` restores the 0.2.15 re-dispatch of every finding.
- Duplicate findings count once.
- Past the cap, re-reported items match by id and severity.
- A finding's stop level sticks until a round resolves it.
- An over-cap review keeps the last round's number.
- New state refusals (exit 2) catch a hand-edited or damaged `review_budget`.

See `CHANGELOG.md`.

**v0.2.15** — a patch release on v0.2.14: the review budget records a finding's identity as `id_digest` instead of `id_key`, which gitleaks' default `generic-api-key` rule reported as an API key in every `conductor-state.json` (a state written by 0.2.14 still loads and is rewritten); and `post-state-write.sh` no longer demands `post_deployment` on a 5 -> 7 transition when optional Phase 6 was never entered, as `schemas/gate-contract.json` already said. v0.2.14 was a patch release on v0.2.13: review rounds are capped per gate and every external validation is time-boxed (`scripts/review-budget.py`, `review_budget` in `lib/budget-defaults.yaml`), and at the cap any open CRITICAL finding stops the run (rule D1); every kernel ask point has a documented unattended behaviour (`lib/unattended-ask-points.json`, `docs/UNATTENDED.md`), and the research agent stops asking in an unattended run; contract consumer tests pin bulletproof-memory's MCP tools manifest and event-router's events/v1. v0.2.13 was a docs-only patch release on v0.2.12: the `dashboard-integration` skill describes the shipped integration (the conductor writes `conductor-state.json`, and the BPS.ai Dashboard in the Bulletproof suite shows it) instead of a "conductor-dashboard" that was never published. v0.2.12 made skill mining find the Qdrant key file under `$HOME` (the old default quoted `~`, so it was never expanded), and the context-management skill names context-guard's tool and state folder as a plugin install exposes them (`mcp__plugin_context-guard_context-budget__context_budget`). v0.2.11 made the agents that use memory list each memory tool under both server registration names (`mcp__claude-memory__*` and `mcp__bulletproof-memory__*`), so they work with the bulletproof-memory server as its docs register it. v0.2.10 changed behaviour: `stream-init.sh` refuses an init config whose `n8n_url` differs from the `N8N_URL` environment variable, `stream-state-mutate.sh` refuses every mutation when the Python module `jsonschema` is not installed, and `skill-promote-patch.sh` only applies a patch to an existing `~/.claude/skills/<slug>/SKILL.md`. v0.2.0 added the gate-contract enforcement work, declared agent tool allow-lists, a fail-closed Gemini validator path, and the audit-emitter substrate-trust fix. See [`CHANGELOG.md`](CHANGELOG.md), including its **Known issues** section, before upgrading. Stream-mode primitives remain experimental.

See [`API.md §11 Versioning Rules`](API.md) for how semver applies to each part of the surface.

---

## Known issues in this release

- **A spawn whose state update fails still reports success.** `lib/stream/stream-spawn-workflow.sh` ignores the exit status of `stream-state-mutate.sh` and prints `{"ok":true}`, so when the mutate fails the spawned workflow is missing from the parent's `spawned_workflow_ids` with no error shown. The one known cause, the first append with `jsonpatch` installed (a known issue of 0.2.8), is fixed in 0.2.9; the ignored exit status is not.
- **Skill promotion's terminal check is not a boundary against a pseudo-terminal.** `scripts/skill-promote.sh` and `scripts/skill-promote-patch.sh` read APPROVE/REJECT only from a terminal, but a process that allocates one (`script`, `expect`) can still answer. Pair them with a permission rule that prompts for those scripts (`SECURITY.md`).

## Security

Security issues: see [`SECURITY.md §17.2`](SECURITY.md) for the coordinated disclosure policy. Do **not** open public issues or PRs for vulnerabilities.

---

## License

[Apache-2.0](LICENSE). The kernel bundles no third-party packages, so the SBOM ([`sbom.cdx.json`](sbom.cdx.json)) lists the kernel as its single root component with no bundled dependencies. At run time its scripts use operator-provided tools (`bash`, `python3`, `jq`, `sqlite3`, `curl`, `uuidgen`; the optional `mcp` Python package for `scripts/code-mode-audit-mcp.py`); see [`docs/SBOM.md`](docs/SBOM.md).

---

## Acknowledgments

The kernel is extracted from a private orchestration system that powered tier-classified multi-agent development workflows since 2024. The OSS release is the canonical home of the orchestration contract; the originating system continues as one of several domain-plugin consumers.
