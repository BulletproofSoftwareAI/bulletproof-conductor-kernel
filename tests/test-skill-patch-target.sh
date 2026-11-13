#!/usr/bin/env bash
# test-skill-patch-target.sh — scripts/skill-promote-patch.sh only ever targets
# ~/.claude/skills/<slug>/SKILL.md.
#
# The script reads its target path from the patch's `---` header. It tried that
# path as written (absolute, or relative to the current directory) before it
# tried the skills directory, and it joined the header path under the skills
# directory without resolving `..`. A patch drafted by an agent could therefore
# name any file called SKILL.md that the operator can write (another plugin's
# skill, a project's skill, a draft still waiting in _proposed/), and APPROVE
# overwrote it. The target must now resolve, symlinks included, to
# <skills dir>/<slug>/SKILL.md.
#
# Each case runs the real script with HOME pointed at a scratch directory and
# the decision supplied as CANCEL (the only value the script accepts without a
# terminal), so nothing is ever applied. A refused target is exit 1 before the
# decision step; an accepted target reaches "Operator did not approve".
#
# Exit 0 = all pass, 1 = any failure.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PATCHER="$ROOT/scripts/skill-promote-patch.sh"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); echo "PASS: $1"; }
bad() { FAIL=$((FAIL + 1)); echo "FAIL: $1"; }

TMP="$(mktemp -d)"
cleanup() { [ -n "${TMP:-}" ] && [ -d "$TMP" ] && find "$TMP" -depth -delete 2>/dev/null; }
trap cleanup EXIT

# write_skill <path> <description>
write_skill() {
  mkdir -p "$(dirname "$1")"
  printf -- '---\nname: fx-skill\ndescription: %s\n---\n\n# Fixture Skill\n\n## 1. When To Use\n\nUse this when the fixture needs exercising.\n\n## 2. Context\n\nReads one input file.\n\n## 3. Process\n\n### Step 1: Read\n\nRead the file.\n\n## 4. Output Format\n\nA short plain-text summary.\n\n## 5. Guardrails\n\n- Never write outside the working directory.\n\n## 6. Standalone Mode\n\nWorks without any external service.\n' "$2" > "$1"
}

# setup <case>: a scratch HOME with one installed skill (fx-skill), plus files
# named SKILL.md in places a patch must not reach. Sets D (case dir) and SKILLS.
setup() {
  D="$TMP/$1"; SKILLS="$D/home/.claude/skills"
  mkdir -p "$SKILLS/_patches" "$D/fixture"
  write_skill "$D/fixture/baseline.md" "Baseline description before the patch."
  write_skill "$D/fixture/patched.md"  "Description after the patch."
  for f in "$SKILLS/fx-skill/SKILL.md" "$D/outside/victim/SKILL.md" \
           "$D/home/.claude/elsewhere/victim/SKILL.md" "$SKILLS/_proposed/draft/SKILL.md"; do
    mkdir -p "$(dirname "$f")"; cp "$D/fixture/baseline.md" "$f"
  done
  ln -s "$D/outside/victim" "$SKILLS/linked"
}

# run <header path>: build a patch whose `---`/`+++` header names <header path>,
# run the patcher on it from the case directory. Sets OUT and RC.
run() {
  diff -u --label "$1" --label "$1" "$D/fixture/baseline.md" "$D/fixture/patched.md" \
    > "$SKILLS/_patches/fx-1.patch"
  OUT="$(cd "$D" && HOME="$D/home" CONDUCTOR_STATE_PATH="$D/conductor-state.json" \
    SKILL_PATCH_NONINTERACTIVE_DECISION=CANCEL \
    bash "$PATCHER" "$SKILLS/_patches/fx-1.patch" </dev/null 2>&1)"
  RC=$?
}

# refused <label>: exit 1, no target was accepted, the decision step was not reached.
refused() {
  local why=""
  [ "$RC" -eq 1 ] || why+="exit=$RC (want 1); "
  if grep -q 'Target skill:' <<<"$OUT"; then why+="accepted: $(grep 'Target skill:' <<<"$OUT" | head -1); "; fi
  if grep -q 'Operator did not approve' <<<"$OUT"; then why+="the decision step was reached; "; fi
  [ -z "$why" ] && ok "$1" || bad "$1 — $why"
}

# accepted <label> <expected target path>
accepted() {
  local why=""
  [ "$RC" -eq 0 ] || why+="exit=$RC (want 0); "
  grep -qF "Target skill: $2 " <<<"$OUT" || why+="target is not $2: $(grep 'Target skill:' <<<"$OUT" | head -1); "
  grep -q 'Operator did not approve' <<<"$OUT" || why+="the decision step was not reached; "
  [ -z "$why" ] && ok "$1" || bad "$1 — $why"
}

setup abs
run "$D/outside/victim/SKILL.md"
refused "absolute header path outside the skills directory is refused"

setup cwd
run "a/outside/victim/SKILL.md"
refused "header path that exists relative to the current directory, outside the skills directory, is refused"

setup dotdot
run "a/../elsewhere/victim/SKILL.md"
refused "header path that climbs out of the skills directory with .. is refused"

setup symlink
run "a/linked/SKILL.md"
refused "skill directory that is a symlink to a directory outside the skills directory is refused"

setup nested
run "a/_proposed/draft/SKILL.md"
refused "header path below <slug>/ depth (_proposed/draft/SKILL.md, an unapproved draft) is refused"

setup slug
run "a/fx-skill/SKILL.md"
accepted "control: a/<slug>/SKILL.md resolves to the installed skill" "$SKILLS/fx-skill/SKILL.md"

setup abs-inside
run "$SKILLS/fx-skill/SKILL.md"
accepted "control: an absolute header path to <skills dir>/<slug>/SKILL.md is accepted" "$SKILLS/fx-skill/SKILL.md"

setup other-prefix
run "a/some/checkout/skills/fx-skill/SKILL.md"
accepted "control: a longer header path still maps to the installed skill by its slug" "$SKILLS/fx-skill/SKILL.md"

echo "test-skill-patch-target: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
