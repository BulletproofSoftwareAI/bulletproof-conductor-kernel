# Tokens: an estimate, a count and a cap

A conductor run uses many tokens. You see an estimate before it starts, the run counts what it uses, and at a cap it saves its state and pauses. No security, privacy or quality check is skipped, shortened or marked passed to save tokens.

`scripts/token-budget.py` does all of it. It uses only the Python standard library and sends nothing anywhere.

## Before the run

`/conductor-dev:conduct new ...` first shows a range per tier, how many runs it comes from, and the cap. The figures are in `lib/token-estimates.json`. They come from runs of the maintainers with older versions, so they are an estimate and not a measurement of your run. Where there is no usable record (tier MINOR), it says so.

Most of the number is not new text: 95 to 97% is the conversation being read again from the cache on every turn. What share of your plan a run takes cannot be shown, because Claude Code does not tell a plugin.

For STANDARD and MAJOR in an interactive session without a cap of your own, the conductor asks once: the default cap, a lower one, or a smaller tier where the tier rules allow it.

## The cap

| Order | Where | Example |
|---|---|---|
| 1 | At the end of your command | `/conductor-dev:conduct new <description> --token-cap 60M` (also `800k`, `none`; the number is for the whole run) |
| 2 | The environment | `CONDUCTOR_TOKEN_CAP=60M` |
| 3 | Your answer to the question | only below the default |
| 4 | The default of the tier | TRIVIAL 10M, MINOR 40M, STANDARD 120M, MAJOR 200M |

The defaults are a judgment, not measured. For STANDARD and MAJOR they lie inside the range of the recorded runs, so a large run pauses there. `lib/token-estimates.json` says how to replace them with measured ones.

- **The tier** of the first estimate decides the default. A smaller tier lowers the cap, a larger one later does not raise it; the estimate always shows the cap that holds.
- **80%:** a warning, with the phase and the phases still ahead. If an agent gets there first, it comes there, and again at the conductor's next call: a headless session does not show the one in the agent.
- **Just before the cap** (1M tokens, or a tenth of a smaller cap) no new agent starts and the pause begins, so that closing the run fits below it.
- **100%:** the next tool call of every agent is refused, with the text what to save. Each agent can still read or write the state file and `.md` handoff files, six times. An agent that goes on for more than six replies is stopped.
- **Paused** is not failed and not done. The conductor-dev release gate refuses a paused run. You can still talk to the session; no agent starts.
- **Go on** with `/conductor-dev:conduct resume --token-cap <more>`. The same record goes on, also in a new session.

**The cap is not exact.** The hook sees a run only when an agent calls a tool. Replies without a tool call, the closing turns and one shortened context come on top, each about the size of the context (up to 150,000 tokens). Measured on one small run without the reserve: a cap of 700k ended at 1.2M, so 0.5M above it. Each agent still at work can add its own closing turns.

**Without a terminal** (`claude -p`) nothing is asked and the default cap holds. A paused run ends with exit code 0, like any `claude -p` run whose agent ends its turn. If an agent had to be stopped, Claude Code prints an empty result. So a script should check `token-budget.py report --json` (`paused` is not null) or the file `.conductor-cache/TOKEN-CAP-PAUSED.txt` in the project, which has the count and the resume command. Resume removes that file.

**For a status page that runs as another user** there is `.conductor/runs/token-cap-status.out`, because only the owner can enter `.conductor-cache/`. It is JSON and readable by others. No recorded check can have its name. While the run is not paused it is `{"paused": false}`; while it is, it holds four fields and nothing else: `paused` (true), `since` (UTC), `used` and `cap` (tokens, as they were when the pause began). A figure that the record does not hold in the right form is null. The file is written at the run's first tool call, and again when it says something else than the record: at a pause, at a resume that lifts it, when a new run has begun and at the first tool call after a reset. It is written in one step and never through a link. Folders that were there keep their mode, so others see the file only if they can enter `.conductor` and `.conductor/runs`. If it cannot be written, one line on stderr says so, and the pause holds or ends all the same; the file then keeps what it said before, for example when the user of the run loses the right to enter `.conductor`. Git ignores the folder (its own `.gitignore`), so the file is no uncommitted change.

## A budget per phase

The cap is divided over the phases in the way the largest recorded STANDARD runs used their tokens (phases 4 and later together). With the default STANDARD cap of 120M:

| Phase | 0 | 1 | 2 | 3 | 4 and later |
|---|---|---|---|---|---|
| Budget | 2.7M | 9.0M | 21.2M | 73.3M | 13.8M |

This division is a judgment from three runs, and other tiers use the same one because there is no better record. Without a cap there are no phase budgets.

- The estimate prints the budgets, and the conductor writes them into the state file (`token_budget.by_phase`). The hook works them out itself and does not read them from there.
- The first time a phase goes over its budget, the conductor gets an `ESCALATE` with the figures, at its next tool call. An agent at work is not interrupted.
- **With a person there,** no new agent starts until you answered the question "Phase budget" or typed a message, in a session of the run. That holds in the next phase too. Everything else goes on.
- What is used before the state file names a phase has no budget. The report shows it as `start`.
- **Unattended,** nothing waits: the report names the phase, and the cap still holds.
- It skips no check, and going over a phase budget is no failure.

## The count

`python3 <kernel>/scripts/token-budget.py report` prints the tokens per phase in four parts: re-read context, new context, new text and uncached input. `--json` gives the same for a script. The final report of a run contains it.

- The source is Claude Code's own transcripts: the session's file and its `subagents/` files. Each reply counts once. On a real run with a subagent the sum equals the usage that `claude -p` itself reports, in all four parts.
- The count belongs to the run: a resumed session adds up, a second run in the same session starts at zero, and the count of a finished run stands still. A `new` that never began, for example because its PRD was refused, changes nothing: your next message goes on without a cap or in the run before it, and `resume` finds that run. If the work does start after such a message, it counts from its estimate or its first saved state, and the report says so. A state file that cannot be read does not lift a pause; `/conduct reset` does.
- When Claude Code shortens a long context, that call is not in the transcript, but the size of the context it read is, and that is counted. Measured on one such run, the total was 0.5% below what `claude -p` reported.
- The separate Claude that validates where `agy` is not installed leaves no transcript. `scripts/claude-validate.py` adds the tokens that Claude Code reports for it to the phase that is running. If it was stopped at its time limit, its use is unknown and the report says so. The cap acts at the next tool call, not during that validation.
- Not counted: models that other tools call (codex, agy), and any other call that Claude Code does not write to a transcript.
- When something cannot be read, the number is "unknown" or "at least", and the build goes on.

## What it is not

The cap saves tokens. It is not a security control.

- **Raising it:** you do, by typing `resume --token-cap <more>`. An answer to the question can only lower the cap, a tier that is raised later does not raise it, and the hook refuses an agent's direct attempts: running the script's hook commands, or writing the record.
- **The limit of that:** an agent that can run shell commands could still do it in a roundabout way, for example with a script file. Nothing in a plugin can prevent that. The report names where the cap came from.
- **Two runs in one folder** are told apart by the start time of their first phase (`phase_history` in the state file). When you start a new run while an unfinished one is there and neither has that time, or both have the same, the new one can be held by the old cap, or the old pause note stays and the release gate refuses. `/conductor-dev:conduct resume --token-cap <n>` lifts both; the two runs then share one count.
- **The record** is outside the project, in `~/.cache/conductor-kernel/token-use/` (or under `XDG_CACHE_HOME`), one folder per project, named by a hash. It holds counts, the ids of sessions, messages and agents, and no names, paths or text. Only your user can read it (mode 600). When a new run starts, in any project, the records that nobody used for 30 days are removed if their run is finished and you typed no `--token-cap` for it, and unreadable ones, which hold nothing that could still be used. The record of a run that is paused or was never finished, and one with a cap you typed, stays until you delete it. You can delete a record at any time when no run is going on. The project itself gets no file from the count, only the note above while a run is paused. So a release gate of an older conductor-dev is not affected.

A run started in another way than the command is counted from the first tool call after its state file names the session, and the report says so.
