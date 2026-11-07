# Contributing to conductor-kernel

Thanks for considering a contribution. This document covers the PR process, scope guidance, code-style expectations, signing requirements, and security disclosure rules. Reading time: ~8 minutes. Apply the rules below before opening a PR; we will close any PR that ignores them with a pointer back here.

---

## Scope

The kernel is **domain-agnostic on purpose**. Contributions are welcomed in the following categories:

| Category | Welcome | Examples |
|---|---|---|
| New primitive in `API.md` | Yes, with discussion first | A new validator type, a new state primitive, a new gate kind |
| Bug fix to existing primitive | Yes | Off-by-one in budget tracking, schema validation error code typo |
| New domain-agnostic agent under `agents/` | Yes, with discussion first | A new validator agent applicable to multiple domains |
| New domain-agnostic skill under `skills/` | Yes, with discussion first | A new capability the kernel publishes for downstream consumers |
| Documentation improvements to `API.md`, `SECURITY.md`, `docs/` | Yes | Clarifications, additional examples, broken-link fixes |
| Tests or verification scripts | Yes | New test cases against existing primitives |
| Schema additions/extensions | Yes, additive only | New optional fields in workflow-state or stream-state schemas |
| Domain-specific code | **No** | Domain code belongs in a separate domain plugin (see `examples/example-domain/` for the contract) |
| Breaking changes to v0.1.0 surface | Not until v1.0.0 unless security-driven | Per API.md §11 deprecation rules |

If you are unsure whether a change is in scope, open a discussion issue before writing the PR.

---

## Before opening a PR

1. **Read [`API.md`](API.md) end-to-end**. The public surface is small enough to read in one sitting (~1 hour); its opening status table says which exports are code and which are prose contracts.
2. **Read [`SECURITY.md`](SECURITY.md)**. Security-relevant changes have additional gates.
3. **Check open issues** to make sure your change isn't already underway or already declined.
4. **Open a discussion issue** for any change touching the public API surface or adding a new agent/skill. Implementation PRs without prior discussion are unlikely to land.

---

## PR process

1. Fork the repository and create a feature branch off `main`.
2. Make your change, with tests where applicable.
3. Run the verification scripts:
   ```
   scripts/verify-agent-tools.sh
   scripts/verify-cross-plugin-dispatch.sh
   scripts/verify-audit-emission.sh
   scripts/check-gate-contract.sh
   tests/test-gate-contract.sh
   ```
4. Run gitleaks against the working tree:
   ```
   gitleaks detect --source . --config .gitleaks.toml --no-banner --no-git
   ```
   The working tree must produce zero findings.
5. Open the PR with:
   - A clear title (imperative mood: "Add X" / "Fix Y" / "Document Z").
   - A body that cites the discussion issue (if any), the affected API surface area, the threat-model finding addressed (if security-driven), and the test plan.
6. Sign your commits with a verified signature (DCO sign-off or GPG signed commit). PRs with unsigned commits will not be merged.

---

## Code style

The kernel ships **Markdown agent definitions, JSON Schema state contracts, Bash scripts, and a few standard-library Python scripts** (the audit emitter and code-mode tooling). There is no compiled code. Style rules per file type:

### Markdown (agents, skills, API.md, SECURITY.md, docs)

- ATX-style headers (`# Heading`).
- Sentence-case headers in body, Title-Case in TOCs.
- Code blocks fenced with triple backticks and a language tag (` ```bash`, ` ```python`, ` ```json`).
- Inline code in backticks; file paths in backticks; environment variables in backticks.
- No trailing whitespace.
- Newline at end of file.
- 100-character soft wrap (no hard limit).

### JSON / JSON Schema

- 2-space indent.
- One key per line in objects.
- Strict ordering: `"$schema"`, `"$id"`, `"title"`, `"description"`, then the rest alphabetically. (Existing files may not all comply; do not refactor pre-existing files solely to fix ordering.)
- Comments are NOT permitted in JSON (use `description` fields).
- New schemas declare `additionalProperties: false` at the top level (RC-13 / F-18); extension lives in `domain_extensions` only. (`workflow-state.schema.json` is currently `true` at the top level for backward compatibility.)

### Bash scripts

- `#!/usr/bin/env bash` shebang.
- `set -euo pipefail` near the top.
- Use `[[ ... ]]` for tests, not `[ ... ]`.
- Quote ALL variables: `"$var"`.
- Functions named in `snake_case`.
- Echo to stderr for diagnostics: `echo "..." >&2`.
- Exit codes documented in script header.

### YAML

- 2-space indent.
- No tabs.
- Use comments to explain non-obvious values.

---

## Dual-land procedure (gate contract files)

Four files are shipped by both this repository and `conductor-dev` and must not drift. Land them **here first**, then copy into the domain plugin — never edit the two copies independently.

| File | Relationship to the conductor-dev copy |
|---|---|
| `schemas/gate-contract.json` | byte-identical |
| `scripts/check-gate-contract.sh` | byte-identical |
| `tests/test-gate-contract.py` + `tests/test-gate-contract.sh` | byte-identical |
| `hooks/scripts/post-state-write.sh` | identical except the `SCHEMA_FILE=` line, which names each repo's own schema (`workflow-state.schema.json` here, `conductor-state.schema.json` there) |

`schemas/gate-contract.json` is the single source of truth for which gates exist, which phase exit each one gates, and what counts as satisfied. Adding, removing or moving a gate means updating, in the same PR: the manifest, the hook's `PHASE_GATES` table, the canonical fenced list in `lib/dispatcher-core.md`, the parenthetical list in `API.md`, and the gate definition in `skills/workflow-reference/references/verification-gates.md`. The dev-side copies (`commands/conduct.md`, `schemas/conductor-state.schema.json`) follow in a paired conductor-dev PR.

Verify before committing:

```
shellcheck -x -S error -e SC1091 hooks/scripts/*.sh scripts/check-gate-contract.sh
tests/test-gate-contract.sh                      # all cases must pass; the suite prints its count
CONDUCTOR_KERNEL_ROOT=. CONDUCTOR_DEV_ROOT=../bulletproof-conductor-dev \
  scripts/check-gate-contract.sh                 # must exit 0
```

A `SKIP:` line means that assertion was **not made** — usually a missing sibling checkout. Treat skips as unverified, never as passes. CI runs this script without a dev checkout, so the cross-repo assertions skip there by design; the paired conductor-dev job closes the other direction with a pinned kernel checkout.

> **Migration note — in-flight workflows on the legacy vocabulary.** Deploying this hook over a workflow whose state still uses the schema_version 1.0 `verification_status` vocabulary (`extraction_complete`, `specs_complete`, …) hard-BLOCKS its next phase transition at STANDARD/MAJOR/CRITICAL: those keys share no ids with the gate contract, so every gate reads `null` and fails closed.
> Reproduce with conductor-dev's `tests/fixtures/conductor-state.v1.0.json` at a 3 → 4 transition; the block names `builder_readback is null`.
> Recover either by completing the gates under the new vocabulary, or — for a one-write override — delete `<state-dir>/.conductor-cache/conductor_last_phase` to force the cold-start path, which skips enforcement for exactly one write and records the gap as a `COLD START` notice plus a `gate_cold_start` audit event.
> Finish a legacy workflow before upgrading where you can; the override leaves one transition unverified.

---

## Commit messages

Format:

```
<type>(<scope>): <subject>

<body>

Co-Authored-By: <name> <email>
```

Types: `feat`, `fix`, `docs`, `chore`, `refactor`, `test`, `security`.
Scope: optional (e.g., `dispatcher`, `audit`, `state`, `streams`, `recovery`).
Subject: imperative mood, no trailing period, ≤72 chars.
Body: explain WHY, not WHAT. Reference issue/PR numbers.

Example:

```
fix(audit): correctly reject prompt_ref without storage_uri (KER-AE-007)

Previously the audit emitter accepted prompt_ref objects missing the
storage_uri field, which made the F-04 mitigation incomplete. Reject
with KER-AE-007 instead of silently dropping the reference.

Co-Authored-By: Jane Doe <jane@example.org>
```

---

## Signing requirements

The kernel uses signed commits for all changes that touch the public API surface, security policy, or release infrastructure. Signing options:

- **GPG-signed commits**: `git commit -S` with a key registered in your GitHub account.
- **DCO sign-off**: `git commit -s` and we will check the DCO bot signature.

Maintainers check for one of these at review; CI does not check signatures or DCO sign-off.

The release manager additionally signs release tags with cosign per the supply-chain-security contract (see [`agents/supply-chain-security.md`](agents/supply-chain-security.md)).

---

## Security disclosure

**Do not** open a public issue or PR for a vulnerability. See [`SECURITY.md §17.2`](SECURITY.md) for the coordinated disclosure policy. We commit to a 24-hour auto-ack, 14-day triage, and 90-day public disclosure window for good-faith reports.

Researchers who follow the policy receive a non-prosecution commitment for good-faith research that does not exfiltrate user data, degrade availability, or violate the privacy of third parties.

---

## Releasing (maintainers only)

The OSS-readiness checklist MUST be all green before any `git push --tags v<version>` to the public remote: tests green, SBOM regenerated, SECURITY.md contact current, no secrets in history, LICENSE and NOTICE present, CHANGELOG updated.

---

## Code of conduct

This project follows the [Contributor Covenant v2.1](https://www.contributor-covenant.org/version/2/1/code_of_conduct/). Report violations privately through the GitHub private vulnerability reporting channel in `SECURITY.md §17.2`.

---

## License

By contributing, you agree that your contributions will be licensed under the Apache-2.0 License (the same license as the project itself).
