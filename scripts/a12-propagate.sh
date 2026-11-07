#!/usr/bin/env bash
# a12-propagate.sh — A12 Stage 1: repo -> repo propagation across the roots
# scripts/copies-manifest.json declares.
#
# WRITTEN IN A1, RUN BY A12. Creating it inside A12 would make A12 its own
# prerequisite; A1 writes both instruments and A12 run 1 propagates both. It is
# itself a declared `identical_everywhere` path, because a mirror carrying an
# older propagator would apply different variant-line rules — a propagation
# defect that propagation itself could not correct.
#
# Implements A12 Stage 1 Steps 1-2:
#
#  Step 1 — derive the path set from the manifest and the invoking task:
#    1. Candidate set = every identical_everywhere[].path and every
#       expected_variants[].path, EACH WITH ITS OWN roots LIST. They are not all
#       four roots: lib/dispatcher-core.md and scripts/ci-dispatcher-diff.sh are
#       scoped to ["kernel","bp_kernel"] (NC-22).
#    2. Intersect with the paths the invoking task actually edited (--files).
#       --paths may NARROW it further; --paths may NEVER widen it to an
#       undeclared path — an undeclared path is a manifest gap and is reported,
#       not propagated.
#    3. Undeclared-path guard: a --files token that is in NO manifest entry and
#       matches NO a12_never_propagates pattern is exit 1, naming it. Tokens
#       under commands/** and docs/** (and .gitignore) are EXEMPT, NOT
#       PROPAGATED, and RECORDED as `not propagated (a12_never_propagates)` —
#       exemption is not silence.
#    4. There is no fourth clause. A12 NEVER touches commands/*.md, in any root,
#       under any flag. Revision 3.2's --consumer-path exception is DELETED
#       (NC-28): a wholesale dev -> bp_dev copy of commands/conduct.md publishes
#       the operator's home directory to a public repo and destroys 95 lines of
#       deliberate product divergence.
#
#  Step 2 — propagate, respecting expected_variants. THIS IS NOT `cp`:
#    - identical_everywhere: copy the kernel's file to every other root in THAT
#      path's roots list.
#    - expected_variants with variant_lines: copy the body, then WRITE
#      expected_by_root[<destination root>] over every line matching `match`.
#      THE VALUE COMES FROM THE MANIFEST, NEVER FROM THE DESTINATION FILE
#      (NC-26). "Restore the destination's own line" is a read-modify-write
#      against the file being overwritten, which makes the loss permanent and
#      undetectable. A destination root absent from expected_by_root is exit 1,
#      never a fall-back to what is on disk.
#    - expected_variants with variant_pointer: copy with the pointed-at value
#      PRESERVED PER DESTINATION, since it is the declared variant.
#    - NEVER propagate into excluded_roots.
#
# `Files:` token grammar (NC-36 / D17): `<root>/<repo-relative-path>`, separated
# by `·`, `,` or whitespace, one token per file, no line ranges, no prose. An
# UNQUALIFIED token is repo-relative in root `kernel` — the fallback that makes
# the guard total.
#
# Usage:
#   a12-propagate.sh --stage 1 [--task A<n>] [--files <csv>] [--paths <csv>]
#
# Exit codes: 0 = propagation complete (or nothing to do, stated explicitly).
#             1 = undeclared path, manifest gap, or a write that could not be
#                 performed to the manifest's rules.
#             2 = usage error.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFEST="$SCRIPT_DIR/copies-manifest.json"
STAGE=1
TASK=""
FILES_CSV=""
PATHS_CSV=""
DRY_RUN=0

while [ $# -gt 0 ]; do
  case "$1" in
    --stage)    STAGE="${2:?--stage requires a value}";      shift 2 ;;
    --task)     TASK="${2:?--task requires a value}";        shift 2 ;;
    --files)    FILES_CSV="${2:?--files requires a value}";  shift 2 ;;
    --paths)    PATHS_CSV="${2:?--paths requires a value}";  shift 2 ;;
    --manifest) MANIFEST="${2:?--manifest requires a path}"; shift 2 ;;
    --dry-run)  DRY_RUN=1; shift ;;
    -h|--help)  sed -n '2,60p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "a12-propagate.sh: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

if [ "$STAGE" != "1" ]; then
  echo "a12-propagate.sh: --stage $STAGE is not this tool's job." >&2
  echo "  A12 Stage 2 is repo -> registry installPath. Per A12 Stage 2 Step 6 it must" >&2
  echo "  be performed THROUGH THE PLUGIN INSTALL PATH so that installed_plugins.json's" >&2
  echo "  gitCommitSha pin actually moves; a direct copy is explicitly struck (critic F3)" >&2
  echo "  because it leaves the pin stale while cmp reports green. This script performs" >&2
  echo "  Stage 1 only." >&2
  exit 2
fi

command -v jq >/dev/null 2>&1 || { echo "a12-propagate.sh: jq is required" >&2; exit 2; }
[ -f "$MANIFEST" ] || { echo "a12-propagate.sh: manifest not found: $MANIFEST" >&2; exit 2; }

if [ -z "$FILES_CSV" ] && [ -z "$PATHS_CSV" ]; then
  echo "a12-propagate.sh: refusing to run with neither --files nor --paths." >&2
  echo "  Stage 1 Step 1 derives its path set by INTERSECTION with the invoking task." >&2
  echo "  Propagating the whole manifest unasked is a blind mass copy, which A1 Step 4b" >&2
  echo "  forbids outright ('Never blind-overwrite')." >&2
  exit 2
fi

mq() { jq -r "$@" "$MANIFEST"; }
expand_tilde() { case "$1" in "~"/*) printf '%s\n' "$HOME/${1#\~/}" ;; *) printf '%s\n' "$1" ;; esac; }

MARKER="$(mq '.roots_required_marker')"
mapfile -t ROOT_NAMES < <(mq '.roots | keys_unsorted[]')
declare -A ROOT_PATH=()
for r in "${ROOT_NAMES[@]}"; do
  ROOT_PATH["$r"]="$(expand_tilde "$(mq --arg r "$r" '.roots[$r]')")"
done

SRC_ROOT="kernel"
[ -n "${ROOT_PATH[$SRC_ROOT]:-}" ] || { echo "a12-propagate.sh: manifest declares no 'kernel' root" >&2; exit 1; }

echo "A12 STAGE 1 — repo → repo"
echo "manifest: $MANIFEST"
echo "task:     ${TASK:-<unstated>}"
echo "source:   $SRC_ROOT=${ROOT_PATH[$SRC_ROOT]}"
echo

# --- Excluded roots (Step 2, last bullet) -----------------------------------
# Keys may be ~/-relative, like .roots; expand them the same way so the guard compares like with like.
mapfile -t EXCLUDED < <(mq '.excluded_roots | keys[]' | while IFS= read -r _e; do expand_tilde "$_e"; done)
is_excluded() {
  local p="$1" e
  for e in "${EXCLUDED[@]}"; do
    case "$e" in
      *'/**') [ "${p#"${e%/**}"/}" != "$p" ] && return 0 ;;
      *)      [ "$p" = "$e" ] && return 0 ;;
    esac
  done
  return 1
}

# --- Declared path set, each with its own roots list (Step 1 clause 1) -------
declare -A DECLARED_ROOTS=()   # rel -> csv of roots
declare -A DECLARED_KIND=()    # rel -> identical | variant_lines | variant_pointer
declare -A DECLARED_IDX=()     # rel -> index within its array

IE_N="$(mq '.identical_everywhere | length')"
for ((i = 0; i < IE_N; i++)); do
  rel="$(mq --argjson i "$i" '.identical_everywhere[$i].path')"
  DECLARED_ROOTS["$rel"]="$(mq --argjson i "$i" '.identical_everywhere[$i].roots | join(",")')"
  DECLARED_KIND["$rel"]="identical"
  DECLARED_IDX["$rel"]="$i"
done
EV_N="$(mq '.expected_variants | length')"
for ((i = 0; i < EV_N; i++)); do
  rel="$(mq --argjson i "$i" '.expected_variants[$i].path')"
  DECLARED_ROOTS["$rel"]="$(mq --argjson i "$i" '.expected_variants[$i].roots | join(",")')"
  if [ "$(mq --argjson i "$i" '.expected_variants[$i] | has("variant_lines")')" = "true" ]; then
    DECLARED_KIND["$rel"]="variant_lines"
  else
    DECLARED_KIND["$rel"]="variant_pointer"
  fi
  DECLARED_IDX["$rel"]="$i"
done

# --- a12_never_propagates (Step 1 clause 3's declared exemption list) --------
mapfile -t NEVER < <(mq '.a12_never_propagates[]')
is_exempt() {
  local p="$1" pat
  for pat in "${NEVER[@]}"; do
    case "$pat" in
      *'/**') [ "${p#"${pat%/**}"/}" != "$p" ] && return 0 ;;
      *)      [ "$p" = "$pat" ] && return 0 ;;
    esac
  done
  return 1
}

# --- Tokenise --files per the Files: grammar --------------------------------
# Separators are `·`, `,` or whitespace. Prose and parentheticals are not tokens
# and are ignored by the guard. An unqualified token is repo-relative in kernel.
declare -A FROM_FILES=()
GUARD_FAIL=0
if [ -n "$FILES_CSV" ]; then
  echo "--- Step 1 clause 3: undeclared-path guard over the invoking task's Files: line"
  # `|| [ -n "$tok" ]` is load-bearing: the final token carries no trailing
  # newline, and a bare `read` would DROP IT SILENTLY — a propagation tool that
  # quietly ignores the last file it was given is the defect class this whole
  # plan exists to eliminate.
  while IFS= read -r tok || [ -n "$tok" ]; do
    [ -n "$tok" ] || continue
    case "$tok" in *'/'*) : ;; *) echo "  ignored (not a path token): $tok"; continue ;; esac
    # Strip a leading declared root name, else treat as kernel-relative.
    rel="$tok"; qualroot=""
    for r in "${ROOT_NAMES[@]}"; do
      if [ "${tok#"$r"/}" != "$tok" ]; then qualroot="$r"; rel="${tok#"$r"/}"; break; fi
    done
    [ -n "$qualroot" ] || qualroot="$SRC_ROOT"
    if is_exempt "$rel"; then
      echo "  $tok → $rel: not propagated (a12_never_propagates)"
      continue
    fi
    if [ -z "${DECLARED_ROOTS[$rel]:-}" ]; then
      echo "  UNDECLARED: $tok → '$rel' is in no manifest entry and matches no a12_never_propagates pattern" >&2
      GUARD_FAIL=1
      continue
    fi
    FROM_FILES["$rel"]=1
    echo "  $tok → $rel: declared, roots=[${DECLARED_ROOTS[$rel]}]"
  done < <(printf '%s' "$FILES_CSV" | tr '·,' '\n\n' | tr -s ' \t' '\n' | sed 's#^\./##')
  echo
fi

if [ "$GUARD_FAIL" = "1" ]; then
  echo "a12-propagate.sh: MANIFEST GAP — the invoking task edits a path no manifest entry declares." >&2
  echo "  The task that CREATES a path is the task that ADDS it to copies-manifest.json," >&2
  echo "  in the same commit, before its own A12 run (NC-27/NC-9). Fix the manifest." >&2
  exit 1
fi

# --- Build the selected set (Step 1 clause 2) -------------------------------
declare -a SELECTED=()
if [ -n "$PATHS_CSV" ]; then
  while IFS= read -r rel || [ -n "$rel" ]; do   # see the --files loop: never drop the last token
    [ -n "$rel" ] || continue
    if is_exempt "$rel"; then
      echo "  --paths $rel: not propagated (a12_never_propagates)"
      continue
    fi
    if [ -z "${DECLARED_ROOTS[$rel]:-}" ]; then
      echo "a12-propagate.sh: --paths names '$rel', which is in no manifest entry." >&2
      echo "  --paths may NARROW the derived set; it may NEVER widen it to an undeclared path." >&2
      exit 1
    fi
    if [ -n "$FILES_CSV" ] && [ -z "${FROM_FILES[$rel]:-}" ]; then
      echo "a12-propagate.sh: --paths names '$rel', which the invoking task's --files does not." >&2
      echo "  --paths is a narrowing of the task's edited set, not an addition to it." >&2
      exit 1
    fi
    SELECTED+=("$rel")
  done < <(printf '%s' "$PATHS_CSV" | tr '·,' '\n\n' | tr -s ' \t' '\n')
else
  for rel in "${!FROM_FILES[@]}"; do SELECTED+=("$rel"); done
fi

if [ "${#SELECTED[@]}" -eq 0 ]; then
  echo "NOTHING TO PROPAGATE: the intersection of the task's declared paths with the manifest is empty."
  echo "roots written: none"
  exit 0
fi
IFS=$'\n' SELECTED=($(printf '%s\n' "${SELECTED[@]}" | sort -u)); unset IFS

# --- Step 2: propagate ------------------------------------------------------
echo "--- Step 2: propagate (identical_everywhere by copy; expected_variants by rule)"
declare -A ROOTS_WRITTEN=()
WROTE=0

# copy_mode <content-file> <destination> <mode-reference-file>
#
# The mode reference is a SEPARATE argument on purpose. The variant_lines branch
# passes a mktemp file as the content, and mktemp files are 0600 — taking the
# mode from the content file silently stripped +x off hooks/scripts/post-state-write.sh
# in every destination root. A PostToolUse hook that is not executable is an
# enforcement-off condition, and `cmp` cannot see it, so nothing downstream
# would have reported it. Always take the mode from the ORIGINAL source.
copy_mode() {
  local src="$1" dst="$2" moderef="${3:-$1}"
  mkdir -p "$(dirname "$dst")"
  cat "$src" > "$dst"
  if [ -x "$moderef" ]; then chmod +x "$dst"; else chmod -x "$dst" 2>/dev/null || true; fi
}

for rel in "${SELECTED[@]}"; do
  kind="${DECLARED_KIND[$rel]}"
  idx="${DECLARED_IDX[$rel]}"
  src="${ROOT_PATH[$SRC_ROOT]}/$rel"
  echo "  $rel  [$kind]  roots=[${DECLARED_ROOTS[$rel]}]"
  if [ ! -f "$src" ]; then
    echo "a12-propagate.sh: source missing — $SRC_ROOT/$rel does not exist ($src)." >&2
    exit 1
  fi

  IFS=',' read -r -a prs <<< "${DECLARED_ROOTS[$rel]}"
  for r in "${prs[@]}"; do
    [ "$r" = "$SRC_ROOT" ] && continue
    droot="${ROOT_PATH[$r]:-}"
    if [ -z "$droot" ]; then
      echo "a12-propagate.sh: path '$rel' declares root '$r', which .roots does not define." >&2
      exit 1
    fi
    if is_excluded "$droot"; then
      echo "    $r: SKIPPED — excluded_roots"
      continue
    fi
    if [ ! -d "$droot" ] || [ ! -f "$droot/$MARKER" ]; then
      echo "a12-propagate.sh: destination root '$r' does not resolve to a directory containing $MARKER: $droot" >&2
      exit 1
    fi
    dst="$droot/$rel"

    case "$kind" in
      identical)
        if [ "$DRY_RUN" = "1" ]; then echo "    $r: would copy → $dst"; continue; fi
        copy_mode "$src" "$dst"
        echo "    $r: copied → $dst"
        ;;

      variant_lines)
        # Copy the body, then WRITE expected_by_root[<destination root>] over
        # every line matching `match`. The value comes from the MANIFEST.
        VL_N="$(mq --argjson i "$idx" '.expected_variants[$i].variant_lines | length')"
        tmp="$(mktemp)"; cat "$src" > "$tmp"
        for ((j = 0; j < VL_N; j++)); do
          m="$(mq --argjson i "$idx" --argjson j "$j" '.expected_variants[$i].variant_lines[$j].match')"
          exp="$(mq --argjson i "$idx" --argjson j "$j" --arg r "$r" \
                   '.expected_variants[$i].variant_lines[$j].expected_by_root[$r] // null')"
          if [ "$exp" = "null" ]; then
            rm -f "$tmp"
            echo "a12-propagate.sh: destination root '$r' is absent from expected_by_root for '$rel' match '$m'." >&2
            echo "  There is NO fall-back to whatever is on disk (NC-26). Declare it in the manifest." >&2
            exit 1
          fi
          # Rewrite in awk so the replacement text is data, never a sed script.
          awk -v pat="$m" -v repl="$exp" '{ if ($0 ~ pat) print repl; else print }' "$tmp" > "$tmp.new"
          mv "$tmp.new" "$tmp"
          echo "    $r: variant '$m' ← expected_by_root[$r]"
        done
        if [ "$DRY_RUN" = "1" ]; then echo "    $r: would write → $dst"; rm -f "$tmp"; continue; fi
        copy_mode "$tmp" "$dst" "$src"
        rm -f "$tmp"
        echo "    $r: written → $dst"
        ;;

      variant_pointer)
        ptr="$(mq --argjson i "$idx" '.expected_variants[$i].variant_pointer')"
        ptr_arr="$(printf '%s' "$ptr" | jq -R 'split("/") | map(select(length>0))')"
        if [ -f "$dst" ]; then
          keep="$(jq -c --argjson p "$ptr_arr" 'getpath($p)' "$dst")"
          origin="destination's own $ptr preserved"
        else
          # First propagation into this root: there is no destination value to
          # preserve, so the source's is used. Stated, not silent.
          keep="$(jq -c --argjson p "$ptr_arr" 'getpath($p)' "$src")"
          origin="no prior copy in $r — seeded from $SRC_ROOT/$ptr"
        fi
        if [ "$DRY_RUN" = "1" ]; then echo "    $r: would write → $dst ($origin)"; continue; fi
        mkdir -p "$(dirname "$dst")"
        jq --argjson p "$ptr_arr" --argjson keep "$keep" 'setpath($p; $keep)' "$src" > "$dst"
        echo "    $r: written → $dst ($origin)"
        ;;
    esac
    ROOTS_WRITTEN["$r"]=1
    WROTE=$((WROTE + 1))
  done
done

echo
echo "--- Step 4: record the roots, not just the files"
echo "task:           ${TASK:-<unstated>}"
echo "paths:          $(IFS=,; echo "${SELECTED[*]}")"
if [ "${#ROOTS_WRITTEN[@]}" -eq 0 ]; then
  echo "roots written:  none"
else
  echo "roots written:  $(printf '%s\n' "${!ROOTS_WRITTEN[@]}" | sort | paste -sd, -)"
fi
echo "files written:  $WROTE"
echo
echo "Now verify with A12 Stage 1 Step 3:  STRICT=1 bash scripts/check-copies.sh; echo \"EXIT=\$?\""
exit 0
