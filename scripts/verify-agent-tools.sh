#!/bin/bash
# scripts/verify-agent-tools.sh
# Phase 1 exit-gate check per kernel-api.md §13.5 (RC-12 / F-15).
#
# Verifies every agent file under agents/ declares an explicit `tools:` list in
# its YAML frontmatter, and that none declares `allowed-tools:`.
#
# WHY THE KEY MATTERS (measured 2026-09-03, Claude Code 2.1.259):
# Claude Code restricts a subagent's tools ONLY via the `tools:` frontmatter key.
# `allowed-tools:` is NOT read for agents — an agent declaring it runs with FULL
# default tool access. Evidence: orchestrator-plugin agents use `tools:` and the
# harness lists them with restricted sets; this kernel's `critic` declared
# `allowed-tools: [Read, Grep]` and the harness listed it as "All tools".
#
# Until 2026-09-03 this script checked `allowed-tools:`, so it reported
# "PASS: all 19 kernel agents declare allowed-tools" while all 19 were in fact
# unrestricted. A gate that enforces the wrong key is worse than no gate: it
# passes review. `allowed-tools:` is therefore now a FAILURE in its own right,
# not merely a miss.
#
# Exit codes:
#   0  — every agent file declares tools:, none declares allowed-tools:
#   1  — at least one agent is missing tools: or still declares allowed-tools:
#   2  — unexpected error (no agents/ directory, no agent files, etc.)

set -eu

AGENTS_DIR="$(dirname "$0")/../agents"

if [ ! -d "$AGENTS_DIR" ]; then
  echo "FAIL: agents/ directory not found at $AGENTS_DIR"
  exit 2
fi

shopt -s nullglob 2>/dev/null || true   # bash; zsh users invoke via bash
AGENT_FILES=( "$AGENTS_DIR"/*.md )
if [ "${#AGENT_FILES[@]}" -eq 0 ]; then
  echo "FAIL: no agent files found under $AGENTS_DIR"
  exit 2
fi

EXIT=0
TOTAL=0
PASSED=0
MISSING=()
WRONG_KEY=()
for f in "${AGENT_FILES[@]}"; do
  TOTAL=$((TOTAL + 1))
  agent_name=$(basename "$f" .md)

  # Both awk scans read only the YAML frontmatter (between the first two `---`).
  has_tools=0
  awk '/^---$/{f=!f; next} f && /^tools:[[:space:]]*\[/{found=1; exit 0} END{exit !found}' \
    "$f" >/dev/null && has_tools=1

  has_wrong=0
  awk '/^---$/{f=!f; next} f && /^allowed-tools:/{found=1; exit 0} END{exit !found}' \
    "$f" >/dev/null && has_wrong=1

  if [ "$has_wrong" -eq 1 ]; then
    echo "FAIL: $agent_name — declares allowed-tools:, which the harness IGNORES (use tools:)"
    WRONG_KEY+=( "$agent_name" )
    EXIT=1
  elif [ "$has_tools" -eq 1 ]; then
    PASSED=$((PASSED + 1))
  else
    echo "FAIL: $agent_name — missing tools: frontmatter (non-empty list required)"
    MISSING+=( "$agent_name" )
    EXIT=1
  fi
done

if [ "$EXIT" -eq 0 ]; then
  echo "PASS: all $TOTAL kernel agents declare tools:"
else
  echo "----------------------------------------"
  echo "Summary: $PASSED/$TOTAL agents passed."
  [ "${#MISSING[@]}"   -eq 0 ] || echo "Missing tools:      ${MISSING[*]}"
  [ "${#WRONG_KEY[@]}" -eq 0 ] || echo "Wrong key in use:   ${WRONG_KEY[*]}"
fi
exit $EXIT
