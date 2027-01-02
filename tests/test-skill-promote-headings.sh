#!/usr/bin/env bash
# tests/test-skill-promote-headings.sh — end-to-end suite for the writing-skills
# shape validators inside scripts/skill-promote.sh and scripts/skill-promote-patch.sh.
#
# WHAT THIS GUARDS
# ----------------
# ~/.claude/templates/skill-template.md mandates NUMBERED section headings
# ("## 1. When To Use", "## 2. Context", "## 3. Process", "## 4. Output Format",
# "## 5. Guardrails", "## 6. Standalone Mode"). The validators' heading regexes
# were anchored as `^#{1,3}\s+<name>`, so a template-conformant skill failed with
# section_missing:when_to_use/context/output_format/guardrails and could never be
# promoted or patched. The fix inserts an optional `(?:\d+\.\s+)?` after
# `^#{1,3}\s+` in every heading pattern.
#
# Note: Python 3 `re` treats `\d` as any Unicode decimal digit, not just 0-9.
# That is accepted as-is — a heading numbered with non-ASCII digits is still a
# numbered heading.
#
# HOW IT DRIVES THE REAL SCRIPTS
# ------------------------------
# Each case runs the real script end to end with HOME pointed at a per-case
# scratch dir under one mktemp root, cwd set to that case dir, and
# CONDUCTOR_STATE_PATH pointed at a non-existent file in it. The operator decision
# is supplied as CANCEL through SKILL_PROMOTE_NONINTERACTIVE_DECISION /
# SKILL_PATCH_NONINTERACTIVE_DECISION: CANCEL is the only value those variables
# accept, and it hits the `*)` branch, which logs "Operator did not approve" and
# exits 0 without moving, applying or emitting anything. Cases 9-14 assert that
# APPROVE and REJECT are refused without a terminal. Nothing touches the real ~/.claude.
#
# Validator outcome is asserted separately from the decision step:
#   validator FAIL = exit 2 AND section_missing:<name> in the output
#   validator PASS = exit 0, no section_missing at all, the decision step was
#                    reached ("Operator did not approve"), and nothing was
#                    promoted / applied.
#
# THE EIGHT CASES (1-4 skill-promote.sh, 5-8 skill-promote-patch.sh)
# -------------------------------------------------------------------
#   1/5 (a) template-numbered headings ................ PASS (fails on unfixed code)
#   2/6 (b) unnumbered headings ........................ PASS
#   3/7 (c) numbered, Guardrails section absent ........ exit 2, only guardrails missing
#   4/8 (d) "## 12 When To Use" (number, NO dot) ....... exit 2, only when_to_use missing
#         Documents actual behaviour, not a requirement: the optional prefix is
#         `\d+\.\s+`, so a number without a dot is not consumed and the heading
#         does not match the when_to_use pattern.
#
# Usage:  test-skill-promote-headings.sh [scripts-dir]
#         Default: ../scripts relative to this file.
#
# Exit: 0 if every case's observed exit code and output assertions hold, else 1.

set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SCRIPTS="${1:-$(cd "$HERE/.." && pwd)/scripts}"
PROMOTE="$SCRIPTS/skill-promote.sh"
PATCHER="$SCRIPTS/skill-promote-patch.sh"

for s in "$PROMOTE" "$PATCHER"; do
  if [ ! -f "$s" ]; then
    echo "ERROR: script under test not found: $s" >&2
    exit 1
  fi
done

tmp="$(mktemp -d)"
if [ -z "$tmp" ] || [ ! -d "$tmp" ]; then
  echo "ERROR: mktemp -d failed" >&2
  exit 1
fi
trap 'rm -r -- "$tmp"' EXIT

PASS=0
FAIL=0
RESULTS=""

REQUIRED_NAMES="when_to_use context process output_format guardrails"

# --- fixtures ----------------------------------------------------------------
# write_skill <path> <variant> [description]
#   variant: numbered | unnumbered | numbered_no_guardrails | numbered_nodot
write_skill() {
  local path="$1" variant="$2" desc="${3:-Fixture skill used by the heading validator test suite.}"
  local h1 h2 h3 h4 h5 h6
  case "$variant" in
    numbered|numbered_no_guardrails)
      h1="## 1. When To Use"; h2="## 2. Context"; h3="## 3. Process"
      h4="## 4. Output Format"; h5="## 5. Guardrails"; h6="## 6. Standalone Mode" ;;
    unnumbered)
      h1="## When To Use"; h2="## Context"; h3="## Process"
      h4="## Output Format"; h5="## Guardrails"; h6="## Standalone Mode" ;;
    numbered_nodot)
      h1="## 12 When To Use"; h2="## 2. Context"; h3="## 3. Process"
      h4="## 4. Output Format"; h5="## 5. Guardrails"; h6="## 6. Standalone Mode" ;;
    *) echo "ERROR: unknown fixture variant $variant" >&2; return 1 ;;
  esac
  mkdir -p "$(dirname "$path")"
  {
    printf -- '---\nname: fx-skill\ndescription: %s\n---\n\n# Fixture Skill\n\n' "$desc"
    printf '%s\n\nUse this when the fixture needs exercising.\n\n' "$h1"
    printf '%s\n\nReads one input file.\n\n' "$h2"
    printf '%s\n\n### Step 1: Read\n\nRead the file.\n\n### Step 2: Report\n\nReport the result.\n\n' "$h3"
    printf '%s\n\nA short plain-text summary.\n\n' "$h4"
    if [ "$variant" != "numbered_no_guardrails" ]; then
      printf '%s\n\n- Never write outside the working directory.\n\n' "$h5"
    fi
    printf '%s\n\nWorks without any external service.\n' "$h6"
  } > "$path"
}

# --- runners -------------------------------------------------------------------
# Each runner sets OUT and RC.
run_promote() {
  local dir="$1"
  OUT="$(cd "$dir" && HOME="$dir/home" CONDUCTOR_STATE_PATH="$dir/conductor-state.json" \
    SKILL_PROMOTE_NONINTERACTIVE_DECISION=CANCEL \
    bash "$PROMOTE" fx-skill </dev/null 2>&1)"
  RC=$?
}

run_patch() {
  local dir="$1"
  OUT="$(cd "$dir" && HOME="$dir/home" CONDUCTOR_STATE_PATH="$dir/conductor-state.json" \
    SKILL_PATCH_NONINTERACTIVE_DECISION=CANCEL \
    bash "$PATCHER" "$dir/home/.claude/skills/_patches/fx-skill-1.patch" </dev/null 2>&1)"
  RC=$?
}

setup_promote() {
  local n="$1" variant="$2" dir="$tmp/case$1"
  OUT="(setup failed for case $n)"; RC=99
  mkdir -p "$dir/home/.claude/skills/_proposed/fx-skill"
  write_skill "$dir/home/.claude/skills/_proposed/fx-skill/SKILL.md" "$variant"
}

setup_patch() {
  local n="$1" variant="$2" dir="$tmp/case$1"
  OUT="(setup failed for case $n)"; RC=99
  local skill="$dir/home/.claude/skills/fx-skill/SKILL.md"
  mkdir -p "$dir/home/.claude/skills/_patches" "$dir/fixture"
  # Baseline differs from the post-patch content only in its description line.
  write_skill "$skill" "$variant" "Baseline description before the patch."
  cp "$skill" "$dir/fixture/baseline.md"
  write_skill "$dir/fixture/patched.md" "$variant"
  diff -u --label a/fx-skill/SKILL.md --label b/fx-skill/SKILL.md \
    "$dir/fixture/baseline.md" "$dir/fixture/patched.md" \
    > "$dir/home/.claude/skills/_patches/fx-skill-1.patch"
  if [ $? -ne 1 ]; then
    echo "ERROR: case $n could not build its patch fixture" >&2
    return 1
  fi
}

# --- assertions -----------------------------------------------------------------
record() {  # record <n> <ok:0|1> <label> <detail>
  if [ "$2" -eq 0 ]; then
    PASS=$((PASS + 1)); RESULTS+="PASS case $1 $3"$'\n'
  else
    FAIL=$((FAIL + 1)); RESULTS+="FAIL case $1 $3 — $4"$'\n'
    RESULTS+="$(printf '%s\n' "$OUT" | sed 's/^/    | /')"$'\n'
  fi
}

# assert_validator_pass <n> <label> <promote|patch>
assert_validator_pass() {
  local n="$1" label="$2" kind="$3" dir="$tmp/case$1" why=""
  [ "$RC" -eq 0 ] || why+="exit=$RC (want 0); "
  if printf '%s' "$OUT" | grep -q 'section_missing'; then
    why+="output contains section_missing: $(printf '%s' "$OUT" | grep -o 'section_missing:[a-z_]*' | sort -u | tr '\n' ' '); "
  fi
  printf '%s' "$OUT" | grep -q 'Operator did not approve' || why+="decision step not reached; "
  if [ "$kind" = promote ]; then
    [ -f "$dir/home/.claude/skills/_proposed/fx-skill/SKILL.md" ] || why+="draft no longer in _proposed; "
    [ ! -e "$dir/home/.claude/skills/fx-skill" ] || why+="skill was promoted; "
  else
    [ -f "$dir/home/.claude/skills/_patches/fx-skill-1.patch" ] || why+="patch no longer in _patches; "
    cmp -s "$dir/home/.claude/skills/fx-skill/SKILL.md" "$dir/fixture/baseline.md" || why+="target SKILL.md was modified; "
  fi
  record "$n" "$([ -z "$why" ] && echo 0 || echo 1)" "$label" "$why"
}

# assert_validator_fail_only <n> <label> <missing-name>
#   exit 2, section_missing:<name> present, no OTHER required section missing.
assert_validator_fail_only() {
  local n="$1" label="$2" want="$3" why="" other
  [ "$RC" -eq 2 ] || why+="exit=$RC (want 2); "
  printf '%s' "$OUT" | grep -Eq "section_missing:${want}([^a-z_]|\$)" || why+="section_missing:${want} absent; "
  for other in $REQUIRED_NAMES; do
    [ "$other" = "$want" ] && continue
    if printf '%s' "$OUT" | grep -Eq "section_missing:${other}([^a-z_]|\$)"; then
      why+="unexpected section_missing:${other}; "
    fi
  done
  record "$n" "$([ -z "$why" ] && echo 0 || echo 1)" "$label" "$why"
}

# --- skill-promote.sh -----------------------------------------------------------
setup_promote 1 numbered && run_promote "$tmp/case1"
assert_validator_pass 1 "skill-promote: template-numbered headings pass validator" promote

setup_promote 2 unnumbered && run_promote "$tmp/case2"
assert_validator_pass 2 "skill-promote: unnumbered headings pass validator" promote

setup_promote 3 numbered_no_guardrails && run_promote "$tmp/case3"
assert_validator_fail_only 3 "skill-promote: numbered, no Guardrails -> exit 2 section_missing:guardrails" guardrails

# "## 12 When To Use": number without a dot is NOT consumed by (?:\d+\.\s+)?,
# so when_to_use is reported missing. Documented behaviour, not a requirement.
setup_promote 4 numbered_nodot && run_promote "$tmp/case4"
assert_validator_fail_only 4 "skill-promote: '## 12 When To Use' (no dot) -> exit 2 section_missing:when_to_use" when_to_use

# --- skill-promote-patch.sh -----------------------------------------------------
setup_patch 5 numbered && run_patch "$tmp/case5"
assert_validator_pass 5 "skill-promote-patch: template-numbered headings pass validator" patch

setup_patch 6 unnumbered && run_patch "$tmp/case6"
assert_validator_pass 6 "skill-promote-patch: unnumbered headings pass validator" patch

setup_patch 7 numbered_no_guardrails && run_patch "$tmp/case7"
assert_validator_fail_only 7 "skill-promote-patch: numbered, no Guardrails -> exit 2 section_missing:guardrails" guardrails

# Same no-dot behaviour as case 4.
setup_patch 8 numbered_nodot && run_patch "$tmp/case8"
assert_validator_fail_only 8 "skill-promote-patch: '## 12 When To Use' (no dot) -> exit 2 section_missing:when_to_use" when_to_use

# --- the approval gate cannot be answered from the environment ----------------------
# An agent running these scripts through a shell tool has no terminal on stdin.
# Before the fix it could set *_NONINTERACTIVE_DECISION=APPROVE and the draft was
# promoted (or the patch applied) with "APPROVE was entered at a terminal" in the log. Now only
# CANCEL is accepted from the variable; APPROVE and REJECT need a terminal.
# assert_refused <n> <label> <promote|patch>: exit 1, the refusal is logged, nothing moved.
assert_refused() {
  local n="$1" label="$2" kind="$3" dir="$tmp/case$1" why=""
  [ "$RC" -eq 1 ] || why+="exit=$RC (want 1); "
  # Here-strings, not `printf | grep -q`: under `pipefail` a grep that exits on its
  # first match can kill printf with SIGPIPE and turn a match into a failure.
  grep -q 'refusing to decide' <<<"$OUT" || why+="refusal not logged; "
  if grep -Eq 'Operator (APPROVED|REJECTED)' <<<"$OUT"; then why+="a decision was recorded; "; fi
  if [ "$kind" = promote ]; then
    [ -f "$dir/home/.claude/skills/_proposed/fx-skill/SKILL.md" ] || why+="draft no longer in _proposed; "
    [ ! -e "$dir/home/.claude/skills/fx-skill" ] || why+="skill was promoted; "
    [ ! -e "$dir/home/.claude/skills/_rejected" ] || [ -z "$(ls -A "$dir/home/.claude/skills/_rejected" 2>/dev/null)" ] || why+="draft was archived; "
  else
    [ -f "$dir/home/.claude/skills/_patches/fx-skill-1.patch" ] || why+="patch no longer in _patches; "
    cmp -s "$dir/home/.claude/skills/fx-skill/SKILL.md" "$dir/fixture/baseline.md" || why+="target SKILL.md was modified; "
  fi
  record "$n" "$([ -z "$why" ] && echo 0 || echo 1)" "$label" "$why"
}

run_promote_with() {  # run_promote_with <dir> <decision-or-empty>
  local dir="$1"
  OUT="$(cd "$dir" && HOME="$dir/home" CONDUCTOR_STATE_PATH="$dir/conductor-state.json" \
    SKILL_PROMOTE_NONINTERACTIVE_DECISION="$2" \
    bash "$PROMOTE" fx-skill </dev/null 2>&1)"
  RC=$?
}

run_patch_with() {
  local dir="$1"
  OUT="$(cd "$dir" && HOME="$dir/home" CONDUCTOR_STATE_PATH="$dir/conductor-state.json" \
    SKILL_PATCH_NONINTERACTIVE_DECISION="$2" \
    bash "$PATCHER" "$dir/home/.claude/skills/_patches/fx-skill-1.patch" </dev/null 2>&1)"
  RC=$?
}

setup_promote 9 numbered && run_promote_with "$tmp/case9" APPROVE
assert_refused 9 "skill-promote: APPROVE from the environment, no terminal -> refused, nothing promoted" promote

setup_promote 10 numbered && run_promote_with "$tmp/case10" REJECT
assert_refused 10 "skill-promote: REJECT from the environment, no terminal -> refused, nothing archived" promote

setup_promote 11 numbered && run_promote_with "$tmp/case11" ""
assert_refused 11 "skill-promote: no terminal and no variable -> refused" promote

setup_patch 12 numbered && run_patch_with "$tmp/case12" APPROVE
assert_refused 12 "skill-promote-patch: APPROVE from the environment, no terminal -> refused, nothing applied" patch

setup_patch 13 numbered && run_patch_with "$tmp/case13" REJECT
assert_refused 13 "skill-promote-patch: REJECT from the environment, no terminal -> refused, nothing archived" patch

# APPROVE piped on stdin is not a terminal either.
setup_promote 14 numbered
OUT="$(cd "$tmp/case14" && printf 'APPROVE\n' | HOME="$tmp/case14/home" CONDUCTOR_STATE_PATH="$tmp/case14/conductor-state.json" \
  bash "$PROMOTE" fx-skill 2>&1)"; RC=$?
assert_refused 14 "skill-promote: APPROVE piped on stdin -> refused, nothing promoted" promote

# --- summary ----------------------------------------------------------------------
echo
printf '%s' "$RESULTS"
echo
echo "cases: $((PASS + FAIL))  passed: $PASS  failed: $FAIL"
if [ "$FAIL" -eq 0 ]; then
  echo "ALL PASS"
  exit 0
fi
exit 1
