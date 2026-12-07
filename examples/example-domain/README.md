# example-domain — conductor-kernel reference plugin

A minimum-viable domain plugin that integrates with `conductor-kernel`. Read this file first. Total reading time: ~10 minutes. Total hands-on integration time: ~30 minutes for a new contributor.

This example is the reference for the OSS release per PRD-20 §8 Phase 8 and REQ-XCT-011 / REQ-XCT-014.

---

## What this example demonstrates

1. **Plugin manifest shape** — `plugin.json` with kernel dependency declaration.
2. **Slash command** — `commands/example.md` showing verb dispatch.
3. **Domain agent** — `agents/example-agent.md` showing the canonical agent skeleton.
4. **Cross-plugin dispatch** — calling `conductor-kernel:critic` for second-opinion validation.
5. **Audit emission (prose contract)** — the command describes recording the action via `kernel.audit_emit`. `kernel.audit_emit` has no executable implementation in the kernel (see `API.md`), so nothing records this event unless your own tooling does.

What it does NOT demonstrate (deliberately, for scope):
- Stream-mode subscriptions (see `API.md §5` and `lib/stream/`)
- Recovery / retry / circuit-break (see `API.md §6.recovery_*` and `skills/retry-policy/`)
- Memory primitives (see `API.md §6.memory_*` and `skills/agent-capabilities/`)
- Gate evaluation (see `API.md §4.gates_evaluate_and_enforce`)

For all of the above, see the full kernel surface in `API.md`.

---

## Prerequisites

- Claude Code installed and authenticated (>= 1.0.0)
- `conductor-kernel` plugin installed (>= 0.1.0)
- (Optional) `governance-plugin`: this example works unchanged without it. (Only
  the kernel's stream-mode scripts write audit events; they go to a local JSONL
  fallback file when no governance audit DB is found.)
- (Optional) an external memory MCP server exposing `memory_recall` / `memory_store`
  tools, if you want the agent to use them

---

## Installation (local development)

From a fresh Claude Code workspace, with this repository cloned locally:

```bash
# 1. Add the bulletproof marketplace and install the kernel (one-time)
/plugin marketplace add BulletproofSoftwareAI/bulletproof-marketplace
/plugin install conductor-kernel@bulletproof

# 2. Install this example (path to your local clone of this repo)
/plugin install <path-to-this-repo>/examples/example-domain

# 3. Verify both are loaded
/plugin list
# Expected: conductor-kernel @ 0.2.12, example-domain @ 0.1.0
```

---

## Walk through the example in three steps

### Step 1: Read the manifest

Open `plugin.json`. Note:

- `peerDependencies` lists `conductor-kernel` (required) and `governance-plugin` (optional in practice — see Prerequisites above).
- `exports` tells Claude Code where to find slash commands and agents.
- `_meta.purpose` documents intent for downstream readers.

### Step 2: Read the slash command

Open `commands/example.md`. The frontmatter declares:

- `description` — surfaces in `/plugin command-list`
- `argument-hint` — the help-line shown when the user types `/example` with no args
- `allowed-tools` — the explicit per-command tool allowlist (`allowed-tools` is the key Claude Code reads for slash commands)

The body of the command is prose that Claude Code interprets at dispatch time. Note the four-move pattern: parse verb -> dispatch agent -> delegate validation to `conductor-kernel:critic` -> emit audit event.

### Step 3: Read the agent

Open `agents/example-agent.md`. The frontmatter declares the same fields every kernel agent declares (name, description, model, `tools`, color). For agents the tool list key is `tools:`; Claude Code ignores `allowed-tools:` in agent frontmatter. The body documents:

- **Intent** — what the agent does
- **Verbs** — the precise dispatch contract
- **Process** — step-by-step execution
- **Cross-plugin dispatch** — how it interacts with `conductor-kernel:critic`
- **Failure modes** — what can go wrong and how the system responds

---

## Try it

```
/example hello
```

Expected output: a greeting from `example-agent`, then a `PASS` from `conductor-kernel:critic`, then the final validated output to the user.

```
/example echo "hello world"
```

Expected output: `"hello world"` echoed back exactly, validated by critic for byte-equality.

```
/example validate examples/example-domain/README.md
```

Expected output: a two-sentence summary plus the SHA-256 of this file, validated by critic for "summary cites file AND contains 64-hex hash".

---

## How to extend (build your own domain)

1. Copy this directory to a new location.
2. Rename `example-domain` → your domain slug (e.g., `acme-platform`, `my-soc`).
3. In `plugin.json`, update `name`, `description`, `keywords`, `_meta`.
4. Replace `example-agent.md` with the agents you actually need. Each agent declares its `tools:` list per kernel RC-12. Start with one agent, grow incrementally.
5. Replace `example.md` with the slash command your domain exposes. Use the BEGIN_CANONICAL / END_CANONICAL marker pattern from `lib/dispatcher-core.md` for production prose (the example keeps prose inline for legibility).
6. For each agent that delegates validation, dispatch `conductor-kernel:critic` (or `conductor-kernel:gemini-validator` for cross-model validation).
7. For each destructive action, add your own human-approval step (for example governance-plugin's). `kernel.workflow.gates_evaluate_and_enforce` is specified in `API.md §4` but not implemented.
8. For each event-driven flow, wire stream-mode subscriptions per `API.md §5`.

---

## Common questions

**Q: Where is the dispatcher prose?**
A: The kernel-canonical version is at `lib/dispatcher-core.md`. Production domain commands duplicate that prose between `BEGIN_CANONICAL` / `END_CANONICAL` markers. This example keeps prose inline because it is a teaching surface, not a production surface. CI tooling drift-checks the canonical block in production commands; this example is exempt.

**Q: What about HUMAN_GATE?**
A: This example has no destructive actions, so no human gate fires. The kernel ships no human-approval gate: `kernel.workflow.gates_evaluate_and_enforce` is specified (`API.md §4`) but not implemented. If your domain has destructive actions, put an approval step in front of them yourself (for example with governance-plugin). The kernel's PostToolUse hook only blocks phase transitions whose verification gates have not passed.

**Q: How do I see the audit events?**
A: This example's `kernel.audit_emit` step is a prose contract; no kernel code records it. The kernel code that writes audit events is the stream-mode scripts (into governance-plugin's `audit.db` at the path `scripts/lib/paths.sh` resolves, else the local JSONL fallback file) and the opt-in workflow-mode `audit_sink` emitter (see `skills/state-management/SKILL.md`).

**Q: How do I add memory operations?**
A: Declare the external memory server's `memory_recall` / `memory_store` tools in your agent's `tools:` list under both registration names (`mcp__claude-memory__*` and `mcp__bulletproof-memory__*`, as `agents/example-agent.md` does) and call them directly. The kernel does not wrap them and does not inject or enforce a `domain` (the `API.md §6` memory contract is specified, not implemented), so scope your memories yourself.

**Q: How do I add stream-mode?**
A: See `API.md §5` and `lib/stream/`. Stream-mode is out of scope for this example; its scripts are experimental.

---

## License

Apache-2.0 — same as the kernel. See `LICENSE` at the repo root.

---

## Feedback

If you onboarded with this example and have suggestions, open an issue against the kernel repo. The goal is **30 minutes from first read to first PR**; if it took longer, that's a documentation defect.
