# Fewer tokens, same checks

Every model turn re-sends the whole conversation. So the cost of a run is mostly turns × context size, not the text that is written. In one measured benchmark run, 95% of the tokens were re-read context, 125 of the orchestrator's 225 turns only slept and looked, and contexts grew to 365,000 tokens. These rules remove that. None of them removes, shortens or skips a security, privacy or quality check.

## What is enforced, and by what

| Rule | Enforced by | What happens |
|---|---|---|
| No sleep-and-look turns | `hooks/scripts/efficiency-guard.sh` (PreToolUse) | The command is denied, with the way to wait instead |
| Agents run in the foreground in a headless run | the same hook | A background dispatch is changed to a foreground one (in auto permission mode: denied with the instruction) |
| No resuming of finished agents in a headless run | the same hook | `SendMessage` to a finished agent is denied; a fresh agent gets the files |
| Subagents stay under 150,000 tokens | `autoCompactWindow: 150000` in every agent's frontmatter; Claude Code compacts | Backstop in the hook: over the cap, the agent may only write its handoff and commit |
| The orchestrator stays under 150,000 tokens | your launch command (below) | Backstop in the hook: over the cap, it may not dispatch; it saves its state and pauses |
| Small chunks and handoff files | the domain plugin (conductor-dev: `scripts/scope-guard.py`) | |

The hook acts only inside a conductor workflow: in an agent of a conductor plugin, or in a session whose directory has an unfinished `conductor-state.json` or `workflow-state.json` that belongs to that session. It fails open: when it cannot read its input it allows the call and says so on stderr.

## Start the orchestrator with the cap

The orchestrator is the Claude Code session itself, so no agent file can set its window. Start it like this:

```bash
claude --autocompact 150k                                              # interactive
claude --autocompact 150k -p "/conductor-dev:conduct new --prd PRD.md"  # headless
```

`CLAUDE_CODE_AUTO_COMPACT_WINDOW=150000` does the same. In a session that is already running, use `/autocompact 150k`. Claude Code starts to compact about 33,000 tokens below the window.

**Without it,** an orchestrator that passes 150,000 tokens cannot dispatch more agents. A headless run then saves its state and ends, and continues with the workflow's resume command. Every check that is still open stays open in the state.

## Which waits are allowed

- Up to 30 seconds of `sleep` in one command, and at most 3 waits with no work between them.
- A loop that probes a service (`curl`, `nc`, `docker`, `lsof`, a Unix socket, your own check script, ...), however long.
- A loop that does work between its sleeps, a watchdog in the background, and a sleep inside a program or a test.

The hook reads shell text, so a determined workaround (a script file that sleeps) gets through. It stops the habit, not an adversary.

Denied: longer fixed sleeps, loops that only watch a file or a process for longer than 30 seconds, and any sleep followed by reading a background task's output file.

## How Claude Code waits (measured with 2.1.354)

- Foreground agents sent in one message run at the same time, and the call returns when they are done.
- `claude -p` stops a background agent after 10 idle minutes and drops its result (`CLAUDE_CODE_PRINT_BG_WAIT_CEILING_MS`).
- An agent that ends its turn loses the background commands it started.

## Settings

| Variable | Default | Effect |
|---|---|---|
| `CONDUCTOR_CONTEXT_CAP` | `150000` | The hook's cap in tokens (`200k` also works), at least 100000; `off` disables the hook's cap check. It does not change Claude Code's own window. |

Requires Claude Code 2.1.296 or later for `autoCompactWindow` in an agent; on an older version only the hook's backstop applies.
