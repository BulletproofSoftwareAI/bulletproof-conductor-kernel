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
| 1 | At the end of your command | `/conductor-dev:conduct new <description> --token-cap 60M` (also `800k`, `none`) |
| 2 | The environment | `CONDUCTOR_TOKEN_CAP=60M` |
| 3 | Your answer to the question | only below the default |
| 4 | The default of the tier | TRIVIAL 10M, MINOR 40M, STANDARD 120M, MAJOR 200M |

The defaults are a judgment, not measured. `lib/token-estimates.json` says how to replace them with measured ones.

- **80%:** one warning, with the phase and the phases still ahead.
- **100%:** the next tool call of every agent is refused, with the text what to save. Each agent can still write the state file and `.md` handoff files, for six calls in all. An agent that goes on after that is stopped.
- **Paused** is not failed and not done. The conductor-dev release gate refuses a paused run. You can still talk to the session; no agent starts.
- **Go on** with `/conductor-dev:conduct resume --token-cap <more>`. The same record goes on, also in a new session.

The cap goes by whole replies, so a run ends a little above it: the replies that were already on their way are counted too.

**Without a terminal** (`claude -p`) nothing is asked and the default cap holds. A paused run ends with exit code 0, like any `claude -p` run whose agent ends its turn. If an agent had to be stopped, Claude Code prints an empty result. So a script should check `token-budget.py report --json` (`paused` is not null) or the file `.conductor-cache/TOKEN-CAP-PAUSED.txt`, which has the count and the resume command.

## The count

`python3 <kernel>/scripts/token-budget.py report` prints the tokens per phase in four parts: re-read context, new context, new text and uncached input. `--json` gives the same for a script. The final report of a run contains it.

- The source is Claude Code's own transcripts: the session's file and its `subagents/` files. Each reply counts once. On a real run with a subagent the sum equals the usage that `claude -p` itself reports, in all four parts.
- The count belongs to the run: a resumed session adds up, and a second run in the same session starts at zero.
- When Claude Code shortens a long context, that call is not in the transcript, but the size of the context it read is, and that is counted. Measured on one such run, the total was 0.5% below what `claude -p` reported.
- Not counted: models that other tools call (codex, agy), and any other call that Claude Code does not write to a transcript.
- When something cannot be read, the number is "unknown" or "at least", and the build goes on.

## What it is not

The cap saves tokens. It is not a security control. No command raises it for the agent: only your typed prompt or your environment does, and an answer to the question can only lower it. But the record is an ordinary file, `.conductor-cache/token-use.json`, and an agent that can run shell commands could change it. It holds counts, message ids and the paths of the transcripts, and no text from them. A run started in another way than the command is counted from the first tool call after its state file names the session, and the report says so.
