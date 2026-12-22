# Budget Action Matrix

## Capacity — read it, do not assume it

**Every percentage on this page is a percentage of the EFFECTIVE window: the
`autoCompactWindow` setting, which is where auto-compaction actually fires.**
That is NOT the model's advertised window. On a 1M-context model with
`autoCompactWindow: 500000`, the operative ceiling is 500K, and the statusline
payload's `context_window.context_window_size` still advertises 1000000 — read
that field and every gate on this page fires at the wrong point.

Resolve the real number at runtime, in this order:

1. context-guard's `context_budget` MCP tool — returns live usage, the
   effective window, and the current escalation tier. Preferred. Installed as a
   plugin (the marketplace install), its server is `context-budget` in plugin
   `context-guard`, so Claude Code names the tool
   `mcp__plugin_context-guard_context-budget__context_budget`. Only a server
   registered under the name `context-guard` exposes it as
   `mcp__context-guard__context_budget` (a server registered by hand).
2. context-guard's `sessions/<session_id>/effective` file in its state
   directory, `${CONTEXT_GUARD_STATE_DIR:-${CLAUDE_CONFIG_DIR:-~/.claude}/context-guard/state}`
   (context-guard 3.8 and later; through 3.7 the state lived in the plugin
   directory's own `state/`, which a marketplace update left empty)
   → `.effective_window` and `.used_percentage` (context-guard rebases these
   onto the effective window; the `raw` file next to it does not).
3. `autoCompactWindow` in `${CLAUDE_CONFIG_DIR:-~/.claude}/settings.json`.

| Metric | Value | At a 500K effective window |
|--------|-------|----------------------------|
| Words → Tokens | × 1.3 | — |
| Safe threshold | 50% of effective window | ~250,000 tokens |
| Danger threshold | 60% of effective window | ~300,000 tokens |

> **Do not hard-code a token count here again.** Until 2026-09-14 this table
> asserted a flat ~200,000-token capacity with a 100K/120K safe/danger pair.
> That predated the 1M-context models and the 500K `autoCompactWindow`, so every
> gate on this page was firing at roughly 2.5× too conservative — CRITICAL
> tripped at 120K of a 500K window (24%), not at 60%. `lib/dispatcher-core.md`
> had it right all along: "60% of the model's window", a ratio, not a constant.

> **The 150K cap is the window, not a threshold.** Inside a conductor workflow the
> effective window itself is set to 150,000 (`autoCompactWindow` in each agent's
> frontmatter, `claude --autocompact 150k` for the orchestrator). The ratios above
> still apply to it: 60% of 150K is 90,000 tokens.

## Code Quality vs Context Usage

Percentages below are of the effective window, same as everywhere else on this
page. These are directional heuristics, not measurements.

| Context % | Code Quality | Typical Issue |
|-----------|--------------|---------------|
| 0-25% | World-class | Full attention, comprehensive |
| 25-50% | Good | Minor oversights |
| 50-75% | Degraded | Corner-cutting, "more concise" |
| 75-100% | Poor | Stubs, placeholders, incomplete |

## Action Matrix

| Status | % Range | Spawn Behavior | Context Transfer | Checkpoint |
|--------|---------|---------------|------------------|------------|
| HEALTHY | 0-40% | Standard | Full spec + BRD excerpt + interfaces | Not required |
| MONITOR | 40-50% | Lean | Essential spec sections + BRD ID + minimal signatures, and the paths of everything the task or review needs | Recommended |
| APPROACHING | 50-60% | Checkpoint-first | Checkpoint summary + current spec, and the paths of everything the task or review needs | Mandatory |
| CRITICAL | >60% | Lean spawn, small returns | Checkpoint summary, and the paths of everything the task or review needs; full handoff written to file | Mandatory (no halt) |

> **Do not halt or ask the operator to start a new session at CRITICAL.**
> Write the full handoff, save `session-state` via `memory_scratch`, and keep
> working. Auto-compaction fires at the effective window and `context-guard`'s
> SessionStart hook resumes the task from the saved state. Prefer a lean spawn
> with a short cited return over doing the same work inline — the spawn is the
> cheaper of the two in context terms.

## Spec Counter Management

- Counter starts at 0 each planning session
- Increments after each spec is processed
- At counter == 3 OR status APPROACHING:
  1. Reset counter to 0
  2. Generate checkpoint summary
  3. Continue planning from the checkpoint summary, dropping the superseded spec
     detail from working context. Do NOT end the session to do this — shedding
     context and restarting are different operations, and only the first is
     wanted here.

## Context Rot Indicators

Watch for these signs that context is degrading:

1. **Instruction fade**: Agent stops following rules from early in the conversation
2. **Contradictions**: Agent gives answers that conflict with earlier statements
3. **Fact amnesia**: Agent forgets established facts about the project
4. **Quality decline**: Code becomes less thorough, more shortcuts
5. **Repetition**: Agent re-asks questions already answered

**These indicators are the one legitimate trigger for ending a session.** Token
count alone is not — auto-compaction handles that, and the operator has said
explicitly they only want to start a new session when quality has degraded
substantially. So: never propose a restart because a percentage crossed a line;
propose one when you can point at a specific indicator above that has actually
appeared, and say which one.

When an indicator does appear: generate the handoff, save `session-state` via
`memory_scratch`, and tell the operator which indicator you observed and what
it was — so the call is theirs to make on evidence, not on a budget reading.
