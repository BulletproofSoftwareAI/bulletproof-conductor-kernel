#!/usr/bin/env bash
# scripts/ci-dispatcher-diff.sh — DRIFT DETECTOR for the canonical dispatcher block.
#
# Live implementation (A4, plan revision 3.9). Replaces the v0.1.0 STUB, whose
# header documented a contract the stub never ran and which was wrong in two
# ways: it matched only the colon form of sync_hash (so clue.md, which carries
# the attribute form only, produced an EMPTY declared hash and an unexplained
# "drift" — NC-14), and it resolved its canonical source through
# `dirname $0` (so a byte-identical copy planted in a dev root exits 1 on its
# own guard, because neither dev root ships the canonical source — NC-22).
#
# CONTRACT OF RECORD
# ------------------
# 1. EVERY path is resolved through scripts/copies-manifest.json (NC-22).
#    `dirname $0` is used ONCE, and only to locate that manifest.
#      - canonical source ....... .canonical_source{root,path}  -> .roots[root]
#      - mirrors ................ .canonical_source.mirrored_to[] -> .roots[root]
#      - consumers .............. ITERATED from .canonical_consumers (NC-18/NC-23)
#    An absent/empty .canonical_consumers, or a root that does not resolve, is
#    exit 1 with a named reason — NEVER a silent zero-iteration pass.
#
# 2. MARKER MATCHING IS ANCHORED AT LINE START, ALWAYS (NC-30). The extractor
#    takes the FIRST anchored BEGIN and the FIRST anchored END after it.
#    "Last match" is specifically forbidden. Two traps require this, and one
#    rule defeats both:
#      - trap 1 (file-specific): clue.md:11 mentions the BEGIN marker in prose
#        BEFORE the real marker at :17.
#      - trap 2 (universal): lib/dispatcher-core.md:5 names BOTH markers in
#        prose and that line is part of the canonical BODY, so every consumer
#        carries both marker tokens inside its own block, by construction.
#        Measured: conduct.md loose=2/anchored=1; clue.md loose=3/anchored=1.
#        A last-match BEGIN extractor truncates 6 lines off the front.
#
# 3. sync_hash MATCHING COVERS BOTH SYNTAXES AND EVERY OCCURRENCE (NC-14):
#      - colon form ..... ^[[:space:]]*sync_hash:[[:space:]]*<64 hex>
#      - attribute form . sync_hash="<64 hex>"
#    All occurrences within one file must AGREE; disagreement is exit 1 with
#    both values named. ZERO occurrences is exit 1 ("no declared hash"), never
#    exit 0. The colon form is anchored and requires 64 hex characters for a
#    third reason measured in A4: the LAST LINE OF THE CANONICAL BODY mentions
#    `sync_hash:` in prose, so every consumer inherits that mention too — in
#    clue.md it is the ONLY line matching an unanchored `sync_hash:` grep.
#
# 4. BLOCK BOUNDARY RULE: exactly one leading blank line immediately after the
#    BEGIN marker and exactly one trailing blank line immediately before the
#    END marker are stripped, and NOTHING else. This is positional and bounded
#    to one line at each end — it is not `diff -B` and not a blank-line amnesty;
#    a blank-line hunk anywhere else in the body is still drift.
#
# 5. Every consumer is reported. The script does NOT early-exit on the first
#    failure: a run that prints fewer consumer names than the manifest declares
#    is itself a defect (NC-23), so the count must be checkable in the output.
#
# Usage:  ci-dispatcher-diff.sh [--manifest <path>]
#
# Exit codes:
#   0 — every consumer's declared hash matches the canonical source's sha256
#       and every extracted block matches the canonical body under rule 4.
#   1 — drift, a manifest/resolution failure, or a missing prerequisite.
#   2 — usage error.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
MANIFEST="$SCRIPT_DIR/copies-manifest.json"

while [ $# -gt 0 ]; do
  case "$1" in
    --manifest) MANIFEST="${2:?--manifest requires a path}"; shift 2 ;;
    -h|--help)  sed -n '2,60p' "$0"; exit 0 ;;
    *) echo "ci-dispatcher-diff.sh: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

# The ONLY two marker expressions in this script. Both anchor at line start.
# Every marker match in every instrument must anchor this way (A4 Step 3).
BEGIN_RE='^<!-- BEGIN_CANONICAL'
END_RE='^<!-- END_CANONICAL'

FAILURES=0
CONSUMERS_CHECKED=0

fail() { echo "FAIL: $*"; FAILURES=$((FAILURES + 1)); }
die()  { echo "FAIL: $*"; exit 1; }

command -v jq >/dev/null 2>&1 || die "jq is required to read the manifest and is not on PATH"
[ -f "$MANIFEST" ] || die "copies-manifest.json not found at $MANIFEST"

sha256_of() {
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$1" | awk '{print $1}'
  else
    shasum -a 256 "$1" | awk '{print $1}'
  fi
}

# Resolve a manifest root key to an existing directory, or fail loudly.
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
# after it. Never the last match.
extract_block() {
  awk -v b="$BEGIN_RE" -v e="$END_RE" '
    !inb && $0 ~ b { inb = 1; next }
    inb  && $0 ~ e { exit }
    inb            { print }
  ' "$1"
}

# Boundary rule 4: strip exactly one leading and one trailing blank line.
strip_boundary_blanks() {
  awk '
    { line[NR] = $0 }
    END {
      first = 1; last = NR
      if (NR > 0 && line[first] ~ /^[[:space:]]*$/) first++
      if (last >= first && line[last] ~ /^[[:space:]]*$/) last--
      for (i = first; i <= last; i++) print line[i]
    }
  ' "$1"
}

# Every declared sync_hash in a file, both syntaxes, one per line.
declared_hashes() {
  local f="$1"
  { grep -oE '^[[:space:]]*sync_hash:[[:space:]]*[0-9a-fA-F]{64}' "$f" || true; } \
    | grep -oE '[0-9a-fA-F]{64}' || true
  { grep -oE 'sync_hash="[0-9a-fA-F]{64}"' "$f" || true; } \
    | grep -oE '[0-9a-fA-F]{64}' || true
}

# ---------------------------------------------------------------------------
# Canonical source
# ---------------------------------------------------------------------------
SRC_ROOT_KEY="$(jq -r '.canonical_source.root // empty' "$MANIFEST")"
SRC_PATH="$(jq -r '.canonical_source.path // empty' "$MANIFEST")"
[ -n "$SRC_ROOT_KEY" ] || die "manifest has no .canonical_source.root"
[ -n "$SRC_PATH" ]     || die "manifest has no .canonical_source.path"

SRC_ROOT_DIR="$(resolve_root "$SRC_ROOT_KEY")" \
  || die "canonical_source root '$SRC_ROOT_KEY' does not resolve to an existing directory via .roots"
KERNEL_CORE="$SRC_ROOT_DIR/$SRC_PATH"
[ -f "$KERNEL_CORE" ] || die "canonical source not found at $KERNEL_CORE (root '$SRC_ROOT_KEY')"

EXPECTED_HASH="$(sha256_of "$KERNEL_CORE")"
CANON_LINES="$(wc -l < "$KERNEL_CORE" | tr -d ' ')"

echo "canonical source : $KERNEL_CORE"
echo "  root           : $SRC_ROOT_KEY"
echo "  sha256         : $EXPECTED_HASH"
echo "  lines          : $CANON_LINES"
echo

# ---------------------------------------------------------------------------
# Mirrors of the canonical source
# ---------------------------------------------------------------------------
MIRROR_COUNT="$(jq -r '(.canonical_source.mirrored_to // []) | length' "$MANIFEST")"
echo "mirrors declared : $MIRROR_COUNT"
if [ "$MIRROR_COUNT" -gt 0 ]; then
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
    mhash="$(sha256_of "$mfile")"
    if [ "$mhash" = "$EXPECTED_HASH" ]; then
      echo "  MIRROR OK  $mroot  $mfile  sha256=$mhash"
    else
      fail "mirror $mroot is NOT identical to the canonical source"
      echo "       $mfile"
      echo "       mirror   sha256=$mhash"
      echo "       expected sha256=$EXPECTED_HASH"
      diff "$KERNEL_CORE" "$mfile" | sed 's/^/       /' || true
    fi
  done < <(jq -r '(.canonical_source.mirrored_to // [])[]' "$MANIFEST")
fi
echo

# ---------------------------------------------------------------------------
# Consumers — ITERATED from the manifest. Never hardcoded (NC-18/NC-23).
# ---------------------------------------------------------------------------
CONSUMER_COUNT="$(jq -r '(.canonical_consumers // []) | length' "$MANIFEST")"
if [ "$CONSUMER_COUNT" -eq 0 ]; then
  die "manifest declares no canonical consumers (.canonical_consumers absent or empty) — refusing to pass on a zero-iteration loop (NC-23)"
fi
echo "consumers declared: $CONSUMER_COUNT"
echo

TMPDIR_RUN="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_RUN"' EXIT

while IFS=$'\t' read -r croot cpath; do
  [ -n "$croot" ] || continue
  CONSUMERS_CHECKED=$((CONSUMERS_CHECKED + 1))
  echo "consumer $CONSUMERS_CHECKED/$CONSUMER_COUNT: root=$croot path=$cpath"

  if ! cdir="$(resolve_root "$croot")"; then
    fail "consumer root '$croot' does not resolve to an existing directory via .roots"
    echo
    continue
  fi
  cfile="$cdir/$cpath"
  echo "  file           : $cfile"
  if [ ! -f "$cfile" ]; then
    fail "$croot: consumer file absent at $cfile"
    echo
    continue
  fi

  # --- sync_hash, both syntaxes, every occurrence -------------------------
  all_hashes="$(declared_hashes "$cfile" | tr 'A-F' 'a-f')"
  if [ -z "$all_hashes" ]; then
    fail "$croot: no declared hash in $cfile (neither 'sync_hash:' nor 'sync_hash=\"…\"' form)"
    echo
    continue
  fi
  occ_count="$(printf '%s\n' "$all_hashes" | wc -l | tr -d ' ')"
  uniq_hashes="$(printf '%s\n' "$all_hashes" | sort -u)"
  uniq_count="$(printf '%s\n' "$uniq_hashes" | wc -l | tr -d ' ')"
  echo "  sync_hash occs : $occ_count (distinct: $uniq_count)"
  if [ "$uniq_count" -ne 1 ]; then
    fail "$croot: sync_hash occurrences DISAGREE within $cfile"
    printf '%s\n' "$uniq_hashes" | sed 's/^/       declared: /'
    echo
    continue
  fi
  declared="$(printf '%s\n' "$uniq_hashes" | head -1)"
  echo "  declared hash  : $declared"

  if [ "$declared" != "$EXPECTED_HASH" ]; then
    fail "DRIFT (hash) $croot: $cfile sync_hash=$declared expected=$EXPECTED_HASH"
  fi

  # --- block extraction and content diff ----------------------------------
  if ! grep -qE "$BEGIN_RE" "$cfile"; then
    fail "DRIFT (block) $croot: $cfile has no canonical block — no line-anchored BEGIN marker"
    echo
    continue
  fi
  if ! grep -qE "$END_RE" "$cfile"; then
    fail "DRIFT (block) $croot: $cfile has no line-anchored END marker"
    echo
    continue
  fi

  raw="$TMPDIR_RUN/raw.md"
  blk="$TMPDIR_RUN/blk.md"
  extract_block "$cfile" > "$raw"
  raw_lines="$(wc -l < "$raw" | tr -d ' ')"
  strip_boundary_blanks "$raw" > "$blk"
  blk_lines="$(wc -l < "$blk" | tr -d ' ')"
  echo "  extracted      : $raw_lines lines (raw) / $blk_lines lines (after boundary rule)"

  if [ "$raw_lines" -eq 0 ]; then
    fail "DRIFT (block) $croot: $cfile canonical block is empty"
    echo
    continue
  fi

  if diff -q "$KERNEL_CORE" "$blk" >/dev/null 2>&1; then
    echo "  block          : OK (identical to canonical body)"
  else
    fail "DRIFT (content) $croot: $cfile canonical block differs from $KERNEL_CORE"
    diff -u "$KERNEL_CORE" "$blk" | sed 's/^/       /' || true
  fi
  echo
done < <(jq -r '(.canonical_consumers // [])[] | [.root, .path] | @tsv' "$MANIFEST")

# ---------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------
echo "consumers checked: $CONSUMERS_CHECKED of $CONSUMER_COUNT declared"
if [ "$CONSUMERS_CHECKED" -ne "$CONSUMER_COUNT" ]; then
  fail "consumer iteration was partial — $CONSUMERS_CHECKED of $CONSUMER_COUNT (NC-23)"
fi
echo "FAILURES: $FAILURES"

[ "$FAILURES" -eq 0 ] || exit 1
echo "OK: canonical block is in sync across all $CONSUMER_COUNT consumers and $MIRROR_COUNT mirror(s)."
exit 0
