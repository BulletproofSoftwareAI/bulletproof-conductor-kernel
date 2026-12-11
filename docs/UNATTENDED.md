# Unattended runs (kernel ask points)

A domain conductor such as conductor-dev can run with nobody at the keyboard: headless `claude -p`, CI, an explicit `--unattended` flag, or `CONDUCTOR_UNATTENDED=1`. The domain plugin decides the mode, records it in its state as `run_mode`, and starts every dispatch prompt with `RUN_MODE: unattended`. For the dev domain, see conductor-dev `docs/UNATTENDED.md`.

In that mode nobody can answer a question. So every place in the kernel's agents, canonical dispatcher block, skills and playbooks that would ask, confirm with, escalate to or wait for a person has a documented unattended behaviour. The table is `lib/unattended-ask-points.json`. Each entry has one of three behaviours:

- **default**: the run continues with the documented default. The conductor appends `{ask_point, behaviour, decision, at, phase}` to `run_mode.decisions`, and the final report lists it for sign-off.
- **hard_stop**: used only for a risky action. Allowed risks are `destructive`, `security`, `hard_limit`, `human_only`, `spend`, `operator_only_command`, and `no_input`. The action is not taken. The conductor records `run_mode.stopped` with the reason and stops.
- **not_an_ask**: the wording matched, but nothing waits on a person. Examples are an event name, a counter, a rule that forbids asking, and a notice sent without waiting.

This follows the settled intent for unattended runs: the conductor stops only for risky actions, plus a final human sign-off after the work. A failure is never turned into a pass. A step that runs out of attempts, a validation error, or a gate that did not run stays unsatisfied and is named in the final report.

`tests/test-unattended-ask-points.py` scans `agents/`, `commands/`, `lib/`, `skills/` and `workflows/` for asking language. It fails on any line the table does not cover, so a new ask point fails CI until someone classifies it. It also fails on a stale entry, on a hard stop without an allowed risk and a reason, and on an id missing from this page. The same test file ships byte-identical in conductor-dev.

The canonical dispatcher block (`lib/dispatcher-core.md`) is not changed by this. Its escalation points are classified here, and conductor-dev classifies its own copy in `commands/conduct.md`.

## The table

| Ask point | Where | What it waits for | Unattended | What happens |
|---|---|---|---|---|
| `validator-crash-retries` | `agents/completeness-validator.md` | A decision after the completeness validator crashes twice. | default | Record completeness validation as not run (never a pass), continue independent work and report it; the gate that needs it stays unsatisfied. |
| `critic-hard-limit-violation` | `agents/critic.md` | A person after the critic finds a hard-limit or prohibited-behaviour violation. | hard_stop (hard_limit) | The gate goes BLOCKING and the workflow halts with the evidence; nothing further runs until a person resumes it. Reason: `UNATTENDED-HARD-LIMIT-VIOLATION`. |
| `gemini-fail-escalate` | `agents/gemini-validator.md` | A decision after a Gemini FAIL verdict. | default | Re-dispatch within the attempt limits; after that, mark the step failed with all findings, continue independent work and report it. The verdict is never recorded as a pass. |
| `gemini-error-major` | `agents/gemini-validator.md` | A decision when Gemini validation errors at MAJOR/CRITICAL. | default | The step stays blocked and is recorded as ERROR (never a pass); the run continues with independent work and the final report names the unvalidated step. |
| `recovery-escalated-event` | `agents/recovery-engine.md` | Nothing: the name of an audit event. | not_an_ask | An event name; it waits on nobody. |
| `recovery-escalations-counter` | `agents/recovery-engine.md` | Nothing: a state counter. | not_an_ask | A counter; it waits on nobody. |
| `research-unattended-rule` | `agents/research.md` | Nothing: the rule that replaces asking in an unattended run. | not_an_ask | Restates the unattended behaviour of the research agent; it waits on nobody. |
| `research-scope-clarify` | `agents/research.md` | Clarification of an ambiguous research request, and a choice between research angles. | default | Set the scope from the description and PRD, state the chosen scope at the top of the output, and list the assumptions. |
| `research-company-profile` | `agents/research.md` | A company profile or context before writing product documents. | default | Skip the question; use the General profile plus the context in the description and PRD. |
| `research-company-profile-missing` | `agents/research.md` | Company context when no profile exists. | default | Skip the prompt; use the General profile and list the assumptions. |
| `research-context-loading` | `agents/research.md` | Company profile or context (workflow diagram). | default | Same as research-company-profile: proceed with the General profile. |
| `research-brd-intent` | `agents/research.md` | The stakeholder's intent (Section 3.6) before the BRD is finalised. | default | Write Section 3.6 from the BRD's own objectives, users and constraints, marked as derived in an unattended run with its source sections and needing human sign-off; the conductor's intent step then records it derived: true. |
| `research-notify-completion` | `agents/research.md` | Nothing: a completion notice. | not_an_ask | A notice sent without waiting for an answer; in an unattended run it becomes part of the agent's output. |
| `research-notify-brd-saved` | `agents/research.md` | Nothing: tells the user where the BRD was saved. | not_an_ask | A notice sent without waiting for an answer; in an unattended run it becomes part of the agent's output. |
| `retrospective-promotion-control` | `agents/retrospective.md` | The operator's APPROVE before a drafted skill is promoted. | hard_stop (operator_only_command) | The retrospective only drafts; nothing is promoted unattended (the promotion scripts exit 1 without a terminal). Reason: `UNATTENDED-OPERATOR-COMMAND`. |
| `spec-alignment-ambiguous` | `lib/dispatcher-core.md` | Answers to the spec-alignment reviewer's AMBIGUOUS items. | default | Re-dispatch the architect once with the ambiguous items, resolving each from the BRD or else by the most conservative reading inside the PRD's scope; record the resolutions in spec_alignment.issues and run_mode.decisions. |
| `readback-questions` | `lib/dispatcher-core.md` | Answers to the implementer's readback questions. | default | Answer each from the BRD, architecture and specs; where they are silent, give the most conservative answer inside the PRD's scope and record it. |
| `gemini-verdict-escalate` | `lib/dispatcher-core.md` | A decision after a second Gemini FAIL. | default | Mark the step failed with all findings, continue independent work and report it; never recorded as a pass. |
| `gemini-error-pause` | `lib/dispatcher-core.md` | A decision when Gemini validation errors (STANDARD pauses, MAJOR/CRITICAL blocks). | default | Do not pause. Record ERROR (never a pass). STANDARD continues with the error in the final report; at MAJOR/CRITICAL the step stays blocked and is reported like a failed gate. |
| `remediation-attempt-3` | `lib/dispatcher-core.md` | A decision after a third failed remediation attempt. | default | Mark the step failed with the full finding history, continue independent work and report it; the gate stays unsatisfied. |
| `remediation-loops-exhausted` | `lib/dispatcher-core.md` | A decision after two remediation loops leave findings open. | default | Mark the step failed with the unresolved findings, continue independent work and report it; the gate stays unsatisfied. |
| `max-retries` | `lib/dispatcher-core.md` | A decision after two retries. | default | Move the task to failed_tasks with its history (the retry policy's dead-letter path), continue independent work and report it. |
| `recovery-unclassifiable` | `lib/recovery-playbook.yaml` | A decision on an error the recovery engine cannot classify. | default | Move the task to failed_tasks with the error, continue independent work and report it. If no work remains that does not depend on it, the run ends and the final report names the error. |
| `unavailable-agent-notice` | `skills/agent-capabilities/references/routing-rules.md` | Nothing to answer: a notice that an external agent is unavailable (the tier rule then decides continue or block). | not_an_ask | The notice goes into the run's output and final report; the tier-conditional continue-or-block rule applies unchanged, and the skipped gate is never a pass. |
| `context-handoff-no-ask` | `skills/context-management/SKILL.md` | Nothing: the rule forbids asking. | not_an_ask | Already unattended-safe: hand off and continue. |
| `context-critical-no-ask` | `skills/context-management/references/budget-thresholds.md` | Nothing: the rule forbids asking. | not_an_ask | Already unattended-safe: hand off and continue. |
| `recovery-exhausted-event` | `skills/event-automation/references/event-taxonomy.yaml` | Nothing: the description of an audit event. | not_an_ask | An event description; it waits on nobody. |
| `retry-user-intervention` | `skills/retry-policy/SKILL.md` | Retry, skip or abort for a task that needs user intervention. | default | Do not wait: take the Dead Letter Queue path (move the task to failed_tasks and continue). A security issue or critical failure still halts (escalation paths 4 and 5). |
| `retry-attempt-3` | `skills/retry-policy/references/retry-policy.yaml` | A decision on the third attempt. | default | Move the task to failed_tasks with full context, continue independent work and report it. |
| `retry-major-failed-tasks` | `skills/retry-policy/references/retry-policy.yaml` | Resolution of failed tasks before a MAJOR workflow can complete. | default | Failed tasks stay in failed_tasks and are listed in the final report; a MAJOR workflow with unresolved failed tasks does not report success. |
| `self-healing-escalate` | `skills/self-healing/references/recovery-playbook.yaml` | A decision after self-healing is exhausted. | default | Move the task to failed_tasks with full context, continue independent work and report it. |
