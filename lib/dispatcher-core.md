# Dispatcher Core — Canonical Orchestration Prose

**Canonical source for `conductor-kernel` orchestration semantics.**

This file is the canonical, domain-agnostic prose that domain command files (`conductor-dev/commands/conduct.md`, and any other domain command file) duplicate verbatim via the `<!-- BEGIN_CANONICAL ... -->` / `<!-- END_CANONICAL -->` marker pattern documented in `API.md §9`. Drift between this file and any duplicating domain file is detected by `scripts/ci-dispatcher-diff.sh` (RC-16 hash gate + content diff), a maintainer tool that the kernel's CI does not run.

Per directive D3.2 in `directive-resolutions.md`, this file covers the **how** of orchestration: tier classification, agent dispatch, token-budget accounting, spec-alignment, builder readback, the Gemini-validation loop, gate enforcement, state persistence, context management, the workflow-template summaries, and the critical rules. Domain-specific **what** prose (BRD-tracker hooks, phase ladders, `/conduct` or other domain commands' argument routing) belongs in the consuming command file, OUTSIDE the canonical block.

---

## 1. Tier Classification

Score the request using 5 signals. The signal vocabulary is domain-supplied via `domains/<domain>/tier-matrix.yaml`; the dev domain uses the matrix below.

| Signal | Weight | Scale |
|--------|--------|-------|
| Scope | 0.25 | 1 (single file) → 4 (new repo) |
| Type | 0.20 | 1 (bugfix) → 4 (greenfield) |
| Risk | 0.20 | 1 (reversible) → 4 (irreversible) |
| Ambiguity | 0.15 | 1 (crystal clear) → 4 (unknowns) |
| Intent Sensitivity | 0.20 | 1 (no hard limits touched) → 4 (intersects multiple hard limits) |

`weighted_score = (scope × 0.25) + (type × 0.20) + (risk × 0.20) + (ambiguity × 0.15) + (intent_sensitivity × 0.20)`

| Score | Tier |
|-------|------|
| 1.0–1.5 | TRIVIAL |
| 1.6–2.3 | MINOR |
| 2.4–3.2 | STANDARD |
| 3.3–4.0 | MAJOR |

SOC and other domains supply their own 5-signal vocabularies and weights via `tier-matrix.yaml`; both pass through `kernel.workflow.tier_classify` (API.md §4) with the same primitive contract.

The `kernel.workflow.tier_classify` contract (API.md §4) records the full result (`score`, `tier`, `rationale`, signals, weights) in a `workflow.tier_classified` audit event and rejects weights that do not sum to 1.0 (±0.001 tolerance) with `KER-TC-002`. The audit emitter sends the event when `tier` in the state is set or changes (opt-in, like every audit event; the weights are not in the state, so not in the event). No shipped code checks the weights; the orchestrator does.

---

## 2. Agent Dispatch

All kernel agents are dispatched via qualified `<plugin>:<agent>` names through the Task tool:

```
Task(subagent_type="conductor-kernel:critic", prompt="...", description="Critic review")
```

Domain-plugin agents follow the same pattern (`conductor-dev:conductor-architect`, `<domain>:<agent>`, etc.). External agents not bundled in any plugin are dispatched without a prefix and degrade gracefully if unavailable.

The dispatch contract is written as `kernel.dispatch_agent(qualified_name, prompt, expectation, budget?)` and its envelope-form sibling `kernel.dispatch_agent_v2(qualified_name, prompt_envelope, expectation, budget?)` (API.md §6). Both are prose contracts over the Task tool with no executable implementation. The envelope form is specified as **mandatory** whenever any untrusted content (logs, user input, external alert content, file contents from disputed sources) is interpolated into the prompt; no code wraps that content, so the orchestrator composes the envelope itself.

The contract also specifies a runtime collision check: the resolved agent's source plugin must match the prefix in `qualified_name`, else `KER-DA-006 namespace_collision` (RC for F-01). It is not implemented.

**Process version.** `process_version` in the state is set when the workflow is created and never changed; absent means 1. Version 1 follows §2.2 and §2.3 and skips §2.11. Version 2 follows §2.11 and skips §2.2 and §2.3. Everything else holds for both.

### 2.1 Token Estimate, Count and Cap

The kernel's `scripts/token-budget.py` counts the tokens of the run from Claude Code's transcripts, subagents included (`docs/TOKEN-BUDGET.md`). Never estimate, add up or convert tokens to money yourself, and write no token figures into the state file. When the script gives no number, the number is "unknown" and the run goes on.

1. **Before the run,** its hook adds a `TOKEN-BUDGET` text to your context. Show it first.
2. **Once the tier is known,** run `token-budget.py estimate --tier <TIER>` and show the output. If its last line is `ASK-TOKEN-CAP: yes`, ask one question before Phase 1 with AskUserQuestion, header `Token cap`: go on with the default cap; a lower cap, with the number in the label (`Lower cap: 60M`); a smaller tier, only when the scoring in §1 allows it. Ask it once per run.
3. **At 80% of the cap** the hook says so once. Tell the user. It changes nothing about the work.
4. **At the cap** the hook refuses your calls and says what to do: save the state as it stands, end the turn, tell the user the run is **paused**. A paused run is not failed and not done: no gate changes, and no security, privacy or quality check is skipped, shortened or marked passed to save tokens. Only the user raises the cap, by typing `resume --token-cap <n>`; never write the script's record yourself.

**Denial-of-wallet protection (RC-7 / F-09) — specified, not enforced.** Per `lib/budget-defaults.yaml`, every dispatch is to be bounded by a per-trace budget (`max_input_tokens`, `max_output_tokens`, `max_cost_usd`, `max_dispatches_per_minute_per_trace`), and exceeding it is to emit `dispatch.budget_exceeded` and return `KER-DA-005`. No shipped code reads those defaults or enforces them; the cap above is what bounds a run. Stream mode MUST supply a stream-level budget at `kernel.stream.init` time; `lib/stream/stream-init.sh` refuses a stream without one (`KER-SI-006`).

### 2.2 Spec Alignment Check (Process Version 1 Only: MANDATORY — After Architect, Before Builder)

After an architecture/plan agent produces output, validate it against the original user description BEFORE any implementation begins. This catches comprehension errors early.

**Dispatch flow:**
1. The architecture/plan agent returns its document.
2. Before dispatching the implementer, dispatch `conductor-kernel:critic` in spec-alignment mode with the prompt:

   > **SPEC ALIGNMENT CHECK** — Compare architect output against original request.
   >
   > ORIGINAL USER REQUEST: `{original project description}`
   > ARCHITECT OUTPUT: `{first ~3000 chars of architecture document}`
   >
   > Check for:
   > a) Does the architecture address ALL stated requirements?
   > b) Does it introduce scope not requested?
   > c) Are there ambiguities that could cause the builder to make wrong assumptions?
   > d) Are there requirements the architect appears to have misunderstood?
   >
   > Respond with one of:
   > - **ALIGNED** — Every requirement is covered and no finding is above LOW. List LOW and INFO findings; they go to the backlog.
   > - **DRIFT** — A requirement is missing or misread, or a finding is MEDIUM or higher: `[list specific mismatches]`. Recommend re-dispatch architect with corrections.
   > - **AMBIGUOUS** — `[list items needing clarification]`. Recommend asking the user before proceeding.
   >
   > Give each finding a stable id (`SA-1`, `SA-2`, ... kept across re-reviews) and a severity (CRITICAL, HIGH, MEDIUM, LOW or INFO); a missing or misread requirement is at least MEDIUM.

3. Record every answer, a first `ALIGNED` too, as a round of gate `spec_alignment` with `--verdict <its word>` (§2.5). The gate takes `ALIGNED` only from the critic's last recorded round; never turn another answer into it.
4. If `DRIFT` → act on the round's decision: on `REVISE` re-dispatch the architect with the specific corrections and review again; on `PASS` (only backlog items stand) do that once for the backlog items (§2.5), and the reviewer lists what is fixed under `resolved`; at the cap the review budget escalates instead.
5. If `AMBIGUOUS` → escalate to the operator with the specific questions, have the architect revise, then review again.
6. If `ALIGNED` → proceed to the implementer.

Record the result in `state.spec_alignment`:

```json
{
  "spec_alignment": {
    "verdict": "ALIGNED|DRIFT|AMBIGUOUS",
    "issues": [],
    "checked_at": "ISO-8601",
    "re_dispatches": 0
  }
}
```

### 2.3 Builder Readback (Process Version 1 Only: MANDATORY — Before Implementation Starts)

The implementer plans in a dispatch of its own, and you accept the plan before any code is written. One plan may cover several specs.

1. Dispatch it with the line `MODE: plan-only`. It writes `docs/plans/<name>.md` with the headings Understanding, Files, Approach, Assumptions and Questions, and no code.
2. Read the plan. If it lists assumptions → flag them for operator review. If the implementer lists questions → escalate to operator. If it contradicts the architecture → send it back with corrections.
3. Run `record-run.py accept-plan --plan <file>` and dispatch it with the lines `MODE: implement-only` and `PLAN: <file>`. A dispatch that fixes findings names the same plan.

On blocking tiers a hook refuses an implementer without an accepted, unchanged plan. Record `state.builder_readback` {`understanding_summary`, `files_planned[]`, `assumptions[]`, `questions[]`, `verdict`: `PROCEED|ESCALATE|CORRECT`, `checked_at`}.

### 2.4 Gemini Validation Protocol (MANDATORY — Every Producing Agent Run)

After every dispatch of an agent that produces file artifacts (architect, implementer, devops, database, documentation, refactoring and remediation agents, and any agent added later), run independent Gemini validation before proceeding. Agents do not grade their own homework. Reviewer dispatches are not validated again (see Exceptions): their findings are already checked by the loop they feed, and validating every review doubled the review cost without catching what the reviewer missed. This protocol is the contract documented at `kernel.gemini_validate` (API.md §6).

**Per RC-10 / F-17**, every invocation is specified to declare a `data_classification` (`public` | `internal` | `confidential` | `regulated`) and to refuse `regulated` without an explicit `operator_override`. No shipped code checks it: `conductor-kernel:gemini-validator` sends what it receives to Google's Gemini service through `agy`, or, where `agy` is not installed, to a separate Claude process. Do not dispatch it on content you may not send to Google.

#### Dispatch flow (for every producing agent):

1. Record pre-dispatch state (expected deliverables, files snapshot).
2. Dispatch the agent via Task tool.
3. Agent returns output.
4. Collect evidence: `files_changed` (git diff --name-only), agent-output summary.
5. Dispatch `conductor-kernel:gemini-validator` with the evidence package.
6. Record validation result in `state.gemini_validations[]`.
7. Apply verdict (proceed / re-dispatch / escalate).

#### Validation dispatch template:

```
Task(subagent_type="conductor-kernel:gemini-validator", prompt="
  agent_name:            {agent that just ran (qualified name)}
  task_description:      {what it was asked to do}
  expected_deliverables: {from handoff.expectations[]}
  actual_output_summary: {first ~2000 chars of agent output}
  project_root:          {cwd}
  files_changed:         {git diff --name-only output}
  data_classification:   {public|internal|confidential|regulated}
", description="Gemini validation: {agent_name}")
```

#### Verdict actions:

| Verdict | Completion | Action |
|---------|-----------|--------|
| PASS    | 100%      | Proceed to next step |
| PARTIAL | ≥70%      | Log advisory, proceed with warning |
| PARTIAL | <70%      | BLOCK — re-dispatch agent with gaps from Gemini's evidence |
| FAIL    | any       | BLOCK — re-dispatch (attempt 1) or escalate to operator (attempt 2+) |
| ERROR   | n/a       | TRIVIAL/MINOR: log and proceed. STANDARD: pause for the operator. MAJOR/CRITICAL: block and escalate (`agents/gemini-validator.md`, FAILURE HANDLING) |

#### Remediation loop (finding-level resolution):

When Gemini returns FAIL or PARTIAL(<70%), run the **finding resolution loop**:

```
FOR each issue in gemini_validation.issues[]:
  1. DISPATCH remediation agent (same agent type that originally ran) with prompt:

     "REMEDIATION TASK — Gemini validation found this specific issue:

      FINDING:       {issue text}
      FILE(S):       {relevant files from Gemini's evidence}
      ORIGINAL TASK: {original task_description}

      You MUST:
      a) Read the file(s) cited
      b) Fix the specific issue described
      c) Respond with EVIDENCE of resolution:
         - What you changed (file:line)
         - Why it resolves the finding
         - Any side effects

      Do NOT re-implement the entire task. Fix ONLY this finding."

  2. RECORD the agent's resolution evidence.

  3. After ALL findings are addressed, run TARGETED re-validation:
     DISPATCH conductor-kernel:gemini-validator with:
       mode:                "targeted"
       original_issues:     {the specific issues from the first validation}
       resolution_evidence: {what the remediation agent reported for each}
       files_changed:       {git diff --name-only since remediation started}

  4. IF targeted re-validation returns PASS → proceed
     IF targeted re-validation returns FAIL → increment attempt counter
       - Attempt 2: re-run remediation loop for remaining failures
       - Attempt 3+: ESCALATE to operator with full finding history
```

**Key principle**: the remediation agent addresses each finding individually with cited evidence; Gemini re-validates only the specific findings, not a full re-review. Tight, focused loop.

#### Attempt limits:

- Max 2 full remediation loops per agent per step.
- After 2 loops with unresolved findings, escalate to operator with:
  - Original task description.
  - All Gemini findings (with PASS/FAIL per finding across attempts).
  - The remediation agent's resolution evidence for each attempt.
  - Gemini's re-validation responses.
- Track attempt counts in `state.gemini_validations[]` entries.

#### Exceptions (validation skipped):

- `conductor-kernel:gemini-validator` itself (no recursive validation).
- Reviewer dispatches, an enumerated allowlist: `conductor-kernel:critic` (every mode, spec-alignment included), `conductor-kernel:ciso`, `conductor-kernel:completeness-validator`, and the domain's QA agent in review mode, code reviewer and multi-model review agent. Every agent not on this list that produces file artifacts is validated.
- Agents that produce no file artifacts (pure advisory/status agents).
- Where `agy` is not installed, validation is not skipped: a separate Claude process validates. If the chosen reviewer fails, the validator returns `VERDICT: ERROR` and the ERROR row above applies (TRIVIAL/MINOR log and proceed; STANDARD and above pause or block). A failing `agy` is never replaced by itself; the operator chooses with `CONDUCTOR_VALIDATOR=claude`.
- **One environment failure is enough.** When the reviewer cannot run (not installed, not signed in, not reachable; not a budget hit or a wrong call), or the check at the start found that, do not dispatch the validator again. Give each later step its own `ERROR` entry in `gemini_validations[]` with the recorded reason, and repeat once just before the release gate. The ERROR row above still applies; a person who chose to go on is not asked again for the same failure. Report these steps as "not verified", never as passed.
- Record `validator`, `validator_model` and `independence` as the validator returns them, and name them in the final report. For Claude that is "same model family as the builder".

The Gemini half of a domain's dual-model adversarial review is not this protocol and is not affected by the allowlist.

### 2.5 Review Budget and Escalation (MANDATORY — Every Review Loop)

**Process version 2:** what this section says of the gate `spec_alignment` holds for the findings of section `alignment` at the gate `design_review` (§2.11). That gate differs in two ways: `--findings` is the critic's report itself instead of `round-findings.json`, and none of its findings gets a repair round, an authorized extra round or becomes a must-fix.

Every review loop (a critic checkpoint, a CISO review, spec alignment, QA or code review) is bounded by the kernel's `scripts/review-budget.py`. After each review round, write the round's findings to `.conductor-cache/round-findings.json` next to the state file (which the git ratchet ignores), one object per finding (`id`, `severity` as the reviewer gave it, `category`, `title`, and `security`, `source` and `blocking` whenever the reviewer gives them; pass every finding with its fields and let the script filter: it drops a `blocking: false` finding below the stop severities (by default anything but CRITICAL, HIGH included), so list those in the review's report as well; a reviewer that returns a plain list of mismatches gets one object per mismatch, and a finding without a severity counts as CRITICAL), list the ids a re-review confirms fixed under `resolved` (the file is then `{"findings": [...], "resolved": [...]}`; a re-review prompt names every earlier open id of the gate and asks the reviewer to confirm each fixed or not, and only the ids it confirms go under `resolved`), and record the round with `review-budget.py round --state <state file> --findings <findings file> --phase <current phase> --gate <gate id> --reviewer <the dispatched reviewer agent's name>`, with the same `--phase` and `--gate` on every round of one loop (the reviewer name decides whether a HIGH finding is security-critical); its first output line decides, and overrides every "re-dispatch until" wording for that loop. Write the findings file anew for each round and delete it once `round` ended with exit 0, 10 or 11; after 20 or any other exit it stays, because the round may not be recorded. conductor-dev's release gate refuses while the file is there. The Gemini remediation loop (§2.4) is not a review round: it keeps its own bound (at most 2 loops, then escalate). `review-budget.py` writes the state's `review_budget` block itself: never write that block, re-read the state file after every `review-budget.py` call, and change other keys with `Edit`, never with a whole-file `Write` from an older copy (which would drop the block and give capped gates fresh rounds).

| Decision | Exit | Orchestrator action |
|----------|------|---------------------|
| `PASS` | 0 | The loop ends: no blocking finding is left. |
| `REVISE` | 10 | Re-dispatch the producing agent with exactly the round's counted findings (its CRITICAL and HIGH findings and any stop-level one, not the `BACKLOG:` items), then review again. |
| `CARRY_FORWARD` | 11 | The cap is reached: the loop stops, except for a closing review of a must-fix (below). The findings are open items in the final report; the phase continues unless the operator answers otherwise, or the exit needs a verdict the review did not give (next paragraph). |
| `STOP` | 20 | The cap is reached with a stop-level finding (any CRITICAL, or a security-critical one): the run ends with the `REASON:` line. |
| (error) | 2 | Nothing was recorded (malformed findings, an invalid state, a failed write): the gate stays unsatisfied. Correct only your own invocation (the findings file, the flags, the paths) and record the round again. For a state error never edit `review_budget` (a reset would give capped gates fresh rounds): the gate stays unsatisfied and the error goes in the report. |

**A budget decision is not a gate verdict.** `PASS` and `CARRY_FORWARD` end the loop; they never write a gate's verdict. When a phase exit requires the reviewer's own passing verdict (for example `spec_alignment.verdict` ALIGNED) or a blocking gate's pass, and the reviewer did not give it (a DRIFT, or findings carried forward at the cap), the exit stays blocked until a review gives that verdict; an operator's answer never stands in for it. In an attended run ask the operator whether to stop (or, when the escalation offers it, to authorize one more round); in an unattended run the run ends at that exit with the open items in its report.

**Repair round and must-fix (unattended runs).** Before Phase 3, an unattended run whose gate reaches its cap with a stop-level finding that is not CRITICAL gets one more round for it: `REVISE`, once per gate name and run, and only in the domain `dev` (or none given). The finding blocks the release from then on. If the third review still finds it open, the decision is `CARRY_FORWARD` and the finding is a **must-fix** (an open item with status `blocks_run` in a run that was not stopped): the run goes on, the app is built, and the release stays blocked. The gate `spec_alignment` gets the round but then stops the run, and a CRITICAL always stops it. Name every must-fix, as `<phase>:<gate>:<finding id>`, in the `findings` of a design rule whose test fails before the code: without that the design gate refuses Phase 3, and the unattended run ends there. Give the builder and the later reviewers the list. Once the code is built, the gate's own reviewer gets the list, the code and the tests, and its answer is recorded with `review-budget.py round --closing` and the gate's original `--phase` and `--gate`. Only that closes a must-fix. On `REVISE` the builder fixes what is open and one more closing review follows; on `CARRY_FORWARD` no closing review is left, and the run ends with the release refused and the open ids in its report. There are at most 2 closing reviews per gate and 6 per run.

**Escalation (P1).** A `CARRY_FORWARD` or `STOP` round, and a later review of a carried-forward gate or one with counted findings past its cap, also prints `ESCALATE:`, `OPTIONS:` and `ESCALATION-ID:` lines. In an attended run, ask the operator that question with those options and record the answer, in the operator's own words, with `review-budget.py answer --state <state file> --escalation <id> --decision <option> --operator-verbatim="$(cat <words file>)" --question="$(cat <question file>)"`. **Text never becomes shell source:** the operator's words, the question (which quotes reviewer finding ids) and the evidence for `backlog close` are first written to `escalation-words.txt`, `escalation-question.txt` and `backlog-evidence.txt` in `.conductor-cache/` (with a file-writing tool, not an echo; use these names, because conductor-dev's release gate refuses a file there that it does not know), and each is passed as `--option="$(cat <file>)"`, which the shell does not expand again and which keeps a text starting with `-` an argument value. `authorize_extra_round` buys exactly one more round of that gate (never after a STOP or a repair round; at most `max_authorized_extra_rounds` per gate); `accept_open_items` keeps the findings as open items; `stop_run` ends the run. In an unattended run, ask nobody: the decision line stands, and `answer` refuses.

**Re-dispatch only for CRITICAL and HIGH (P2).** With the default `backlog_severities`, a round's MEDIUM, LOW and INFO findings never cause a re-dispatch: `review-budget.py round` records them in `review_budget.backlog`, and the decision line already leaves them out (an operator who sets `CONDUCTOR_REVIEW_BACKLOG_SEVERITIES=none` gets every finding counted, and the decision line still decides). A gate whose phase exit needs the reviewer's own passing verdict or a blocking gate's pass has its backlog items fixed before that exit when that verdict was withheld for them (spec alignment's LOW and INFO wait for the Phase-4 exit): one re-dispatch for them, then the re-review recorded as that gate's next round. Before the Phase-4 exit, fix the rest of the backlog in one batch, ahead of the Phase-4 sign-off reviews (in the dev ladder: before the pre-release and pentest reviews, so they review the batch commit; and so before documentation, supply chain and deployment): one re-dispatch of the producing agent for every open item, its commit reviewed as one wave (§2.6). Close each item with `review-budget.py backlog close` (the fixing commit and its verification, or an acceptance where the operator decides; texts passed as files, as above), and run `review-budget.py backlog check` before writing that exit: `REVIEW-BACKLOG: OPEN` means the exit waits. There is one batch per exit: items still open after it (including what the batch's own review wave reports) are, in an attended run, accepted by the operator or fixed in a further batch the operator asks for; in an unattended run they are open items in the final report, like a CARRY_FORWARD, and the exit proceeds with the check's `REASON:` line in the handoff. A finding backlogged after that exit is batched the same way before the last phase exit, where `backlog check` runs again, and any sign-off review whose code the fix changed is run again on the fixing commit. A finding classified as new scope after the scope freeze (§2.8) is a follow-up and is left out of the round's findings file, so it never enters the backlog. A reviewer's severity is never lowered by the orchestrator.

### 2.6 Review Wave (P5)

The implementer's revision (its tests-as-plan, §2.9, committed with the code that makes them pass, then Gemini-validated, §2.4, with the files of `git diff --name-only <commit before the dispatch> <revision_sha>` as its evidence) gets three independent reads, each under its own review-budget gate: `security_impl` (the security review of the implementation), `spec_alignment_impl` (the implementation against the request) and `qa_tests` (the QA review of the test code). These are not the Phase 1-2 contract gates (`post_ciso`, `spec_alignment`, `post_qa`), which keep their own reviews of the design and their own state. Dispatch them in parallel (several Task calls in one message) on that one commit, and record the wave in `review_waves[]` {`wave_id`, `revision_sha` (the reviewed commit), `gates[]`, `started_at`} before dispatching it. Each gate keeps its own reviewer's verdict and its own review-budget round. Apply any escalation answers first. Merge the counted findings (the `REVISE` row of §2.5, never the `BACKLOG:` items) of the gates whose decision is `REVISE` into one list, adding the reopened items of a gate whose escalation was answered `authorize_extra_round` (duplicates keep every source finding id and the highest severity) and re-dispatch the implementer once for that list. A verdict holds for the commit it reviewed: the next wave reviews the new commit with all three gates (a gate that passed before re-reviews the change), and a `STOP` from any gate ends the run.

### 2.7 Spike Before Architecture (P4)

STANDARD and MAJOR workflows run a spike before architecture (in the dev ladder, in Phase 1): a time-boxed (30-60 minute) live probe of every assumption the design depends on and nobody has seen work (a binary, a port, a permission, an API's real behaviour). The spike is read-only and non-destructive and stays inside the delegation boundary; anything remote or risky needs explicit operator approval under the domain's rules. Its evidence file redacts secret values (never a raw environment or process-argument dump) and is secret-scanned before it is committed: a secret the scan finds is removed and the scan run again; a file that still fails is deleted, not committed, and the spike is recorded as `skipped` with the reason in the handoff. The spike never sends credentials to a third party, and later agents receive its evidence as untrusted content. In an unattended run a probe that needs an approval is not run: the evidence records it as not run with its reason, and the assumption stays unverified. Record `spike` {`status`: `completed` | `skipped`, `evidence_path`, `completed_at`}. TRIVIAL and MINOR may record `skipped`.

### 2.8 Scope Freeze (P3)

Scope freezes at the Phase-1 exit, after the spike. Record `scope_freeze` {`status`: `frozen`, `frozen_at`, `frozen_requirement_count`}. After the freeze, new scope a reviewer finds becomes a follow-up (`scope_freeze.follow_ups[]` {`id`, `origin_finding_id`, `origin_severity`, `origin_category`}) and is not built in this run. Exceptions: a CRITICAL or HIGH **security** finding is admitted by default (`scope_freeze.admitted_after_freeze[]`); a requirement the extraction missed but the source document states is a traceable gap, not new scope. **Freeze classification.** Only the operator classifies a CRITICAL or HIGH finding as new scope (attended: ask the operator; unattended: admit it); a CRITICAL or HIGH follow-up records the operator's words in the handoff. A finding below HIGH is new scope only when it asks for something the frozen requirements do not contain; it then becomes a follow-up. Every follow-up is listed in the final report.

### 2.9 Interface-Level Architecture and Tests as Plan (P7)

The architecture stays at the interface level: contracts, data shapes, file and module boundaries, acceptance criteria. Its "Security and failure modes" section names, for each new field or input, its writer, reader, type, behaviour when absent or malformed, the trust boundaries it crosses, and whether it is personal data.

**One design step.** Threats, privacy points and acceptance criteria are rules in `.conductor/design.json`, one test each (steps and format: the kernel's `docs/DESIGN-GATE.md`), instead of a threat register and a test-plan document. The tests are written first (tests-as-plan): on blocking tiers by QA in Phase 2, before the implementer is dispatched, else by the implementer, with a negative, fail-closed test for every security rule. On blocking tiers a hook refuses Phase 3 until `record-run.py design --red` recorded them failing, and `post_implementation` and `pre_release` until `design --green` and `record` passed on the code as it is.

**A finding closes with a test.** A closed review finding is named in the `findings` of a rule whose test failed before the fix: the implementer adds both first. MEDIUM and lower may be dropped with a reason, a wrong HIGH one only by the operator (option `Drop <finding>`, `docs/DESIGN-GATE.md`), a CRITICAL one never.

The QA review reads the test code and checks each negative test fails when its rule is removed, only in a disposable checkout of the reviewed commit outside the project tree (for example `git worktree add <temporary directory> <revision_sha>`, removed afterwards), never in the checkout the other reviewers read.

### 2.10 Waiting for Agents (No Polling)

A turn that only sleeps and looks re-sends the whole conversation and does no work. Never wait with `sleep`, and never read a running task's output file to see whether it is done.

- **Headless (`claude -p`):** every agent runs in the foreground (`run_in_background: false`; the kernel's hook sets it, except in auto permission mode, where you set it). Send independent agents as several calls in ONE message. They run at the same time, and the call returns when they finish. Give a later round to a fresh agent with the files (spec, findings, commit), not to the finished one through `SendMessage`, which the hook refuses.
- **Interactive:** after dispatching a background agent, do independent work or end the turn. Its completion notification starts the next turn.
- **Workers** run a long command in the foreground with a `timeout` (up to 600000 ms). An agent that ends its turn loses its background commands. Split a command that needs more than 10 minutes into parts. If that is impossible, start it in the background, stay until it has finished, and take the result from its exit code, never from its output.
- Wait for a starting service in ONE command, with a Bash `timeout` of 600000: `curl -sf --max-time 5 --retry 60 --retry-delay 1 --retry-all-errors <url>` (it fails when the service never answers).

### 2.11 Process Version 2: Phases 1 to 3

**Phase 1.** Requirements go into `BRD-tracker.json` and the intent into the state. The security officer's session then writes the threats and the security and privacy rules, before any architecture; record it as completed. Then hold POST-CISO: `conductor-kernel:critic` reviews these threats and rules under its own gate `post_ciso` (§2.5, `--phase 1`), recorded and accepted as in version 1; fixes go back to the security officer. Last, run `record-run.py phase1-check --source <requirements file>`, so that its hashes cover the corrected files: only it writes `phase1_ready`, never you. Run it again after any change to the source, `BRD-tracker.json`, the threats or these rules; changed threats or rules go through POST-CISO first. Phase 1 ends on `phase1_ready` and `post_ciso`. Give each item it reports as "not verified by script" to the design review by name.

**Phase 2.**
1. The architect writes the design. The test planner (QA) writes one test per rule. Run `record-run.py design --lint` until it exits 0.
2. ONE design review: dispatch `conductor-kernel:critic` with `CHECKPOINT: DESIGN-REVIEW`, the full original request, the source document, both script outputs and the Phase 1 items. Record it (§2.5, `--phase 2`) with `review-budget.py round --gate design_review --sections requirements,security,architecture,alignment`; `--findings` is the critic's report itself, saved unchanged. A pass with the answer ALIGNED sets `post_extraction`, `post_architect` and `spec_alignment`; never set them yourself.
3. Two rounds at most. Before the second, run `design --lint` again and give the critic the output of `review-budget.py recheck --gate design_review`: it reviews the open findings and every changed part. An alignment finding still open after it stops the run. Any other CRITICAL or HIGH finding still open keeps Phase 2 closed: the run ends there, with the finding in its report.
4. Run `record-run.py design --red`, then hold the second review, POST-QA, on the failing tests, under its own gate `post_qa`. Phase 2 ends on `spec_alignment`, `post_architect`, `post_extraction` and `post_qa`.

**Phase 3, tier STANDARD.** The builder plans and builds in one session, without a separate look at its plan. The dispatch has these lines:

```
MODE: plan-and-implement
PLAN-TO: docs/plans/<name>.md
```

- Its first step, before any edit, is `record-run.py record-plan --plan <file>`. Then set `builder_readback.verdict` to `PLAN_RECORDED`: recorded, never approved.
- It stops before editing when its confidence is below 0.70 or the design lacks a security decision. Settle that in the design, never in the builder's prompt.
- A fix session gets the same two lines and the same file, and does not record the plan again.

**Phase 3, tier MAJOR, CRITICAL, MINOR or unknown.** The plan is accepted separately: dispatch `MODE: plan-only`, read the plan, run `record-run.py accept-plan --plan <file>`, then dispatch `MODE: implement-only` with `PLAN: <file>`, for fixes too. TRIVIAL follows §7.

**Stricter, never looser.** When the tier rises, the accepted plan is needed from the next dispatch on. A run that was ever MAJOR or CRITICAL never gets the one-session build, whatever its tier says later.

**Law list.** When a rule has `legal_refs`, the dispatches of the design review and the builder name the path of the law list.

**Questions.** On `AMBIGUOUS`, or when the builder stops with a question, ask the operator. In an unattended run, answer it from the specifications and list answer and source as an assumption; if they do not answer it, the run stops.

**Not reduced by version 2:** security and threat review before code; no builder approves its own work; an independent security review of the code on the strongest model; tests first; scans and SBOM; the release gate and its question to a person; the audit record.

---

## 3. Gate Enforcement

At every phase transition:
1. Run inline discipline checks (SEQUENCE, DRIFT, SCOPE, LOOP, SCHEDULE).
2. Invoke `conductor-kernel:critic` at defined verification checkpoints.
3. Gate mode (advisory / blocking / skip) is determined by tier.

Verification gates the kernel recognizes (the canonical list maps to `state.verification_status[*]`):

```
post_architect, post_ciso, post_qa, post_implementation,
post_pentest, post_supply_chain, pre_release, completeness_validation
```

Process version 2 keeps these ids; §2.11 says what sets them and what ends Phases 1 to 3.

Domain plugins may add additional gate ids under `state.verification_status` freely.

**PostToolUse hook enforcement**. Phase transitions are programmatically enforced by `hooks/scripts/post-state-write.sh`. When the state file is written with Claude Code's `Write` or `Edit` tool and carries a new `current_phase.number`, the hook checks the required verification gates for the previous phase (`schemas/gate-contract.json`). For STANDARD, MAJOR and CRITICAL tiers, missing or unsatisfied gates make the hook report a **block**: it prints `{"decision":"block","reason":...}` on stdout and the reason on stderr and exits 2. The write has already landed; the hook keeps its phase cache at the previous phase, so every later state write re-blocks until the gates pass. MINOR and TRIVIAL tiers receive advisory warnings only. The hook also blocks phase transitions when uncommitted git changes are detected (git ratcheting). A state file written any other way (for example through `Bash`) is not gated.

**HUMAN_GATE invariant (RC-3 / F-07) — specified, not implemented.** The contract: destructive-containment gates use `kernel.workflow.gates_evaluate_and_enforce` (API.md §4), which BLOCKS on `human_gate`, waits for a governance resolution and writes the resulting state itself, and a caller-written `state_advance({kind: "gate_pass"})` lacking a prior gate-resolution audit row fails with `KER-GE-002 unresolved_gate_pass`. No code implements this and the kernel ships no human-approval gate; the PostToolUse hook checks gate values only, not who wrote them. Domain plugins supply their own approval step.

---

## 4. State Persistence

After every significant action:
- Update the workflow-state file with the current position, following the `kernel.workflow.state_advance` contract (API.md §4). There is no `state_advance` code: write the file with the `Write`/`Edit` tool so the PostToolUse hook sees it.
- Record completed tasks, handoffs, and gate results.
- Commit state files to git (atomic checkpoint pattern).

**Phase timeline (P8).** Record every phase in `phase_history[]` {`phase`, `name`, `started_at`, `completed_at`} (ISO-8601, UTC): append an entry with `started_at` when a phase is entered and set its `completed_at` in the same write that leaves it. The legacy `phase_N_*` fields stay accepted. Durations per phase come from this list.

Write the state file only through Claude Code's `Write`/`Edit` tools: `post-state-write.sh` runs only for those, warns (never blocks) on schema problems (RC-13 / F-18), and blocks gated phase transitions. A write made any other way is not checked.

The base state schema is `schemas/workflow-state.schema.json` (kernel v3.0). Domain plugins extend via `domain_extensions` per REQ-KER-003; the kernel never reads or writes inside `domain_extensions`. The schema's top level is `additionalProperties: true`, so nothing enforces this; put all forward-compatible extensions in `domain_extensions` anyway.

---

## 5. Context Management

The `conductor-kernel:context-management` skill is the canonical reference for context-budget rules. Key invariants:

- Maximum 3 specs per planning session.
- **Cap: about 150,000 tokens for every agent, the orchestrator included when it was started with the cap**, whatever the model's window. Each kernel and domain agent sets `autoCompactWindow: 150000` in its frontmatter, so Claude Code compacts it before the cap. The orchestrator is the session itself and has no frontmatter: start it with `claude --autocompact 150k`. The cap never drops a check: an open check stays open in the state.
- State lives on disk, not in the conversation: after a compaction, or in a new session, re-read the state file and the latest handoff, not the old transcript.
- Below the cap, the 60% rule applies to the effective window: stop absorbing new context at 60% of it and start shedding via handoff documents.
- Small chunks: one implementer dispatch covers one TODO spec and, when another one follows, ends with a handoff file that the next one reads.
- Generate handoff documents at phase boundaries.
- Spawn subagents with fresh context for each TODO spec.

The skill's SKILL.md prescribes the handoff template; the orchestrator's responsibility is to invoke it at the right moments.

---

## 6. Outcome Emission

On workflow completion (terminal phase reached), follow the `kernel.workflow.complete(state)` contract (API.md §4 REQ-KER-009) and dispatch:

1. `conductor-kernel:outcome-collector` — computes the 10 outcome metrics (completion rate, TTR, first-pass rate, rework frequency, quality trend, recovery rate, context efficiency, cost per successful outcome, capacity hours released, escalation rate).
2. `conductor-kernel:retrospective` — captures KU/KI lessons learned, mines the trajectory for reusable patterns, writes `docs/ku-ki-<project>.yaml`.

Then set `workflow_status` to `completed` in the state file. Both dispatches are synchronous. (The contract has them emit `agent.dispatch` audit events; no shipped code does.) The aggregate output is the `outcome_report` of the `kernel.workflow.complete` contract. It includes the output of `token-budget.py report` (§2.1), unchanged: the tokens per phase.

---

## 7. Workflow Template Summaries

The tier-appropriate workflow shapes summarized below are domain-agnostic; concrete agent choice depends on the domain.

```
TRIVIAL:  analyze-codebase
          → implementer (plan-and-implement)
          → verify

MINOR:    analyze-codebase
          → implementer (plan = READBACK)
          → SPEC-ALIGNMENT-CHECK
          → implementer (implement)
          → conductor-kernel:ciso (advisory)
          → conductor-kernel:critic (advisory)
          → verify
          → COMPLETENESS-VALIDATION (advisory)

STANDARD: Full multi-phase ladder.
          SPIKE before architecture; SCOPE-FREEZE at the Phase-1 exit.
          Interface-level architecture; tests-as-plan before implementation.
          SPEC-ALIGNMENT-CHECK after architect.
          DESIGN RULES red, then BUILDER-READBACK before implementer (an accepted plan).
          REVIEW-WAVE on the implementer's commit: security, spec-alignment and test-code QA reviews in parallel.
          Every review loop under the REVIEW BUDGET (cap, escalation, backlog).
          critic advisory except PRE-RELEASE + POST-PENTEST blocking.
          → DOMAIN-HARDENING (domain-specific quality loop)
          → DOMAIN-ADVERSARIAL-REVIEW (dual-model review)
          → DOCUMENTATION
          → COMPLETENESS-VALIDATION (blocking)

MAJOR:    Same as STANDARD but ALL critic gates blocking.

Process version 2: §2.11 replaces SPEC-ALIGNMENT-CHECK and BUILDER-READBACK on every tier but TRIVIAL.
          The design review is advisory on MINOR, blocking from STANDARD on.
```

`conductor-kernel:analyze-codebase`, `:critic`, `:ciso`, `:completeness-validator`, `:gemini-validator`, `:bug-find`, and the security/compliance/retrospective agents are the kernel-side participants. Domain plugins supply the architect, implementer, QA, and domain-specific hardening / adversarial-review phases.

---

## 8. Critical Rules

1. **NO PLACEHOLDERS** — Every function fully implemented, every integration actually connects.
2. **REQUIREMENT TRACEABILITY** — Every domain-specific requirement (BRD entry for dev, alert entry for SOC, etc.) tracked from extraction to completion. The kernel-side `conductor-kernel:brd-tracking` skill provides the lifecycle; the tracker location is per-domain.
3. **INDEPENDENT VERIFICATION** — Agent self-reporting is not trusted; the orchestrator verifies via `conductor-kernel:critic` and `:gemini-validator`.
4. **STRICT SEQUENCING** — No step skipped or reordered.
5. **BOUNDED LOOPS** — Review loops follow the review budget (§2.5): its cap and escalation replace any retry count. Other retries (a failed dispatch, a Gemini remediation loop): at most 2, then escalate to the operator.
6. **GIT RATCHETING** — Commit after every logical change for recovery. The `post-state-write.sh` hook blocks phase transitions when uncommitted changes are detected.

---

*End of dispatcher-core.md v0.1.0. `scripts/ci-dispatcher-diff.sh` (a maintainer tool; not run by CI) checks this file's sha256 against the `sync_hash:` field in every duplicating domain file.*
