# Recorded check runs and code gates (W4-9)

A gate that concerns code is satisfied only by a recorded run of the project's declared check commands, never by a status string written into the state file. This page says how a project opts in, what a recorded run is, and what the kernel refuses.

## The pieces

| File | What it is |
|---|---|
| `gates.yaml` | Which gates are code gates and which checks each needs: `post_implementation` and `pre_release` need `test`, and `lint` and `type` when the project declares them |
| `.conductor/checks.json` (in the project) | The project's declared commands, format `bulletproof.checks.v1` |
| `scripts/record-run.py` | Runs the declared commands and records each run; judges a gate; the hook logic |
| `.conductor/runs/<check>.json` and `.out` (in the project) | One recorded run, format `bulletproof.recorded-run.v1` (`schemas/recorded-run.v1.schema.json`), and its output |
| `hooks/scripts/code-gate-runs.sh` | The hook, registered in `hooks/hooks.json` on PreToolUse (`--pre`, Write, Edit, MultiEdit) and PostToolUse (Write, Edit, MultiEdit) |

The tests of the design's security, privacy and acceptance rules are recorded and judged by the same script and hook: `docs/DESIGN-GATE.md`.

## Declaring checks

```json
{
  "format": "bulletproof.checks.v1",
  "checks": {
    "test": {"argv": ["python3", "-m", "pytest", "-q"], "timeout_s": 1800},
    "lint": {"argv": ["ruff", "check", "."]},
    "type": {"argv": ["mypy", "src"]}
  }
}
```

Each command is an argv list, run without a shell in the project directory. Names start with a lower-case letter, are at most 32 characters of lower-case letters, digits, `-` and `_`, and `gate-status` is reserved. `timeout_s` (1 to 86400) defaults to 1800.

## Recording runs

```
python3 <kernel>/scripts/record-run.py record --project .
RECORDED test: passed (exit 0), output sha256 3b7f0c9e1d2a4b5c..., 2.41s -> .conductor/runs/test.json
```

Exit 0 when every check passed, 1 when one did not, 2 when nothing could be recorded (no checks declared, not a git repository). A record holds the command, its exit code, the SHA-256 of its output, and a fingerprint of the code it ran on: the project as git would commit it now (every file at HEAD with every uncommitted change git does not ignore applied, by mode and object id, so the same content committed later keeps the same fingerprint), leaving out the build's own bookkeeping (`.conductor/runs/`, `.conductor/change-log.jsonl`, `.conductor/change-log-archive/`, `.conductor-cache/`, `conductor-state.json`, `workflow-state.json`, `BRD-tracker.json`, `claude_progress.txt`) and the files the release gate writes, by exact name (`.conductor/rc/<tag>/gate-result.json`, its logs, reports, scans, JUnit files, copy of the state file and built packages, and `compliance-evidence/attestations/<tag>.intoto.jsonl`; any other file there is code). Everything else under `.conductor/`, `checks.json` and any script a check runs included, is code; do not point a check at a script in one of the left-out paths. A check that writes or edits files git does not ignore (a JUnit file, a cache, an auto-fix) changes the code it ran on, and that run never satisfies a gate, even if the change is undone later; gitignore what it writes.

`record-run.py exec --name NAME [--hook --stdin FILE] -- COMMAND...` records any one command the same way (`--timeout` seconds, default 1800), marked `"declared": false`: it is evidence, and never backs a gate, which needs a `record` run of the declared command under its declared timeout. With `--hook` the command is a Claude Code hook given a recorded input, and a deny or block is its refusal. That is how a guard's refusal becomes a recorded run, for example to cite it in a proof dossier.

## Judging a gate

```
python3 <kernel>/scripts/record-run.py gate --project . --gate post_implementation
REFUSED post_implementation: the recorded run of `test` exited 1 (output sha256 9c1e..., .conductor/runs/test.out)
```

A gate is satisfied when every check it needs has a `record` run of the declared command and timeout, whose output still has its recorded hash, that exited 0, did not change the project while it ran, and whose code fingerprint is the code as it is now. Exit 0 (SATISFIED) or 1 (REFUSED).

## What the hook refuses

When a Write, Edit or MultiEdit of `conductor-state.json` or `workflow-state.json` newly sets a code gate to `pass` or `advisory_pass_with_findings` (or `skipped` on an advisory tier), the hook judges that gate. It runs twice: as a PreToolUse hook (`code-gate-runs.sh --pre`) on the text the write would leave, and as a PostToolUse hook on the file written, for a write the first pass could not work out.

- **Blocking tiers** (STANDARD, MAJOR, CRITICAL, and an unknown or absent tier; read from `tier`, else `governance.conductor_tier`, as `post-state-write.sh` reads it): before the write, a refusal denies it (`permissionDecision: deny`), so the gate never reaches the file; after the write, it is `{"decision": "block", "reason": ...}` and exit 2, the same contract as `post-state-write.sh`.
- **Advisory tiers** (MINOR, TRIVIAL): the refusal is a system message.
- **A project with no `.conductor/checks.json`**: a system message saying the gate is backed by no recorded run. It is not blocked: declaring checks is how a project opts in. Making the check mandatory for every project is a separate decision.
- **Every domain**: `post_implementation` and `pre_release` apply always (`schemas/gate-contract.json`), so a project in any domain that declares checks is judged.
- **A write cannot relax the tier the hook already saw** for that state file: a blocking tier stays blocking when a write changes it to MINOR or TRIVIAL, whatever workflow identity the write gives. Where the hook has seen none, the tier the file holds before the write is kept in the same way, but only for the same run: both name the same `workflow_id`, or neither names one and the first time they name is the same. When only one of them names a `workflow_id`, that tier is not kept for later writes. Two states that name neither an id nor a time count as the same run.
- **An Edit or MultiEdit whose result cannot be worked out before it runs**: denied for every file of these names, with a request to write the whole file.
- **A state file that is not a JSON object this check can parse** (a leading byte-order mark is read past, as jq reads it), in a project that has opted in or when it names `current_phase`: refused, since the kernel's jq-based checks might still read it.
- **A state file reached through a symbolic link** is judged in the project of the file it points to, when that has a state file's name, and, when a folder that holds a link on the way uses the recorder (`.conductor/checks.json` or `.conductor/design.json`), in that project too: a gate needs the runs of both. A runs folder that is or sits under a link backs no gate.
- **A symbolic link to something outside the repository** that git does not ignore: `record` and the gate refuse and name the link, because a change there would not be seen. Put the file itself in the repository, or ignore the link and remove it from git (`git rm --cached`). The ignore line needs no slash at its end: `node_modules/` does not match a link of that name. Links inside the repository and to `/dev/null` are fine.
- **Files git cannot attest**: a tracked file marked assume-unchanged or skip-worktree makes the fingerprint, and so the gate, refuse.
- **State file names in another letter case** (`Conductor-State.json` on a case-insensitive file system) are the state file. A status is read as the kernel's jq reads it (a trailing newline dropped).
- **A Write, Edit or MultiEdit of a file under a project's `.conductor/runs/`** (one beside a `.conductor/checks.json` or a state file, or holding `gate-status.json`) (a record, an output, `gate-status.json`): denied before the write; a write that got past that is blocked and the file moved aside (`<name>.tampered-<time>`) so it backs no gate. Records are written by `record-run.py` only.

"Newly" is tracked in `.conductor/runs/gate-status.json`, per state file and workflow (`workflow_id`, else `initiated_at`, `session_started_at`, `started_at` or `created_at`), so one workflow's judgement never vouches for the next; a state with none of these is judged on every write. Only the PostToolUse pass stores a gate as judged (the PreToolUse pass cannot know the write will land). A project that has not opted in gets no such file, so when it opts in, the next state write judges every code gate already set to pass. With a `.conductor/design.json` and no `.conductor/checks.json`, only the tier is stored: a code gate that is set is judged by the design gate again at every write, so after an edit of any file the design's tests have to be run again (`design --green`) before the next state write. An acceptance stored while the project had a checks file stays valid for that workflow after that file is removed. If the file cannot be written it is deleted, so every gate is judged again. The whole check has a 25 s budget inside the harness's 30 s hook timeout; over it, a gate that is being set is refused, and any other write passes with a note (without a `checks.json`, a gate that is set counts as being set at every write). A refused gate is removed from it, so every later write that sets it is judged again until a passing run backs it, whatever status it had before. A gate judged when it was set is not judged again on later writes, so editing docs after `post_implementation` passed does not block the build; `pre_release` judges the code again at its own transition.

On a blocking tier, a write that newly sets a code gate is refused when judging it fails (a git call over its 20 s limit, any internal error), with the cause. Any other write the hook cannot judge (no Python 3.9+, a state file that cannot be opened, a broken `gates.yaml`) passes, like in the kernel's other state hook, with a note saying the gates were not checked. `record` and `gate` fail closed.

`.conductor/runs/` holds a `.gitignore` of `*`, written by `record-run.py`: records are evidence kept beside the code, not part of it, so they leave `git status` clean and do not trip `post-state-write.sh`'s uncommitted-changes check on a phase move. A check that runs past its timeout is killed with everything it started (its own process group).

## What this does not close

- **Weakening the declarations.** `.conductor/checks.json` is the project's own file: deleting `lint` from it drops that requirement, replacing the `test` command with `true` satisfies the gate, and deleting the file turns refusals into notes. Review it like code (CODEOWNERS); CI as arbiter (below) runs the declared commands from the reviewed branch.
- **What ran in between.** A run counts as having changed the code only when the change is still there when it exits; a wrapper that swaps a file and restores it is not seen.
- **A repository inside the project** (a submodule or a nested repository) that has files but no commit that can be read: `record` and the gate refuse and name it. Commit in it, check the submodule out again, or ignore it. An empty submodule folder is fine.
- **Files git converts.** A file counts by the bytes in the working copy, and the fingerprint of a clean checkout is that of the commit. Two conversions are known: CRLF line endings where git writes them on checkout, in a file of up to 64 MiB in which every line has one (a change of such a file to LF is not seen), and Git LFS files, which count by their pointer. A file git converts in another way (another `filter`, `ident`, `working-tree-encoding`) still makes a run stale when it changes, but its fingerprint is not the commit's, so a release gate that compares the two refuses.
- **Large projects.** Every file is read each time a gate is judged; over the hook's 25 s budget the write that sets a gate is refused, on a blocking tier and for a state file reached through links on any tier. Then try again on a less busy machine, or take large generated files out of git and ignore them. git's own record of unchanged files is not used to save that time: it does not vouch for the bytes on disk.
- **The tier pin outlives a workflow.** The blocking tier the hook saw stays pinned for the state file across workflows; a later MINOR workflow in the same file is judged as blocking until `.conductor/runs/gate-status.json` is removed by a person.
- **Output size.** A check's output is held in memory before the 64 MiB cut; a check that prints gigabytes can exhaust it.
- **What git does not see.** Ignored files (`.env`, a virtualenv) are outside the fingerprint by design; a nested repository or submodule counts by its checked-out commit, not its uncommitted changes. A project in a subfolder of a repository (a monorepo) is fingerprinted by its own folder: a change to a shared file outside it does not make its runs stale.
- **The first write.** A workflow whose very first state write the hook sees declares an advisory tier is taken at its word, unless the state file already held the same workflow with a blocking tier.
- **Links inside the repository.** A symbolic link counts by its target's name, as git stores it. A target that git ignores, or that lies outside the project's own folder in a larger repository, can change without making a run stale.
- **A linked state file written under its real name.** The hook then sees only that name: the project that holds the link is not judged.
- **Hard links and concurrent hooks.** A hard link to the state file under another name is not a state file; two state-file writes whose hooks overlap can race on `gate-status.json`.
- **Writes the hooks do not see.** A shell command or another tool that writes the state file or `.conductor/runs/` fires neither hook (below).

A shell command that rewrites the state file fires no hook (`schemas/gate-contract.json`, KNOWN-UNENFORCED, REQ-E-13). Closing that needs CI as the arbiter (W2-4, planned, not part of this change): CI that re-runs `record-run.py record` and `gate` on the pull request. The recorded run's own bytes are evidence of what ran; who ran it is vouched for by whoever signs the evidence (for example bulletproof-compliance's proof dossier).
