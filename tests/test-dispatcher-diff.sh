#!/usr/bin/env bash
# tests/test-dispatcher-diff.sh — the suite for scripts/ci-dispatcher-diff.sh.
#
# Created by A4 (plan revision 3.9), declared in scripts/copies-manifest.json
# under identical_everywhere with roots ["kernel","bp_kernel"] in the SAME
# COMMIT that creates this file (NC-27: a declared-but-absent path is EXIT=1
# for check-copies.sh and there is no skip that rescues it).
#
# WHY THE FIXTURES LOOK LIKE THIS — there are THREE traps, not one (NC-30 + A4):
#
#   TRAP 1 — file-specific, BEFORE the block.
#     clue.md:11 mentions BEGIN_CANONICAL in prose at :11, six lines before the
#     real marker at :17. An extractor taking the first UNANCHORED match starts
#     the block in the preamble. Reproduced by case 8.
#
#   TRAP 2 — universal, INSIDE the block.
#     lib/dispatcher-core.md:5 names BOTH markers in prose, and that line is
#     part of the canonical BODY — so every consumer carries both marker tokens
#     inside its own block, by construction, forever. Measured on the real tree
#     2026-09-14: conduct.md loose=2/anchored=1, clue.md loose=3/anchored=1. An
#     extractor taking the LAST unanchored BEGIN starts at :235 instead of :229
#     and silently truncates 6 lines off the front. Reproduced by EVERY fixture
#     here (the shared fixture core carries the line) and maximised by case 5.
#
#   TRAP 3 — universal, INSIDE the block, and it is about sync_hash not markers.
#     The LAST LINE of the canonical body mentions `sync_hash:` in prose, so
#     every consumer inherits it. Measured 2026-09-14: in clue.md that prose
#     line at :396 is the ONLY line an unanchored `grep 'sync_hash:'` matches —
#     clue.md declares its hash in the attribute form only. An unanchored
#     colon-form matcher therefore reads a prose sentence as the declared hash.
#     Reproduced by the shared fixture core's closing line, and exercised by
#     case 7 (attribute form only).
#
# A fixture that omits the traps passes while the real invocation fails. That
# was v1's error and it is the reason this file exists.
#
# Usage:  test-dispatcher-diff.sh [path-to-ci-dispatcher-diff.sh]
#         Default: ../scripts/ci-dispatcher-diff.sh relative to this file.
#         The argument exists so the suite can be run against the pre-A4 stub
#         (A4 Step 2) as well as against the implementation.
#
# Exit: 0 if every case's observed exit code equals its expected exit code.

set -uo pipefail

HERE="$(cd "$(dirname "$0")" && pwd)"
SUT="${1:-$(cd "$HERE/.." && pwd)/scripts/ci-dispatcher-diff.sh}"

if [ ! -f "$SUT" ]; then
  echo "FATAL: script under test not found: $SUT"
  exit 1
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

# The shared fixture core. Carries TRAP 2 (both marker tokens in prose, inside
# the body) and TRAP 3 (a prose `sync_hash:` mention, inside the body).
write_core() {
  cat > "$1" <<'CORE'
# Fixture Dispatcher Core

**Canonical source for the fixture domain.**

This line mirrors lib/dispatcher-core.md:5 — it names the `<!-- BEGIN_CANONICAL ... -->` and `<!-- END_CANONICAL -->` markers in prose, INSIDE the canonical body, so every consumer inherits both marker tokens inside its own block. TRAP 2.

## Section one

Body line A.
Body line B.
Body line C.

## Section two

Body line D.

---

*End of fixture core. CI hash gate enforces this file's sha256 against the `sync_hash:` field in every duplicating domain file. TRAP 3.*
CORE
}

# Case 5's core: the prose marker mentions are moved onto their own lines, the
# BEGIN one just after the top of the body and the END one just before the
# bottom, so that a last-match BEGIN extractor or a first-match-anywhere END
# extractor mis-bounds the block and the case fails.
write_core_trap5() {
  cat > "$1" <<'CORE5'
# Fixture Dispatcher Core (trap-2 maximal)

Opening line of the body.

The BEGIN_CANONICAL marker named here in prose sits AFTER the real marker, so a last-match extractor starts the block on the next line and truncates the front.

Body line A.
Body line B.
Body line C.

The END_CANONICAL marker named here in prose sits BEFORE the real marker, so a first-match-anywhere extractor ends the block here and truncates the tail.

Closing line of the body.

*End of fixture core. CI hash gate enforces this file's sha256 against the `sync_hash:` field in every duplicating domain file.*
CORE5
}

sha_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

# write_consumer <outfile> <core-file> <colon-hash|-> <attr-hash> <pad:yes|no> <preamble-trap:yes|no>
write_consumer() {
  local out="$1" core="$2" colon="$3" attr="$4" pad="$5" pretrap="$6"
  {
    echo '---'
    echo 'name: fixture-consumer'
    echo 'canonical:'
    echo '  source: lib/dispatcher-core.md'
    if [ "$colon" != "-" ]; then
      echo "  sync_hash:     $colon"
    fi
    echo '---'
    echo
    echo '# Fixture Consumer'
    echo
    if [ "$pretrap" = "yes" ]; then
      # TRAP 1: prose mention of the BEGIN_CANONICAL marker BEFORE the real
      # marker, exactly as clue.md:11 does six lines above clue.md:17.
      echo 'The orchestration semantics are duplicated verbatim from the kernel in the `BEGIN_CANONICAL` block below. Domain-specific prose lives OUTSIDE that block.'
      echo
    fi
    echo "<!-- BEGIN_CANONICAL source=\"lib/dispatcher-core.md\" sync_hash=\"$attr\" -->"
    [ "$pad" = "yes" ] && echo
    cat "$core"
    [ "$pad" = "yes" ] && echo
    echo '<!-- END_CANONICAL -->'
    echo
    echo 'Domain-specific tail prose, outside the block.'
  } > "$out"
}

# write_manifest <outfile> <kernel-root> <consumer-root> <consumer-path>
write_manifest() {
  cat > "$1" <<MANIFEST
{
  "roots": { "kernel": "$2", "dev": "$3" },
  "canonical_source": { "root": "kernel", "path": "lib/dispatcher-core.md", "mirrored_to": [] },
  "canonical_consumers": [ { "root": "dev", "path": "$4" } ]
}
MANIFEST
}

# run_case <number> <expected-exit> <description>  (fixture already built)
run_case() {
  local n="$1" expected="$2" desc="$3"
  local out rc
  out="$(HOME="${CASE_HOME:-$HOME}" bash "$SUT" --manifest "$WORK/case$n/manifest.json" 2>&1)"
  rc=$?
  if [ "$rc" -eq "$expected" ]; then
    PASS=$((PASS + 1))
    RESULTS="${RESULTS}PASS  case $n  exit=$rc (expected $expected)  $desc"$'\n'
  else
    FAIL=$((FAIL + 1))
    RESULTS="${RESULTS}FAIL  case $n  exit=$rc (expected $expected)  $desc"$'\n'
    echo "--- case $n output ---"
    echo "$out" | sed 's/^/    /'
    echo "--- end case $n ---"
  fi
}

# build_case <number> -> creates $WORK/caseN/{kernel,dev} and echoes nothing
build_case() {
  local n="$1"
  mkdir -p "$WORK/case$n/kernel/lib" "$WORK/case$n/dev/commands"
}

# --- case 1: matching sync_hash + identical block --------------------------
build_case 1
write_core "$WORK/case1/kernel/lib/dispatcher-core.md"
H1="$(sha_of "$WORK/case1/kernel/lib/dispatcher-core.md")"
write_consumer "$WORK/case1/dev/commands/x.md" "$WORK/case1/kernel/lib/dispatcher-core.md" "$H1" "$H1" no no
write_manifest "$WORK/case1/manifest.json" "$WORK/case1/kernel" "$WORK/case1/dev" "commands/x.md"
run_case 1 0 "matching sync_hash + identical block"

# --- case 2: wrong sync_hash ------------------------------------------------
build_case 2
write_core "$WORK/case2/kernel/lib/dispatcher-core.md"
H2="$(sha_of "$WORK/case2/kernel/lib/dispatcher-core.md")"
WRONG="$(printf '%064d' 0 | tr '0' 'a')"
write_consumer "$WORK/case2/dev/commands/x.md" "$WORK/case2/kernel/lib/dispatcher-core.md" "$WRONG" "$WRONG" no no
write_manifest "$WORK/case2/manifest.json" "$WORK/case2/kernel" "$WORK/case2/dev" "commands/x.md"
run_case 2 1 "wrong sync_hash"

# --- case 3: drifted block content -----------------------------------------
build_case 3
write_core "$WORK/case3/kernel/lib/dispatcher-core.md"
H3="$(sha_of "$WORK/case3/kernel/lib/dispatcher-core.md")"
cp "$WORK/case3/kernel/lib/dispatcher-core.md" "$WORK/case3/drifted-core.md"
sed 's/^Body line B\./Body line B. DRIFTED./' "$WORK/case3/kernel/lib/dispatcher-core.md" > "$WORK/case3/drifted-core.md"
write_consumer "$WORK/case3/dev/commands/x.md" "$WORK/case3/drifted-core.md" "$H3" "$H3" no no
write_manifest "$WORK/case3/manifest.json" "$WORK/case3/kernel" "$WORK/case3/dev" "commands/x.md"
run_case 3 1 "drifted block content (hash still declared correctly)"

# --- case 4: no block at all ------------------------------------------------
build_case 4
write_core "$WORK/case4/kernel/lib/dispatcher-core.md"
H4="$(sha_of "$WORK/case4/kernel/lib/dispatcher-core.md")"
{
  echo '---'
  echo 'name: fixture-consumer'
  echo "  sync_hash:     $H4"
  echo '---'
  echo
  echo '# Fixture Consumer with no canonical block at all'
  echo
  echo 'Just prose. No markers anywhere.'
} > "$WORK/case4/dev/commands/x.md"
write_manifest "$WORK/case4/manifest.json" "$WORK/case4/kernel" "$WORK/case4/dev" "commands/x.md"
run_case 4 1 "no block at all"

# --- case 5: block BODY contains BOTH marker tokens in prose (trap 2, max) --
build_case 5
write_core_trap5 "$WORK/case5/kernel/lib/dispatcher-core.md"
H5="$(sha_of "$WORK/case5/kernel/lib/dispatcher-core.md")"
write_consumer "$WORK/case5/dev/commands/x.md" "$WORK/case5/kernel/lib/dispatcher-core.md" "$H5" "$H5" no no
write_manifest "$WORK/case5/manifest.json" "$WORK/case5/kernel" "$WORK/case5/dev" "commands/x.md"
run_case 5 0 "both marker tokens in prose INSIDE the body (trap 2 maximal)"

# --- case 6: two sync_hash occurrences that disagree ------------------------
build_case 6
write_core "$WORK/case6/kernel/lib/dispatcher-core.md"
H6="$(sha_of "$WORK/case6/kernel/lib/dispatcher-core.md")"
OTHER="$(printf '%064d' 0 | tr '0' 'b')"
write_consumer "$WORK/case6/dev/commands/x.md" "$WORK/case6/kernel/lib/dispatcher-core.md" "$H6" "$OTHER" no no
write_manifest "$WORK/case6/manifest.json" "$WORK/case6/kernel" "$WORK/case6/dev" "commands/x.md"
run_case 6 1 "two sync_hash occurrences in one file that disagree"

# --- case 7: attribute-form sync_hash only (clue.md's actual shape) ---------
build_case 7
write_core "$WORK/case7/kernel/lib/dispatcher-core.md"
H7="$(sha_of "$WORK/case7/kernel/lib/dispatcher-core.md")"
write_consumer "$WORK/case7/dev/commands/x.md" "$WORK/case7/kernel/lib/dispatcher-core.md" "-" "$H7" no no
write_manifest "$WORK/case7/manifest.json" "$WORK/case7/kernel" "$WORK/case7/dev" "commands/x.md"
run_case 7 0 "attribute-form sync_hash only (trap 3 live: body prose mentions sync_hash:)"

# --- case 8: prose BEGIN_CANONICAL mention before the real marker (trap 1) --
build_case 8
write_core "$WORK/case8/kernel/lib/dispatcher-core.md"
H8="$(sha_of "$WORK/case8/kernel/lib/dispatcher-core.md")"
write_consumer "$WORK/case8/dev/commands/x.md" "$WORK/case8/kernel/lib/dispatcher-core.md" "$H8" "$H8" no yes
write_manifest "$WORK/case8/manifest.json" "$WORK/case8/kernel" "$WORK/case8/dev" "commands/x.md"
run_case 8 0 "prose marker mention BEFORE the real marker (trap 1)"

# --- case 9: block differing only by a leading and a trailing blank line ----
build_case 9
write_core "$WORK/case9/kernel/lib/dispatcher-core.md"
H9="$(sha_of "$WORK/case9/kernel/lib/dispatcher-core.md")"
write_consumer "$WORK/case9/dev/commands/x.md" "$WORK/case9/kernel/lib/dispatcher-core.md" "$H9" "$H9" yes no
write_manifest "$WORK/case9/manifest.json" "$WORK/case9/kernel" "$WORK/case9/dev" "commands/x.md"
run_case 9 0 "block differing only by one leading and one trailing blank line"

# --- case 10: a blank line in the MIDDLE of the block (A5 Step 3) -----------
# Case 9 proves the boundary rule STRIPS the two boundary blanks. Case 10 is
# what proves the rule is BOUNDED rather than a blank-line amnesty: the fixture
# carries the same leading and trailing blanks as case 9 AND one extra blank
# line inside the body. The boundary blanks must still be stripped, the middle
# one must NOT be, and the run must therefore exit 1 on a content diff.
# A `diff -B` comparison — explicitly rejected in A5 Step 2 — passes this case,
# so case 10 fails the moment anyone substitutes one for the other.
build_case 10
write_core "$WORK/case10/kernel/lib/dispatcher-core.md"
H10="$(sha_of "$WORK/case10/kernel/lib/dispatcher-core.md")"
awk '{ print } /^Body line B\.$/ { print "" }' \
  "$WORK/case10/kernel/lib/dispatcher-core.md" > "$WORK/case10/midblank-core.md"
write_consumer "$WORK/case10/dev/commands/x.md" "$WORK/case10/midblank-core.md" "$H10" "$H10" yes no
write_manifest "$WORK/case10/manifest.json" "$WORK/case10/kernel" "$WORK/case10/dev" "commands/x.md"
run_case 10 1 "blank line in the MIDDLE of the block (boundary rule is bounded, not diff -B)"

# --- case 11: manifest roots written as ~/... (the committed manifest's form) --
# jq returns "~/..." verbatim; a resolve_root that tests that literal path with
# [ -d ] reports that every root "did not resolve" on every run.
build_case 11
write_core "$WORK/case11/kernel/lib/dispatcher-core.md"
H11="$(sha_of "$WORK/case11/kernel/lib/dispatcher-core.md")"
write_consumer "$WORK/case11/dev/commands/x.md" "$WORK/case11/kernel/lib/dispatcher-core.md" "$H11" "$H11" no no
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
