# Recorded check runs and code gates (W4-9)

A gate that concerns code is satisfied only by a recorded run of the project's declared check commands, never by a status string written into the state file. This page says how a project opts in, what a recorded run is, and what the kernel refuses.

## The pieces

| File | What it is |
|---|---|
| `gates.yaml` | Which gates are code gates and which checks each needs: `post_implementation` and `pre_release` need `test`, and `lint` and `type` when the project declares them |
| `.conductor/checks.json` (in the project) | The project's declared commands, format `bulletproof.checks.v1` |
| `scripts/record-run.py` | Runs the declared commands and records each run; judges a gate; the hook logic |
| `.conductor/runs/<check>.json` and `.out` (in the project) | One recorded run, format `bulletproof.recorded-run.v1` (`schemas/recorded-run.v1.schema.json`), and its output |
| `hooks/scripts/code-gate-runs.sh` | The PostToolUse hook on `Write|Edit`, registered in `hooks/hooks.json` |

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

Each command is an argv list, run without a shell in the project directory. Names are lower-case letters, digits, `-` and `_`. `timeout_s` defaults to 1800.

## Recording runs

```
python3 <kernel>/scripts/record-run.py record --project .
RECORDED test: passed (exit 0), output sha256 3b7f0c9e1d2a4b5c..., 2.41s -> .conductor/runs/test.json
```

Exit 0 when every check passed, 1 when one did not, 2 when nothing could be recorded (no checks declared, not a git repository). A record holds the command, its exit code, the SHA-256 of its output, and a fingerprint of the code it ran on: every file of the project at HEAD plus every uncommitted change git does not ignore, leaving out the build's own bookkeeping (`.conductor/`, `.conductor-cache/`, `conductor-state.json`, `workflow-state.json`, `BRD-tracker.json`, `claude_progress.txt`). A check that writes files git does not ignore (a JUnit file, a cache) changes the code it ran on; gitignore what it writes, or write it under `.conductor/`, or the run cannot satisfy a gate.

`record-run.py exec --name NAME [--hook --stdin FILE] -- COMMAND...` records any one command the same way. With `--hook` the command is a Claude Code hook given a recorded input, and a deny or block is its refusal. That is how a guard's refusal becomes a recorded run, for example to cite it in a proof dossier.

## Judging a gate

```
python3 <kernel>/scripts/record-run.py gate --project . --gate post_implementation
REFUSED post_implementation: the recorded run of `test` exited 1 (output sha256 9c1e..., .conductor/runs/test.out)
```

A gate is satisfied when every check it needs has a record whose command is the declared one, whose output still has its recorded hash, that exited 0, and whose code fingerprint is the code as it is now. Exit 0 (SATISFIED) or 1 (REFUSED).

## What the hook refuses

When a Write or Edit of `conductor-state.json` or `workflow-state.json` newly sets a code gate to `pass` or `advisory_pass_with_findings` (or `skipped` on an advisory tier), the hook judges that gate:

- **Blocking tiers** (STANDARD, MAJOR, CRITICAL, and an unknown or absent tier): a refusal is `{"decision": "block", "reason": ...}` and exit 2, the same contract as `post-state-write.sh`.
- **Advisory tiers** (MINOR, TRIVIAL): the refusal is a system message.
- **A project with no `.conductor/checks.json`**: a system message saying the gate is backed by no recorded run. It is not blocked: declaring checks is how a project opts in. Making the check mandatory for every project is a separate decision.
- **A build in a known non-dev domain** (`soc`, `clue`, `clue-soc`): code gates are not judged.

"Newly" is tracked in `.conductor/runs/gate-status.json`. A refused status is never stored as seen, so every later write is judged again until a passing run backs it or the status is changed. A gate judged when it was set is not judged again on later writes, so editing docs after `post_implementation` passed does not block the build; `pre_release` judges the code again at its own transition.

Like the kernel's other state hook, the hook passes a write it cannot judge (no Python 3.9+, unreadable state, a broken `gates.yaml`) with a note. `record` and `gate` fail closed.

## What this does not close

A shell command that rewrites the state file fires no hook (`schemas/gate-contract.json`, KNOWN-UNENFORCED, REQ-E-13). Closing that needs CI as the arbiter (W2-4): CI re-runs `record-run.py record` and `gate` on the pull request. The recorded run's own bytes are evidence of what ran; who ran it is vouched for by whoever signs the evidence (for example bulletproof-compliance's proof dossier).
