#!/usr/bin/env bash
# tests/test-canonical-render.sh — the suite for scripts/check-canonical-render.sh.
#
# Created by A8 (plan revision 3.10), declared in scripts/copies-manifest.json
# under identical_everywhere with roots ["kernel","bp_kernel"] in the SAME COMMIT
# that creates this file (NC-27: a declared-but-absent path is EXIT=1 for
# check-copies.sh and there is no skip that rescues it).
#
# WHAT THE SCRIPT UNDER TEST IS FOR — NC-17
# -----------------------------------------
# `commands/conduct.md` is rendered with zero-indexed positional substitution over
# the whitespace-split argument string. Any literal `$<digits>` in the file body —
# INCLUDING inside <!-- BEGIN_CANONICAL --> — is replaced by the Nth argument word
# before the orchestrator ever reads it. Measured: `$15.00` / `$75.00` in
# lib/dispatcher-core.md:83-85 rendered as `opus CISO.00/$75.00` in a live session.
#
# Every other gate-contract instrument compares FILES AT REST and sees two clean,
# identical files. This is the sixth inertness mode: the artifact is correct and
# the thing the orchestrator actually reads is not.
#
# THE TEN CASES (A8 Step 1; 7 original + NC-23's two + NC-30's one)
# -----------------------------------------------------------------
#   1  block with no `$` at all ....................................... exit 0
#   2  block containing `$15.00` ..................... exit 1, naming file:line
#   3  block containing `$0` ......................................... exit 1
#   4  block containing `\$15.00` (backslash-escaped) ................ exit 0
#   5  block containing `$15.00` inside a CODE SPAN .................. exit 1
#         a code span is not an escape — substitution happens before Markdown
#         is ever parsed, so backticks buy nothing
#   6  block containing `$VAR` and `${VAR}` (non-digit) .............. exit 0
#         only `$<digits>` is positional
#   7  `$1000000`, far beyond any plausible argc ..................... exit 1
#         surviving TODAY is luck, not safety
#   8  manifest with `"canonical_consumers": []` ..................... exit 1
#         NC-23: an empty consumer set is a FAILURE, never a trivial pass
#   9  manifest with the `canonical_consumers` key ABSENT ............ exit 1
#         NC-23: same class, different shape
#  10  consumer whose block BODY carries both marker tokens in prose,
#      with a clean body and a `$15.00` in the 6 lines a LAST-MATCH
#      extractor would drop ......................................... exit 1
#         NC-30. This is the case that makes the checker's own extraction
#         falsifiable rather than asserted. An anchored extractor bounds the
#         block at the real markers, sees the `$15.00` and fails. A loose or
#         last-match extractor starts 6 lines late, never sees it, and REPORTS
#         GREEN ON A DEFECTIVE FILE.
#
# Cases 8 and 9 exist because revision 3.1 told the builder to scan "every
# consumer named in copies-manifest.json" while the manifest had no such key. A
# checker built exactly to that spec iterates an EMPTY set, finds nothing, exits
# 0 — so A8 Step 6 passes whether or not Step 5 ran and A11 clause 5 certifies
# itself. These two cases are what make that impossible.
#
# Usage:  test-canonical-render.sh [path-to-check-canonical-render.sh]
#         Default: ../scripts/check-canonical-render.sh relative to this file.
#         The argument exists so the suite can be run BEFORE the checker exists
#         (A8 Step 2) as well as against the implementation. A missing script is
#         reported and the cases still run — it is not a fatal abort, because
#         "every case that expects exit 1 fails" is itself the Step 2 evidence.
#
# Exit: 0 if every case's observed exit code equals its expected exit code AND
#       every declared output assertion holds.

set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SUT="${1:-$(cd "$HERE/.." && pwd)/scripts/check-canonical-render.sh}"

if [ ! -f "$SUT" ]; then
  echo "NOTE: script under test does not exist yet: $SUT"
  echo "      Running the suite anyway — every case expecting exit 1 will fail."
  echo
fi

WORK="$(mktemp -d)"
trap 'rm -rf "$WORK"' EXIT

PASS=0
FAIL=0
RESULTS=""

echo "script under test: $SUT"
echo "fixture workspace: $WORK"
echo

# --- fixture builders -------------------------------------------------------

# write_core <outfile> <body-file-or-dash>
# The canonical source fixture. It carries the universal TRAP 2 line: it names
# BOTH marker tokens in prose, inside the body, exactly as
# lib/dispatcher-core.md:5 does — so every consumer built from it inherits both
# tokens inside its own block, by construction.
write_core() {
  cat > "$1" <<'CORE'
# Fixture Dispatcher Core

**Canonical source for the fixture domain.**

This line mirrors lib/dispatcher-core.md:5 — it names the `<!-- BEGIN_CANONICAL ... -->` and `<!-- END_CANONICAL -->` markers in prose, INSIDE the canonical body, so every consumer inherits both marker tokens inside its own block. TRAP 2.

## Cost rates

| Model  | Input     | Output    |
|--------|-----------|-----------|
| opus   | USD 15.00 | USD 75.00 |
| sonnet | USD 3.00  | USD 15.00 |
| haiku  | USD 0.80  | USD 4.00  |

*End of fixture core.*
CORE
}

# write_consumer <outfile> <block-body-file>
# Wraps a body between line-anchored markers, with prose above and below the
# block that MUST NOT be scanned as part of it.
write_consumer() {
  local out="$1" body="$2"
  {
    echo '---'
    echo 'name: fixture-consumer'
    echo '---'
    echo
    echo '# Fixture Consumer'
    echo
    echo 'Out-of-block prose. This line carries $99.99 and MUST NOT be reported —'
    echo 'only the canonical block is in scope for this checker.'
    echo
    echo '<!-- BEGIN_CANONICAL source="lib/dispatcher-core.md" -->'
    echo
    cat "$body"
    echo
    echo '<!-- END_CANONICAL -->'
    echo
    echo 'Out-of-block tail prose, also carrying $88.88, also out of scope.'
  } > "$out"
}

# write_manifest <outfile> <kernel-root> <consumer-root> <consumer-path> <consumers-mode>
#   consumers-mode: normal | empty | absent
write_manifest() {
  local out="$1" kroot="$2" croot="$3" cpath="$4" mode="${5:-normal}"
  case "$mode" in
    normal)
      cat > "$out" <<MANIFEST
{
  "roots": { "kernel": "$kroot", "dev": "$croot" },
  "canonical_source": { "root": "kernel", "path": "lib/dispatcher-core.md", "mirrored_to": [] },
  "canonical_consumers": [ { "root": "dev", "path": "$cpath" } ]
}
MANIFEST
      ;;
    empty)
      cat > "$out" <<MANIFEST
{
  "roots": { "kernel": "$kroot", "dev": "$croot" },
  "canonical_source": { "root": "kernel", "path": "lib/dispatcher-core.md", "mirrored_to": [] },
  "canonical_consumers": []
}
MANIFEST
      ;;
    absent)
      cat > "$out" <<MANIFEST
{
  "roots": { "kernel": "$kroot", "dev": "$croot" },
  "canonical_source": { "root": "kernel", "path": "lib/dispatcher-core.md", "mirrored_to": [] }
}
MANIFEST
      ;;
  esac
}

# build_case <number>
build_case() {
  mkdir -p "$WORK/case$1/kernel/lib" "$WORK/case$1/dev/commands"
}

# run_case <number> <expected-exit> <description> [expected-output-ERE]
run_case() {
  local n="$1" expected="$2" desc="$3" want="${4:-}"
  local out rc ok=1 why=""
  out="$(HOME="${CASE_HOME:-$HOME}" bash "$SUT" --manifest "$WORK/case$n/manifest.json" 2>&1)"
  rc=$?
  if [ "$rc" -ne "$expected" ]; then ok=0; why="exit=$rc (expected $expected)"; fi
  if [ -n "$want" ] && ! printf '%s\n' "$out" | grep -qE "$want"; then
    ok=0; why="${why}${why:+; }output did not match /$want/"
  fi
  if [ "$ok" -eq 1 ]; then
    PASS=$((PASS + 1))
    RESULTS="${RESULTS}PASS  case $n  exit=$rc (expected $expected)  $desc"$'\n'
  else
    FAIL=$((FAIL + 1))
    RESULTS="${RESULTS}FAIL  case $n  $why  $desc"$'\n'
    echo "--- case $n output ---"
    printf '%s\n' "$out" | sed 's/^/    /'
    echo "--- end case $n ---"
  fi
}

# --- case 1: block with no `$` at all --------------------------------------
build_case 1
write_core "$WORK/case1/kernel/lib/dispatcher-core.md"
write_consumer "$WORK/case1/dev/commands/x.md" "$WORK/case1/kernel/lib/dispatcher-core.md"
write_manifest "$WORK/case1/manifest.json" "$WORK/case1/kernel" "$WORK/case1/dev" "commands/x.md"
run_case 1 0 "block with no \$ at all"

# --- case 2: block containing `$15.00` -------------------------------------
build_case 2
write_core "$WORK/case2/kernel/lib/dispatcher-core.md"
sed 's/| opus   | USD 15.00 | USD 75.00 |/| opus   | $15.00 | $75.00 |/' \
  "$WORK/case2/kernel/lib/dispatcher-core.md" > "$WORK/case2/body.md"
write_consumer "$WORK/case2/dev/commands/x.md" "$WORK/case2/body.md"
write_manifest "$WORK/case2/manifest.json" "$WORK/case2/kernel" "$WORK/case2/dev" "commands/x.md"
# The assertion is not only "exit 1" — the report must name the file AND the line.
run_case 2 1 "block containing \$15.00" 'commands/x\.md:[0-9]+:'

# --- case 3: block containing `$0` -----------------------------------------
build_case 3
write_core "$WORK/case3/kernel/lib/dispatcher-core.md"
{ cat "$WORK/case3/kernel/lib/dispatcher-core.md"; echo; echo 'A bare positional: $0 — the script-name slot.'; } \
  > "$WORK/case3/body.md"
write_consumer "$WORK/case3/dev/commands/x.md" "$WORK/case3/body.md"
write_manifest "$WORK/case3/manifest.json" "$WORK/case3/kernel" "$WORK/case3/dev" "commands/x.md"
run_case 3 1 "block containing \$0"

# --- case 4: block containing `\$15.00` (escaped) --------------------------
build_case 4
write_core "$WORK/case4/kernel/lib/dispatcher-core.md"
{ cat "$WORK/case4/kernel/lib/dispatcher-core.md"; echo; echo 'A backslash-escaped amount: \$15.00 — safe.'; } \
  > "$WORK/case4/body.md"
write_consumer "$WORK/case4/dev/commands/x.md" "$WORK/case4/body.md"
write_manifest "$WORK/case4/manifest.json" "$WORK/case4/kernel" "$WORK/case4/dev" "commands/x.md"
run_case 4 0 "block containing \\\$15.00 (backslash-escaped)"

# --- case 5: `$15.00` inside a CODE SPAN -----------------------------------
# A code span is NOT an escape. Positional substitution happens over the raw
# bytes long before any Markdown parser runs, so backticks protect nothing.
build_case 5
write_core "$WORK/case5/kernel/lib/dispatcher-core.md"
{ cat "$WORK/case5/kernel/lib/dispatcher-core.md"; echo; echo 'Inside a code span: `$15.00` — still substituted.'; } \
  > "$WORK/case5/body.md"
write_consumer "$WORK/case5/dev/commands/x.md" "$WORK/case5/body.md"
write_manifest "$WORK/case5/manifest.json" "$WORK/case5/kernel" "$WORK/case5/dev" "commands/x.md"
run_case 5 1 "\$15.00 inside a code span (a code span is not an escape)"

# --- case 6: `$VAR` / `${VAR}` (non-digit) ---------------------------------
build_case 6
write_core "$WORK/case6/kernel/lib/dispatcher-core.md"
{ cat "$WORK/case6/kernel/lib/dispatcher-core.md"; echo; echo 'Shell variables: $VAR and ${VAR} and $_x — not positional, not reported.'; } \
  > "$WORK/case6/body.md"
write_consumer "$WORK/case6/dev/commands/x.md" "$WORK/case6/body.md"
write_manifest "$WORK/case6/manifest.json" "$WORK/case6/kernel" "$WORK/case6/dev" "commands/x.md"
run_case 6 0 "\$VAR / \${VAR} — only \$<digits> is positional"

# --- case 7: `$1000000` — beyond any plausible argc ------------------------
# Surviving today is luck, not safety: argc is argument-dependent and the next
# invocation with more words consumes it.
build_case 7
write_core "$WORK/case7/kernel/lib/dispatcher-core.md"
{ cat "$WORK/case7/kernel/lib/dispatcher-core.md"; echo; echo 'A very high index: $1000000 — survives today, by luck.'; } \
  > "$WORK/case7/body.md"
write_consumer "$WORK/case7/dev/commands/x.md" "$WORK/case7/body.md"
write_manifest "$WORK/case7/manifest.json" "$WORK/case7/kernel" "$WORK/case7/dev" "commands/x.md"
run_case 7 1 "\$1000000 — high index is luck, not safety"

# --- case 8: `"canonical_consumers": []` -> MUST FAIL (NC-23) --------------
# Everything else about this fixture is clean: the source has no $<digits> and
# the consumer file on disk is byte-identical to case 1's. The ONLY reason to
# exit 1 is the empty consumer set. A checker that iterates an empty loop and
# reports green passes case 1 and fails here.
build_case 8
write_core "$WORK/case8/kernel/lib/dispatcher-core.md"
write_consumer "$WORK/case8/dev/commands/x.md" "$WORK/case8/kernel/lib/dispatcher-core.md"
write_manifest "$WORK/case8/manifest.json" "$WORK/case8/kernel" "$WORK/case8/dev" "commands/x.md" empty
run_case 8 1 "empty canonical_consumers is a FAILURE, not a trivial pass (NC-23)" 'no canonical_consumers'

# --- case 9: `canonical_consumers` key ABSENT -> MUST FAIL (NC-23) ---------
build_case 9
write_core "$WORK/case9/kernel/lib/dispatcher-core.md"
write_consumer "$WORK/case9/dev/commands/x.md" "$WORK/case9/kernel/lib/dispatcher-core.md"
write_manifest "$WORK/case9/manifest.json" "$WORK/case9/kernel" "$WORK/case9/dev" "commands/x.md" absent
run_case 9 1 "absent canonical_consumers key is a FAILURE (NC-23)" 'no canonical_consumers'

# --- case 10: the anchored-extraction fixture (NC-30) ----------------------
# The block body is clean EXCEPT for one `$15.00` placed in the first six lines
# of the block — the exact lines a LAST-MATCH BEGIN extractor drops, because the
# body's own prose names the BEGIN_CANONICAL token six lines in.
#
# anchored extractor  -> block starts at the real marker -> sees $15.00 -> exit 1
# last-match extractor -> block starts 6 lines late      -> never sees it -> exit 0
#
# This case is the ONLY thing standing between a correctly-anchored checker and
# one that merely claims to be.
build_case 10
write_core "$WORK/case10/kernel/lib/dispatcher-core.md"
cat > "$WORK/case10/body.md" <<'BODY10'
# Fixture Dispatcher Core (anchored-extraction trap)

| Model  | Input     | Output    |
|--------|-----------|-----------|
| opus   | $15.00    | USD 75.00 |

This line names the `<!-- BEGIN_CANONICAL ... -->` token in prose, six lines into the body — a LAST-MATCH extractor restarts the block here and never sees the line above.

The rest of the body is entirely clean: USD 3.00, USD 0.80, no positional
sequences at all, and it also names `<!-- END_CANONICAL -->` in prose.

*End of fixture core.*
BODY10
write_consumer "$WORK/case10/dev/commands/x.md" "$WORK/case10/body.md"
write_manifest "$WORK/case10/manifest.json" "$WORK/case10/kernel" "$WORK/case10/dev" "commands/x.md"
run_case 10 1 "hit in the 6 lines a last-match extractor drops (NC-30)" 'commands/x\.md:[0-9]+:'

# --- case 11: manifest roots written as ~/... (the committed manifest's form) --
# jq returns "~/..." verbatim; a resolve_root that tests that literal path with
# [ -d ] reports that every root "did not resolve" on every run.
build_case 11
write_core "$WORK/case11/kernel/lib/dispatcher-core.md"
write_consumer "$WORK/case11/dev/commands/x.md" "$WORK/case11/kernel/lib/dispatcher-core.md"
# shellcheck disable=SC2088
write_manifest "$WORK/case11/manifest.json" "~/kernel" "~/dev" "commands/x.md"
CASE_HOME="$WORK/case11" run_case 11 0 "manifest roots written as ~/... resolve against \$HOME"

# --- summary ----------------------------------------------------------------
echo
printf '%s' "$RESULTS"
echo
echo "cases: $((PASS + FAIL))  passed: $PASS  failed: $FAIL"
if [ "$FAIL" -eq 0 ]; then
  echo "ALL PASS"
  exit 0
fi
exit 1
