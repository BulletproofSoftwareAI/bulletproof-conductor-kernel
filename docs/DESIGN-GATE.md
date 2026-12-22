# The design gate: failing tests before the code

On a STANDARD, MAJOR or CRITICAL run in the dev domain, Phase 3 starts only when the design's security, privacy and acceptance rules are tests that were recorded failing, and it ends only when they are recorded passing. `scripts/record-run.py` decides; `hooks/scripts/code-gate-runs.sh` asks it. MINOR and TRIVIAL runs, other domains and work outside a workflow are not judged.

## In order

1. **Phase 2: write the rules** in `.conductor/design.json`, one test each, and the tests themselves.
2. **`record-run.py design --red`**: every test fails, before the code. Then write Phase 3 to the state.
3. **The builder plans**: a dispatch with the line `MODE: plan-only` writes a plan file. Read it, then `record-run.py accept-plan --plan <file>`.
4. **The builder builds**: a dispatch with the line `PLAN: <file>`. A dispatch that fixes findings names the same plan.
5. **`record-run.py design --green`** and `record-run.py record` on the finished code. Then set `post_implementation`; run both again before `pre_release` if the code changed.

`record-run.py` is short for `python3 <kernel>/scripts/record-run.py`, run in the project folder (or with `--project DIR`).

## The rules file

```json
{
  "format": "bulletproof.design.v1",
  "run": {"argv": ["python3", "-m", "pytest", "-q", "--junitxml={junit}", "{files}"], "total_timeout_s": 600},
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
- `requirements` (ids of `BRD-tracker.json`), `findings` and `legal_refs` (for example `gdpr-2016-679:Art.17.1`) are optional lists. `legal_refs` are not checked; `--red` copies them to the requirements the rule names, and lists the requirements no rule names.
- `already_met` names the existing code that meets the rule. Its test must pass at `--red`. At least one rule must fail, and a design whose security rules are all already met gets a warning.
- `run.argv` is a list, run without a shell. File and test names go in as single arguments; one that starts with `-` or leaves the project is refused.
  - With `{junit}` the command starts **once** for all rules and writes a JUnit report to that path; `{files}` becomes the test files. Vitest: `["npx", "vitest", "run", "--reporter=junit", "--outputFile={junit}", "{files}"]`. A test that is skipped, missing or named twice in the report counts as neither failing nor passing, and so does every test when the framework crashed.
  - Without it the command starts once per rule, with `{file}` and `{test}`, and its exit code is the result: `["python3", "-m", "unittest", "{test}"]`. A test that cannot even be loaded also exits non-zero here, so prefer `{junit}`.
  - `timeout_s` (default 60) limits one start per rule, `total_timeout_s` (default 1800) all of them.
- Load the code under test inside the test, not at the top of the file: a file that cannot be loaded has no failing tests.

## Records

`.conductor/runs/design-red.json` and `design-green.json` have the format `bulletproof.design-run.v1` (`schemas/design-run.v1.schema.json`): for each rule its requirements, test, result, time, exit code, commit, output hash and code fingerprint, which is the one of `docs/RECORDED-RUNS.md`. `design-plans.json` holds the SHA-256 of each accepted plan. Tools cannot write these files; `record-run.py` does.

Once Phase 3 has started, a rule keeps its first failing run. If its test file differs at `--green`, the run counts, and the record and the gate name the rule as "test changed after the failing run", for the reviewer. The hash is of the whole file, so a test added to it names every rule of that file.

## What is refused

| Moment | Refused when |
|---|---|
| A state write that enters Phase 3 | a rule has no recorded run before the code, or its test changed since |
| A dispatch of an agent listed in `gates.yaml` (`design_gate.implementers`) without `MODE: plan-only` | the same (a test may have changed), Phase 3 is not in the state yet, or the prompt names no plan that is accepted as it is now |
| `post_implementation` or `pre_release` set to pass | a rule does not pass on the code as it is, a rule with a failing run left the file, or a review finding was closed without its test |

**Review findings.** A finding that `review-budget.py` recorded as resolved, or closed as fixed, is named in the `findings` of a rule whose test failed before the fix, as `<phase>:<gate>:<finding id>`. MEDIUM and lower may go to `dropped` with a reason instead, unless the finding stops a run. An open finding, and one the operator accepted, is not judged here.

**Plans.** `accept-plan` needs text under the headings Understanding, Files, Approach, Assumptions and Questions, and `none` under Questions.

**A run that started before this version** is not refused: the gates record "design tests: not applied, run started before this version". The sign is the kernel's own phase record (`.conductor-cache/conductor_last_phase`). Without it (a fresh clone), or with a state that has neither an id nor a start time, there is no sign and the run is judged: write the rules of the remaining work and record their failing run.

## What this does not close

- **Whether a test tests its rule**, and fails for the right reason. The QA review reads the test code.
- **Whether the plan was read.** `accept-plan` records an acceptance, not a reading.
- **Who writes code.** A planning builder, another agent or the orchestrator itself can write code; only the listed agents' dispatches are judged.
- **Findings that were never recorded** as a review round.
- **A shell command** that writes the state, the records or the phase record (`docs/RECORDED-RUNS.md`, REQ-E-13), and a machine without Python 3.9+, where the hook passes with a note.
- **Built packages in the release gate's `artifacts/` folder** (`.whl`, `.tar.gz`, `.tgz`, `.zip`) are outside the fingerprint, so code a project loads from one there is not seen.
