# Fewer tokens, same checks

Every model turn re-sends the whole conversation, so a run costs mostly turns × context size. In one recorded benchmark run 95% of the tokens were re-read context, more than half of the orchestrator's 225 turns only slept and looked, and contexts grew to 365,000 tokens. Two features of Claude Code remove most of that. No check is removed or shortened. The estimate before a run, the count and the cap are in [`TOKEN-BUDGET.md`](TOKEN-BUDGET.md).

## 1. Foreground agents: nothing to poll

Foreground agents sent in one message run at the same time. The call returns when they are done and costs no turn.

- **Headless runs (`claude -p`, the Agent SDK without a person attending): polling between the conductor and its agents is prevented.** The hook `scripts/efficiency-guard.py` changes every agent dispatch in a conductor workflow to a foreground one, so there is nothing to wait for. It changes the dispatch and denies none, it is not a security control, and on an internal error the call goes through unchanged.
- **Everywhere else the hook leaves agents alone,** and only the prompt (`lib/dispatcher-core.md` §2.10) asks not to wait for them by polling: in interactive sessions, in Agent SDK sessions that a person attends, in auto permission mode (Claude Code can refuse a call that a hook changed), for forks, and inside an agent that waits for its own command. An interactive session has less reason to poll: Claude Code wakes it when a background agent is done. The hook does not move its agents to the foreground because that would change nothing: by default (fork mode) an interactive session starts every agent in the background and ignores a request to wait (tested on 2.1.354).
- **Headless: the main session cannot wake a finished agent with `SendMessage`.** The same hook refuses it in a workflow and says to start a fresh agent in the foreground with the spec, the findings and the commit. Helper agents, interactive sessions and sessions without a workflow can send messages.
- **A shell command that only polls is refused, in headless and in interactive sessions.** In a conductor workflow `scripts/efficiency-guard.py` also refuses a shell command of the main session that only sleeps and looks (`sleep 60; cat out.log`), with the text what to do instead. A loop that ends by itself, a background command, an agent's command and anything that does work or writes a file (`sort -o`) are left alone. A poll written in another way goes through. The report below counts such turns.

## 2. A context cap of 150,000 tokens

- **Agents:** `autoCompactWindow: 150000` in the frontmatter of every agent. Claude Code (2.1.296 or later) compacts the agent about 33,000 tokens below that.
- **The orchestrator** is the session itself, so a plugin cannot set its window. Start it with the flag, or set `CLAUDE_CODE_AUTO_COMPACT_WINDOW=150000`:

```bash
claude --autocompact 150k                                              # interactive
claude --autocompact 150k -p "/conductor-dev:conduct new --prd PRD.md"  # headless
```

Without it nothing caps the orchestrator; the run works, but costs more. To make it permanent for a project, put `"autoCompactWindow": 150000` in its `.claude/settings.json` before the session starts. In a running session, `/autocompact 150k` works too, and also saves that size to your user settings for the current model.

## 3. What a run did: the report

`python3 <kernel>/scripts/run-report.py` (also `--json`), run in the project, reads the transcripts of the run and its state file:

- gates that did not run, each with its reason,
- each agent with its model, turns and largest context, and whether that was over 150,000 tokens,
- tokens per model,
- turns of the main session that only slept and looked,
- each document that an agent wrote, who read it afterwards, and those that nobody read.

It only reads. It counts the replies that `token-budget.py` counted for the run, so not what a session did before it joined the run or after the end; of a run that was started with a version before 0.7.0, earlier work of its sessions can be in it. A call that failed wrote and read nothing. A document written by a shell command is not seen. A document that itself holds the text `POLLING REFUSED` can be missed as read when a command that sleeps shows it. A shell command that names a document counts as a reader, so "read" can be too high. An unread document is a question, not a fault: files for people, such as the README, are marked. When a transcript is missing or cannot be read, the report says "unknown" for all but the gates.

## What it saves

Simulated on the transcripts of one recorded headless benchmark run, not measured on a new one. Millions of tokens, whole run:

| | Capped session | Session started without the cap |
|---|---|---|
| as recorded: background agents, no cap anywhere | | 168.5 |
| headless, foreground agents | **69.9** | **81.4** |
| interactive, **worst case**: it polls as much as the recorded headless run | 81.6 | 113.7 |

Every figure includes the full performance phase, as it ran in that build. The agents are capped in both columns; the columns differ in the orchestrator. An interactive session gets the cap on the agents, the cap on the orchestrator if it was started with it, and the instruction to end the turn instead of polling. The better it follows that instruction, the closer it gets to the headless row. How much an interactive session really polls has not been measured.
