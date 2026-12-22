# Fewer tokens, same checks

Every model turn re-sends the whole conversation, so a run costs mostly turns × context size. In one recorded benchmark run 95% of the tokens were re-read context, more than half of the orchestrator's 225 turns only slept and looked, and contexts grew to 365,000 tokens. Two features of Claude Code remove most of that. No check is removed or shortened.

## 1. Foreground agents: nothing to poll

Foreground agents sent in one message run at the same time. The call returns when they are done and costs no turn. In a headless run (`claude -p`) the hook `scripts/efficiency-guard.py` changes every dispatch in a conductor workflow to a foreground one, except in auto permission mode, where Claude Code can refuse a changed call.

## 2. A context cap of 150,000 tokens

- **Agents:** `autoCompactWindow: 150000` in the frontmatter of every agent. Claude Code (2.1.296 or later) compacts the agent about 33,000 tokens below that.
- **The orchestrator** is the session itself, so a plugin cannot set its window. Start it with the flag, or set `CLAUDE_CODE_AUTO_COMPACT_WINDOW=150000`:

```bash
claude --autocompact 150k                                              # interactive
claude --autocompact 150k -p "/conductor-dev:conduct new --prd PRD.md"  # headless
```

Without the flag nothing caps the orchestrator. In a running session use `/autocompact 150k`.

## The polling check

The same hook denies the two forms of sleep-and-look that recorded runs used, inside a conductor workflow only:

- `sleep N; look`, with N over 30;
- a loop with sleeps of 3 seconds or more around a file, `grep` or `git` test.

**Scope:** it saves tokens. It is not a security boundary and it does not parse the shell, so other ways to wait get through. It allows every command that does something besides waiting and looking, that names a network tool, or that it does not understand, and it allows everything on an internal error. A command that is denied by mistake can be split, or run with a shorter sleep.
