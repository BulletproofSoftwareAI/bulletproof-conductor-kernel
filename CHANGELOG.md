# Changelog

All notable changes to `conductor-kernel` are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html) per `API.md §11`.

## Unreleased

## 0.8.0 — 2027-01-02

Update while no run is working, conductor-dev first: an installed conductor-dev 1.13.1 holds this kernel at 0.7.x. Until both are new, conductor-dev is disabled and its hooks check nothing. Way back: finish the runs of process version 2, then install conductor-dev 1.13.1 and conductor-kernel 0.7.2 together.

### Added

- **Process version 2 for the design phases.** A run whose state has `"process_version": 2` from its creation on uses it. Without the field a run keeps its steps and gates, so runs in progress finish as they began; what is listed under Changed and Fixed applies to every run. A run keeps its version: a write that changes, adds or removes it is refused. Domains other than `dev` stay on version 1 ([`docs/DESIGN-GATE.md`](docs/DESIGN-GATE.md)). In version 2:
  - **One design review (requirements, security, architecture, alignment) replaces two critic checkpoints and the request-versus-plan check; the separate check of the security plan stays.** `post_extraction`, `post_architect` and `spec_alignment` count only when the last design review recorded with `review-budget.py round --gate design_review` passed and covers all four sections. It has at most two rounds.
  - **Phase 1 ends with a check by a script.** `record-run.py phase1-check` compares the requirements with their source and needs the security officer's finished session. Phase 1 also needs `post_ciso`. When the source, the tracker or the security plan changes before the phase ends, the check must run again.
  - **`record-run.py design --lint` reads the design on paper**, for example requirements without a rule, dead links and text still to be written. `design --red` does this first.
  - **On STANDARD one builder can plan and build in one session.** It records its plan with `record-run.py record-plan` before the first edit. MAJOR, CRITICAL and unknown tiers need an accepted plan as before, and so does a run that was MAJOR or CRITICAL at any time.
- **`SECURITY.md` has a data-flow diagram.** A test compares the stream scripts, audit transports, and Gemini and web agents in it with the code; the rest is kept by hand.
- **CI builds the SBOM and compares it with `sbom.cdx.json`.** `scripts/build-sbom.py` writes the file. A new version needs a new run of it, and a file with one of the listed names of package files stops it.

### Changed

- **The gate contract is version 2.0.0.** `schemas/gate-contract.json` holds the gate table of process version 2 beside the one of version 1, which is unchanged.
- **The texts no longer suggest that a person's approval is checked where it is not.** They say what happens: a question to the person, or a stated name and reason. A comment in `skill-promote.sh` says that its terminal check does not prove who typed the answer. A finding dropped by an answer is now listed as "dropped, by a recorded answer".
- **The instructions of the security and critic agents are rewritten, for both process versions.** The security agent names only the two points where a run starts it: before the architecture, and after the code. Its list of checks per project phase is now advice, not a list of gates.
- **The audit database is closed to other users when a stream script writes to it.** Group and others lose all access to the database, its side files (`-wal`, `-shm`, `-journal`) and the JSONL fallback file, also when they exist already. If the database cannot be closed, the event goes to the fallback file. That is also so for an open database behind a symbolic link: the mode of a link's target is never changed. **Existing installs:** a reader that runs as another user, or through a group, loses access at the next write; run it as the owner of the database. `verify-audit-emission.sh` now checks the side files too.

### Fixed

- **The gate check takes the last recorded review by its position, not by its time**: a failed review with an earlier clock time no longer leaves the gate open. This also holds for version 1. In version 2 a passed design review that is not named as the source of its gates is refused.

## 0.7.2 — 2027-01-01

### Changed

- **A spec-alignment review with only LOW or INFO findings is ALIGNED; one with a MEDIUM or higher is DRIFT.** The LOW and INFO findings wait in the review backlog until the Phase-4 exit. The gate takes ALIGNED only when the critic's last recorded review says it, so an AMBIGUOUS answer needs a second review. `review-budget.py round` needs `--verdict` there and refuses ALIGNED while a MEDIUM or higher is not confirmed fixed. A MEDIUM is fixed in one batch, and the next review confirms it. A run that is in Phase 2 during the upgrade may be asked for that review once; the message says how ([`docs/ADMINISTRATOR.md`](docs/ADMINISTRATOR.md)). **Update conductor-dev to 1.13.1 or later together with this version:** 1.13.0 and earlier do not record the verdict, so every STANDARD, MAJOR or CRITICAL run is stopped there until the review is recorded.
- **An unattended headless run no longer continues an agent with `SendMessage`.** The hook refuses it from the main session and says to start a fresh agent in the foreground with the spec, the findings and the commit. Interactive sessions, helper agents and sessions without a workflow are not affected.
- **An unattended run that ends unfinished without a reason no longer looks like a success.** The hook `run-end.py` asks once to go on or to record why it stops; otherwise `run_mode.abnormal_end` in the state file says so, until the run is finished or explained. A finished run sets `workflow_status` to `completed`. It never keeps a session open.
- **`gemini-validate.sh --check <project>` shows whether the second-model reviewer answers.** After one failure because the reviewer cannot run, the conductor is told not to dispatch it again until one repeat before the release gate. Those steps are reported as "not verified", and the gates still block.
- **New overview picture, briefing and slide deck.** They describe 0.7.1 (before: 0.2.10). The video is still the one for 0.2.10.

### Fixed

- **Two small faults at a cap.** When an external validation hits its time budget and the caller has closed the output, `review-budget.py run` keeps its exit code (124, or 2 when the hit could not be recorded). After a reset, the next tool call also ends the pause in the token record, so `token-budget.py report` no longer says that the run is paused.

## 0.7.1 — 2026-12-29

### Fixed

- **A status page that runs as another user can see whether a run is paused at its token cap.** The note of the pause is in `.conductor-cache/`, which only its owner can enter. A run now also keeps `.conductor/runs/token-cap-status.out`, readable by others: `{"paused": false}`, or during a pause its time, the tokens used and the cap. Git ignores that folder, and `token-cap-status` is now a reserved check name. A damaged record of the pause, or a file that cannot be written, does not lift the pause ([`docs/TOKEN-BUDGET.md`](docs/TOKEN-BUDGET.md)).
- `.conductor-cache/` is closed to others (0700) also when the token budget is the first to create it. One that is there keeps its mode.

## 0.7.0 — 2026-12-29

### Added

- **A token budget per phase.** The cap is divided over the phases as recorded runs used it. A phase that goes over its part gives one `ESCALATE` with the figures. With a person there no new agent starts until they answered; unattended, the run goes on, the report names it and the cap still holds. `token-budget.py estimate` and `report` show the budgets. No check is skipped because of it ([`docs/TOKEN-BUDGET.md`](docs/TOKEN-BUDGET.md)).
- **`scripts/run-report.py`: what a run did with its tokens and documents.** It prints the gates that did not run with their reasons, each agent with its model and largest context, the tokens per model, the turns that only slept and looked, and every document an agent wrote with the agents that read it ([`docs/EFFICIENCY.md`](docs/EFFICIENCY.md)).
- **The state file has a place for what a status page shows.** Tasks can have `area`, `estimate_hours`, `started_at`, `completed_at` and `waiting_for`; `open_decisions` also takes objects; `releases` and `skipped_gates` are new. The skill `state-management` shows them. A record in `skipped_gates` satisfies no gate.
- **A shell command of the main session that only sleeps (10 seconds or more) and looks is refused in a conductor workflow.** The answer says what to do instead. A loop that ends by itself, a background command, an agent's command and anything that does work are left alone. `scripts/efficiency-guard.py`, now also started for `Bash` ([`docs/EFFICIENCY.md`](docs/EFFICIENCY.md)).

### Fixed

- **A state file reached through a link is judged by the record of the real file.** With the state file in one folder linked to the one in another, the phase hook kept a second phase record beside the link, and looked for a second run and for uncommitted changes only there. It now keeps one record, beside the real file, and checks both folders. Of a record that an older version left beside such a link, only the evidence that phase 6 was entered still counts, so the next write through the link is judged from the first phase again. The state file that was just written through the link is no uncommitted work. Limit: this holds for a target named `conductor-state.json` or `workflow-state.json`; a target with another name still counts as uncommitted work.
- **Very many audit alerts at once are shown.** The hook then said that the text of the alert could not be read. It shows the first three.

## 0.6.2 — 2026-12-29

### Fixed

- **A design test in the root of the project is told apart from one of the same name in another Python file.** pytest names a file there without a dot or slash (`test_a`), which `record-run.py design` took for a report that names no file. Such a test could stand in for one that was skipped or missing, and two root files with a test of the same name were refused as ambiguous. A rule for a file in another language, or whose name does not end in lower-case `.py` on a file system that tells the two apart, is matched as before, and so is a report that gives a dotted or full file name.
- **A project with `.conductor/design.json` and no `.conductor/checks.json` keeps the tier the hook saw.** Nothing was stored there, so after a write that lowered the tier to MINOR, a second one that set a code gate got a note instead of a refusal. The tier that the state file holds before the first write the hook sees counts too, when both hold the same `workflow_id`, or neither has one and their start is the same, so a run that was open during an update is covered. The kept tier stays in `.conductor/runs/gate-status.json` for later runs too; it goes when that file is removed or cannot be written. The design gate reads the tier of the run it judges, as before: a later MINOR run in the same state file gets a note from it. Without any checks file the gates themselves are not stored: they are judged again at every state write, as before.

## 0.6.1 — 2026-12-27

### Fixed

- **Hooks and scripts no longer load Python modules from the project.** A Python call inside a shell script looked for modules in the working folder first, so a file such as `json.py` or `jsonschema.py` in the root of the project was imported and run. These calls now start with `-I` or take the working folder out of the module path; the schema check still finds a `jsonschema` installed with `pip install --user`. A `PYTHONPATH` that you set yourself is still used by the calls without `-I`: when it names the project, or has an empty entry, modules are found there as before. `tests/test-python-isolation.py` checks every such call, also in the agent instructions.
- **An open run keeps its token record, however long it rests.** The clean-up also ran on `resume`, and it removed every record that nobody had used for 30 days, so a run that was paused for longer lost its count and your cap. It now runs only when a new run starts, in any project, and removes only the records of finished runs without a cap that you typed, and unreadable ones. The record of a run that was never finished stays until you delete it.
- **A PASS from `agy` that contradicts itself counts as FAIL.** `scripts/gemini-validate.sh` prints FAIL and the reason when an answer with PASS counts a failed deliverable or an unresolved or regressed finding, has an entry with the status FAIL, names such a finding or an issue, or is below 100%. It reads the sections of the asked form, also with Markdown bold, list marks or brackets. It does not see a contradiction written in another way, for example in the summary, as an issue without a list mark, as `None, but b.py is broken` or as `b.py: Failed`. An honest entry that ends in the word, such as `exit code for a bad file: FAIL`, still counts as failed. An answer that cannot be checked is an ERROR. The answer now appears when the validation has ended, and a byte in it that is no UTF-8 no longer loses it on macOS.
- **A must-fix that was closed and is reported again is a must-fix again.** Only a closing review made a high finding outside security a must-fix, so the same finding in a later ordinary review was carried on as an ordinary open item.
- **`record-run.py design --red` records the test file as it was run.** The hash was taken after the run. A test whose file changed while it ran is now refused and not recorded, so a later change of the test stays visible.

## 0.6.0 — 2026-12-26

### Added

- **The independent validation works without Google's `agy`.** Where `agy` is not installed, `gemini-validator` lets a separate Claude process check the work, with the existing Claude subscription sign-in. It has no tools, gets the criteria and the evidence but not the builder's own report, and nothing goes to Google. No answer, a time-out, an unusable answer or a missing sign-in is `VERDICT: ERROR`, with the same consequences per tier as before. `scripts/claude-validate.py`.
- **Every validation names its reviewer**: `validator`, `validator_model` and `independence`. For Claude the report says "same model family as the builder".
- **`CONDUCTOR_VALIDATOR`** (`agy` or `claude`) chooses the reviewer. An installed `agy` that fails is still an ERROR and never replaced by itself; the message names this setting.
- The Claude reviewer's tokens count toward the run's token cap. If it is stopped at its time limit, its use is unknown, and the token report says so.
- A Claude PASS that names an issue counts as FAIL, and one below 100% without an issue as ERROR. An answer that gives a field twice is an ERROR. An API key or another provider in the environment is left unused; one that Claude Code reports from its settings or its stored sign-in is refused. Hooks and a gateway in administrator-managed settings still apply, see `SECURITY.md`.

### Changed

- `gemini-validator` puts the builder's own report into a file of its own; `agy` now gets it at the end of its prompt.
- **A reference to a law that the design copies to a requirement is marked as proposed.** `record-run.py design --red` now also lists it in the requirement's `legal_refs_proposed`, so a report can say that an agent chose it. A person confirms it by taking it out of that list. References that were already in a tracker are not marked. To reject a reference, take it out of the design file and run `design --red` again: a reference nobody has confirmed goes from both lists when a rule of this run had named it for the requirement and none does any more; a confirmed one stays, and so does one that only an earlier run's rules named. If the list of what the run named is damaged, the message says what to do. Only `record-run.py` writes these two fields for an agent, because a reference that an agent writes into `BRD-tracker.json` directly would look confirmed.

### Fixed

- **Only the reviewer that raised a must-fix can close it.** `review-budget.py round --closing` accepted any reviewer. It now refuses another one, names the right one and uses up no closing review. A reviewer that reports the finding only after it became a must-fix does not count. If that agent is not available, a person installs or enables its plugin and resumes the run. The 2 closing reviews per gate now hold for each reviewer that raised a must-fix there, so three of them can finish; the 6 per run are unchanged.
- **A must-fix can no longer be hidden behind a closed item with the same id.** A state whose gate holds an unresolved must-fix without an open item is refused.
- **A state file that is written anew, or an older copy of it, no longer loses a stop, review rounds or open items unnoticed.** `review-budget.py` keeps a mark of each run beside the state, `.conductor/runs/review-rounds.json`. If the state of a run that is not marked as stopped holds less than the mark, the commands that decide or record something and the design gate refuse it, and `report` says so. The new `review-budget.py restore` puts the block back; a stopped run stays stopped. Not covered: review rounds or open items that a stopped run loses (it stays stopped), a state without an id and start time, a rewrite that changes or drops them, and somebody who edits both files on purpose. See `docs/UNATTENDED.md`.
- **Without that mark, a run whose review rounds were taken out of the state no longer passes as one without findings.** If a completed Phase 2, a recorded design test, what is left of the block or the audit copy of an earlier state shows that there were reviews, `review-budget.py` and the design gate refuse the state and say how to put it right: an earlier copy of the state file first. A missing or unknown tier counts as MAJOR here, as in the design gate. A run that completed Phase 2 without recording a review, such as a MINOR run raised to STANDARD, is refused until a Phase 2 review is recorded; the message prints the command. If only the phase history is left, and no mark, a run that lost its rounds looks the same and can record that review too. The checks catch mistakes, not a forged state file. See `docs/UNATTENDED.md`.
- **The phase gate hook works when it inherits bash's POSIX mode.** With bash before 5.1, such as the one of macOS, it failed on every state write without giving a reason.
- The commands that refusals of `review-budget.py` and `record-run.py` print now run: they hold the path of the script and the state file or, for `record-run.py design`, the project they need. A path that holds a line break is not covered.
- A damaged `review_budget` is refused with what to do about it, `null` included. So is a phase number in the history that is too large, which ended in a traceback, and an open item whose severity is not text.
- `review-budget.py round` refuses a phase, gate or reviewer name that ends in a line break.
- A single damaged entry in the list of legal references a run named is reported like a damaged list, and `design --red` keeps a requirement's `legal_refs` when it is plain text instead of a list.
- A stopped run names a finding once, with its highest severity, when it came back as CRITICAL.
- **Correction to the 0.5.0 notes on stepping back to 0.4.0:** 0.4.0 accepts the state of a stopped run only if the gate that stopped it is the one that had the repair round and no other gate had one. If another gate stopped it, 0.4.0 refuses the state.

### Upgrade

- A domain plugin that pins `^0.5.x` does not accept this version: it needs its own release.
- A computer without `agy` now sends the material of a validation to Claude, if Claude Code is signed in with a Claude subscription. Before, nothing was sent and the validation ended in `VERDICT: ERROR`. To keep that, start Claude Code with `CONDUCTOR_VALIDATOR=agy`.

## 0.5.0 — 2026-12-25

### Changed

- **An unattended run no longer ends at a HIGH security finding before the code.** Before Phase 3, a gate at its cap gets one repair round. If the finding is still open, the run goes on and builds the app, and the release stays blocked. `scripts/review-budget.py`, `docs/UNATTENDED.md`.
  - A CRITICAL still stops the run, and so does a severity in `stop_severities`. There is one repair round per gate name and run, and only in the domain `dev` (or none given). The gates for `dev` are off in the domains `soc`, `clue` and `clue-soc`, so nothing would hold back the finding there. An unknown domain name gets none either, to be safe, although the gates treat it as `dev`. Such runs stop as before. The gate `spec_alignment` gets the repair round and then stops as before. Attended runs and the caps from Phase 3 on do not change.
  - The finding is an open item with status `blocks_run` as soon as the repair round is given. conductor-dev 1.8.0 already refuses a release with such an item.

### Added

- **The closing review**, `review-budget.py round --closing`: from Phase 3 on, the only way to close such a finding. At most 2 per gate and 6 per run (`max_closing_rounds_per_gate`, `max_closing_rounds_per_run`). Its history entry holds the commit that was checked out.
- **The design gate asks for a failing test** for each such finding before Phase 3 starts.
- A state whose repair round, must-fix or closing count does not match its records is refused. So is an open must-fix that the gate's own findings call resolved.
- **A new gate status, `repaired`**, for a gate that had its repair round.
- **An open item says if it was a must-fix (`was_must_fix`) and which entry of its gate's history closed it (`closed_by_entry`)**, so a report does not have to work that out from times.

### Upgrade

- A domain plugin that pins `^0.4.x` does not accept this version: it needs its own release, with the new text of `lib/dispatcher-core.md` §2.5 and a step for the closing review.
- Stepping back to 0.4.0: its review budget refuses the state of a run that had a repair round (it does not know the status `repaired`) and writes nothing. Finish such a run on 0.5.0. If the run stopped after its repair round, the gate has the status `stopped`: 0.4.0 accepts that state, and the release stays refused because the run was stopped.

## 0.4.0 — 2026-12-25

### Added

- **A token estimate before the run, a count, and a cap (MC-8).** `scripts/token-budget.py`, `lib/token-estimates.json`, `docs/TOKEN-BUDGET.md`.
  - `/conduct new` shows a range per tier with its source. STANDARD and MAJOR ask once, in an interactive session without a cap of the user's own.
  - Hooks count the tokens from Claude Code's transcripts, subagents included, per phase and across resumed sessions. The agents' own guesses of tokens and money are gone from `lib/dispatcher-core.md` §2.1.
  - At 80% of the cap a warning; at the cap the run saves its state and pauses. The user sets the cap with `--token-cap 60M` or `CONDUCTOR_TOKEN_CAP`. No gate or check changes. A failure to count never stops a run.
  - **Upgrade:** a run now has a default cap (STANDARD 120M). `--token-cap none` turns it off. "Cost per successful outcome" is counted in tokens.
- **The audit event `workflow.tier_classified` is sent (MC-10)** when the state's `tier` is set or changes. Opt-in, like every audit event.

## 0.3.1 — 2026-12-25

### Fixed

- **The Gemini validation could be refused before it ran.** The `gemini-validator`, `research` and `pentest-coordinator` agents worked out the path of `scripts/agy-print.sh` in the shell command itself. A guard that reads commands before they run, such as the install gate of the governance plugin, refuses a program whose path the shell computes, so the review never started. The agents now call the helper by the path Claude Code fills in.

### Added

- `scripts/gemini-validate.sh`: one validation under the wall-clock budget, called by `gemini-validator` in both modes. It ends with a line `AGY_EXIT=<status>`; a missing argument, a name that is no agent name and a missing helper are a `VERDICT: ERROR`, never a pass.
- `tests/test-gemini-validate.sh`, run by CI.

### Changed

- `CONDUCTOR_KERNEL_ROOT` is read by `scripts/gemini-validate.sh`. The `research` and `pentest-coordinator` agents no longer read it and no longer search the plugin folders: they use the kernel they were loaded from. The `critic` agent's audit check needed the variable to be set; it uses its own kernel too.
- The validator's command ends with the validation's own exit status (2, 3 or 124, for example). It always ended with 0 before.

## 0.3.0 — 2026-12-24

A minor version: runs that passed before can be refused.

### Added

- **The design gate: failing tests before the code (MC-3, MC-4).** On STANDARD, MAJOR and CRITICAL runs in the dev domain the security, privacy and acceptance rules of the design live in `.conductor/design.json`, one test each. `docs/DESIGN-GATE.md` has the steps, the format and what it does not close.
  - `record-run.py design --red` records each test failing before the code, `design --green` passing on it (`bulletproof.design-run.v1`, `schemas/design-run.v1.schema.json`). A framework that writes a JUnit report starts once for all rules.
  - `record-run.py accept-plan` records that a builder's plan was accepted.
  - A rule changed or removed after Phase 3 had begun, and a changed test or test command, is named at the gate for review.
  - `.conductor/runs/design-summary.json` (`bulletproof.design-summary.v1`) names the judged design's files by hash, for a release gate or a dossier.
  - A rule can carry the requirements it proves, the findings it closes and `legal_refs`, which `--red` copies to `BRD-tracker.json`.
  - **Limit:** an open review finding does not stop this gate, whatever its severity. conductor-dev's release gate refuses an unresolved CRITICAL finding from 1.6.0 on; an unresolved HIGH one is only named.
- `tests/test-design-gate.py`: every case runs the shipped hooks, among them a small project from an empty folder to `pre_release` without a refusal.

### Changed

- **Breaking: one run per folder.** A project with two state files that both name a run is refused after the update: no gate, no `record`, no builder and no write of a state file passes while `conductor-state.json` and `workflow-state.json` both name one, finished or not. The way out: move the state file of the finished run out of the project and commit that; when both go on, finish one first and keep the other's file outside the project until then. A second file that names no run is ignored. `docs/ADMINISTRATOR.md` has the rule.
- **Breaking: the last phase on record counts only for the run it belongs to.** Until now a finished run's phase 7 stayed on record, and the next run in the folder could open phases without the gates before them.
  - **What changes for you:** the first state write of a run that is under way during the update is judged from phase 1, once. A run whose gates are in the state and whose work is committed goes on without a stop.
  - **What you see** otherwise is a block that ends with "This write is judged from phase 1 on". What to do:
    - The run passed a gate unchecked, for example with a `COLD START`: do the named check now and record it.
    - The run was raised to a higher tier on the way: do the checks that this tier asks for in the earlier phases.
    - The run is in phase 2 or later with uncommitted files: commit them.
  - **No cold start any more.** With no phase on record, as in a new clone or after the record was deleted, the write is judged from phase 1, too; until now one write passed without its gates. A new project starts in phase 1 as before, and a clone of a run whose gates are in the state goes on. Deleting the record was the documented way to skip one check: it is gone, and nothing replaces it. A lower tier for the whole run, written without changing the phase, is still possible and reported as `RECLASSIFIED`. The `COLD START` message and the audit event `gate_cold_start` are no longer sent.
  - **MINOR and TRIVIAL runs, and runs outside the dev domain:** with no phase on record, a write after phase 1 is asked for the gates of STANDARD, or blocked for the domain, because nothing shows whether the tier was lowered just now. Write the state once in phase 1, then in its phase; the block says so. A clone in the middle of such a run needs the same one step. A run that starts in phase 1 notices nothing.
  - A block names every missing gate at once, not one per try.
  - A state without `initiated_at`, `workflow_id` and `session_started_at` is judged from phase 1 on every write. The block says so: add `initiated_at`, as text, with the time the run started.
  - **One rule for the record:** it counts only when it is whole, names this run, and no save has failed since. Otherwise nothing of it is used, its tier and domain included: another run's MINOR or non-dev record lowers nothing for this one. The record is now `.conductor-cache/conductor_run_phase`. The file of the versions before, `conductor_last_phase`, stays where it is and opens no phase; a run of tier MINOR or TRIVIAL, or outside the dev domain, that is under way during the update therefore writes its state once in phase 1.
  - **A damaged record, and a cache folder that cannot be used, skip nothing either.** A line without a valid tier or domain, or with fewer than five fields, counts as no record, for the design gate too. When `.conductor-cache` is a file, a dangling link or read-only, the write is judged from phase 1 on, whatever is on record, and the block says that the phase cannot be saved and what to repair; until now gates were skipped without a message.
  - **A phase that is not saved is always reported, and an old record does not come back.** The hook says so and puts `.conductor-phase-not-saved` beside the state file until a save succeeds; where that is not possible, it deletes the older record or blocks the write. That covers a full disk, an immutable file, a linked `.conductor-cache` whose target is away, and a state that got another phase, tier, domain or run while it was checked. Until now the older, higher phase counted again after the repair, and the next step read as a rollback. Other changes of the state file during the check, such as those of the audit emitter, do not matter.
  - **Audit events of the gate check are sent after the phase is saved,** and a block waits at most 5 seconds for them. A slow sink no longer keeps a phase from being saved.
  - **A state that `jq` cannot read but other tools can is blocked** when it names a run: half of a surrogate pair (a cut emoji) or a very deep nesting. Until now the hook called it invalid JSON and every write passed. The same characters in the written text no longer keep the hook from running. A half-written state still passes, and the message now says that the gates were not checked.
  - **A tool that fails, as on an overloaded machine, no longer drops a gate without a message.** One failed start of `jq`, `cut` or `basename` could let a write pass unchecked and without a word. The gate lists no longer need a temporary file: with bash 3.2 and a full disk they were empty, and a jump from phase 1 to 7 passed. A check that cannot run (git, the schema, the initiator) is reported.
  - **A phase number that no phase has is blocked,** at every tier: below 0, 9 and above, or longer than 16 characters. A very large one ran until Claude Code stopped the hook, or was taken for another phase, and the write passed. `-0` and a number written as text with a sign or an exponent (`"-1"`, `"1e1"`) still pass, with the message GATES NOT ENFORCED.
  - **The state file is recognised under another spelling and through a link.** `Conductor-State.json` on a disk that ignores case, a symbolic link and a second name in the same folder were not checked. A file that only has a similar name is left alone.
  - `SESSION_DIR` no longer moves the record: there is one per project.
  - **An older conductor-dev beside the kernel** runs the same hook with its own rules and its own record. It opens nothing in the kernel's hook, but it can still block a write or print `COLD START`: update both together. `docs/ADMINISTRATOR.md` has the details.
  - **Phase 6 is not forgotten in a clone.** With no phase on record, or with one that does not name this run, a write that passes over phase 6 is asked for `post_deployment`. If the run was never in phase 6, write its state once in phase 5, then go on; the block says so.
  - Two runs with the same `workflow_id` are told apart by `session_started_at` when `initiated_at` is missing.
- A blocking-tier state write that sets a code gate or enters Phase 3 is refused when judging it crashes or takes too long; until now it passed with a note. An edit that creates the state file is judged like a write. An edit of a state file is refused when what it leaves cannot be worked out, and a write of a workflow's state when it cannot be parsed, also without `.conductor/checks.json`. The design records are reserved for `record-run.py` before the project has a state file.
- **Refused now on those runs:** a state write that enters Phase 3 without the failing runs; a dispatch of `conductor-dev:conductor-builder` that is neither `MODE: plan-only` nor names an accepted `PLAN:`; `post_implementation` and `pre_release` without the passing run on the code as it is, or while a closed review finding names no test. A CRITICAL or HIGH finding needs a test that failed before the fix; a lower one may be dropped with a reason, and a HIGH one that was wrong by the operator, whose answer in the question tool a hook records. A `current_phase` without a number is refused too, and a workflow that is called finished is judged until its design passed.
- **Upgrade:** a run that the previous version already had in Phase 3 is not refused, and its gates say so. Without the kernel's phase record (a fresh clone) it is judged: write the rules of the remaining work and record their failing run.
- The implementer reads back its task in a dispatch of its own, before it writes code (`lib/dispatcher-core.md` §2.3). §2.9 makes the threats, the privacy points and the acceptance criteria one set of tests, instead of a threat register, a security section and a test plan.
- A domain plugin that pins `^0.2.x` does not accept 0.3.0: it needs its own release.

### Fixed

- **The code gate closes three gaps in what a recorded run proves.** `docs/RECORDED-RUNS.md` has the rules.
  - The code fingerprint is made of the files' own bytes. Its format, and its value for a clean checkout, stay the same.
  - A symbolic link that leaves the repository refuses the gate and the recording, and the refusal says what to do. Runs that passed before with such a link are refused now.
  - A state file reached through a symbolic link is judged in the link's own project as well.
- When a hand-written record cannot be moved aside, the message says so instead of "was moved".
- **A run recorded after a release gate round can be tied to the release.** The code fingerprint leaves out the files the release gate writes under `.conductor/rc/<tag>/` and `compliance-evidence/attestations/`, by exact name; any other file there still counts. Where such files were there when a run was recorded, the run now reads as "of other code than is here now": record it again.
- **The phase hook has 60 seconds instead of 10.** Claude Code stops a hook at its time limit, and a stopped hook judges nothing. On a very busy machine 10 seconds could be too short.
- **A hook whose script is gone no longer blocks agents.** When a plugin update removes the running version in the middle of a session, its hook lines still run. python3 then exits 2, which Claude Code reads as a block: in a real session every Agent call was refused by the missing `scripts/efficiency-guard.py`, a hook that only saves tokens. Every line in `hooks/hooks.json` now looks for its script first. If it is gone, the help hooks (`session-start.sh`, `efficiency-guard.py`) do nothing, and the gates (`post-state-write.sh`, `code-gate-runs.sh`) say `NOT CHECKED` with the script's name and ask for a restart of Claude Code. **Limit:** they do not block without their script, so that gate is not enforced until the restart. `tests/test-hook-missing-script.py` (new CI step) runs every line with its script missing and with a script in its place.
- **A stop signal no longer loses a validator or its cap hit.** `scripts/review-budget.py run` caught SIGTERM, SIGINT and SIGHUP only while it waited for the validator. A signal right after the start ended the runner at once: the validator kept running and using tokens, and no cap hit was recorded. A signal between the validator's end and the write of the cap hit lost the record. The signals are now caught from before the start until the cap hit is recorded, so a runner that waits for the state's lock stops only after that. Output that nobody reads any more does not lose the cap hit either: it follows after the record and without the state's lock, and a caller that stops reading it holds the runner for at most 60 seconds, or 10 after an earlier stop signal. A stop signal during the audit step after the record waits for that step, which has a limit of 60 seconds. `tests/test-review-budget.py` forces each of these moments.

## 0.2.17 — 2026-12-22

### Added

- **Foreground agents, so there is nothing to poll (MC-1).** `scripts/efficiency-guard.py`, a PreToolUse hook that acts only inside a conductor workflow, runs every agent of a headless session in the foreground. It never denies a call and is not a security control. It leaves interactive sessions, attended Agent SDK sessions, forks and auto permission mode as they are; there, `lib/dispatcher-core.md` §2.10 only tells the agents not to poll, and in headless runs to start agents in the foreground.
- **Context cap of about 150,000 tokens (MC-2).** All 19 agents set `autoCompactWindow: 150000`; models are unchanged. Start the orchestrator with `claude --autocompact 150k`: a plugin cannot set it. `lib/dispatcher-core.md` §5, `docs/EFFICIENCY.md`.

## 0.2.16 — 2026-12-21

### Added

- **A review loop over its cap stops and escalates (efficiency proposal P1).** `scripts/review-budget.py round` already ended a loop at the gate's cap with CARRY_FORWARD or STOP. Every such round, and every later review of a carried-forward gate, now also escalates: three more stdout lines (`ESCALATE: <question for the operator>`, `OPTIONS: accept_open_items, authorize_extra_round, stop_run`, without `authorize_extra_round` once the gate's extra rounds are used up, or after a STOP only `stop_run`, and `ESCALATION-ID: ESC-<n>`) and a pending entry in the new `review_budget.escalations`; a newer escalation of the same gate supersedes an unanswered older one. Characters that are not printable (control characters, Unicode line and paragraph separators) in `REASON:` and `ESCALATE:` text, on every STOP path and in error messages too, are shown as `?`, so a finding id cannot forge a protocol line. A review of a gate whose rounds are used up (carried forward, or passed at its last allowed round) is recorded but not counted as a round, so no number of re-reviews runs a gate's count past its ceiling; a clean re-review of a gate that passed still passes (of a carried-forward gate, it escalates again). It keeps the number of the last round (with `over_cap_attempt` in its history entry and its own label for generated finding ids); 0.2.15 numbered it as the next round, which a later authorized round would have reused.
  - New `answer` subcommand records the operator's answer to one pending escalation, exactly once, with the operator's words and the question asked: `accept_open_items` (the phase continues), `stop_run` (the run stops), or `authorize_extra_round`, which gives a carried-forward gate exactly one more round: its cap becomes its rounds used + 1 whatever the configuration says later, its carried-forward findings are reopened and still block in that round until it lists them under `resolved` (re-reported ones, matched by id and severity, are updated in place, never duplicated; a finding without an id gets a generated one per round, so list that id under `resolved`), at most `max_authorized_extra_rounds` (new, default 1) per gate, and the same operator words cannot authorize a second round of a gate. Refused with exit 2 and nothing recorded: a STOP (rule D1), a replayed, superseded or unknown escalation, an option it does not offer, an unattended run (`run_mode.mode` `unattended` or `CONDUCTOR_UNATTENDED=1`). Answers are cap hits (actions `accept_open_items`, `authorize_extra_round`, `stop`), so the existing audit emitter reports them. A state is refused (exit 2) when `gates.*.extra_rounds` does not match its authorization records, or an authorization is not bound to exactly one escalation of its gate answered `authorize_extra_round` at the same round count. **Limit:** the state file and the command line cannot authenticate the operator, so an orchestrator that ignores its instructions could record an answer nobody gave; an answer is an audited, bounded record (one round per gate by default, never after a STOP, never unattended), not proof of who gave it.
  - `report` lists escalations and authorizations. Exit codes and default caps are unchanged.
  - **Behaviour changes:** a findings file that lists the same finding (id and severity) twice counts it once; a review past the cap sets aside a re-reported open item by id and severity (0.2.15 also compared the category); a finding's stop level sticks until a round resolves it.
  - **New state refusals (exit 2, nothing written),** each a sign of a hand-edited or damaged state that would otherwise buy rounds or lift a STOP: `extra_rounds` that does not match the authorization records; an authorization not bound to exactly one escalation answered `authorize_extra_round` at the same round count, or one whose words or question differ from that escalation's; an escalation answered `authorize_extra_round` without its authorization; a gate's `rounds_used` below its latest authorization's or below a counted round in its history; an empty `stopped` while an escalation, a cap hit or a gate records a STOP. States written by 0.2.14 and 0.2.15 pass these checks (tested).
  - `tests/test-review-cap-escalation.py` (66 checks, new CI step). Negative control: against the 0.2.15 script 55 fail. Eleven single-line mutations of the new code (extra-rounds check, one-line output, reopened items blocking, superseding, unattended refusal, the D1 guard, operator-words reuse, the round ceiling, the stop evidence, the history floor, duplicate findings) each turn it red.
  - `schemas/workflow-state.schema.json`: `review_budget.escalations` (a STOP escalation may offer only `stop_run`; an answered one carries the answer and the operator's words), `review_budget.authorizations`, `gates.*.extra_rounds`, open-item statuses `reopened` and `resolved`, cap-hit actions `authorize_extra_round` and `accept_open_items`.
- **Code gates need recorded runs (W4-9).** A project declares its lint, type and test commands in `.conductor/checks.json`; `scripts/record-run.py record` runs them and writes one `bulletproof.recorded-run.v1` record per check to `.conductor/runs/` (command, exit code, output SHA-256, and a fingerprint of the code it ran on; `schemas/recorded-run.v1.schema.json`). `gates.yaml` names the code gates (`post_implementation`, `pre_release`: `test`, plus `lint` and `type` when declared). A new hook, `hooks/scripts/code-gate-runs.sh`, refuses a state write that newly sets a code gate to a passing status unless every check it needs has a `record` run of the declared command that exited 0 on the code as it is now: as a PreToolUse hook it denies the write before it happens, and as a PostToolUse hook it reports a refusal (block, exit 2) for a write that got past the first pass, which cannot undo that write but keeps refusing every later state write while the gate stays set; on advisory tiers a refusal is a system message. `record-run.py gate` judges one gate; `record-run.py exec [--hook]` records any command or hook run, so a guard's refusal can be cited as evidence. A Write or Edit of a record or of the gate bookkeeping under `.conductor/runs/` is blocked and the file set aside; a refused gate is judged again on every later write; a write cannot relax the tier the hook already saw; records stay out of `git status` (a `.gitignore` in `.conductor/runs/`). Opt-in: a project without `.conductor/checks.json` gets a system message, not a block. The shell-write bypass (REQ-E-13) stays open until CI arbitrates (W2-4). Docs: `docs/RECORDED-RUNS.md`. Tests: `tests/test-record-run.py` (CI), including the plan's check: a code gate set to `pass` by hand, with no recorded run, is refused.

### Changed

- **Only CRITICAL and HIGH review findings go back to the producing agent (efficiency proposal P2).** `review-budget.py round` sends MEDIUM, LOW and INFO findings that are not stop-level to `review_budget.backlog`: they are not blocking findings of the round (a round with only those passes, so they cost no re-dispatch and no re-review) and a `BACKLOG:` line names them. They are fixed in one batch before the Phase-4 exit, which waits until the new `review-budget.py backlog check` prints `REVIEW-BACKLOG: CLEAR` (exit 0; `OPEN` is exit 10). `backlog close` records each item as fixed (with the commit and its verification) or accepted (in the operator's words, never in an unattended run). The same id and severity still open at a gate is one backlog item. The orchestrator step that batches the backlog and runs `backlog check` before the Phase-4 exit is in `lib/dispatcher-core.md` §2.5 and conductor-dev's `agents/conductor.md` (REVIEW BUDGET).
  - Configuration: `review_budget.backlog_severities` (default `[MEDIUM, LOW, INFO]`) and `CONDUCTOR_REVIEW_BACKLOG_SEVERITIES` (a comma list, or `none` for the earlier behaviour, every finding re-dispatched). CRITICAL and HIGH are refused; a stop-level finding (CRITICAL, or security-critical by `security_stop_severities`) is never backlogged, and neither is a finding the gate still tracks (an item the operator reopened, or an unresolved finding of an earlier round, whatever severity it is re-reported at).
  - **Behaviour change:** with the default, a round whose only findings are MEDIUM, LOW or INFO now PASSes where 0.2.15 said REVISE. `tests/test-review-budget.py` pins `none` so it keeps covering the round mechanics for every severity.
  - Schema: `review_budget.backlog` (a fixed item carries its evidence, an accepted one the operator's words). `report` lists the backlog.
  - `tests/test-review-backlog.py` (32 checks, new CI step). Negative control: the 0.2.15 script fails 26 and the P1-only script 25.
  - **New state refusals (exit 2):** a CRITICAL or HIGH backlog item, a closed item without `closed_at` or without text evidence or operator words, an item without `finding_id` or `id_digest`, and a round history that names a backlog item the state no longer holds. Backlog ids are allocated past the highest one, so a gap never makes a duplicate; `backlog close` reads no configuration.
- **The orchestration rules of the efficiency proposals P1-P8 are in the canonical dispatcher prose (`lib/dispatcher-core.md`).** §2.5: every review loop (not the Gemini remediation loop, which keeps its bound of 2) runs under `scripts/review-budget.py`, whose decision line overrides any "re-dispatch until" wording, a budget decision is never a gate verdict (a phase exit that needs the reviewer's passing verdict stays blocked without it), an exit-2 error records nothing, and operator text and evidence reach the command as files, never as shell source; a cap escalation is put to the operator in an attended run and left standing in an unattended one (P1); MEDIUM, LOW and INFO findings go to the review backlog, fixed in one batch before the Phase-4 exit, one batch per exit; in an unattended run what the batch leaves open is reported as open items and the exit proceeds (P2). §2.6: the security, spec-alignment and test-code QA reviews of the implementer's commit (gates `security_impl`, `spec_alignment_impl`, `qa_tests`, distinct from the Phase 1-2 contract gates) run as one parallel wave recorded in `review_waves[]`; the REVISE gates' findings are merged into one re-dispatch, and each new commit gets all three reviews again (P5). §2.7: STANDARD and MAJOR run a time-boxed, read-only spike before architecture (P4). §2.8: scope freezes at the Phase-1 exit; new scope becomes a follow-up, a CRITICAL or HIGH security finding is admitted (P3). §2.9: the architecture stays at the interface level with a "Security and failure modes" section, and the test plan is test code written first, with a negative test per security rule (P7). §4: `phase_history[]` records each phase's start and end (P8). §2.4: Gemini validation runs after agents that produce file artifacts; reviewer dispatches are on an enumerated allowlist and are not validated again, and an unavailable `agy` still applies the ERROR row (P6). §8: the "MAX 2 RETRIES" rule becomes "BOUNDED LOOPS": review loops follow the review budget, other retries (a failed dispatch, the Gemini remediation loop) stay at 2; the spec-alignment DRIFT loop is bounded by the review budget, and its reviewer gives each mismatch a stable id and a severity. §2.5 also says `review-budget.py` alone writes `review_budget` (other keys change with `Edit`; an exit-2 state error is reported, never repaired), its files live in `.conductor-cache/` next to the state file, and a gate whose exit needs the reviewer's verdict has its backlog items fixed before that exit. §2.8 lists every scope-freeze follow-up in the final report. `agents/critic.md` (POST-ARCHITECT) judges the interface level and the security section; `agents/gemini-validator.md` names the allowlist.
- **Schema:** `spike`, `scope_freeze`, `review_waves`, and typed `phase_history` entries (the legacy entry shape stays accepted). These are prose rules recorded in state; no hook enforces them yet, so runs already in flight are not broken.
- **Unattended registry:** new `review-budget-escalation`, `budget-verdict-exit`, `scope-freeze-classification`, `spike-approval` and `review-backlog-acceptance`; `max-retries` re-anchored on the bounded-loops rule. `docs/UNATTENDED.md` no longer says the canonical block is unchanged.

### Tests

- `tests/test-orchestration-rules.py` (new CI step): the prose contract of each rule, the removal of the superseded wording, and the schema records with seven refusals. Negative control: against the 0.2.15 `dispatcher-core.md` and schema, 20 of 21 fail.

## 0.2.15 — 2026-12-14

### Fixed

- **The review budget's finding identity is no longer a secret-scanner hit.** `scripts/review-budget.py` wrote the SHA-256 of each finding's full id as `id_key` in `review_budget.gates.*.findings` and `review_budget.open_items`. gitleaks' default `generic-api-key` rule matches a name containing `key` followed by a high-entropy token, so every entry was reported as an API key: a PRD-to-delivery run's release candidate was refused with 87 secrets findings, all of them these fields. The field is now `id_digest`, a name none of the rule's keywords (access, api, auth, key, credential, creds, passwd, password, secret, token) match; gitleaks 8.30.1 on that run's state file reports 87 findings before and 0 after.
  - **Backward compatible.** A state written by 0.2.14 still loads: `id_key` is read wherever `id_digest` is (resolving, carrying and re-report matching), and each such entry is rewritten as `id_digest` on the next write. `id_key` is never written. An entry holding both names with different values, or a non-string value under either, is a state error (exit 2).
  - `schemas/workflow-state.schema.json` defines `id_digest` and keeps `id_key` as a deprecated property in both places.
  - `tests/test-review-budget.py` §13: a generated state has no `id_key` and 0 matches for the reproduced rule, and 0 findings from the real `gitleaks` binary when it is installed (skipped only when it is absent); controls show the `id_key` form is reported on every entry; a 0.2.14 state resolves and carries by `id_key` and is rewritten.
  - A state already committed with `id_key` keeps the findings in git history; gitleaks scans history, so a project that ran 0.2.14 needs a gitleaks baseline or allowlist entry for those commits.
- **An optional Phase 6 that never ran no longer blocks 5 -> 7.** `hooks/scripts/post-state-write.sh` enforces every phase's exit gates on a multi-phase jump (H6), so a 5 -> 7 transition demanded `verification_status.post_deployment` even when deployment was skipped. `schemas/gate-contract.json` says of that gate: "Phase 6 is optional; if never entered, no 6-exit transition occurs and the gate never fires". The hook now drops an optional phase's exit gates from a jump that passes over it only when nothing shows the phase was entered. It fails closed: the phase counts as entered when the hook saw any write at phase 6 (a sticky `.conductor-cache/phase_entered_6` marker, also set from a cache line written by an older hook), when the state records it (`phase_6_completed_at`, `verification_status_phase_6`, 6 in `phases_completed` / `completed_phases`), or when `post_deployment` has any recorded status. A rollback cannot hide a phase that ran, and a missing state record never removes a gate. 6 -> 7 is enforced as before, and so is every other gate in a jump's range (4 -> 7 still enforces the phase-4 and phase-5 gates). The skip is reported (`OPTIONAL PHASE SKIPPED` system message; `optional_phase_skipped` audit event when phase auditing is enabled). Tests: `tests/test-gate-contract.py` `OPT6/*`.
  - Dual-land: conductor-dev's copy of the hook (identical apart from its `SCHEMA_FILE=` line) and of `tests/test-gate-contract.py` must take the same change. Both copies run on every state write, so a 5 -> 7 skip passes only once both have it.

## 0.2.14 — 2026-12-13

### Added

- **Unattended runs: every kernel ask point has a documented behaviour.** `lib/unattended-ask-points.json` lists each place in the agents, the canonical dispatcher block, the skills and the playbooks that asks, confirms with, escalates to or waits for a person. Each one says what happens when nobody can answer: a documented default, or a hard stop with a reason for risky actions only. See `docs/UNATTENDED.md`; the dev-domain conductor detects the mode (conductor-dev `scripts/run-mode.sh`).
  - `tests/test-unattended-ask-points.py`, byte-identical in conductor-dev, fails CI on any ask point the table does not classify.
  - The research agent no longer asks in an unattended run (its dispatch prompt starts with `RUN_MODE: unattended`). It sets the scope from the description and PRD, skips the company-profile questions, and writes a missing Section 3.6 from the BRD's own objectives, users and constraints, marked as derived and needing sign-off.
- **Contract consumer tests for two upstream contracts.** Each vendors the upstream file under
  `contracts/<repo>/`, pins its sha256 and source commit in `pin.json`, and runs in CI
  (`kernel-tests`).
  - `tests/test-memory-mcp-manifest.py`: every `mcp__bulletproof-memory__<tool>` and
    `mcp__claude-memory__<tool>` reference in a tracked file must name a tool in
    bulletproof-memory's `contracts/mcp-tools-v1.json`, and a glob must match at least one.
    All 71 references found today resolve. Same test as conductor-dev's.
  - `tests/test-events-v1-audit-event.py`: `schemas/events/audit-event.schema.json` must equal
    the copy bulletproof-event-router's events/v1 embeds as `$defs/kernel_audit_event_v1`, and
    events/v1 must accept a kernel-valid audit event wrapped per the documented mapping and
    refuse one the kernel schema refuses. An edit to audit-event v1 now fails here until the
    router's contract moves with it.
- **Review rounds are capped and every external validation is time-boxed.** On a measured
  PRD-to-delivery run, review loops had no cap and one Gemini validation held the run for 595 s
  although Gemini had answered in about 45 s. `scripts/review-budget.py` is the bound: `round`
  records one review round of one gate and answers PASS (0), REVISE (10), CARRY_FORWARD (11: cap
  reached, the blocking findings become open items for the final report and the phase
  continues) or STOP (20: cap reached with a stop-level finding, or the run was already
  stopped); `run` runs a validator in its own process group under a wall-clock budget and
  records a timeout; `report` prints the open items. Defaults live in the new `review_budget`
  section of `lib/budget-defaults.yaml` (2 rounds per gate, 3 in phases 3-4, 300 s per
  validation) and are overridden by `CONDUCTOR_REVIEW_MAX_ROUNDS`,
  `CONDUCTOR_REVIEW_MAX_ROUNDS_P<phase>` and `CONDUCTOR_VALIDATION_BUDGET_SECONDS`. Every cap hit
  is written to `conductor-state.json` `review_budget.cap_hits` and emitted by
  `audit_emitter.py` as `review_cap_hit` (warning) or `review_cap_stop` (error).
  `tests/test-review-budget.py`.
  - **Rule D1: at the round cap, ANY open CRITICAL finding stops the run**, whatever its
    category; a security-critical finding (CRITICAL or HIGH with a security category,
    `security: true` or a security reviewer) stops it too. Every key of a findings file is
    read in any case (`Severity`, `SEVERITY`, `"Security": true`, `"Category": "security"`);
    the severity value is stripped of whitespace and newlines and case-folded, CRIT / MED /
    INFORMATIONAL are aliases, and a missing or unrecognised severity counts as CRITICAL,
    never HIGH. The reported value is kept as `severity_raw` and shown in the report. A
    CRITICAL marked `"blocking": false` is still blocking.
    No configuration can lower it: `review_budget.stop_severities` always includes CRITICAL,
    names are trimmed and upper-cased, and an unknown severity name (aliases such as CRIT included) is a config error (exit 2).
  - **A findings file with a duplicated key is refused, not merged.** Any object, at any
    depth, with a key given more than once (exactly, or as a case variant such as `severity`
    and `Severity`), and any string that is not valid Unicode (a lone surrogate), makes the
    whole file invalid: exit 2, a stderr line naming the key and its path, nothing recorded
    and no round consumed. The same file is refused on every call, so it can neither burn
    rounds nor stand in for a review; an already-recorded STOP is still returned first.
  - **A finding's identity is the SHA-256 of its full id** (`id_key` in the state), kept
    apart from the id shown in reports (an id over 120 characters is shown as a prefix plus
    16 hex digits of that hash). `"resolved"` matches full ids only, so ids that share a long
    prefix stay distinct and no crafted id can resolve another finding.
  - **Resolution is explicit.** Each gate keeps a per-finding history (id, normalised
    severity, stop-level, resolved). A finding is resolved when a later findings file of the
    same gate lists its id under `"resolved"` (`{"findings": [...], "resolved": ["F1"]}`). A
    stop-level finding from an earlier round that is neither reported again nor resolved still
    counts: the gate cannot PASS, and at the cap the run stops.
  - **Corrupt or unwritable state is exit 2**, never a traceback and never a silent reset of a
    gate's round count (a `review_budget` block, gate entry, list, flag or count of the wrong
    type, a gate without `rounds_used` or `status`, a `stopped` record without a reason, a
    state nested too deeply to read or write).
    A STOP that cannot be written still prints STOP and exits 20 (`run`: 124 with
    `REVIEW-BUDGET: STOP`), with a stderr line saying it was not recorded; any other decision
    that cannot be written is exit 2.
  - **`run` exit 124 means a budget hit and nothing else**: the runner killed the validator at
    the budget, the runner itself was signalled, or the validator reported its own budget
    timeout (a `BUDGET:` line, believed only with a non-zero exit). The cap hit records which
    (`detected_by`). A validator that exits 124 on its own is reported as 125, and one killed
    by a signal it did not get from the runner as 128+N. A validator's own exit 2 or 125 passes
    through unchanged; like the runner's, it means no verdict and no budget hit. The tier is
    stripped and case-folded; a state tier that is not a string or not a known tier counts as
    CRITICAL, so its timeout stops the run.
  - **Leftover processes are removed**: at the budget and after a normal exit, the runner
    signals the validator's process group and every process carrying the run's
    `REVIEW_BUDGET_RUN_ID` environment marker, which reaches descendants that left the group
    with `setsid`. Not reached: a descendant that left the group and cleared its environment,
    or on macOS a protected system binary that left the group.

### Changed

- `scripts/agy-print.sh` takes its outer kill and agy print timeout from the validation budget
  (300 s and 290 s by default; were 570 s and 9 min) and enforces the budget with its own watchdog
  when neither `timeout` nor `gtimeout` exists (a stock macOS had no outer limit at all). Timeouts
  end with a `BUDGET:` line. `AGY_OUTER_TIMEOUT` can only shorten the outer kill: 0 (which
  switched `timeout` off), a negative or non-numeric value, or one above the budget is replaced
  by the budget. The `gemini-validator` agent runs it through `review-budget.py run`.

## 0.2.13 — 2026-12-10

### Docs

- The `dashboard-integration` skill now describes the shipped integration: the conductor writes `conductor-state.json`, any tool can read it, and the BPS.ai Dashboard in the Bulletproof suite shows it; the clone, `npm run dev`, `localhost:3001` and SSE event steps for a "conductor-dashboard" that was never published are gone, with `references/sse-events.md`.

## 0.2.12 — 2026-12-07

### Fixed

- **Skill mining finds the Qdrant key file under your home directory.**
  `scripts/lib/skill-mining-helpers.sh` defaulted `QDRANT_ENV_FILE` to
  `"${QDRANT_ENV_FILE:-~/.bulletproof-memory/.env}"`. Inside double quotes the `~` is never
  expanded, so the resolver looked for a relative `./~/.bulletproof-memory/.env`, never found the
  key, and every Qdrant trajectory query failed with `QDRANT_API_KEY not found in env or .env
  files` unless the key was exported. The
  default is now `${HOME}/.bulletproof-memory/.env`; `QDRANT_ENV_FILE` and an exported
  `QDRANT_API_KEY` still win. This was the only quoted-tilde default in the kernel's scripts.
  `tests/test-skill-mining-key-path.sh` (in CI) fails on the old default.
- **The context-management skill names context-guard as a plugin install exposes it.** The skill
  told the orchestrator to call `mcp__context-guard__context_budget` and to read context-guard's
  per-session `effective` file under `plugins/local/context-guard/state/`. Installed as a plugin,
  context-guard serves the tool from its `context-budget` server, so Claude Code names it
  `mcp__plugin_context-guard_context-budget__context_budget`; the old name is only that of a
  server registered by hand. Since context-guard 3.8.0 its state lives in
  `${CONTEXT_GUARD_STATE_DIR:-${CLAUDE_CONFIG_DIR:-~/.claude}/context-guard/state}`. Both
  `SKILL.md` and `references/budget-thresholds.md` now say so.
  `tests/test-context-guard-refs.py` (in CI) fails on the old wording; with `CONTEXT_GUARD_ROOT`
  set to a context-guard checkout it also derives the tool name from that checkout's
  `plugin.json` and `.mcp.json`.

## 0.2.11 — 2026-11-29

One fix: memory tools under both server registration names. One pull request: #11.

### Fixed

- **Memory tools work under either server registration name.** The agents that use memory
  (`retrospective`, `prediction-engine`, `pentest-coordinator`, `secrets-lifecycle`,
  `supply-chain-security`) and the example agent and command listed only
  `mcp__claude-memory__*` tools. The bulletproof-memory server's docs register it as
  `bulletproof-memory`, which names its tools `mcp__bulletproof-memory__*`, so those agents could
  not call it. Each memory tool is now listed under both prefixes; `claude-memory` registrations
  keep working. `tests/test-memory-tool-prefixes.py` (in CI) fails when a memory grant lacks its
  twin.

## 0.2.10 — 2026-11-14

Security fixes for the five conductor-kernel rows of the 2026-11-13 Low-findings triage (rows 34,
36, 39, 40, 42), a test that records the skill-promotion pseudo-terminal limit, and the CI move to
the self-hosted runner. Three pull requests: #3, #4, #5.

### Behaviour changes — read before upgrading

- **An init config that names its own n8n host is refused (row 34).** `lib/stream/stream-init.sh`
  takes the n8n URL from the `N8N_URL` environment variable (default `http://localhost:5679`). A
  config `n8n_url` that differs is refused with `KER-SI-002`, with or without `--dry-run`. A setup
  that named its n8n host only in the config must set `N8N_URL` instead.
- **Stream state is not mutated without a schema check (row 42).** `lib/stream/stream-state-mutate.sh`
  refuses every mutation (`KER-SS-002`, exit 2) when the Python module `jsonschema` is not installed
  or `schemas/stream-state.schema.json` cannot be loaded. Until now such a mutation was stored
  unchecked. Install `jsonschema` for the `python3` on `PATH`.
- **A skill patch only applies to an installed skill (row 39).** `scripts/skill-promote-patch.sh`
  refuses (exit 1) a patch whose header does not map to an existing
  `~/.claude/skills/<slug>/SKILL.md`. Patches that targeted a `SKILL.md` elsewhere (an absolute
  path, a path relative to the current directory, a nested path such as
  `_proposed/<slug>/SKILL.md`, a skill directory that is a symlink out of the skills directory) no
  longer apply.
- **The skill sanitizer rejects more, and its preview hides less (row 36).** Text containing "ignore
  all previous/prior instructions/prompts" is now rejected. The preview no longer removes zero-width
  and bidirectional-override characters; it prints each as `<U+XXXX>` and counts them in a WARNING
  line.

### Security

- **Low-findings fixes, 2026-11-13 triage rows 34, 36, 39, 40, 42 (#4).** Row 34: `stream-init.sh`
  sent the n8n API key to a URL taken from the init config. Row 36: the deny pattern missed "ignore
  all previous instructions", and the preview removed invisible characters that the promoted file
  keeps. Row 39: `skill-promote-patch.sh` took its target from the patch header without confining
  it. Row 40: `skill-promote.sh` and `skill-promote-patch.sh` wrote to the predictable
  `/tmp/.skill-promote-sanit.$$` and `/tmp/.skill-patch-sanit.$$`; they now use `mktemp` and the
  script's own `mktemp -d` directory (no behaviour change). Row 42: `stream-state-mutate.sh`
  accepted a state it could not schema-check. Row 40's other half (`memory-note.sh`,
  `memory-helpers.sh`) is in conductor-dev, not this repository.

### Known limitations

- `lib/stream/stream-spawn-workflow.sh` still ignores a failed mutate and prints `{"ok":true}`
  (README "Known issues in this release").
- The skill-promote terminal check is not a boundary against a pseudo-terminal; #5 adds the test
  that records it (below).

### Changed

- CI: each Linux job in `ci.yml`, and the `gate` job in `codeql.yml`, runs on the self-hosted runner
  when the repository variable `BP_RUNNER_LINUX` is set and on GitHub-hosted `ubuntu-latest` when it
  is not; CodeQL `analyze` stays GitHub-hosted (#3). No behaviour change.

### Tests

- New: `tests/test-skill-promote-pty-known-limit.py` (8) drives the `skill-promote.sh` approval
  prompt through a same-user pseudo-terminal and asserts the behaviour as it is: `APPROVE` and
  `REJECT` written that way are accepted, a pipe is refused (#5). No behaviour change;
  `scripts/skill-promote.sh` is untouched, and `scripts/skill-promote-patch.sh` is not driven through
  a pseudo-terminal.
- New with #4: `tests/test-stream-init-n8n-url.sh` (21), `tests/test-skill-sanitize-preview.sh`
  (18), `tests/test-skill-patch-target.sh` (8), `tests/test-skill-promote-tmpfile.sh` (12),
  `tests/test-stream-schema-fail-closed.sh` (6). All run in the `kernel-tests` CI job.

## 0.2.9 — 2026-11-10

Security fixes from the 2026-11-10 review, and the `jsonpatch` first-append fix that 0.2.8 listed as
a known issue. `hooks/scripts/lib/audit_emitter.py`, `hooks/scripts/post-state-write.sh` (modulo its
`SCHEMA_FILE` line), `schemas/gate-contract.json`, `tests/test-gate-contract.py`,
`tests/test-audit-sink-trust.py`, `tests/test-audit-emitter-retry.py` and
`tests/test-audit-outbox-hook.py` change byte-for-byte together with conductor-dev 1.2.9; ship the
pair. The marketplace pin moves to `conductor-kernel--v0.2.9`.

### Behaviour changes — read before upgrading

- **An audit sink configured only in `conductor-state.json` stops sending.** The destination
  (`transport`, `syslog_target`, `syslog_facility`, `syslog_app_name`, `auth`) is now read only from
  the operator-owned file named by `CONDUCTOR_AUDIT_SUBSTRATE_CONFIG` (default
  `~/.config/conductor-kernel/audit-substrate.json`), under its `audit_sink` object. Move the
  destination there and set `enabled: true` in both files. Until then no events are sent; the state
  write is not blocked, and a notice naming the file appears once per project on stderr and in
  `audit_sink.last_error`. `"trust_state_sink": true` in that file restores the old behaviour and
  removes the control; it is for migration and tests. The `substrate` transport is unaffected.
- **Leaving a phase from a sub-step is gated.** A workflow that went `3 -> 3.5 -> 4` was not gated at
  either write; `3.5 -> 4` now blocks until the phase 3 exit gates pass.

### Security

- **The state file could choose where the audit trail went.** Any agent that can write
  `conductor-state.json` could point the `file`, `http` or `syslog-*` sink at a file or host of its
  choosing. The emitter now takes the destination from the operator-owned config (absolute, outside
  the project and `/tmp`, owned by you or root, not group/world-writable); the same keys in the state
  file are ignored. A sink sends only when both files say `enabled: true`. `events_to_emit` is the
  union of the two lists, so the state file can add event types but not remove one the operator
  listed. A trusted config that exists but fails a trust check is reported on every run.
- **A transition out of a fractional phase enforced nothing.** `N -> N.5` enforces nothing for
  phase N and `N.5 -> N+1` did not either, so a sub-step skipped the parent's exit gates. A move from
  a fractional phase across an integer boundary now enforces the exit gates of every integer phase
  it leaves, as the integer case does. A move between sub-steps of one phase (`3.5 -> 3.7`) still
  enforces nothing; `schemas/gate-contract.json` records that as the only unenforced shape.
- **`skill-publish.sh --output` could delete a directory it did not write.** The bundle step replaces
  the output directory, so `--output "$HOME"` removed it recursively. The script now refuses `/`, the
  home directory, any ancestor of the home or skill directory, a symlink, a non-directory, and a
  non-empty directory with no `manifest.json` written by this script.
- **`code-mode-dispatch.sh` rendered task values as program text.** A `steps[].tool` that is not an
  identifier in `--tool-surface` is refused (exit 2). Trajectory id, agent name, step arguments and
  schema keys are emitted as JSON literals; intent text cannot leave its comment; `envelope_hash`
  must be `sha256:` plus 64 hex characters (exit 3); placeholders are substituted in one pass.
- **An agent could approve its own skill proposal (partial fix).** `skill-promote.sh` and
  `skill-promote-patch.sh` took APPROVE or REJECT from `SKILL_PROMOTE_NONINTERACTIVE_DECISION` /
  `SKILL_PATCH_NONINTERACTIVE_DECISION`, and the audit trail then recorded an operator approval.
  Both are now read only from a terminal on stdin; the variables are honoured with one value,
  `CANCEL`, and piped input is refused. Not closed: a process that allocates a pseudo-terminal
  (`script`, `expect`) can still answer the prompt. Pair the scripts with a permission rule that
  prompts for them.

### Fixed

- **The first append to `spawned_workflow_ids` was lost with `jsonpatch` installed.** RFC 6902
  refuses `add /spawned_workflow_ids/-` on a state with no such list, so
  `lib/stream/stream-state-mutate.sh` exited 1 with a traceback and wrote neither the state change
  nor its `stream.state_mutate` audit event. The `jsonpatch` path now creates the missing list
  first, as the built-in patcher already did. Invalid patches still fail closed.

### Known limitations

- `lib/stream/stream-spawn-workflow.sh` still ignores a failed mutate and prints `{"ok":true}`
  (README "Known issues in this release").
- The skill-promote terminal check is not a boundary against a pseudo-terminal (above).

### Changed

- CI: CodeQL runs behind a gate job that skips the analysis while the repository is private and
  code scanning is unavailable (`CODEQL_ON_PRIVATE=true` overrides); it starts by itself once the
  repository is public.
- Repository links, install commands and package metadata point at the `BulletproofSoftwareAI`
  organization. Author and copyright names are unchanged.
- `SECURITY.md`, `docs/ADMINISTRATOR.md`, `docs/HOW-TO-USE.md` and `config.example` describe the
  audit destination rule; `agents/retrospective.md` describes the terminal-only approval.

### Tests

- New: `tests/test-audit-sink-trust.py` (25), `tests/test-code-mode-dispatch.py` (30),
  `tests/test-skill-publish-output.sh`. All three run in CI.
- `tests/test-gate-contract.py`: S6 covers a fractional source across an integer boundary, between
  sub-steps, backward, and `5.7 -> 6`.
- `tests/test-stream-audit-fallback.sh` 60 -> 61: the first append with either patcher.
- `tests/test-skill-promote-headings.sh`: cases 9-14, APPROVE and REJECT set through the variable
  with no terminal are refused and nothing is promoted, applied or archived.
- `tests/test-audit-emitter-retry.py` and `tests/test-audit-outbox-hook.py` build their sink in the
  state file, so each runs with a private trusted config that sets `trust_state_sink`.

## 0.2.8 — 2026-11-06

Known issue found after release: with `jsonpatch` installed, the first `spawned_workflow_ids` append fails and its `stream.state_mutate` audit event is lost, while `stream-spawn-workflow.sh` reports success. Fixed in 0.2.9; `stream-spawn-workflow.sh` still ignores a failed mutate.

Seventh patch from the 2026-11-04 release audit, after an independent re-verify of 0.2.7.
`hooks/scripts/lib/audit_emitter.py`, `hooks/scripts/post-state-write.sh` (modulo its `SCHEMA_FILE`
line), `tests/test-audit-emitter-retry.py`, `tests/test-audit-outbox-hook.py` and
`scripts/copies-manifest.json` change byte-for-byte together with conductor-dev 1.2.8; ship the pair.
The marketplace pin moves to `conductor-kernel--v0.2.8`.

### Known limitations

- Write order is kept in a counter inside `.conductor-cache/audit-outbox.lock`. If that file is
  deleted, torn, replaced by an older copy or cannot be opened (including a `.conductor-cache`
  directory at mode 000) while the cache outbox, `prior_state.json` or the fallback outbox cannot be
  read, gate transitions written in that period can be lost with no `audit_events_lost` record, and
  `last_error` is then cleared. The audit-sink docs now say so; no fix ships in this release.
- A record already sent can be sent again, with the same `event_id`, while the cache outbox (which
  holds the delivered list) cannot be read and a copy of that record remains in a fallback or spill
  file that could not be removed. It is now listed with the other duplicate cases.

### Fixed

- **A clock step could still lose an event, and so could the two outbox homes blocked in turn.** The
  homes were ordered by `covers`/`awaits` flags and a `seq` taken from the clock, so a clock stepped
  back an hour, or the cache and the fallback made unreadable one after the other, lost a
  `gate_block`. Order now comes from a counter kept in the lock file: each emitter that holds the lock
  takes the next value before it reads the state file, every snapshot is saved with the counter of the
  write it came from (in the same file), and the lock file names the home holding the newest one. A
  run derives events only when it can read that snapshot and has every state write taken since;
  otherwise it holds the current one with its counter, and the held writes are diffed in counter order
  once everything needed can be read. The clock is not used for ordering at all.
- **A sent event came back after 2,000 more.** `delivered` kept the last 2,000 ids, so a record still
  in a spill file that could not be read or removed, or in a fallback that could not be removed, was
  sent again once enough events followed. An older delivered id is now kept while a queue file still
  present held it when it was last read (up to 20,000 more; past that `last_error` says some may be
  sent twice). The ids of held states already diffed, and the `audit_events_lost` record of a file
  left unreadable, are kept the same way.
- **Dropped held states never reached the sink, and `last_error` cut the note.** Past 100 held states
  the oldest were dropped with a note only. Now the emitter stops waiting, diffs from the newest
  snapshot it can read through every held state, and queues an `audit_events_lost` record (`reason`,
  `count`, `first_seq`, `last_seq`); held states whose file is deleted before it is read are reported
  the same way. `audit_sink.last_error` keeps 2,000 characters instead of 200.
- **A writer that drops `emit_count`/`last_error` got one of three repeated `gate_block`s.** The event
  id came from the snapshot alone, so a state that recurred byte for byte reused the ids of its first
  occurrence. The id basis now includes the snapshot's counter (or held-state id).
- **With neither home writable a record could be sent twice.** The events were sent from memory and
  derived again, with nothing to say they had been sent. The queue and the state writes it came from
  now go to a spill file, which is sent from and read like an outbox.

### Changed

- An emitter that times out on the lock keeps the state it read in a spill file (marked with the
  counter it saw plus one half) for the lock holder to diff, rather than records derived from the
  snapshot on disk.
- `SECURITY.md` state the tested guarantees and list the cases that can send an event twice
  or lose one.
- `scripts/copies-manifest.json`: the emitter note no longer carries a date.

### Tests

- `tests/test-audit-emitter-retry.py` 95 -> 125 (22 fail at 0.2.7): the lock
  header and held-state bookkeeping, the pin bound, the snapshot choice (header, no header, stale
  header, unreadable snapshot, a missing counter); homes blocked in turn with 1 and 8 emitters per
  write; the clock stepped an hour back and forward; a delivered `gate_block` past more than 2,000
  events with its spill unreadable, its spill unremovable, the fallback unremovable, and the
  fallback unremovable then unreadable; a busy emitter's state read late; a lock lost between
  load and save; an unreadable newest snapshot not written over; the held-state cap and removed held states reported to the sink;
  `last_error` past 200 characters; a recurring state, held and not; the lock header torn and
  deleted; `prior_state.json` deleted; a spill file as the home. The home-order and held-bound
  checks of 0.2.7 are replaced by these.

## 0.2.7 — 2026-11-06

Sixth patch from the 2026-11-04 release audit, after an independent re-verify of 0.2.6.
`hooks/scripts/lib/audit_emitter.py`, `hooks/scripts/post-state-write.sh` (modulo its `SCHEMA_FILE`
line), `tests/test-audit-emitter-retry.py`, `tests/test-audit-outbox-hook.py` and
`scripts/copies-manifest.json` change byte-for-byte together with conductor-dev 1.2.7; ship the pair.
The marketplace pin moves to `conductor-kernel--v0.2.7`.

### Fixed

- **The dirty-tree ratchet let a rename onto an excluded name through.** A staged `git mv` of tracked
  code onto `.conductor-audit-outbox.lock`, the fallback outbox, a spill name, `workflow-state.json`
  or `.conductor-cache/` hid the deletion of its source, so uncommitted removal of code passed a
  phase transition. A rename or copy is now judged by its source path as well as its destination.
- **An event could still be lost when an unreadable outbox became readable again.** 0.2.6 chose the
  newer queue by the unreadable file's identity (inode, size, mtime), so a `touch`, a restore with
  `cp -p`, or a hard-link swap while it was unreadable made the older snapshot win and the second
  `gate_block` was never derived. No file identity is used now: records from both homes and spill
  files are merged by `event_id`, each save records which other home's snapshot it already includes
  (`covers`), and `seq` is max(previous + 1, the clock in ns).
- **A transition was lost while the fallback outbox was unreadable.** The cache's `prior_state.json`
  was stale (the newer snapshot was in the unreadable fallback), so a fail->pass `gate_pass` and its
  `gate_decision` were never derived. While the fallback is unreadable and the cache outbox does not
  cover it, nothing is derived from the stale snapshot: each state write is held (at most 100, the
  oldest dropped with an `AUDIT EVENTS LOST` note), including those of an emitter that could not get
  the lock, and diffed in order from the fallback's snapshot once it can be read.
- **A sink's text still reached `last_error` through errors that are not `HTTPError`.** A malformed
  status line (`BadStatusLine`), a dropped connection or a refused redirect reported the exception's
  message. Any HTTP-layer failure now reports the status code, or the exception's class name only.

### Tests

- `tests/test-audit-emitter-retry.py` 67 -> 95 (15 fail at 0.2.6): an unreadable outbox readable again
  after a touch, an mtime +1 ns, a `copy2` restore and a hard-link swap; the fallback unreadable (chmod
  only and touched; exact order pass, pass->fail, fail->pass, pass->fail); a busy emitter while the
  fallback is unreadable; a fallback created before any cache outbox, and an older fallback the
  cache outbox covers, each made unreadable; a raw-socket sink with a malformed status line, status code and version
  and a refused redirect; in-process checks that the temp file is fsynced before the rename and the
  directory after it, that a torn outbox that cannot be moved aside is not written over, of the home
  order rules, the held-state merge and bound, the clock-based `seq`, the snapshot used when the cache
  outbox is unreadable, and the `printable` caps. Runs on Python 3.9 (an f-string needed 3.12).
- `tests/test-audit-outbox-hook.py` 35 -> 49 (6 fail at 0.2.6): six `git mv` cases onto excluded names
  (one with the state directory a subdirectory), spill and temp names one character too short or
  long, the emitter's files in a subdirectory state directory, and the 300-character cut of an alert
  line.

### Changed

- Dated rulings, review names and dates, and review-round notes removed from shipped comments,
  docs, schema descriptions and tests (`agents/research.md`, `agents/retrospective.md`,
  `scripts/copies-manifest.json`, `tests/test-audit-emitter-parity.py`, `scripts/change-log-query.sh`,
  `hooks/scripts/post-state-write.sh` and others).

## 0.2.6 — 2026-11-06

Fifth patch from the 2026-11-04 release audit, after an independent re-verify of 0.2.5.
`hooks/scripts/lib/audit_emitter.py`, `hooks/scripts/post-state-write.sh` (modulo its `SCHEMA_FILE`
line), `tests/test-audit-emitter-retry.py`, `tests/test-audit-outbox-hook.py` and
`scripts/copies-manifest.json` change byte-for-byte together with conductor-dev 1.2.6; ship the pair.
The marketplace pin moves to `conductor-kernel--v0.2.6`.

### Fixed

- **An event was lost when an unreadable outbox became readable again.** While the cache outbox
  could not be read, the fallback counted its `seq` from the files it could read and restarted low;
  once the old outbox was readable again its higher `seq` won and its old snapshot was used, so the
  fallback's newer snapshot was discarded and an event derived after it (a second `gate_block`) was
  never sent. A queue saved while the other home is unreadable now records that file's identity
  (inode, size, mtime); while the other file is still that file, the newer queue and its snapshot
  win whatever the `seq` numbers say. Events queued in the formerly unreadable file are sent after
  the events sent meanwhile.
- **The dirty-tree ratchet still let some paths through.** `:!workflow-state.json` and
  `:!.conductor/change-log.jsonl` matched directories of those names (`workflow-state.json/evil.py`),
  and names built to fit the outbox patterns (`.conductor-audit-outbox.json.corrupt-evil.py`,
  `.conductor-audit-outbox.spill-evil.json`, a file literally named `.conductor-audit-outbox.jso[n]`)
  passed. The ratchet now lists every changed file (`git status -z --untracked-files=all`) and
  excludes only exact names: the two state files, the change log, `.conductor-cache/`, and the
  emitter's files in the forms it writes (`spill-<32 hex>.json`, `<name>.<8 chars>.tmp`,
  `<name>.corrupt-<time>-<pid>`).
- **A hostile HTTP sink's reason phrase reached `last_error` and the operator's systemMessage.**
  HTTP errors are now reported as the status code only; every alert line and `last_error` are
  reduced to printable ASCII, and the hook drops anything else before the systemMessage.

### Tests

- `tests/test-audit-emitter-retry.py` 58 -> 67: the outbox readable again (both `gate_block`s and
  all four `gate_decision`s delivered), an unreadable fallback with a read-only cache not written
  over, a lock file swapped while an emitter waits in `flock` (the post-flock inode check), and a
  hostile HTTP sink; an unreadable spill counted as lost once. `tests/test-audit-outbox-hook.py`
  19 -> 35: `/` inside a wildcard part, built-to-match names, directories named like the state
  files, the ad-hoc (`_emit_adhoc_audit`) alert path, and a control character in a file name, in the
  emitter's text and in the hook's own filter.

### Changed

- Dated ruling and round notes removed from `scripts/agy-print.sh`, `tests/test-agy-print.sh`,
  `scripts/copies-manifest.json`, `hooks/scripts/lib/audit_emitter.py` and
  `hooks/scripts/post-state-write.sh`.

## 0.2.5 — 2026-11-05

Fourth patch from the 2026-11-04 release audit, after an independent re-verify of 0.2.4.
`hooks/scripts/lib/audit_emitter.py`, `hooks/scripts/post-state-write.sh` (modulo its `SCHEMA_FILE`
line), `tests/test-audit-emitter-retry.py` and the new `tests/test-audit-outbox-hook.py` change
byte-for-byte together with conductor-dev 1.2.5; ship the pair. The marketplace pin moves to
`conductor-kernel--v0.2.5`.

### Fixed

- **An outbox, fallback or spill file that could not be read was written over or deleted.** A queue
  file the emitter could not open (mode 000, or owned by another user after a `sudo` run) was
  reported as unreadable and then replaced by a new, empty outbox, or, for a spill file, deleted
  unread: its queued events were gone and the next clean write cleared the only report. Such a file
  is now left in place, never written over or deleted, and read again on every write, so its events
  are sent once it becomes readable; until then `last_error` says its events are `UNRECOVERED`, and
  the queue is kept in the other home. Each loss (an unreadable file, or a torn file whose records
  could not all be recovered) also queues one `audit_events_lost` record (severity `error`), sent
  whether or not it is listed in `events_to_emit`, so it reaches the sink and is not hidden when a
  later write clears `last_error`.
- **A deleted or replaced lock file let two emitters own the outbox.** `flock` holds an inode, not a
  path: once the lock file was removed or replaced, a second emitter locked the new file while the
  first still believed it held the lock, and the first then wrote its stale queue over the second's
  (a `gate_block` was lost). After `flock` the emitter now checks that the locked inode is still the
  file at the lock path, retrying if not, and checks again before every outbox write; a holder whose
  lock file changed writes its queue to a spill file instead and stops sending.
- **A busy emitter with nowhere to write dropped its events even with the sink up.** When the lock
  was held past the 3 s wait and no spill file could be written, the events were only reported on
  stderr. They are now sent directly (possibly ahead of older queued events).
- **Loss and not-saved reports reached nobody when the state file could not be rewritten.** The hook
  ran the emitter with `2>/dev/null`, and `last_error` lives in the state file, so with a read-only
  state directory nothing recorded the problem. The emitter now prints `audit_emitter: ALERT: ...`
  lines for lost or unsaved events, and `post-state-write.sh` shows them to the operator in its
  `systemMessage` (`AUDIT EVENTS AT RISK: ...`, at most 3 lines).
- **The dirty-tree ratchet excluded any path starting with `.conductor-audit-outbox`.** The pathspec
  `':!.conductor-audit-outbox*'` let uncommitted source files, whole directories and modified tracked
  files with that prefix through a phase transition. The hook now excludes exactly the fallback
  outbox, its lock, its spill files, their temp files and torn copies moved aside, with `glob`
  pathspecs that cannot match `/` or a leading directory. `tests/test-audit-outbox-hook.py` covers
  17 ratchet cases (8 that must pass, 9 that must still block) and the systemMessage alert.

### Changed

- Docs no longer say the fallback outbox helps on a full disk: it is on the same filesystem as the
  cache. They now say exactly what happens when the state directory is read-only (`last_error` is
  not written; the hook's `systemMessage` is the only record).
- Dated round and session narrative removed from shipped code, hooks and tests.

## 0.2.4 — 2026-11-05 (fix round 3)

Third patch from the 2026-11-04 release audit, after an independent re-verify of 0.2.3.
`hooks/scripts/lib/audit_emitter.py`, `hooks/scripts/post-state-write.sh` (modulo its `SCHEMA_FILE`
line) and `tests/test-audit-emitter-retry.py` change byte-for-byte together with conductor-dev 1.2.4;
ship the pair. The marketplace pin moves to `conductor-kernel--v0.2.4`.

### Fixed

- **An audit outbox that could not be saved lost the failed events once the state moved on.** When
  `.conductor-cache/audit-outbox.json` could not be written (read-only cache, a non-file in the way),
  the emitter kept only the old snapshot, so the next write diffed it against a state that had moved
  on: a gate that failed and then passed never sent its `gate_block`, and the repair cleared
  `last_error`. The queue and its snapshot are now saved together, in the cache or, when the cache
  cannot be written, in `.conductor-audit-outbox.json` beside the state file (a separate file, not a
  field in the state file, because the next writer of the state file need not keep unknown fields).
  When neither can be written, the snapshot does not advance and `last_error` starts with
  `AUDIT OUTBOX NOT SAVED`. `last_error` is no longer cleared while events are queued. The hook's
  dirty-tree check ignores `.conductor-audit-outbox*`.
- **Parallel emitters lost and duplicated events.** Parallel PostToolUse hooks ran emitters on one
  state file with no lock and one shared temp-file name (8 parallel emits: events lost in 5 of 6
  runs with a broken-then-repaired sink, 1 to 9 duplicates with a healthy sink). Every emitter now
  takes an exclusive `flock` on `.conductor-cache/audit-outbox.lock` around load, diff, save, send
  and the state-file writeback, waiting at most 3 s; one that times out spills its records to a
  uniquely named file that the next emitter merges and sends. Every temp file has a unique name.
  Delivered event_ids are remembered (last 2,000), so an event derived again is not re-sent.
- **An unreadable outbox's events were never re-sent.** It is still moved aside; now every complete
  record in it is queued again, and `last_error` and stderr say how many were recovered and how many
  were lost (`count` is written before the records so the header survives a torn tail).
- **Durability.** Outbox, fallback, spill, snapshot and state-file writes go through a uniquely
  named temp file that is fsynced before the atomic rename, and the directory is fsynced after it.
- Correction to the previous entry: delivery is **at least once**, not duplicate-free. A crash
  between a send and the outbox rewrite re-sends that record with the same `event_id`.
- **Stream audit: an INSERT that wrote no row counted as delivered.** A trigger doing `RAISE(IGNORE)`
  makes the INSERT succeed with no row. `kernel_audit_emit` now checks the row count and sends such
  an event to the JSONL fallback, with the reason on stderr.
- **Stream audit: an operator-supplied value could break or forge the fallback line.** Payloads were
  built with `printf '%s'`, so a `"` in `--stream-id` (or `--reason`) wrote invalid JSON, and a
  crafted id could add keys, including a second `event_type`. Every stream audit payload is now built
  by `kernel_json` (json.dumps), and the fallback line by json.dumps; a payload that is not one JSON
  object is kept as the string `payload_raw`.

### Tests

- `tests/test-audit-emitter-retry.py`: 18 -> 40 cases (outbox unwritable three ways, snapshot held
  when nothing can be saved, event_id dedupe against the queue and the delivered ids, torn outbox,
  lock timeout spill, 8 parallel emitters x 10 rounds x 2 sinks with 0 lost and 0 duplicates). At
  0.2.3: 27 passed, 12 failed (one case crashed).
- `tests/test-stream-audit-fallback.sh`: 55 -> 60 cases (RAISE(IGNORE), hostile stream id, fallback
  writer, the documented 2 s lock wait). At 0.2.3: 4 fail.

### Docs

- SECURITY.md: the workflow-mode audit paragraph now states the outbox locations, at-least-once
  delivery, the lock, what durable means and the limit when nothing can be saved; the "Specified,
  not implemented" table lists `kernel.stream.init` creating the stream-state document.
- `lib/stream/stream-init.sh`: the stale "Uses sqlite3 if available" comment is corrected.
- Comments and rule sources no longer cite sections of a maintainer's private instruction file
  (`scripts/skill-publish.sh`, `scripts/lib/agentskills-validator.sh`,
  `scripts/lib/skill-mining-helpers.sh`, `scripts/skill-promote.sh`, the process-knowledge
  development and governance rule files); the rule is stated instead. Example strings that named a
  personal notes tool are neutral.

## 0.2.3 — 2026-11-04 (fix round 2)

Second patch from the 2026-11-04 release audit, after an independent re-verify of 0.2.2.
`hooks/scripts/lib/audit_emitter.py`, `tests/test-audit-emitter-retry.py` and
`tests/test-script-injection.py` change byte-for-byte together with conductor-dev 1.2.3; ship the
pair. The marketplace pin moves to `conductor-kernel--v0.2.3`.

### Security

- **Stream events authenticated against the caller's own subscription.** `stream-handle-event.sh`
  took the subscription, including `authentication.kind` and `audit_warning_acknowledged`, from the
  same stdin document as the event, so whoever wrote that document chose its own authentication: an
  inline `{"kind":"none","audit_warning_acknowledged":true}` was accepted for a stream that had
  never been initialised. The subscription now comes only from the stream's stored state
  (`stream-state-get.sh`), matched on the event's `source`; an inline `subscription` is ignored. No
  stored state → `KER-SE-001` (exit 2); no matching subscription or unreadable state → `KER-SE-004`
  (exit 5); each is audited as `stream.event_auth_failure`. `--event-file`/`--auth-file` calls can
  now authenticate. `stream-init.sh` does not store the stream state; write it with
  `stream-state-mutate.sh` (HOW-TO-USE, API.md §5). Test: `tests/test-stream-auth-lookup.py`
  (1/11 before, 11/11 after).

### Fixed

- **Failed audit sends were lost once the state moved on.** 0.2.2 kept the old prior-state snapshot
  after a failed send, but the next write diffed it against the *current* state, so an event whose
  condition changed again in between was never sent: a gate that failed and then passed lost its
  `gate_block`, a spawned-then-killed agent lost `kill_switch` and `nhi_terminate`, phase 1→2→3
  lost the 1→2 transition, a budget flag that flipped back lost `cost_threshold`. Every computed
  event now goes into a durable outbox (`.conductor-cache/audit-outbox.json`) before the snapshot
  advances, and the outbox is sent oldest first, stopping at the first failure, so queued events go
  out in order and before newer ones, and a record leaves the outbox only once sent (0.2.4 corrects this: delivery is
  at least once, and parallel emitters could still lose or duplicate events). Records carry an `event_id`. Ad-hoc events go through the same outbox. The outbox
  holds at most 1,000 records; past that the oldest are dropped and replaced by one
  `audit_events_dropped` record (severity `error`, counts per type), and the drop is written to
  `audit_sink.last_error` and logged on stderr. Test: `tests/test-audit-emitter-retry.py`
  (7/18 before, 18/18 after).
- **Stream audit events were dropped when the database existed but refused the row.** The seven
  stream scripts ran `sqlite3 … 2>/dev/null || true`, so a DB with no `audit_events` table or a
  different schema, a read-only DB file, or a DB locked by another writer lost the event, including
  `stream.event_auth_failure`, and the script reported success. All seven now write through
  `kernel_audit_emit` (`scripts/lib/paths.sh`): bound-parameter `INSERT` with a 2 s lock wait, else
  the JSONL fallback with the DB error on stderr; when the fallback fails too the script prints
  `AUDIT EVENT LOST` on stderr and the emit returns non-zero. `stream-health.sh` no longer aborts
  before auditing when its metrics query fails; it reports `metrics_error`. Test:
  `tests/test-stream-audit-fallback.sh` (16/55 before, 55/55 after).

### Docs

- `SECURITY.md`, `API.md`, `docs/HOW-TO-USE.md`, `docs/ADMINISTRATOR.md`, `docs/INSTALL.md`,
  `docs/SBOM.md` and `tests/stream-mode-integration.test.md` describe the outbox, the stored
  subscription lookup and the stream audit fallback as built.
- `API.md §5 init` no longer says `stream.init` creates the stream-state document: it never did.
  It is marked NOT IMPLEMENTED, with the `state_mutate` bootstrap to use instead.

## 0.2.2 — 2026-11-04

Security and correctness patch from the 2026-11-04 release audit. `hooks/scripts/post-state-write.sh`,
`hooks/scripts/lib/state-utils.sh`, `hooks/scripts/lib/audit_emitter.py` and
`tests/test-gate-contract.py` change byte-for-byte together with conductor-dev 1.2.2; ship the pair.

### Security

- **Command injection in the state-write hook.** `post-state-write.sh` spliced the written file's path
  and the schema path into `python3 -c` source between single quotes, and `state-utils.sh` did the
  same with the state path and the field name. A directory name containing a quote ran arbitrary
  Python inside a hook that fires on every Write/Edit with no permission prompt. Values now reach
  Python only through argv to a quoted heredoc. Test: `tests/test-hook-injection.sh` (0/7 before,
  7/7 after).
- **Same class elsewhere.** `lib/stream/stream-handle-event.sh` spliced event and auth JSON into
  `'''…'''` literals (an event payload could run code), `scripts/build-skill-index.sh` spliced every
  SKILL.md frontmatter field into `"""…"""` literals (a skill description could run code), and
  `stream-health.sh`, `skill-promote.sh`, `skill-promote-patch.sh`, `skill-publish.sh`,
  `lib/skill-mining-helpers.sh` and `lib/agentskills-validator.sh` did the same with arguments,
  rejection reasons, trajectory records and paths. All now use argv or the environment;
  `stream-health.sh --window-seconds` must be a positive integer. Test:
  `tests/test-script-injection.py`, a static scan of every `*.sh` plus dynamic probes (1/8 before,
  8/8 after).
- **Unauthenticated stream events were accepted.** `stream-handle-event.sh` synthesised a
  `kind: none` subscription when the caller passed none, so any event without a subscription (and
  every `--event-file`/`--auth-file` call, which cannot carry one) skipped authentication. It now
  fails closed: `KER-SE-004`, exit 5, audited as `stream.event_auth_failure`.

### Fixed

- **Gate blocks now reach Claude Code on every harness version.** The hook printed
  `{"decision":"block"}` and exited 1, a non-blocking error code that older Claude Code versions
  neither parse nor show. It now exits 2 with the reason on stderr and keeps the JSON on stdout.
  Scripted callers that tested for exit 1 must test for exit 2.
- **Failed audit sends were dropped for good.** `audit_emitter.py` saved its prior-state snapshot even
  when a send failed, so the failed events were never detected again. The snapshot now advances only
  when every event of the write was sent; the next write re-sends the rest (at-least-once).
  Test: `tests/test-audit-emitter-retry.py`.
- **Governance audit DB never found.** `scripts/lib/paths.sh` (and `scripts/code-mode-audit-mcp.py`,
  `agents/critic.md`) looked at `$GOVERNANCE_PLUGIN_ROOT/state/audit.db` and an XDG path; governance-plugin
  writes neither. The resolver now follows governance-plugin's own order (`GOVERNANCE_AUDIT_DB`,
  `GOVERNANCE_DATA_DIR`, `<config>/plugins/data/governance-*/audit.db`, `<config>/governance/audit.db`),
  after `AUDIT_DB_OVERRIDE`. Test: `tests/test-audit-db-path.sh`.
- **Five stream scripts dropped audit events.** `stream-pause`, `-resume`, `-health`,
  `-spawn-workflow` and `-state-mutate` returned without writing when no audit DB was found; they now
  append to the JSONL fallback like `stream-init` and `stream-handle-event`. Test:
  `tests/test-stream-audit-fallback.sh`.
- **`stream-spawn-workflow.sh` without `--trigger-event-id`** recorded `trigger_event_id: null`, which
  `schemas/stream-state.schema.json` rejected, so the parent stream never recorded the spawned
  workflow. The field now accepts null.
- **F5:** the `phase_unparseable` audit event reported `tier: "unread"`; it now carries the real tier.
- **Git ratchet** now also excludes `workflow-state.json`, the second state basename the hook enforces;
  a repo tracking it could never pass a blocking transition.
- **`check-canonical-render.sh` / `ci-dispatcher-diff.sh`** did not expand the committed manifest's
  `~/` roots, so every root "did not resolve". Both now expand a leading `~/`.
- **Critic verdict vocabulary:** the example domain and `verify-cross-plugin-dispatch.sh` now use the
  critic's real `PASS`/`FAIL` (they expected `NEEDS_REWORK` / `ACCEPT|REJECT|ACCEPT_WITH_FINDINGS`).
- **F2 closed:** conductor-dev 1.2.1 and later ship this emitter byte-for-byte
  (`tests/test-audit-emitter-parity.sh`).

### Documentation

- **The security docs now describe what ships.** `SECURITY.md` was rewritten around the controls
  that exist (gate hook, stream auth for `hmac`/`shared_secret`, opt-in `audit_sink`,
  `agy-print.sh`, substrate trust); the RC/F mitigations with no code (envelope wrapping, budget
  enforcement, memory domain isolation, `gates_evaluate_and_enforce`, `state_init` containment,
  `data_classification`, redactor hook, recovery override signing, HMAC-gated audit writes, …) moved
  to a "Specified, not implemented" table. `API.md` opens with an implementation-status table and
  marks the §4/§6 workflow and shared primitives as prose contracts; `plugin.json` lists those 16
  names under `specified` instead of `stable`.
- `HOW-TO-USE.md`, `ADMINISTRATOR.md` (tools table regenerated from frontmatter; DB resolver; exit 2;
  CI jobs), `INSTALL.md`, `OVERVIEW.md`, `SBOM.md` (Apache-2.0, `agy`, Python/JS composition,
  `metadata.component` in `sbom.cdx.json`), `README.md` and `CONTRIBUTING.md` corrected to the
  code. Missing files, `specs/` paths, `gemini`/`KER-GV-*` codes, the invalid install command and the
  "CI fails the build on drift" claim are gone. The media files (infographic, deck, video) predate
  this and are labelled as such in README.
- Canonical block (`lib/dispatcher-core.md`, new sha256 `e71fd096…`): the hook exits 2, the
  primitives are prose contracts, and the private-plugin name-drops are generic. Sanitized prose:
  internal codenames, references to the maintainer's private CLAUDE.md and tooling, and the size of
  a live audit DB. `scripts/copies-manifest.json` roots are now neutral `~/src/<repo>` placeholders.

### Upgrade notes

- Anything that scripted the hook and tested for exit code 1 must test for 2.
- Stream callers must pass a `subscription` with every event (`--stdin`); `--event-file` mode now
  always fails authentication.
- If you pointed the kernel at governance with `GOVERNANCE_PLUGIN_ROOT`, that still works when
  `<root>/state/audit.db` exists; a default governance install is now found without it.

## 0.2.1 — 2026-10-29

Patch release. No agent, skill, hook or schema behaviour changes for users of the plugin; the
fixes are in the maintainer instrument `scripts/check-gate-contract.sh` (shared byte-for-byte
with conductor-dev 1.2.1) and in reference files.

### Fixed

- **Agent frontmatter:** removed the `tags` key from `agents/bug-find.md` and
  `agents/pentest-coordinator.md`. Claude Code does not recognise it and logged a WARN for each file at
  load; nothing in the plugin read it.
- **Caller-type names in `skills/agent-interop/references/auth-config.yaml`** now match the
  gateway's `caller_type` values and conductor-dev 1.2.1's agent cards: `conductor` (was
  `local`), `telegram-bridge` (was `telegram_bot`), `n8n` (was `n8n_workflows`).

- **`scripts/check-gate-contract.sh` failed in CI.** Assertion F mapped the repos named in
  `schemas/gate-contract.json` `byte_identical_across` to checkouts by DIRECTORY NAME, so any
  checkout not literally named `conductor-kernel`/`conductor-dev`/`bulletproof-*` (for example the
  dev CI job's pinned kernel at `.kernel-pinned`) failed with "names repo 'conductor-kernel',
  which no root … resolves to". Repos are now identified by content: the `name` in each present
  root's `.claude-plugin/plugin.json` (else `plugin.json`), with a leading `bulletproof-` dropped.
- **`STRICT=1` failed on roots a job never needed.** Every root declared in
  `scripts/copies-manifest.json` (including private mirrors such as `clue_soc` and the `~/Code`
  checkouts) had to exist, so the dev CI job could not pass on a runner. Roots are now REQUIRED
  or OPTIONAL: `CONDUCTOR_REQUIRED_ROOTS` (space/comma list) names the required ones; unset, the
  required set is every root given through `CONDUCTOR_<NAME>_ROOT` plus the current checkout.
  An absent optional root is skipped with a `::notice::` naming it and does not fail a STRICT
  run; an absent required root still fails.
- New `tests/test-gate-contract-ci-layout.sh` (also a step in the `kernel-tests` CI job) runs
  the checker in a CI layout: `.kernel-pinned`, empty `HOME`, `STRICT=1`.

### Privacy

- `skills/process-knowledge/references/domains/security.yaml` (`SEC-CSF-EC-001`): the `source`
  no longer names private host aliases.

### Upgrading

- Plugin users: nothing to do.
- Maintainers: a `STRICT=1` run of `check-gate-contract.sh` no longer fails when a declared root
  that the run did not ask for is absent; it prints a notice instead. To require such a root,
  name it in `CONDUCTOR_REQUIRED_ROOTS` (documented in `docs/ADMINISTRATOR.md` and
  `config.example`).

## 0.2.0 — 2026-10-29 dogfood port

Brings the published kernel up to the code its maintainer runs day to day, and adds the
gate-contract enforcement work (Track A). Minor bump: no export was removed, but gate
enforcement is stricter, so read **Upgrading** before you install it over a running workflow.

### Added

- **Gate contract (Track A).** `schemas/gate-contract.json` is the single list of phase gates;
  `hooks/scripts/post-state-write.sh` enforces it at the STANDARD/MAJOR/CRITICAL tiers, sheds
  dev-only gates loudly for a non-dev domain, cross-checks the declared domain against the
  workflow initiator, and reports an unparseable `current_phase` (`GATES NOT ENFORCED`) instead
  of passing silently. `scripts/check-gate-contract.sh` asserts the manifest against every other
  place the gate list is written; `tests/test-gate-contract.{sh,py}` is the behavioural suite.
- Maintainer instruments for keeping several checkouts in step: `scripts/copies-manifest.json`,
  `scripts/check-copies.sh`, `scripts/a12-propagate.sh`, `scripts/ci-dispatcher-diff.sh`,
  `scripts/check-canonical-render.sh` and their tests.
- `scripts/agy-print.sh` — the only way kernel agents call the `agy` (Antigravity) CLI: resolves
  the real binary, never passes `--dangerously-skip-permissions`, leads every prompt with a
  no-tools preamble, strips metered API keys from agy's environment, and prints
  `VERDICT: ERROR` (non-zero exit) instead of empty output. Test: `tests/test-agy-print.sh`.
- `tests/test-audit-substrate-trust.{sh,py}`, `tests/test-skill-promote-headings.sh`,
  `tests/test-audit-emitter-parity.{sh,py}` (F2 regression) and `tests/test-version-sync.sh`.
- `config.example` and new rows in `docs/ADMINISTRATOR.md` for every environment variable.

### Changed

- **All 19 agents declare `tools:`** (the key Claude Code enforces) instead of `allowed-tools:`,
  which was ignored, so the agents had been unrestricted. `ciso`, `critic`, `research` and
  `analyze-codebase` gain `Bash`. Invocation examples moved from frontmatter into the body.
- `gemini-validator`, `research` and `pentest-coordinator` go through `scripts/agy-print.sh`;
  an agy failure or timeout is reported as `VERDICT: ERROR`, never as a pass.
- `context-management` no longer instructs a session restart at L3/L4 and measures budget
  against the effective (auto-compact) window.
- `skill-promote.sh` / `skill-promote-patch.sh` accept numbered template headings.
- Hook `timeout` values are now in seconds (5 and 10), as Claude Code documents; they were
  5000 and 10000, which Claude Code read as roughly 83 minutes and 2.8 hours.
- `${CLAUDE_PLUGIN_ROOT}` is quoted in `hooks/hooks.json`, so an install path with a space works.
- README install id corrected to `conductor-kernel@conductor-kernel`; claims about a JSONL
  audit fallback and budget tracking now say what the code actually does.
- Security contact is GitHub private vulnerability reporting.

### Security

- **Audit emitter no longer executes an interpreter or cwd taken from `conductor-state.json`.**
  The `substrate` transport reads them only from an operator-owned config
  (`$CONDUCTOR_AUDIT_SUBSTRATE_CONFIG`, default `~/.config/conductor-kernel/audit-substrate.json`),
  validates ownership and permissions, refuses paths in the project or `/tmp`, and runs `python -I`.
- `emit_http` allowlists http(s) schemes; the TLS socket pins TLS 1.2 as a floor.

### Upgrading (config migration)

1. **Substrate audit users:** move `substrate_python` / `substrate_cwd` out of
   `conductor-state.json` `audit_sink` into the operator config above (file 0600, directory 0700).
   Until you do, the sink records `last_error` and executes nothing; the state write still succeeds.
2. **In-flight workflows on the schema 1.0 `verification_status` vocabulary** hard-block their next
   phase transition at STANDARD/MAJOR/CRITICAL. Finish them before upgrading, or see the
   migration note in `CONTRIBUTING.md` (Gate contract section) for the one-write cold-start override.
3. No other user data or config changes.

### Known issues

The Track A security re-review (second CISO review, 2026-09-14) did **not** clear this tree.
Open items, by severity:

- **F2 (HIGH) — audit emitter forked between kernel and conductor-dev.** conductor-dev's copy of
  `hooks/scripts/lib/audit_emitter.py` has no `substrate` transport and returns early when
  `syslog_target` is unset, so a `substrate` sink in a conductor-dev workflow records nothing and
  no error. **Kernel side fixed in this release:** the manifest now declares the emitter
  `identical_everywhere`, and `tests/test-audit-emitter-parity.sh` reproduces the defect against a
  forked copy (`last_error=None`) and passes against a copy of the kernel's file. **Fully closed only
  when conductor-dev ships this kernel's emitter byte-for-byte**; run
  `tests/test-audit-emitter-parity.sh` with `CONDUCTOR_DEV_ROOT` pointing at your conductor-dev
  install to check a given pair. Treat this as a release blocker for the kernel/dev pair.
- **F1 (MEDIUM)** — `check-gate-contract.sh` assertion B2 reads only the first `case` arm of
  `_gate_applicable`; a widened arm placed after it is missed (the behavioural suite still catches it).
- **F5 (MEDIUM)** — the `phase_unparseable` audit event reports `tier: "unread"`: the tier is read
  three lines after the event is emitted in `post-state-write.sh`.
- **MEDIUM** — `post-state-write.sh` accepts both `conductor-state.json` and `workflow-state.json`
  but excludes only the former from the git ratchet.
- **MEDIUM** — exact-match workflow-initiator allowlist: a `bulletproof-conductor-dev:conduct`
  entry is dead code because that plugin writes `conductor-dev:conduct`.
- **LOW** — `verify-agent-tools.sh` is not declared in `copies-manifest.json`.
- Not part of the kernel: human approval before destructive actions (governance-plugin), and
  budget enforcement (`lib/budget-defaults.yaml` is specified, not read by any script).

## [0.1.0] — 2026-05-12

Initial release. First OSS-quality contract.

### Added

- 19 domain-agnostic agents extracted from the legacy `conductor-plugin`: `critic`, `gemini-validator`, `recovery-engine`, `outcome-collector`, `checkpoint`, `event-router`, `ciso`, `llm-security`, `pentest-coordinator`, `secrets-lifecycle`, `supply-chain-security`, `research`, `retrospective`, `compliance`, `compliance-overview`, `prediction-engine`, `completeness-validator`, `bug-find`, `analyze-codebase`. Every kernel agent declares an explicit `allowed-tools` frontmatter per `API.md §13.5` (RC-12 / F-15).
- 14 domain-agnostic skills under `skills/` per `API.md §3`.
- `lib/dispatcher-core.md` — canonical orchestration prose covering tier classification, agent dispatch, token budget tracking, spec alignment, builder readback, Gemini validation loop, gate enforcement, state persistence, and outcome emission. Duplicated by domain command files via `<!-- BEGIN_CANONICAL ... -->` markers.
- `lib/budget-defaults.yaml` — default per-dispatch budget for denial-of-wallet protection per RC-7 / F-09.
- `lib/recovery-playbook.yaml` — kernel-shipped 7-category recovery strategy stub per `API.md §6` and RC-15 / F-13. Full strategy content is a Phase 2 follow-up.
- `schemas/workflow-state.schema.json` (v3.0) and `schemas/stream-state.schema.json` (v3.0). Backward-compatible with legacy v1/v2 conductor-state files per REQ-CDV-002.
- `schemas/events/` directory and README for per-source event JSON Schemas per REQ-XCT-007.
- `scripts/verify-cross-plugin-dispatch.sh`, `scripts/verify-audit-emission.sh`, `scripts/verify-agent-tools.sh` — Phase 1 exit-gate verification scripts.
- `scripts/ci-dispatcher-diff.sh` — placeholder per `API.md §9.3` (Phase 2 builder authors the live implementation).
- `templates/n8n-audit-emitter.json` (stub) and `templates/canonical-source-header.md` per REQ-XCT-002 and `API.md §9.2`.
- `SECURITY.md` per `API.md §17` covering threat model summary, coordinated disclosure, supported versions, data flows, hardening recommendations, and known limitations.

### Known limitations (full list in `SECURITY.md §17.6`)

- Stream-mode primitives are API surface only at v0.1.0; implementation lands in Phase 3.
- `kernel.memory_recall_cross_domain`, `kernel.audit_verify`, and `kernel.local_validate` are reserved namespaces; implementations land in later phases additively.
- `kernel.workflow.gates_evaluate` is deprecated at v0.1.0 in favor of `kernel.workflow.gates_evaluate_and_enforce`; removed at v1.0.0.
- Default recovery playbook strategies are stubbed; full strategy YAML lands in Phase 2.

[0.2.0]: https://github.com/BulletproofSoftwareAI/bulletproof-conductor-kernel/releases/tag/v0.2.0
[0.1.0]: https://github.com/BulletproofSoftwareAI/bulletproof-conductor-kernel/releases/tag/v0.1.0
