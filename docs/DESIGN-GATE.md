# The design gate: failing tests before the code

On a STANDARD, MAJOR or CRITICAL run in the dev domain, Phase 3 starts only when the design's security, privacy and acceptance rules are tests that were recorded failing, and it ends only when they are recorded passing. `scripts/record-run.py` decides; `hooks/scripts/code-gate-runs.sh` asks it. MINOR and TRIVIAL runs, the domains `schemas/gate-contract.json` lists as `known_non_dev_domains` and work outside a workflow are not judged. A run that was judged once stays judged, whatever tier or domain a later write names; a MINOR run raised to STANDARD in Phase 3 is judged from that write on.

## In order

1. **Phase 2: write the rules** in `.conductor/design.json`, one test each, and the tests themselves.
2. **`record-run.py design --red`**: every test fails, before the code. Then write Phase 3 to the state.
3. **The builder plans**: a dispatch with the line `MODE: plan-only` writes a plan file. Read it, then `record-run.py accept-plan --plan <file>`.
4. **The builder builds**: a dispatch with the line `PLAN: <file>`. A dispatch that fixes findings names the same plan.
5. **`record-run.py design --green`** and `record-run.py record` on the finished code. Then set `post_implementation`; run both again before `pre_release` if the code changed. Commit `.conductor/design.json` with the code, and run `record-run.py gate --gate pre_release` on the final commit: it judges the design once more and renews the summary.

`record-run.py` is short for `python3 <kernel>/scripts/record-run.py`, run in the project folder (or with `--project DIR`).

**One run per folder.** When `conductor-state.json` and `workflow-state.json` both name a run, `design`, `accept-plan`, `record` and `gate` refuse, and so do a builder's dispatch and every write of a state file that would leave both. The refusal says how to go on; [`ADMINISTRATOR.md`](ADMINISTRATOR.md) has the rule.

## The rules file

```json
{
  "format": "bulletproof.design.v1",
  "run": {"argv": ["python3", "-m", "pytest", "-q", "--rootdir=.", "--junitxml={junit}", "{files}"], "total_timeout_s": 600},
  "none": {"privacy": "holds no personal data"},
  "rules": [
    {"id": "AC-1", "kind": "acceptance", "rule": "two numbers are added", "requirements": ["REQ-001"],
     "file": "tests/test_app.py", "test": "test_adds"},
    {"id": "SEC-1", "kind": "security", "rule": "text is refused with a TypeError", "requirements": ["REQ-001"],
     "file": "tests/test_app.py", "test": "test_refuses_text"}
  ],
  "dropped": [{"findings": ["3:qa_tests:M-1"], "reason": "wording of a comment"}]
}
```

- `kind` is `security`, `privacy` or `acceptance`. There is always an acceptance rule. A kind without a rule needs its reason under `none`.
- `requirements` (ids of `BRD-tracker.json`), `findings` and `legal_refs` (for example `gdpr-2016-679:Art.17.1`) are optional lists. `legal_refs` are not checked here (`bpc laws --check` of bulletproof-compliance says whether each entry exists). `--red` copies them to the requirements the rule names, and lists the requirements no rule names. Each copied reference also goes into the requirement's `legal_refs_proposed`, because an agent chose it. A person who agrees takes it out of that list and leaves it in `legal_refs`; it is not proposed again. A person or a critic rejects a reference in the design file, not in the tracker: take it out of the rule's `legal_refs` and run `design --red` again. That takes a reference nobody has confirmed out of both lists of each requirement for which a rule of this run had named it and none does any more (`.conductor/runs/design-refs.json` holds what the run's rules named). A reference that only an earlier run's rules named stays until a person decides; one that a rule of this run named too goes like any other. All of them stay when the state has no id or start time. If `design-refs.json` or one entry in it is damaged, `--red` takes nothing out and says so: delete that file and run `design --red` again; a person then takes out of both lists what the rules had named before. Taken out of the tracker only, it comes back with the next `--red`. A confirmed reference is never taken out automatically. Only `record-run.py` may write these two fields for an agent: a reference that an agent writes into `BRD-tracker.json` directly has no mark and looks confirmed.
- `already_met` names the existing code that meets the rule. Its test must pass at `--red`. At least one rule must fail, and a design whose security rules are all already met gets a warning.
- `run.argv` is a list, run without a shell. File and test names go in as single arguments; one that starts with `-` or leaves the project is refused.
  - With `{junit}` the command starts **once** for all rules and writes a JUnit report to that path; `{files}` becomes the test files. Vitest: `["npx", "vitest", "run", "--reporter=junit", "--outputFile={junit}", "{files}"]`. A test that is skipped, missing or named twice in the report counts as neither failing nor passing, and so does every test when the framework crashed, or ended with an error although no test failed. The report must name the test's file (as a path or a module, seen from the project folder: `--rootdir=.` for pytest), or no file at all; for a framework that names something else, such as a Go package, use the other form.
  - Without it the command starts once per rule, with `{file}` and `{test}`, and its exit code is the result: `["python3", "-m", "unittest", "{test}"]`. A test that cannot even be loaded also exits non-zero here, so prefer `{junit}`.
  - `timeout_s` (default 60) limits one start per rule, `total_timeout_s` (default 1800) all of them.
- Load the code under test inside the test, not at the top of the file: a file that cannot be loaded has no failing tests.

## Records

`.conductor/runs/design-red.json` and `design-green.json` have the format `bulletproof.design-run.v1` (`schemas/design-run.v1.schema.json`): for each rule its requirements, test, result, time, exit code, commit, output hash and code fingerprint, which is the one of `docs/RECORDED-RUNS.md`. `design-plans.json` holds the SHA-256 of each accepted plan. `design-summary.json` (`bulletproof.design-summary.v1`) is written each time a gate finds the design in order, and removed when a gate refuses it: the judged code, what is to be reviewed, `dropped_by_operator` (finding, severity, question, words, date) and `files`, the path, SHA-256 and size of the design and its record files, for a release gate or a dossier to bind; the state and the test outputs are not in it. `review-rounds.json` is the mark of the review rounds (`docs/UNATTENDED.md`), written by `review-budget.py`. Tools cannot write these files; the two scripts do.

A record belongs to the workflow it was made in: a later one in the same folder records its own runs (a rule the existing code meets by then says so in `already_met`) and accepts its own plan. A failing run holds for the rule as it was written, with its text, kind, test and `findings`; a finding added to a rule later needs a new failing run.

Once Phase 3 has started, a rule keeps its first failing run. One whose text, kind or test is changed needs a new one, and the gate names it for review. If its test file or the test command differs at `--green`, the run counts, and the record and the gate name the rule as "test changed after the failing run" (or "test command changed ..."), for the reviewer. `already_met` cannot replace a failing run then. The hash is of the whole file, so a test added to it names every rule of that file. From Phase 3 on, put the test that closes a finding into a new file and name that file in the finding's rule: `--red` and `--green` then record it, and the other rules stay unchanged. A test file that no rule names is covered only by the project's declared checks (`record`).

**Records lost after the code was written** (a deleted `.conductor/runs/`, a fresh clone): take the code out, for example with git, run `design --red`, put the code back, then run `design --green` and `record`. `already_met` is no way out for code of this run.

**A renamed test counts as a changed rule.** In Phase 3 keep the name the rule was recorded failing with. If the new name must stay, take the same way: code out, `--red`, code back, `--green`, `record`.

The hooks write into `.conductor/runs/` only in a project that has `.conductor/checks.json` or `.conductor/design.json`. Elsewhere a run is judged in the same way but not remembered, so the note about an older run repeats.

## What is refused

| Moment | Refused when |
|---|---|
| A state write that enters Phase 3 | a rule has no recorded run before the code, or it or its test changed since, or a must-fix is not named in a rule whose test failed, or the run's review rounds are missing ([`UNATTENDED.md`](UNATTENDED.md)) |
| Any state write | `current_phase` has no number, or what it would leave cannot be worked out or parsed (on a run of any tier, since that text could raise it) |
| A dispatch of an agent listed in `gates.yaml` (`design_gate.implementers`) without `MODE: plan-only` | the same (a test may have changed), Phase 3 is not in the state yet, or the prompt names no plan that is accepted as it is now. A workflow the state calls finished is judged too, until every rule is recorded passing. Every state file from the session's folder up to the top of its repository, and in `CLAUDE_PROJECT_DIR`, is judged; one refusal is enough. A finished workflow's state is passed over beside a run that goes on; an abandoned one refuses until its file is moved away, and two running workflows each need the plan accepted |
| `post_implementation` or `pre_release` set to pass | a rule does not pass on the code as it is, a rule with a failing run left the file, a review finding was closed without its test, or the run's review rounds are missing |

In all of them, a check that crashes or runs out of its 25 seconds refuses and names the cause.

**Review findings.** A finding that `review-budget.py` recorded as resolved, or closed as fixed, is named in the `findings` of a rule whose test failed before the fix, as `<phase>:<gate>:<finding id>`. MEDIUM and lower may go to `dropped` with a reason instead, unless the finding stops a run. A HIGH finding that turned out to be wrong also needs the operator: ask with AskUserQuestion, with an option labelled exactly `Drop <phase>:<gate>:<finding id>`. A hook keeps that answer (no other) in `design-answers.json`; a later answer to the same question that is not `Drop` takes it back. Only the option as it is counts: text the operator types is no drop. In a multi-select question each chosen `Drop` counts, unless the answer holds anything that is not an offered option. The answer is kept for the run that names the finding: unfinished runs first, then the nearest from the session's folder up. The gate shows it as "dropped, by a recorded answer" with the words and the date, never as met. An unattended run cannot do this, and a CRITICAL finding is never dropped. A finding about the architecture belongs to a rule of Phase 2, whose test fails before the code like any other. An open finding, and one the operator accepted, is not judged here.

**Must-fixes.** A must-fix is a finding with the status `blocks_run` in a run that was not stopped ([`UNATTENDED.md`](UNATTENDED.md)). Phase 3 starts only when each one is named in the `findings` of a rule whose test failed. A rule with `already_met` does not count. If no test can show the finding, an unattended run ends there. This is checked only on entry to Phase 3: a must-fix that a closing review finds later does not refuse the builder who fixes it. Once closed, it needs its test like every closed finding.

**Plans.** `accept-plan` needs text under the headings Understanding, Files, Approach, Assumptions and Questions, and `none` under Questions.

**A run that started before this version** is not refused: the gates record "design tests: not applied, run started before this version". The sign is the kernel's phase record: `.conductor-cache/conductor_run_phase`, or, as long as there is none, `conductor_last_phase` of the version before. Without it (a fresh clone), when it is cut short or damaged, when it names another run, after a failed save (`.conductor-phase-not-saved` is there), or with a state that has neither an id nor a start time, there is no sign and the run is judged: write the rules of the remaining work and record their failing run.

## Process version 2

A run whose state has `"process_version": 2` from its creation on follows these rules as well. Without the field, or with 1, everything above holds and nothing here does. Any other value is refused.

**The version stays.** The hook keeps it in `.conductor/runs/gate-status.json`, beside the tier: `"_process_version:<state file>": {"version": 2, "workflows": [<the run's id and start times>]}`. A write that changes, adds or removes the version of a run is refused; an explicit 1 and no field are the same. A run that gets another id but keeps its start time is the same run. Names that the state file no longer has stay on record with their version, under `"_process_version:<state file>#<version>"`, so a run that is renamed and named back keeps its version too. Version 2 is also refused when that file cannot be read.

**`record-run.py phase1-check --source <file>`** is the last step of Phase 1, after the critic's check of the security plan (`post_ciso`); the phase needs both. The script needs every numbered requirement of the source in `BRD-tracker.json` (as an id or in an entry's text), a description for each requirement, a filled `intent` in the state, a security rule in `.conductor/design.json` (its test can come later), `docs/security-review.md`, and a finished session of the security officer in the state (`completed_tasks` with outcome `success`, or `agent_instances` with status `completed`). Requirements without a number, or a "must" or "shall" on a line without one, are reported as "not verified by script": the design review confirms them by name. The source is a text file inside the project.

When nothing is missing it writes `.conductor/runs/design-phase1.json` (`bulletproof.design-phase1.v1`): under `workflows`, by the run's id, `phase1_ready` (true), `workflow`, `checked_at`, `source` (path, sha256), `tracker_sha256`, `security_review_sha256`, `security_plan` (`id`, `kind` and `rule` of each security and privacy rule), `requirements` (how many), `security_rules` (ids) and `not_verified_by_script` (a list, empty when all was compared). A check that fails removes the run's entry. On the way out of Phase 1, and only there, the phase hook compares the three files and the security and privacy rules with this record. Requirement ids, tests and other rules that are added later change nothing. After any other change, run the check again; a changed security plan goes through `post_ciso` first. In `.conductor/design.json` the rules are enough here: `run`, tests and requirement ids can come later, and everything after Phase 1 needs them.

**`record-run.py design --lint`** reads the design on paper, and `--red` does so first. One line per fault:

- a requirement that no rule names, a rule that names an unknown one, or a `todo_file` that is missing or does not name its requirement;
- a file in `TODO/` that no requirement and no map names. Maps are `TODO/00-*.md` and `docs/architecture.md`;
- `docs/architecture.md` or `docs/security-review.md` that is missing;
- one of the maps `TODO/00-brd-mapping.md`, `TODO/00-page-inventory.md` and `TODO/00-link-matrix.md` that is missing;
- a page of the inventory (a table with the columns Page and Spec File) that no link leads out of, in a table with Source and Destination. "All Pages" as a source is each of them, and a link to itself is no way out;
- links of Type `Redirect` that lead in a circle. Pages that link to each other are ordinary navigation;
- a link without a destination, a link to a file that is not there, a file a map names that is not there, or a row of a `Spec Status` table without a specification. Addresses of other sites and routes that start with `/` are not followed;
- text still to be written (TBD, FIXME, "TODO:", "lorem ipsum", "coming soon", "to be decided", "[insert ...");
- the text of a rule (three words or more) in `TODO/`, `docs/architecture.md` or `docs/security-review.md`: write its id there;
- an id in those files that looks like the design's rule ids and is none. In a specification, FR-, TR-, AR- and AC- numbers are its own.

`--lint` prints a `CHECKED` line for each check it did. An inventory that lists no page is reported as "not verified by script": the design review confirms that the product has none.

**A builder that plans and builds in one session.** On tier STANDARD a dispatch with the lines `MODE: plan-and-implement` and `PLAN-TO: <file>` starts without an accepted plan, when Phase 3 is in the state, the failing tests are recorded, `spec_alignment.verdict` is ALIGNED, and `post_architect`, `post_qa`, `post_ciso` and `post_extraction` have passed. The state's word is not enough: the last design review of this run in `review-rounds.json` must have passed. On every other tier, an unknown one included, the builder needs an accepted plan as before.

**`record-run.py record-plan --plan <file>`** is that builder's first step, before any edit. The plan needs what `accept-plan` needs. It is stored in `design-plans.json` under `self_recorded` (`sha256`, `recorded_at`, `workflow`), apart from the accepted ones under `plans`, and never counts as accepted. Recorded text stays: a change goes into a plan of its own.

**`post_implementation` and `pre_release`** are refused when no plan is on record (on STANDARD a self-recorded or an accepted one, else an accepted one), when the first one is later than the first commit with code after the first failing run, or when its file has changed since. Tests, documents and the build's own files are not code. Code that was never committed has no time, so there only the record itself is checked.

**Exit codes** of `phase1-check` and `design --lint`: 0 in order, 1 something is missing or wrong, 2 cannot be judged.

## What this does not close

- **What a script could not verify**, in `not_verified_by_script`. The design review confirms each item by name, but its report has no fixed place for them, so `round` does not check that it did.
- **Whether the critic read a changed security plan again.** After a change, `phase1-check` must run again; it compares files and does not prove a second reading, so ask for the `post_ciso` check again.
- **A report that contradicts itself in free text.** `round` refuses a second `ALIGNMENT:` line in the usual forms, not in a table or a sentence. An open MEDIUM or higher alignment finding is refused in any case.
- **A `workflow_id` used again under the other process version** is refused, also for a new run. Give each run its own `workflow_id`.
- **Whether a test tests its rule**, and fails for the right reason. The QA review reads the test code.
- **A test changed after its failing run** is named for review, not refused.
- **Whether the plan was read.** `accept-plan` records an acceptance, not a reading.
- **A session started outside the project's folder.** Without a state file on the way up a builder is not judged; a note says so.
- **Who writes code.** A planning builder, another agent or the orchestrator itself can write code; only the listed agents' dispatches are judged.
- **Builders started from a Workflow script.** Claude Code (tried with 2.1.355) shows the hook no Agent call for them, and its SubagentStart event cannot stop them, so they start without a check of the plan or the failing tests. The state write into Phase 3 and both later gates still judge the run.
- **An open finding, also a CRITICAL or HIGH one.** This gate judges findings that were closed, and must-fixes on entry to Phase 3. conductor-dev's release gate refuses an unresolved CRITICAL finding from 1.6.0 on; an unresolved HIGH one is only named. So read `review-budget.py report` before a release.
- **A finding's id named in a rule before the finding exists.** Ids can be guessed, so a rule whose test failed early can list ids in advance and then counts as the test of those findings. The reviewer compares the rule's text with the finding.
- **The Gemini validator reads `conductor-state.json` only.** A run in `workflow-state.json` is validated without its review budget.
- **Findings that were never recorded** as a review round, and whether the severity in the state is the reviewer's.
- **Whether the operator really answered.** The hook keeps what Claude Code hands it as the result of the question tool. An agent can forge that with a shell command that writes the record or calls the hook, and it words the question itself, so the summary keeps the question.
- **Going back to Phase 2** allows rules to be changed or removed. `design-red.json` keeps the first form of each under `revised`, and the gate names them for review. A state without an id or start time has no such memory: it also takes over the records and the accepted plan of an earlier run without one in the same folder, and so does a run whose start "time" is only the same date. Give each run a `workflow_id`, or an `initiated_at` with the time. A run whose id is changed or taken away counts as another workflow.
- **A shell command** that writes the state, the records or the phase record (`docs/RECORDED-RUNS.md`, REQ-E-13), and a machine without Python 3.9+, where the hook passes with a note.
- **Built packages in the release gate's `artifacts/` folder** (`.whl`, `.tar.gz`, `.tgz`, `.zip`) are outside the fingerprint, so code a project loads from one there is not seen.
