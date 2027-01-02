# Software Bill of Materials (SBOM)

## Summary

`conductor-kernel` v0.7.2 **bundles no third-party packages**. It is composed
entirely of:

- **Markdown** — 19 agent definitions (`agents/`), 14 skill definitions (`skills/`),
  and canonical orchestration prose (`lib/dispatcher-core.md`).
- **JSON Schema** — 2 state schemas, the gate contract and the recorded-run schema (`schemas/`), and 3
  event-envelope schemas (`schemas/events/`).
- **Bash** — verification scripts, hook scripts, and the stream-mode scripts.
- **Python** — the workflow-mode audit emitter (`hooks/scripts/lib/audit_emitter.py`),
  the code-mode audit MCP server (`scripts/code-mode-audit-mcp.py`), and Python
  snippets embedded in several Bash scripts. Standard library only, except
  `code-mode-audit-mcp.py`, which imports the `mcp` package.
- **JavaScript** — the code-mode program template (`scripts/lib/code-mode-template.js`)
  and the Code-node source inside `templates/n8n-audit-emitter.json`.
- **YAML / JSON** — configuration and template files (`gates.yaml`, `lib/budget-defaults.yaml`,
  `lib/recovery-playbook.yaml`, `templates/n8n-audit-emitter.json`, `plugin.json`).

There is no compiled artifact, no `package.json`, no `requirements.txt`, and no
`pyproject.toml` to resolve — so there are no bundled or transitive package
dependencies to enumerate. Run-time tools the scripts call are listed under
"Operator-provided (environment) dependencies" below.

## Machine-readable SBOM

The authoritative machine-readable SBOM is [`../sbom.cdx.json`](../sbom.cdx.json)
(CycloneDX 1.5). It declares the kernel as its root component in
`metadata.component`, with an empty `components[]` array, an empty
`dependencies[].dependsOn`, and a `compositions` entry of `aggregate: "complete"` —
asserting that nothing third-party is bundled.

| CycloneDX field | Value |
|---|---|
| Format / spec | CycloneDX 1.5 |
| Root component | `pkg:generic/conductor-kernel@<version>` (`metadata.component`) |
| Component type | library |
| Bundled direct dependencies | 0 |
| Bundled transitive dependencies | 0 |
| Composition aggregate | complete |
| Declared license | Apache-2.0 |

## Operator-provided (environment) dependencies

The following tools are **not bundled** with the kernel — they are environment
dependencies an operator provides, and only some workflows need them:

| Tool | Used by | Required? |
|---|---|---|
| Claude Code `>= 1.0.0` | The plugin runtime | Yes |
| `bash`, `python3` | Scripts and hooks | Yes |
| `jq` | The phase-gate hook (gate enforcement is disabled without it), maintainer scripts | Strongly recommended |
| `sqlite3` | `verify-audit-emission.sh`, `stream-health.sh` metrics (stream-mode audit writes use Python's `sqlite3` module) | Optional (health reports zero metrics without it) |
| `curl` | Stream-mode n8n and Qdrant calls | Only for stream mode |
| `uuidgen` | Stream-mode event ids | Optional (falls back to Python) |
| Python package `jsonschema` | Full schema validation in the PostToolUse hook; the stream-state check in `stream-state-mutate.sh` | Optional for the hook (falls back to a `jq` required-field check); required for stream-state mutations (refused without it) |
| Python package `mcp` | `scripts/code-mode-audit-mcp.py` | Only if used (its audit tool currently always fails closed) |
| `governance-plugin >= 0.1.0` | Audit database for the stream-mode scripts | Optional |
| `agy` (Antigravity CLI) | `gemini-validator`, `research`, `pentest-coordinator` agents, via `scripts/agy-print.sh` | Only if used; `gemini-validator` uses `claude` where it is not installed |
| An external memory MCP server (`memory_recall` / `memory_store` tools) | Agents that declare `mcp__claude-memory__*` / `mcp__bulletproof-memory__*` tools | Only if used |
| Qdrant | Stream-mode state | Only for stream mode |
| `n8n` + `n8n-mcp` | Stream-mode subscriptions | Only if used |
| `gitleaks` / `trufflehog` | `secrets-lifecycle` agent | Only if used |

## Base images

None. The kernel ships no Dockerfile and no container image. It runs inside the
Claude Code process; there is no separate runtime image to attest.

## Regeneration

`scripts/build-sbom.py` builds the file from `.claude-plugin/plugin.json` and
`CHANGELOG.md`. CI builds it again and fails when the committed file differs; a
pull request that changes only `docs/` or `media/` skips this. After a version change, run:

```bash
python3 scripts/build-sbom.py
```

The script stops with an error when there is a tracked file with one of the names listed
in it (`PACKAGE_FILES`: common package manifests, lock files, vendor folders and image
recipes). The SBOM then needs a scanner
such as Syft, and this page and the script have to change. A file with another
name, and third-party code copied into a source file, are not recognised.

---

Apache-2.0 © 2026 bulletproofsoftware-ai. See [LICENSE](../LICENSE) and [NOTICE](../NOTICE).
