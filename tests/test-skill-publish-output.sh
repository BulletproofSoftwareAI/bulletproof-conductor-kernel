#!/usr/bin/env bash
# test-skill-publish-output.sh — skill-publish.sh must not delete a directory it did not write.
#
# THE HOLE. `skill-publish.sh <slug> --output DIR` removed DIR recursively before
# writing the bundle, whatever DIR was: `--output "$HOME"` or a project root
# deleted that tree.
#
# THE FIX UNDER TEST. DIR is refused (exit 1, nothing removed) when it is `/`, the
# home directory, an ancestor of the home or skill directory, a symlink, a
# non-directory, or a non-empty directory with no manifest.json written by this
# script. An empty or new directory, and a previous bundle, still work.
#
# Every case runs the real script with HOME pointed at a scratch directory. The
# dangerous cases (`/`, the home directory) are safe to run: the fixture skill
# FAILS nothing, so the script would reach the delete step if the check were
# missing — which is why HOME is a scratch directory and `/` is only ever passed
# to a script whose check runs before any file is touched; a canary file proves
# the scratch tree survived.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PUBLISH="$ROOT/scripts/skill-publish.sh"
tmp="$(mktemp -d)"
trap 'find "$tmp" -depth -delete 2>/dev/null' EXIT

PASS=0; FAIL=0
ok()  { PASS=$((PASS + 1)); echo "PASS: $1"; }
bad() { FAIL=$((FAIL + 1)); echo "FAIL: $1 — $2"; }

H="$tmp/home"
SK="$H/.claude/skills/fx-skill"
mkdir -p "$SK"
cat > "$SK/SKILL.md" <<'MD'
---
name: fx-skill
description: Fixture skill used to exercise the publish script's output directory checks.
license: Apache-2.0
metadata:
  version: "1.0.0"
---

# Fixture Skill

## When To Use

Use this when the fixture needs exercising.
MD
echo canary > "$H/canary.txt"
echo canary > "$SK/canary.txt"

run() {  # run <output-dir>  -> sets OUT, RC
  OUT="$(HOME="$H" bash "$PUBLISH" fx-skill --output "$1" 2>&1)"; RC=$?
}

intact() { [ -f "$H/canary.txt" ] && [ -f "$SK/canary.txt" ] && [ -f "$SK/SKILL.md" ]; }

# refused <label> <output-dir> [<file that must still exist>]
refused() {
  run "$2"
  local why=""
  [ "$RC" -eq 1 ] || why+="exit=$RC (want 1); "
  printf '%s' "$OUT" | grep -q '^ERROR: output' || why+="no output-directory error; "
  intact || why+="scratch home or skill damaged; "
  if [ -n "${3:-}" ] && [ ! -e "$3" ]; then why+="$3 was removed; "; fi
  if [ -z "$why" ]; then ok "$1"; else bad "$1" "$why$(printf '%s' "$OUT" | tail -2 | tr '\n' ' ')"; fi
}

# Does the fixture reach the bundle step at all? If the validator rejected it,
# the refusals below would prove nothing.
run "$tmp/fresh"
if [ "$RC" -eq 0 ] && [ -f "$tmp/fresh/manifest.json" ]; then
  ok "a new output directory gets a bundle"
else
  bad "a new output directory gets a bundle" "exit=$RC $(printf '%s' "$OUT" | tail -3 | tr '\n' ' ')"
fi

refused "the filesystem root is refused" "/"
refused "the home directory is refused" "$H"
refused "an ancestor of the home directory is refused" "$tmp"
refused "the skills directory (ancestor of the skill) is refused" "$H/.claude/skills"
refused "the skill directory itself is refused" "$SK"

mkdir -p "$tmp/project/src"; echo keep > "$tmp/project/src/main.py"
refused "a non-empty directory this script did not write is refused" "$tmp/project" "$tmp/project/src/main.py"

mkdir -p "$tmp/forged"; echo keep > "$tmp/forged/data.txt"
echo '{"generator": "something-else@1.0.0"}' > "$tmp/forged/manifest.json"
refused "a manifest.json from another generator does not unlock deletion" "$tmp/forged" "$tmp/forged/data.txt"

mkdir -p "$tmp/real-target"; echo keep > "$tmp/real-target/data.txt"
ln -s "$tmp/real-target" "$tmp/link"
refused "a symlink is refused" "$tmp/link" "$tmp/real-target/data.txt"

echo file > "$tmp/plainfile"
refused "an existing regular file is refused" "$tmp/plainfile" "$tmp/plainfile"

mkdir -p "$tmp/empty"
run "$tmp/empty"
if [ "$RC" -eq 0 ] && [ -f "$tmp/empty/manifest.json" ]; then ok "an existing empty directory gets a bundle"
else bad "an existing empty directory gets a bundle" "exit=$RC"; fi

echo stale > "$tmp/fresh/stale.txt"
run "$tmp/fresh"
if [ "$RC" -eq 0 ] && [ -f "$tmp/fresh/manifest.json" ] && [ ! -e "$tmp/fresh/stale.txt" ]; then
  ok "a previous bundle is replaced (stale file gone)"
else
  bad "a previous bundle is replaced (stale file gone)" "exit=$RC"
fi

OUT="$(HOME="$H" bash "$PUBLISH" fx-skill 2>&1)"; RC=$?
if [ "$RC" -eq 0 ] && [ -f "$SK/.publish/manifest.json" ] && intact; then ok "the default output (<skill>/.publish) still works"
else bad "the default output (<skill>/.publish) still works" "exit=$RC $(printf '%s' "$OUT" | tail -2 | tr '\n' ' ')"; fi

echo
echo "cases: $((PASS + FAIL))  passed: $PASS  failed: $FAIL"
[ "$FAIL" -eq 0 ] && { echo "ALL PASS"; exit 0; }
exit 1
