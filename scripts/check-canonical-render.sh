#!/usr/bin/env bash
# scripts/check-canonical-render.sh — NC-17 GUARD.
#
# Asserts that no unescaped `$<digits>` sequence exists anywhere in the canonical
# dispatcher block, in its source, in its mirrors, or in any consumer that
# embeds it.
#
# WHY THIS INSTRUMENT EXISTS — the sixth inertness mode
# -----------------------------------------------------
# `commands/conduct.md` is rendered with zero-indexed positional substitution
# over the whitespace-split argument string. ANY literal `$<digits>` in the file
# body — including inside <!-- BEGIN_CANONICAL --> — is replaced by the Nth
# argument word BEFORE the orchestrator ever reads it.
#
# Measured, live: lib/dispatcher-core.md:83-85 read `$15.00` / `$75.00`,
# `$3.00` / `$15.00`, `$0.80` / `$4.00`. As rendered into the orchestrator's
# context with one session's arguments the same table read
# `opus CISO.00/$75.00`, `sonnet —.00/CISO.00`, `haiku resume.80/MAJOR.00` —
# `$0`->word 1, `$3`->word 4, `$4`->word 5, `$15`->word 16, `$75` exceeding argc
# and surviving literally. That table is the input to token-budget accounting,
# so every by-model and by-phase figure derived from it was wrong.
#
# Every OTHER gate-contract instrument compares files AT REST — ci-dispatcher-diff.sh
# (content diff + sync_hash), check-gate-contract.sh, check-copies.sh, byte
# identity. All of them see two clean, identical files and report green. The
# artifact is correct and the thing the orchestrator actually reads is not.
#
# ASSERTION, NOT ESCAPING. Escaping fixes today's three lines and silently
# regresses the next time someone writes a dollar amount. An assertion is
# self-extending and cannot regress without turning red. (CISO's stated
# preference in the NC-17 record.) The fix of record is `USD 15.00`, not
# `\$15.00`: the rendered output has to read correctly to a human too.
#
# CONTRACT OF RECORD
# ------------------
# 1. EVERY path is resolved through scripts/copies-manifest.json (NC-22).
#    `dirname $0` is used ONCE, and only to locate that manifest — never to
#    locate the canonical source, because a byte-identical copy of this script
#    planted in a dev root would then exit 1 on its own guard.
#      - canonical source ..... .canonical_source{root,path} -> .roots[root]
#      - mirrors .............. .canonical_source.mirrored_to[] -> .roots[root]
#      - consumers ............ ITERATED from .canonical_consumers
#
# 2. AN EMPTY CONSUMER SET IS A FAILURE (NC-23). Each with its own named exit
#    message:
#      - .canonical_consumers ABSENT  -> exit 1, "declares no canonical_consumers"
#      - .canonical_consumers EMPTY   -> exit 1, same class
#      - a consumer root that does not resolve, or a file that is missing
#                                     -> exit 1. NEVER a skip. A skip here is
#                                        the same self-certification wearing a
#                                        different exit code.
#    This is not hypothetical: revision 3.1 specified "scan every consumer named
#    in copies-manifest.json" while the manifest HAD NO SUCH KEY. A checker built
#    exactly to that spec iterates an empty set, finds nothing, exits 0 — so A8
#    Step 6 passes whether or not Step 5 ran, and A11 clause 5 asserts the
#    success of a loop that never executed. The clause certified itself.
#
# 3. THE SCRIPT PRINTS THE COUNT AND EVERY FILE IT WILL SCAN, BEFORE SCANNING.
#    A green run that scanned 5 files (1 source + 1 mirror + 3 consumers) is
#    evidence. A green run that prints nothing is not.
#
# 4. MARKER MATCHING IS ANCHORED AT LINE START, ALWAYS (NC-30). The extractor
#    takes the FIRST anchored BEGIN and the FIRST anchored END after it. "Last
#    match" is specifically forbidden. Two traps require this and one rule
#    defeats both:
#      - trap 1 (file-specific): clue.md:11 mentions the begin marker in prose
#        BEFORE the real marker at :17.
#      - trap 2 (universal): lib/dispatcher-core.md:5 names BOTH marker tokens
#        in prose and that line is part of the canonical BODY, so every consumer
#        carries both tokens inside its own block, by construction, forever.
#        Measured: conduct.md loose=2/anchored=1; clue.md loose=3/anchored=1. A
#        last-match extractor starts the block SIX LINES LATE and would scan a
#        block that excludes its own opening lines — reporting green on a file
#        it never fully read. Case 10 of tests/test-canonical-render.sh is what
#        makes this falsifiable rather than asserted.
#
# 5. SCOPE PER FILE:
#      - canonical source and its mirrors ... scanned IN FULL
#      - consumers .......................... only the extracted canonical block
#        Out-of-block prose in a consumer is that domain's own business.
#
# WHAT COUNTS AS A HIT
#   A `$` immediately followed by a decimal digit, where the `$` is not itself
#   immediately preceded by a backslash.
#     $15.00      HIT      positional: becomes argument word 16
#     $0          HIT      positional: becomes argument word 1
#     $1000000    HIT      survives TODAY only because argc is small — luck
#     `$15.00`    HIT      a code span is NOT an escape; substitution happens
#                          over raw bytes, long before Markdown is parsed
#     \$15.00     no hit   backslash-escaped
#     $VAR ${VAR} no hit   only $<digits> is positional
#
# Usage:  check-canonical-render.sh [--manifest <path>]
#
# Exit codes:
#   0 — every scanned file is free of unescaped $<digits>, and the consumer set
#       was non-empty and fully iterated.
#   1 — at least one hit, or a manifest/resolution failure, or an empty or
#       absent consumer set.
#   2 — usage error.

set -uo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
MANIFEST="$SCRIPT_DIR/copies-manifest.json"

while [ $# -gt 0 ]; do
  case "$1" in
    --manifest) MANIFEST="${2:?--manifest requires a path}"; shift 2 ;;
    -h|--help)  sed -n '2,100p' "$0"; exit 0 ;;
    *) echo "check-canonical-render.sh: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

# The ONLY two marker expressions in this script. Both anchor at line start.
# Contract rule 4 — see the header. Do not add a second, looser match.
BEGIN_RE='^<!-- BEGIN_CANONICAL'
END_RE='^<!-- END_CANONICAL'

HITS=0
FAILURES=0
SCANNED=0

fail() { echo "FAIL: $*"; FAILURES=$((FAILURES + 1)); }
die()  { echo "FAIL: $*"; exit 1; }

command -v jq >/dev/null 2>&1 || die "jq is required to read the manifest and is not on PATH"
[ -f "$MANIFEST" ] || die "copies-manifest.json not found at $MANIFEST"

resolve_root() {
  local key="$1" dir
  dir="$(jq -r --arg k "$key" '.roots[$k] // empty' "$MANIFEST")"
  [ -n "$dir" ] || return 1
  # The committed manifest writes roots as ~/...; jq does not expand them.
  # shellcheck disable=SC2088
  case "$dir" in "~"/*) dir="$HOME/${dir#\~/}" ;; esac
  [ -d "$dir" ] || return 1
  printf '%s\n' "$dir"
}

# Extract the canonical block body: FIRST anchored BEGIN, FIRST anchored END
# after it. Never the last match. Emits "<lineno-in-source>\t<text>" so hits can
# be reported at their TRUE line number in the consumer file, not at an offset
# into the extract.
extract_block_numbered() {
  awk -v b="$BEGIN_RE" -v e="$END_RE" '
    !inb && $0 ~ b { inb = 1; next }
    inb  && $0 ~ e { exit }
    inb            { printf "%d\t%s\n", NR, $0 }
  ' "$1"
}

# Whole file, same numbered form, for sources and mirrors.
number_whole_file() {
  awk '{ printf "%d\t%s\n", NR, $0 }' "$1"
}

# Read "<lineno>\t<text>" on stdin, report every unescaped $<digits>.
# Character-walk, because POSIX ERE has no lookbehind and "not preceded by a
# backslash" is exactly a lookbehind.
scan_numbered() {
  local label="$1"
  awk -v label="$label" '
    {
      tab = index($0, "\t")
      lineno = substr($0, 1, tab - 1)
      text   = substr($0, tab + 1)
      n = length(text)
      for (i = 1; i <= n; i++) {
        if (substr(text, i, 1) != "$") continue
        if (i >= n) continue
        nxt = substr(text, i + 1, 1)
        if (nxt < "0" || nxt > "9") continue
        if (i > 1 && substr(text, i - 1, 1) == "\\") continue   # escaped
        # the offending text: the $ and the digit run that follows it
        j = i + 1
        while (j <= n && substr(text, j, 1) >= "0" && substr(text, j, 1) <= "9") j++
        printf "  HIT  %s:%s: %s\n", label, lineno, text
        printf "       offending sequence: %s\n", substr(text, i, j - i)
        hits++
        break   # one report per line is enough to fail it
      }
    }
    END { print "HITCOUNT " hits + 0 }
  '
}

# scan_file <label> <numbered-stream-producer> <file>
scan_file() {
  local label="$1" mode="$2" file="$3" out hc
  if [ "$mode" = "block" ]; then
    out="$(extract_block_numbered "$file" | scan_numbered "$label")"
  else
    out="$(number_whole_file "$file" | scan_numbered "$label")"
  fi
  hc="$(printf '%s\n' "$out" | awk '/^HITCOUNT /{print $2}')"
  printf '%s\n' "$out" | grep -v '^HITCOUNT ' || true
  HITS=$((HITS + hc))
  SCANNED=$((SCANNED + 1))
  if [ "$hc" -eq 0 ]; then
    echo "  OK   $label ($mode): no unescaped \$<digits>"
  else
    fail "$label ($mode): $hc line(s) carry an unescaped \$<digits> sequence"
  fi
}

# ---------------------------------------------------------------------------
# Resolve everything FIRST, print the plan, then scan. Contract rule 3.
# ---------------------------------------------------------------------------
SRC_ROOT_KEY="$(jq -r '.canonical_source.root // empty' "$MANIFEST")"
SRC_PATH="$(jq -r '.canonical_source.path // empty' "$MANIFEST")"
[ -n "$SRC_ROOT_KEY" ] || die "manifest has no .canonical_source.root"
[ -n "$SRC_PATH" ]     || die "manifest has no .canonical_source.path"

SRC_ROOT_DIR="$(resolve_root "$SRC_ROOT_KEY")" \
  || die "canonical_source root '$SRC_ROOT_KEY' does not resolve to an existing directory via .roots"
KERNEL_CORE="$SRC_ROOT_DIR/$SRC_PATH"
[ -f "$KERNEL_CORE" ] || die "canonical source not found at $KERNEL_CORE (root '$SRC_ROOT_KEY')"

# NC-23: the consumer set must exist and be non-empty BEFORE anything is scanned.
if [ "$(jq -r 'has("canonical_consumers")' "$MANIFEST")" != "true" ]; then
  die "copies-manifest.json declares no canonical_consumers (key absent) — refusing to pass on a zero-iteration loop (NC-23)"
fi
CONSUMER_COUNT="$(jq -r '.canonical_consumers | length' "$MANIFEST")"
if [ "$CONSUMER_COUNT" -eq 0 ]; then
  die "copies-manifest.json declares no canonical_consumers (key present but empty) — refusing to pass on a zero-iteration loop (NC-23)"
fi

MIRROR_COUNT="$(jq -r '(.canonical_source.mirrored_to // []) | length' "$MANIFEST")"
PLANNED=$((1 + MIRROR_COUNT + CONSUMER_COUNT))

echo "manifest         : $MANIFEST"
echo "canonical source : $KERNEL_CORE  (root $SRC_ROOT_KEY)"
echo "mirrors declared : $MIRROR_COUNT"
echo "consumers declared: $CONSUMER_COUNT"
echo
echo "files to scan    : $PLANNED"
echo "  [source] $KERNEL_CORE  (whole file)"
if [ "$MIRROR_COUNT" -gt 0 ]; then
  while IFS= read -r mroot; do
    [ -n "$mroot" ] || continue
    mdir="$(resolve_root "$mroot" 2>/dev/null)" || { echo "  [mirror:$mroot] <UNRESOLVED ROOT>"; continue; }
    echo "  [mirror:$mroot] $mdir/$SRC_PATH  (whole file)"
  done < <(jq -r '(.canonical_source.mirrored_to // [])[]' "$MANIFEST")
fi
while IFS=$'\t' read -r croot cpath; do
  [ -n "$croot" ] || continue
  cdir="$(resolve_root "$croot" 2>/dev/null)" || { echo "  [consumer:$croot] <UNRESOLVED ROOT> $cpath"; continue; }
  echo "  [consumer:$croot] $cdir/$cpath  (canonical block only)"
done < <(jq -r '.canonical_consumers[] | [.root, .path] | @tsv' "$MANIFEST")
echo

# ---------------------------------------------------------------------------
# Scan: source
# ---------------------------------------------------------------------------
echo "--- canonical source ---"
scan_file "$KERNEL_CORE" whole "$KERNEL_CORE"
echo

# ---------------------------------------------------------------------------
# Scan: mirrors
# ---------------------------------------------------------------------------
if [ "$MIRROR_COUNT" -gt 0 ]; then
  echo "--- mirrors ---"
  while IFS= read -r mroot; do
    [ -n "$mroot" ] || continue
    if ! mdir="$(resolve_root "$mroot")"; then
      fail "mirror root '$mroot' does not resolve to an existing directory via .roots"
      continue
    fi
    mfile="$mdir/$SRC_PATH"
    if [ ! -f "$mfile" ]; then
      fail "mirror $mroot: canonical source absent at $mfile"
      continue
    fi
    scan_file "$mfile" whole "$mfile"
  done < <(jq -r '(.canonical_source.mirrored_to // [])[]' "$MANIFEST")
  echo
fi

# ---------------------------------------------------------------------------
# Scan: consumers — ITERATED from the manifest, never hardcoded
# ---------------------------------------------------------------------------
echo "--- consumers ---"
CONSUMERS_CHECKED=0
while IFS=$'\t' read -r croot cpath; do
  [ -n "$croot" ] || continue
  CONSUMERS_CHECKED=$((CONSUMERS_CHECKED + 1))
  if ! cdir="$(resolve_root "$croot")"; then
    fail "consumer root '$croot' does not resolve to an existing directory via .roots (NEVER a skip — NC-23)"
    continue
  fi
  cfile="$cdir/$cpath"
  if [ ! -f "$cfile" ]; then
    fail "$croot: consumer file absent at $cfile (NEVER a skip — NC-23)"
    continue
  fi
  if ! grep -qE "$BEGIN_RE" "$cfile"; then
    fail "$croot: $cfile has no line-anchored canonical BEGIN marker — nothing to scan"
    continue
  fi
  if ! grep -qE "$END_RE" "$cfile"; then
    fail "$croot: $cfile has no line-anchored canonical END marker — block is unbounded"
    continue
  fi
  blk_lines="$(extract_block_numbered "$cfile" | wc -l | tr -d ' ')"
  if [ "$blk_lines" -eq 0 ]; then
    fail "$croot: $cfile canonical block is empty — nothing was scanned"
    continue
  fi
  echo "  block: $cfile  ($blk_lines lines, anchored extraction)"
  scan_file "$cfile" block "$cfile"
done < <(jq -r '.canonical_consumers[] | [.root, .path] | @tsv' "$MANIFEST")
echo

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
echo "consumers checked: $CONSUMERS_CHECKED of $CONSUMER_COUNT declared"
if [ "$CONSUMERS_CHECKED" -ne "$CONSUMER_COUNT" ]; then
  fail "consumer iteration was partial — $CONSUMERS_CHECKED of $CONSUMER_COUNT (NC-23)"
fi
echo "files scanned    : $SCANNED of $PLANNED planned"
echo "HITS: $HITS"
echo "FAILURES: $FAILURES"

if [ "$FAILURES" -ne 0 ] || [ "$HITS" -ne 0 ]; then
  exit 1
fi
echo "OK: no unescaped \$<digits> in the canonical source, $MIRROR_COUNT mirror(s) or $CONSUMER_COUNT consumer block(s)."
exit 0
