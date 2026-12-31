# bulletproof-conductor-kernel 0.7.1: system overview

This page describes bulletproof-conductor-kernel 0.7.1, released 2026-12-29. [`API.md`](../API.md),
[`SECURITY.md`](../SECURITY.md) and [`docs/`](../docs/) are the reference; where they differ from this page, they are right.

## What it is

conductor-kernel is a plugin for Claude Code. It holds the parts that every multi-agent workflow needs, so that a
domain plugin does not have to build them again. It has no slash command of its own. `conductor-dev`, the plugin for
software projects, is built on it and brings it along.

| Layer | Does |
|---|---|
| Domain plugin, such as conductor-dev | the command and the workflow |
| conductor-kernel | shared agents, gates, checks, state schemas |
| governance-plugin, optional | the audit trail |

## Five things it settles

1. **Dispatch.** A domain plugin calls a kernel agent by its full name, such as `conductor-kernel:critic`, and gets
   `PASS` or `FAIL` back.
2. **Validation.** A second model checks a result before it is accepted.
3. **Audit trail.** Events go to the governance plugin's database when it is there. For workflows this is off until you
   turn it on.
4. **State.** The progress of a run is in a JSON file, so it survives a restart of the conversation.
5. **Gates.** Hooks report a block when a phase starts before its gates have passed.

It ships 19 agents, among them `critic`, `ciso`, `gemini-validator`, `completeness-validator` and `research`, and 14
skills.

## What is code, and what is an instruction

| Code that runs | Instructions that a model follows |
|---|---|
| the hooks for phase gates and code gates | the size of a job |
| the recorded runs and the design gate | dispatch and retries |
| the token count and its cap | when a validation has to run |
| the budget for reviews | recovery after an error |

[`API.md`](../API.md) opens with a table that says which is which.

## Gates

- **Phase gates.** After each write of the state file with `Write` or `Edit`, `post-state-write.sh` looks whether the phases before it have
  passed their gates. At STANDARD, MAJOR and CRITICAL it reports a block; below that it warns.
- **Code gates.** When a project names its checks in `.conductor/checks.json`, a gate on code passes only with a recorded
  run of those checks. `scripts/record-run.py` runs them and writes the record.
- **Design gate.** The rules for security, privacy and acceptance are in `.conductor/design.json`, with one test each.
  The test has to fail before the code is written, and pass after it.

## The second opinion

The validator is Gemini through the `agy` command. Where `agy` is not installed, a separate Claude process does it.
That one is of the same model family as the builder, and the record says so. `CONDUCTOR_VALIDATOR=agy` or `claude`
sets the choice.

## What a run may use

- **Token cap.** On by default: 10 million tokens for TRIVIAL, 40 for MINOR, 120 for STANDARD, 200 for MAJOR. The
  numbers are judgment, not measurement. The count comes from Claude Code's own transcripts. At the cap the run
  pauses.
- **Budget per phase.** Each phase has a part of the cap. A phase that goes over it is reported.
- **Budget for reviews.** At most two closing reviews for one gate and six in one run.
- **Context cap.** Agents work with at most 150,000 tokens of context each.
- **Foreground agents.** In the main session of a conductor workflow, a hook refuses a foreground shell command
  that does nothing but sleep for ten seconds or more.

`scripts/run-report.py` tells afterwards what the run did.

## Stream mode

Eight scripts in `lib/stream/` react to events such as webhooks instead of running one job to its end. They are
experimental. They need n8n and a Qdrant store.

## Install

```
claude plugin marketplace add BulletproofSoftwareAI/bulletproof-marketplace
claude plugin install conductor-dev@bulletproof
```

This brings the kernel along. To build a domain plugin of your own, install `conductor-kernel@bulletproof`.
[`examples/example-domain/`](../examples/example-domain/) shows one from end to end.

## Known limits

- The phase hook sees the tools `Write` and `Edit` only. A state file that is written through the shell is not checked.
- Without `jq` no gate is checked, and a warning says so.
- One run per project folder.
- The token cap saves tokens. It is not a security control.
- The kernel has no approval step for destructive actions. That is the job of the governance plugin.
