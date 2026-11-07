#!/usr/bin/env bash
# check-copies.sh — assert that every path scripts/copies-manifest.json declares
# is in the state the manifest declares it to be in, across every root in that
# path's own `roots` list, AND across the copies that actually EXECUTE.
#
# This file MUST be byte-identical in conductor-dev/scripts/,
# bulletproof-conductor-kernel/scripts/ and bulletproof-conductor-dev/scripts/.
# It is a declared `identical_everywhere` path in the manifest it reads.
#
# Clauses (A1 Step 2 of the SDF conductor integration plan, revision 3.5):
#   1. STRICT defaults to 1 (NC-11). STRICT=0 is the opt-out and prints a
#      ::warning:: naming every skip. An unreachable declared root under the
#      default is a FAILURE, never a tolerated skip.
#   2. RESOLVED: <name>=<abspath> [present|MISSING] is printed for every declared
#      root and every enumerated executing copy, on EVERY run, BEFORE any
#      comparison (CISO C4).
#   3. identical_everywhere: cmp -s against the `kernel` root. Mismatch -> fail,
#      printing diff | head -40.
#   4. expected_variants with variant_lines (NC-12, sharpened to per-root
#      equality by NC-26 / critic D12): compare with the matching lines REMOVED
#      FROM BOTH SIDES, and separately assert that EACH removed line in root R is
#      byte-equal to expected_by_root[R] — that root's OWN declared value, not
#      membership in a set. A line equal to ANOTHER root's legitimate value is a
#      FAILURE. A root in the path's `roots` list but absent from
#      expected_by_root is a MANIFEST GAP -> exit 1, never an unchecked line.
#   5. expected_variants with variant_pointer (this manifest's self-declaration):
#      compare `jq -S 'delpaths([<pointer>])'`; then assert the pointed-at object
#      has exactly the declared key set and each value is a directory containing
#      roots_required_marker.
#   6. Executing copies (NC-6) — resolved FROM THE INSTALL REGISTRY, never
#      globbed. For each executing_plugins entry, take the single active
#      installPath for that registry_key and compare every declared path PRESENT
#      under it against the mapped repo root. A stale ACTIVE copy is a FAILURE.
#      A registry_key absent from the registry is informational, not a failure.
#      Archived version pins under cache/ and the ~/.claude/plugins/local/
#      symlinks are deliberately NOT compared — see the manifest's
#      $comment_install_registry.
#   7. FILE MODE (A1 D20): for every identical_everywhere and expected_variants
#      path, the EXECUTABLE BIT is compared against the `kernel` root's copy as
#      a BOOLEAN — not a full stat mode, because umask and filesystem
#      differences make the low bits noise while only the exec bit is
#      semantically load-bearing. A mismatch is a FAILURE. Clauses 3-5 compare
#      CONTENT only; when the A1 Step 8 propagator stripped +x off
#      hooks/scripts/post-state-write.sh in every destination root, `cmp`
#      reported 48 PASS / 0 FAIL while a PostToolUse hook sat non-executable —
#      enforcement off, under a green gate. This clause runs beside the content
#      comparison it complements, under the same guards.
#
# Options:
#   --root <name>    Narrow to one declared root's PRESENCE AND SHAPE. This is a
#                    narrowing, not a STRICT relaxation: it suppresses no
#                    failure, and STRICT=1 still holds. Per the plan it is
#                    available at A1 Step 5 ONLY; every other invocation in the
#                    plan is unscoped.
#   --manifest <path>  Read a different manifest. Used by A1 Step 6's negative
#                    tests to run against staged scratch roots. It is a CLI
#                    argument, not an ambient environment variable, so NC-8's
#                    prohibition on environment-dependent resolution is intact.
#
# Exit codes: 0 = every declared assertion made and passed.
#             1 = any mismatch, any manifest gap, or (under STRICT=1) any skip.

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
MANIFEST="$SCRIPT_DIR/copies-manifest.json"
STRICT="${STRICT:-1}"
SCOPE_ROOT=""

while [ $# -gt 0 ]; do
  case "$1" in
    --root)     SCOPE_ROOT="${2:?--root requires a root name}"; shift 2 ;;
    --manifest) MANIFEST="${2:?--manifest requires a path}";    shift 2 ;;
    -h|--help)  sed -n '2,50p' "${BASH_SOURCE[0]}"; exit 0 ;;
    *) echo "check-copies.sh: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

command -v jq >/dev/null 2>&1 || { echo "check-copies.sh: jq is required" >&2; exit 2; }
[ -f "$MANIFEST" ] || { echo "check-copies.sh: manifest not found: $MANIFEST" >&2; exit 2; }
jq -e . "$MANIFEST" >/dev/null 2>&1 || { echo "check-copies.sh: manifest is not valid JSON: $MANIFEST" >&2; exit 2; }

FAIL=0
SKIP_N=0
SKIP_LIST=""
fail() { echo "FAIL: $*" >&2; FAIL=1; }
pass() { echo "PASS: $*"; }
note() { echo "NOTE: $*"; }
skip() {
  SKIP_N=$((SKIP_N + 1))
  SKIP_LIST="${SKIP_LIST}${*}"$'\n'
  if [ "$STRICT" = "1" ]; then
    fail "$*  (STRICT=1: a skip is a failure)"
  else
    echo "SKIP: $*  (no assertion made)"
  fi
}

mq() { jq -r "$@" "$MANIFEST"; }

expand_tilde() { case "$1" in "~"/*) printf '%s\n' "$HOME/${1#\~/}" ;; *) printf '%s\n' "$1" ;; esac; }

MARKER="$(mq '.roots_required_marker')"
mapfile -t ROOT_NAMES < <(mq '.roots | keys_unsorted[]')

if [ -n "$SCOPE_ROOT" ]; then
  found=0
  for r in "${ROOT_NAMES[@]}"; do [ "$r" = "$SCOPE_ROOT" ] && found=1; done
  [ "$found" = "1" ] || { echo "check-copies.sh: --root '$SCOPE_ROOT' is not a declared root" >&2; exit 2; }
fi

echo "MANIFEST: $MANIFEST  (contract_version $(mq '.contract_version'), updated $(mq '.updated'))"
echo "STRICT=$STRICT${SCOPE_ROOT:+  SCOPE=--root $SCOPE_ROOT}"
echo

# ---------------------------------------------------------------------------
# Clause 2 — resolution report, printed on EVERY run, BEFORE any comparison.
# ---------------------------------------------------------------------------
declare -A ROOT_PATH=()
declare -A ROOT_OK=()

for r in "${ROOT_NAMES[@]}"; do
  p="$(expand_tilde "$(mq --arg r "$r" '.roots[$r]')")"
  ROOT_PATH["$r"]="$p"
  if [ -d "$p" ] && [ -f "$p/$MARKER" ]; then
    ROOT_OK["$r"]=1
    echo "RESOLVED: $r=$p [present]"
  else
    ROOT_OK["$r"]=0
    echo "RESOLVED: $r=$p [MISSING]"
    # Clause 1: unreachable declared root is a FAILURE under the default.
    skip "declared root '$r' does not resolve to a directory containing $MARKER: $p"
  fi
done

REGISTRY="$(expand_tilde "$(mq '.install_registry')")"
declare -A EXEC_PATH=()
declare -A EXEC_ROOT=()
mapfile -t EXEC_KEYS < <(mq '.executing_plugins[].registry_key')

echo
if [ ! -f "$REGISTRY" ]; then
  skip "install registry not found: $REGISTRY (executing copies could not be enumerated)"
else
  for k in "${EXEC_KEYS[@]}"; do
    mapped="$(mq --arg k "$k" '.executing_plugins[] | select(.registry_key==$k) | .root')"
    n="$(jq -r --arg k "$k" '(.plugins[$k] // []) | length' "$REGISTRY")"
    if [ "$n" = "0" ]; then
      echo "EXECUTING: $k → not installed"
      note "$k is absent from the install registry — informational, not a failure (clause 6)"
      continue
    fi
    if [ "$n" != "1" ]; then
      fail "install registry declares $n entries for '$k'; clause 6 requires exactly one active installPath"
      continue
    fi
    ip="$(expand_tilde "$(jq -r --arg k "$k" '.plugins[$k][0].installPath' "$REGISTRY")")"
    ver="$(jq -r --arg k "$k" '.plugins[$k][0].version // "none"' "$REGISTRY")"
    sha="$(jq -r --arg k "$k" '.plugins[$k][0].gitCommitSha // "none (key absent)"' "$REGISTRY")"
    EXEC_PATH["$k"]="$ip"
    EXEC_ROOT["$k"]="$mapped"
    if [ -d "$ip" ]; then
      echo "RESOLVED: exec:$k=$ip [present]"
    else
      echo "RESOLVED: exec:$k=$ip [MISSING]"
      skip "active installPath for '$k' does not exist: $ip"
      unset 'EXEC_PATH[$k]'
    fi
    echo "EXECUTING: $k → $ip (version $ver, sha $sha)"
  done
fi
echo

# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------

# in_scope <root> — under --root, only the scoped root participates.
in_scope() { [ -z "$SCOPE_ROOT" ] || [ "$1" = "$SCOPE_ROOT" ]; }

# require_present <path> <root> — returns 1 and fails if the declared path is
# absent from a root that declares it. There is no skip level that rescues this
# (NC-27/NC-29).
require_present() {
  local rel="$1" r="$2" f
  if [ "${ROOT_OK[$r]:-0}" != "1" ]; then
    fail "$rel in root $r: root did not resolve, so the path could not be compared"
    return 1
  fi
  f="${ROOT_PATH[$r]}/$rel"
  if [ ! -f "$f" ]; then
    fail "$rel is DECLARED for root $r but is ABSENT there: $f"
    return 1
  fi
  return 0
}

# check_exec_bit <path> <root> — clause 7. Compare the executable bit of a root's
# copy against the kernel's, as a boolean. Callers place this beside their own
# content comparison, so it inherits that comparison's guards and adds no new
# skip condition of its own.
check_exec_bit() {
  local rel="$1" r="$2" ksrc dst kx rx
  ksrc="${ROOT_PATH[kernel]}/$rel"
  dst="${ROOT_PATH[$r]}/$rel"
  if [ -x "$ksrc" ]; then kx="exec"; else kx="non-exec"; fi
  if [ -x "$dst" ];  then rx="exec"; else rx="non-exec"; fi
  if [ "$kx" = "$rx" ]; then
    pass "$rel mode matches in root $r (kernel=$kx, $r=$rx)"
  else
    fail "$r/$rel: mode differs (kernel=$kx, $r=$rx)"
  fi
}

# ---------------------------------------------------------------------------
# Clause 3 — identical_everywhere
# ---------------------------------------------------------------------------
IE_N="$(mq '.identical_everywhere | length')"
for ((i = 0; i < IE_N; i++)); do
  rel="$(mq --argjson i "$i" '.identical_everywhere[$i].path')"
  mapfile -t prs < <(mq --argjson i "$i" '.identical_everywhere[$i].roots[]')
  echo "--- identical_everywhere: $rel  roots=[$(IFS=,; echo "${prs[*]}")]"

  src_ok=0
  if printf '%s\n' "${prs[@]}" | grep -qx 'kernel'; then
    if require_present "$rel" kernel; then src_ok=1; fi
  else
    fail "$rel: manifest gap — identical_everywhere entries are compared against the 'kernel' root, which is not in this path's roots list"
  fi
  src="${ROOT_PATH[kernel]}/$rel"

  for r in "${prs[@]}"; do
    in_scope "$r" || continue
    [ "$r" = "kernel" ] && { [ "$src_ok" = "1" ] && pass "$rel present in root kernel"; continue; }
    require_present "$rel" "$r" || continue
    if [ -n "$SCOPE_ROOT" ]; then pass "$rel present in root $r"; continue; fi
    [ "$src_ok" = "1" ] || continue
    dst="${ROOT_PATH[$r]}/$rel"
    check_exec_bit "$rel" "$r"          # clause 7
    if cmp -s "$src" "$dst"; then
      pass "$rel identical in root $r"
    else
      fail "$rel DIVERGES between root kernel and root $r"
      echo "  diff kernel/$rel $r/$rel  (first 40 lines)" >&2
      diff "$src" "$dst" | head -40 >&2 || true
    fi
  done
done
echo

# ---------------------------------------------------------------------------
# Clauses 4 and 5 — expected_variants
# ---------------------------------------------------------------------------
EV_N="$(mq '.expected_variants | length')"
for ((i = 0; i < EV_N; i++)); do
  rel="$(mq --argjson i "$i" '.expected_variants[$i].path')"
  mapfile -t prs < <(mq --argjson i "$i" '.expected_variants[$i].roots[]')
  has_lines="$(mq --argjson i "$i" '.expected_variants[$i] | has("variant_lines")')"
  has_ptr="$(mq --argjson i "$i" '.expected_variants[$i] | has("variant_pointer")')"
  echo "--- expected_variants: $rel  roots=[$(IFS=,; echo "${prs[*]}")]"

  if [ "$has_lines" != "true" ] && [ "$has_ptr" != "true" ]; then
    fail "$rel: manifest gap — an expected_variants entry declares neither variant_lines nor variant_pointer, so nothing describes how it legitimately differs"
    continue
  fi

  # ---- Clause 4: variant_lines -------------------------------------------
  if [ "$has_lines" = "true" ]; then
    VL_N="$(mq --argjson i "$i" '.expected_variants[$i].variant_lines | length')"

    # Strip every variant match line from a file, on stdout.
    strip_variants() {
      local f="$1" tmp j m
      tmp="$(cat "$f")"
      for ((j = 0; j < VL_N; j++)); do
        m="$(mq --argjson i "$i" --argjson j "$j" '.expected_variants[$i].variant_lines[$j].match')"
        tmp="$(printf '%s\n' "$tmp" | grep -Ev -- "$m" || true)"
      done
      printf '%s\n' "$tmp"
    }

    require_present "$rel" kernel && src_ok=1 || src_ok=0
    src="${ROOT_PATH[kernel]}/$rel"

    for r in "${prs[@]}"; do
      in_scope "$r" || continue
      require_present "$rel" "$r" || continue
      dst="${ROOT_PATH[$r]}/$rel"

      # 4a — per-root identity of every line matching a variant pattern.
      for ((j = 0; j < VL_N; j++)); do
        m="$(mq --argjson i "$i" --argjson j "$j" '.expected_variants[$i].variant_lines[$j].match')"
        exp_json="$(mq --argjson i "$i" --argjson j "$j" --arg r "$r" \
                      '.expected_variants[$i].variant_lines[$j].expected_by_root[$r] // null')"
        if [ "$exp_json" = "null" ]; then
          fail "$rel in root $r: MANIFEST GAP — root '$r' is in this path's roots list but has no expected_by_root entry for match '$m'; a matching line must never go unchecked"
          continue
        fi
        mapfile -t hits < <(grep -E -- "$m" "$dst" || true)
        if [ "${#hits[@]}" -eq 0 ]; then
          fail "$rel in root $r: no line matches the declared variant pattern '$m'; the variant this manifest asserts does not exist in this copy"
          continue
        fi
        bad=0
        for line in "${hits[@]}"; do
          if [ "$line" != "$exp_json" ]; then
            fail "$rel in root $r: variant line is not this root's declared value"
            echo "  found:    $line" >&2
            echo "  expected: $exp_json   (expected_by_root[$r])" >&2
            bad=1
          fi
        done
        [ "$bad" = "0" ] && pass "$rel in root $r: variant line equals expected_by_root[$r]"
      done

      # 4b — body identity, variant lines removed from BOTH sides.
      [ -n "$SCOPE_ROOT" ] && continue
      [ "$r" = "kernel" ] && continue
      [ "$src_ok" = "1" ] || continue
      check_exec_bit "$rel" "$r"        # clause 7
      if diff -q <(strip_variants "$src") <(strip_variants "$dst") >/dev/null; then
        pass "$rel body identical in root $r (variant lines removed from both sides)"
      else
        fail "$rel DIVERGES between root kernel and root $r OUTSIDE its declared variant lines"
        echo "  diff kernel/$rel $r/$rel, variant lines removed  (first 40 lines)" >&2
        diff <(strip_variants "$src") <(strip_variants "$dst") | head -40 >&2 || true
      fi
    done
  fi

  # ---- Clause 5: variant_pointer -----------------------------------------
  if [ "$has_ptr" = "true" ]; then
    ptr="$(mq --argjson i "$i" '.expected_variants[$i].variant_pointer')"
    # JSON-pointer -> jq path array. Only object keys are used by this manifest.
    ptr_arr="$(printf '%s' "$ptr" | jq -R 'split("/") | map(select(length>0))')"
    ptr_label="$ptr"

    require_present "$rel" kernel && src_ok=1 || src_ok=0
    src="${ROOT_PATH[kernel]}/$rel"

    for r in "${prs[@]}"; do
      in_scope "$r" || continue
      require_present "$rel" "$r" || continue
      dst="${ROOT_PATH[$r]}/$rel"

      if ! jq -e . "$dst" >/dev/null 2>&1; then
        fail "$rel in root $r: not valid JSON, so its $ptr_label variant cannot be asserted"
        continue
      fi

      # 5a — the pointed-at object's shape and resolvability, per root.
      declared_keys="$(mq '.roots | keys | sort | join(",")')"
      actual_keys="$(jq -r --argjson p "$ptr_arr" 'getpath($p) | keys | sort | join(",")' "$dst")"
      if [ "$declared_keys" != "$actual_keys" ]; then
        fail "$rel in root $r: $ptr_label key set is [$actual_keys]; the declared key set is [$declared_keys]"
      else
        shape_ok=1
        while IFS=$'\t' read -r kname kval; do
          kval="$(expand_tilde "$kval")"
          if [ ! -d "$kval" ] || [ ! -f "$kval/$MARKER" ]; then
            fail "$rel in root $r: $ptr_label.$kname='$kval' does not resolve to a directory containing $MARKER"
            shape_ok=0
          fi
        done < <(jq -r --argjson p "$ptr_arr" 'getpath($p) | to_entries[] | "\(.key)\t\(.value)"' "$dst")
        [ "$shape_ok" = "1" ] && pass "$rel in root $r: $ptr_label declares exactly the $(echo "$declared_keys" | tr ',' '\n' | wc -l | tr -d ' ') declared roots, each resolvable"
      fi

      # 5b — body identity with the declared variant removed.
      [ -n "$SCOPE_ROOT" ] && continue
      [ "$r" = "kernel" ] && continue
      [ "$src_ok" = "1" ] || continue
      check_exec_bit "$rel" "$r"        # clause 7
      if diff -q \
           <(jq -S --argjson p "$ptr_arr" 'delpaths([$p])' "$src") \
           <(jq -S --argjson p "$ptr_arr" 'delpaths([$p])' "$dst") >/dev/null; then
        pass "$rel identical in root $r with $ptr_label removed"
      else
        fail "$rel DIVERGES between root kernel and root $r with $ptr_label removed"
        echo "  diff kernel/$rel $r/$rel, $ptr_label removed  (first 40 lines)" >&2
        diff <(jq -S --argjson p "$ptr_arr" 'delpaths([$p])' "$src") \
             <(jq -S --argjson p "$ptr_arr" 'delpaths([$p])' "$dst") | head -40 >&2 || true
      fi
    done
  fi
done
echo

# ---------------------------------------------------------------------------
# Clause 6 — the copies that EXECUTE
# ---------------------------------------------------------------------------
mapfile -t ALL_DECLARED < <(mq '[.identical_everywhere[], .expected_variants[]] | .[] | "\(.path)\t\(.roots|join(","))"')

for k in "${EXEC_KEYS[@]}"; do
  ip="${EXEC_PATH[$k]:-}"
  [ -n "$ip" ] || continue
  r="${EXEC_ROOT[$k]}"
  in_scope "$r" || continue
  echo "--- executing copy: $k (root $r) → $ip"
  if [ "${ROOT_OK[$r]:-0}" != "1" ]; then
    fail "executing copy $k maps to root '$r', which did not resolve"
    continue
  fi
  compared=0
  for line in "${ALL_DECLARED[@]}"; do
    rel="${line%%$'\t'*}"
    roots_csv="${line#*$'\t'}"
    printf '%s\n' "${roots_csv//,/$'\n'}" | grep -qx "$r" || continue
    exec_f="$ip/$rel"
    repo_f="${ROOT_PATH[$r]}/$rel"
    [ -f "$exec_f" ] || continue          # absent under installPath -> nothing to compare
    compared=$((compared + 1))
    if [ ! -f "$repo_f" ]; then
      fail "executing copy $k carries $rel but root $r does not: $repo_f"
      continue
    fi
    if cmp -s "$exec_f" "$repo_f"; then
      pass "executing $k: $rel matches root $r"
    else
      fail "executing copy $k is STALE for $rel — it differs from root $r"
      echo "  diff $r/$rel $ip/$rel  (first 40 lines)" >&2
      diff "$repo_f" "$exec_f" | head -40 >&2 || true
    fi
  done
  [ "$compared" = "0" ] && note "$k: no declared path is present under its installPath — nothing to compare, which is not a failure (clause 6, informational branch)"
done
echo

# ---------------------------------------------------------------------------
# Verdict
# ---------------------------------------------------------------------------
if [ "$SKIP_N" -gt 0 ] && [ "$STRICT" != "1" ]; then
  while IFS= read -r s; do
    [ -n "$s" ] && echo "::warning::check-copies.sh SKIPPED an assertion (STRICT=0): $s"
  done <<< "$SKIP_LIST"
fi

echo "SKIPS: $SKIP_N"
if [ "$FAIL" = "0" ]; then
  echo "RESULT: PASS${SCOPE_ROOT:+ (scoped to root $SCOPE_ROOT)}"
  exit 0
fi
echo "RESULT: FAIL${SCOPE_ROOT:+ (scoped to root $SCOPE_ROOT)}" >&2
exit 1
