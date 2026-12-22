---
name: conductor-context-management
description: |
  Context budget monitoring, the 60% rule, handoff document generation, and fresh context isolation. Use when monitoring context budget, generating handoffs, or managing context-aware spawning of subagents.
---

# Context Management

## The 60% Rule

Claude's output quality degrades as context fills. The conductor MUST monitor context usage and act before quality drops.

## The Absolute Cap

Every conductor agent stays under about **150,000 tokens**, whatever the model's window, and so does an orchestrator that was started with the cap (below). Without it, the ratios apply to the window the session really has. The cost of a turn is the size of the conversation it re-sends, so a ratio of a 1M window protects nothing.

- **Subagents:** `autoCompactWindow: 150000` in the agent's frontmatter (Claude Code 2.1.296 or later). Compaction starts about 33,000 tokens below the window.
- **Orchestrator:** the session itself; start it with `claude --autocompact 150k` (or `CLAUDE_CODE_AUTO_COMPACT_WINDOW=150000`).

This is a setting for the effective window, not a new threshold: every percentage on these pages is still a percentage of the effective window. Details: `docs/EFFICIENCY.md`.

## Context Budget Thresholds

Context guard uses **distance-to-compaction** rather than absolute usage percentages, since the effective window varies by configuration as well as by model.

| Context Guard Level | Distance to Compaction | Action |
|---------------------|----------------------|--------|
| L0 (none) | >30% | Full capacity -- work normally |
| L1 | <=30% | MONITOR -- optimize usage, delegate to subagents |
| L2 | <=15% | APPROACHING -- save state, summarize instead of quoting, keep working |
| L3 | <=7% | Save state, then CONTINUE -- compaction is the handoff |
| L4 | <=3% | Save state NOW, then CARRY ON -- compaction is imminent and wanted |

None of these tiers is a stop. Auto-compaction fires on its own and `context-guard`'s SessionStart hook resumes the task from the saved state.

For the authoritative action matrix, see `references/budget-thresholds.md`.

## Budget Estimation

```
estimated_tokens        = total_conversation_words x 1.3
usage_percentage        = (estimated_tokens / EFFECTIVE_WINDOW) x 100
remaining_percentage    = 100% - usage_percentage
distance_to_compaction  = remaining_percentage - COMPACT_THRESHOLD
```

**`EFFECTIVE_WINDOW` is the `autoCompactWindow` setting, NOT `context_window_size`.**
The statusline payload's `context_window.context_window_size` reports the MODEL
window (e.g. 1000000) even when `autoCompactWindow` is 500000, so dividing by it
understates usage by half and every gate above fires too late. Resolve the
effective window per `references/budget-thresholds.md` — prefer context-guard's
`context_budget` MCP tool (`mcp__plugin_context-guard_context-budget__context_budget`
when context-guard is installed as a plugin), which returns it directly.

`COMPACT_THRESHOLD` is learned, not fixed: context-guard averages the
`remaining=` values of the last 10 entries in its `compaction.log` (falling back
to 16). Do not hardcode either value.

## Context-Aware Spawn Protocol

### L0 (>30% remaining)
Standard spawn. Include: spec file, BRD-tracker excerpt, interface summaries.

### L1 (<=30% remaining)
Lean spawn. Include: spec file (essential sections), BRD requirement ID and acceptance criteria, minimal interface signatures, and the paths of everything the task or review needs.

### L2 (<=15% remaining)
Checkpoint-first spawn:
1. Generate handoff document (see format below)
2. Store checkpoint
3. Spawn subagent with checkpoint summary + current spec, and the paths of everything the task or review needs
4. Clear working state for current task

### L3/L4 (<=7% remaining)
**Full handoff required — but do NOT stop, and do NOT ask the user to restart.**
1. Generate FULL handoff document
2. Store all decisions and state (memory_scratch key `session-state`)
3. Keep working. Auto-compaction fires on its own at the effective window and
   `context-guard`'s SessionStart hook replays the saved state automatically —
   that is the designed handoff path, not a failure.
4. Prefer a lean spawn over no spawn: a subagent that returns a short cited
   conclusion costs far less context than doing the same work inline.

> Through v3.6 this section said "STOP current operation" and "Instruct user to
> start fresh session". That ended sessions before compaction could run, so the
> operator restarted by hand several times a day. Compaction is the handoff.

## Handoff Document Format

For handoff format, see `references/handoff-format.md` (FULL format required for STANDARD/MAJOR tier, abbreviated acceptable for MINOR).

## Phase Checkpoint Format

At every phase boundary:

```markdown
## PHASE CHECKPOINT: [Phase N] → [Phase N+1]

**Generated**: [timestamp]
**Context Usage Estimate**: [X]%

### 1. ACCOMPLISHMENTS
- [Completed deliverable 1]
- [Key milestone achieved]

### 2. DECISIONS MADE
| Decision | Rationale | BRD-REQ |
|----------|-----------|---------|
| [Decision 1] | [Why] | REQ-XXX |

### 3. CURRENT STATUS
- **Position**: Phase [N] Complete
- **BRD Progress**: [X/Y] requirements at "[status]"
- **Files Created**: [count]
- **Tests Status**: [passing/failing/pending]

### 4. NEXT STEPS
**Immediate Action**: [Concrete next task]
**Expected Deliverable**: [What should be produced]
**Success Criteria**: [How to verify]
```

## Fresh Context Rules

- Maximum 3 specs per planning session
- After 3 specs OR hitting APPROACHING → reset counter, generate checkpoint
- Each TODO spec executed in isolated subagent with fresh context
- INCLUDE: single spec, BRD excerpt, interface definitions, project conventions, and the paths of everything the task or review needs (a handoff file, findings)
- EXCLUDE: other specs, full history, unrelated code

For handoff template, see `references/handoff-format.md`.
For budget action matrix, see `references/budget-thresholds.md`.

## Subagent Return Contract

The "Fresh Context Rules" above isolate what goes INTO a subagent. This rule governs what comes BACK. A subagent's final message is appended verbatim to the orchestrator's context — a subagent that burns 128k tokens and then echoes its full spec back adds that spec to the parent window in one shot. This is the dominant cause of mid-turn context spikes (a single dispatch can move the orchestrator from comfortable to compaction).

Every dispatched agent MUST follow the return contract, and the conductor injects it into every Task prompt via the constraint envelope:

1. **Write the full work product to a file** — spec → `/TODO/`, analysis/report → its named path, code → the repo. Never hold the deliverable only in the return message.
2. **Return a pointer, not a payload** — the final message contains only: file path(s), a ≤10-line summary, and any BLOCKING issues.
3. **Never echo** full file contents, full diffs, full command/tool output, or quoted source in the return message.
4. **The orchestrator reads the file** when it needs detail; it does not need the content inlined.

A subagent that violates this contract is treated as a partial failure by the critic/gemini-validator (the deliverable file is the artifact of record, not the chat message).

## Enforcement (context-guard interlock)

These rules are surfaced by the `context-guard` plugin's PreToolUse hook (v3.7+):

- The hook is **advisory end to end — it refuses nothing**. Through v3.6 it hard-denied `Task` dispatch at L4 via `permissionDecision: "deny"`; v3.7 removed that. Refusing delegation at the moment delegation best conserves context was backwards once compaction became the intended outcome.
- L3/L4 escalation announcements and a persistent L4 reminder fire on every tool use, instructing an immediate state-save via `memory_scratch` — and then to **keep working into compaction**, not to wind down or hand back to the user.
- `session_start.sh` detects `source=compact` and replays the saved `session-state` key, so the post-compaction session resumes mid-task on its own.

Do not rely on the hook as the primary control — honor the CONTEXT GATE proactively. The hook is the backstop for when the model misses its own gate.

## Three-Tier Memory Model (E4)

Memory is organized in three tiers, each with distinct mutation semantics:

| Tier | Surface | Mutation | Bound | Decay |
|---|---|---|---|---|
| **Live Notes** | `~/.claude/memory/MEMORY.md` `<!-- LIVE_NOTES_* -->` region | `memory-note.sh add/replace/remove` | 2200 chars | Agent-rewritten naturally; capacity header signals saturation |
| **Index** | `~/.claude/memory/MEMORY.md` outside the markers | Operator-only (hard limit) | None | Stable, version-controlled |
| **Qdrant** | `memory_store` MCP tool | Agent + n8n consolidation | None (tiered storage) | Hippocampal sweep per Barman driver |

### When To Use Each

- **Current task scratchpad, transient observation, "I just learned X about this session"** → Live Notes via `memory-note.sh add`. Decays naturally as the agent rewrites.
- **Stable file-reference pointer, "this concept lives at path P"** → propose Index edit to operator; do NOT write directly.
- **Trajectory, procedure, episode, anything that should survive future sessions** → `memory_store` to Qdrant. Pin if it must defend against weekly consolidation drain.

### Hard Limit

Agent attempts to write to MEMORY.md outside the `<!-- LIVE_NOTES_* -->` region are refused by the protection script. The Live Notes region is the ONLY agent-writable surface in MEMORY.md.
