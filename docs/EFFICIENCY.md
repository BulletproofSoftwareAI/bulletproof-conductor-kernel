# Fewer tokens, same checks

Every model turn re-sends the whole conversation, so a run costs mostly turns × context size. In one recorded benchmark run 95% of the tokens were re-read context, more than half of the orchestrator's 225 turns only slept and looked, and contexts grew to 365,000 tokens. Two features of Claude Code remove most of that. No check is removed or shortened.

## 1. Foreground agents: nothing to poll

Foreground agents sent in one message run at the same time. The call returns when they are done and costs no turn.

- **Headless runs (`claude -p`, the Agent SDK): polling is prevented.** The hook `scripts/efficiency-guard.py` changes every agent dispatch in a conductor workflow to a foreground one, so there is nothing to wait for. It never denies a call, it is not a security control, and on an internal error the call goes through unchanged.
- **Everywhere else polling is only discouraged,** by the prompt (`lib/dispatcher-core.md` §2.10): in interactive sessions, in auto permission mode (Claude Code can refuse a call that a hook changed), for forks, and inside an agent that waits for its own command. An interactive session has less reason to poll: Claude Code wakes it when a background agent is done. The hook leaves it alone because it could change nothing there: by default (fork mode) an interactive session starts every agent in the background and ignores a request to wait (tested on 2.1.354).

## 2. A context cap of 150,000 tokens

- **Agents:** `autoCompactWindow: 150000` in the frontmatter of every agent. Claude Code (2.1.296 or later) compacts the agent about 33,000 tokens below that.
- **The orchestrator** is the session itself, so a plugin cannot set its window. Start it with the flag, or set `CLAUDE_CODE_AUTO_COMPACT_WINDOW=150000`:

```bash
claude --autocompact 150k                                              # interactive
claude --autocompact 150k -p "/conductor-dev:conduct new --prd PRD.md"  # headless
```

Without it nothing caps the orchestrator; the run works, but costs more. To make it permanent for a project, put `"autoCompactWindow": 150000` in its `.claude/settings.json` before the session starts. In a running session, `/autocompact 150k` works too, and also saves that size to your user settings for the current model.

## The short concurrency check

Without a stated performance target, a request of the operator or doubt, conductor-dev runs one short concurrency check instead of the full performance phase. Its starvation limits were tuned on one fault in one application, so it can miss other faults. A 409 or 429 also fails the check, and the result says how to correct the scenario. It does not see a service that is evenly slow for every client (the result has the times). A pass is no load test.

## What it saves

Simulated on the transcripts of one recorded headless benchmark run, not measured on a new one. Millions of tokens, whole run:

| | Capped session | Session started without the cap |
|---|---|---|
| as recorded: background agents, no cap anywhere | | 168.5 |
| headless, foreground agents | **69.9** | **81.4** |
| interactive, **worst case**: it polls as much as the recorded headless run | 81.6 | 113.7 |

The agents are capped in both columns; the columns differ in the orchestrator. An interactive session gets the cap on the agents, the cap on the orchestrator if it was started with it, and the instruction to end the turn instead of polling. The better it follows that instruction, the closer it gets to the headless row. How much an interactive session really polls has not been measured.
