#!/usr/bin/env bash
# check-gate-contract.sh — assert schemas/gate-contract.json against every other
# place the gate list is written down. This file MUST be byte-identical in every
# root scripts/copies-manifest.json declares for it — kernel, dev, bp_kernel and
# bp_dev (A3 Step 4; it was a hardcoded pair before).
#
# Assertions (R3):
#   A. Manifest is well-formed and self-consistent.
#   B. Manifest <-> the hook's PHASE_GATES and PHASE_GATES_V2 tables (hooks/scripts/post-state-write.sh).
#   C. Manifest <-> the dev schema's verification_status property keys (bidirectional).
#   D. Manifest canonical-eight <-> the fenced list in EVERY file of the canonical
#      chain — one source, its mirrors, and every consumer — enumerated from
#      copies-manifest.json, never hardcoded (NC-18: hardcoding is what lost
#      bp_dev/commands/conduct.md from every earlier revision).
#   E. Manifest canonical-eight <-> the parenthetical list in kernel API.md, if present.
#   F. Cross-repo byte identity of gate-contract.json + this script (R4), across
#      every repo gate-contract.json's own byte_identical_across declares.
#
# Any list this run cannot reach (wrong repo, sibling checkout absent) is SKIPPED
# WITH A VISIBLE NOTICE naming exactly what was skipped — never silently.
#
# STRICT=1 turns every skip into a failure. Use it wherever this script is a
# REQUIRED check: a required check that quietly asserts nothing is worse than no
# check at all, because it reports green.
#
# REQUIRED vs OPTIONAL roots. A job names the roots it needs in
# CONDUCTOR_REQUIRED_ROOTS (space- or comma-separated copies-manifest root
# names). Unset, the required set is every root this run was explicitly pointed
# at with CONDUCTOR_<NAME>_ROOT, plus the root that IS this checkout. Every other
# declared root is OPTIONAL: when it is absent (a CI runner has no clue_soc and
# no ~/Code mirror), the assertions over it are skipped with a ::notice:: naming
# it, and that skip does NOT fail a STRICT=1 run. A REQUIRED root that is absent
# still fails under STRICT=1.
#
# Repos are identified by CONTENT, never by directory name: the repo name a
# byte_identical_across entry carries is matched against each present root's
# .claude-plugin/plugin.json (else plugin.json) "name", with a leading
# "bulletproof-" dropped. A CI checkout at `.kernel-pinned` is still
# conductor-kernel.
#
# Exit codes: 0 = all reachable assertions pass, 1 = mismatch (or, under STRICT=1,
# any assertion that could not be made).

set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
MANIFEST="$REPO_ROOT/schemas/gate-contract.json"
COPIES_MANIFEST="$REPO_ROOT/scripts/copies-manifest.json"

FAIL=0
SKIP_N=0
SKIP_LIST=""
fail()  { echo "FAIL: $*" >&2; FAIL=1; }
pass()  { echo "PASS: $*"; }
skip()  { echo "SKIP: $*  (no assertion made)"; SKIP_N=$((SKIP_N+1)); SKIP_LIST="${SKIP_LIST}${*}"$'\n'; }
# An assertion that could not be made ONLY because an optional root is absent.
# Always printed, never silent, but not a failure under STRICT=1.
OSKIP_N=0
OSKIP_LIST=""
oskip() { echo "SKIP (optional root absent): $*  (no assertion made)"; OSKIP_N=$((OSKIP_N+1)); OSKIP_LIST="${OSKIP_LIST}${*}"$'\n'; }

command -v jq >/dev/null 2>&1 || { echo "FAIL: jq is required" >&2; exit 1; }
[ -f "$MANIFEST" ] || { echo "FAIL: manifest not found at $MANIFEST" >&2; exit 1; }
jq empty "$MANIFEST" 2>/dev/null || { echo "FAIL: manifest is not valid JSON" >&2; exit 1; }

# ---------------------------------------------------------------------------
# Root resolution — CONFIGURATION, NOT DISCOVERY (CISO NC-8, A3 Steps 1-2)
#
# Roots are DECLARED in scripts/copies-manifest.json, which is committed, and are
# READ here. Nothing searches the filesystem for a sibling checkout. Per root,
# in precedence order:
#
#   1. CONDUCTOR_<NAME>_ROOT in the environment   -> via=env       (CI layouts)
#   2. copies-manifest.json .roots[<name>]        -> via=manifest  (the default)
#   3. $REPO_ROOT, for the `kernel` root only, when the manifest declares no
#      kernel root                                -> via=repo_root
#
# A verdict that depends on ambient state is not a verdict, so the manifest — not
# the environment — is the source of truth. The env vars survive only as an
# override, and every run PRINTS which route produced each root (CISO C4).
#
# The `$REPO_ROOT/../bulletproof-conductor-{kernel,dev}` defaults this replaces
# were measured absent on 2026-09-13, which is precisely why assertions C, D, E
# and F had never actually run. NOTE THE SEMANTIC CHANGE: KERNEL_ROOT and
# DEV_ROOT now name the KERNEL and DEV repos. The bulletproof mirrors are
# BP_KERNEL_ROOT and BP_DEV_ROOT — variables no revision before A3 had.
#
# Under STRICT=1 a declared root that resolves [MISSING] is a FAILURE, not a
# tolerated skip: [MISSING] may only ever appear on a STRICT=0 run, which prints
# ::warning:: naming what went unasserted.
# ---------------------------------------------------------------------------
_canon() { ( cd "$1" 2>/dev/null && pwd -P ) || printf '%s\n' "$1"; }
_upper() { printf '%s' "$1" | tr '[:lower:]' '[:upper:]'; }

declare -A ROOT=()
declare -A ROOT_VIA=()
declare -a ROOT_NAMES=()
COPIES_OK=0
if [ -f "$COPIES_MANIFEST" ] && jq empty "$COPIES_MANIFEST" 2>/dev/null; then
    COPIES_OK=1
    while IFS= read -r _rn; do [ -n "$_rn" ] && ROOT_NAMES+=("$_rn"); done \
        < <(jq -r '.roots | keys_unsorted[]' "$COPIES_MANIFEST")
else
    # No root list can be invented here: a hardcoded fallback set is the NC-18
    # defect in another costume. Say so once, loudly, and let every assertion
    # that needed a root report itself unmade.
    skip "roots — $COPIES_MANIFEST is absent or not valid JSON; NO root resolves and no assertion over any root is made"
fi

for _n in "${ROOT_NAMES[@]}"; do
    _ev="CONDUCTOR_$(_upper "$_n")_ROOT"
    _mv="$(jq -r --arg n "$_n" '.roots[$n] // empty' "$COPIES_MANIFEST")"
    if [ -n "${!_ev:-}" ]; then
        _val="${!_ev}"; _via="env"
    elif [ -n "$_mv" ]; then
        _val="$_mv"; _via="manifest"
    else
        _val=""; _via="unresolved"
    fi
    # `~`-relative roots are expanded the same way copies-manifest.json's other
    # consumers expand them, so a portable manifest stays portable.
    case "$_val" in "~"/*) _val="$HOME/${_val#\~/}" ;; esac
    if [ "$_n" = "kernel" ]; then
        if [ -z "$_val" ]; then
            _val="$REPO_ROOT"; _via="repo_root"
        elif [ "$(_canon "$_val")" = "$(_canon "$REPO_ROOT")" ]; then
            # The manifest's kernel root IS this checkout: prefer $REPO_ROOT, the
            # tree actually under edit, over a string that could name another
            # clone of the same repo.
            _val="$REPO_ROOT"; _via="$_via(=repo_root)"
        fi
    fi
    ROOT["$_n"]="$_val"
    ROOT_VIA["$_n"]="$_via"
    printf -v "$(_upper "$_n")_ROOT" '%s' "$_val"
done

_resolved="RESOLVED: REPO_ROOT=$REPO_ROOT"
_resolved_via="RESOLVED-VIA:"
for _n in "${ROOT_NAMES[@]}"; do
    if [ -n "${ROOT[$_n]}" ] && [ -d "${ROOT[$_n]}" ]; then _mark="[present]"; else _mark="[MISSING]"; fi
    _resolved="$_resolved  $(_upper "$_n")_ROOT=${ROOT[$_n]:-<unresolved>} $_mark"
    _resolved_via="$_resolved_via $_n=${ROOT_VIA[$_n]}"
done
echo "$_resolved"
echo "$_resolved_via"
echo

# Required roots: CONDUCTOR_REQUIRED_ROOTS when set, else every root resolved
# from the environment plus the root that is this checkout (see the header).
declare -A REQUIRED=()
declare -A ABSENT_OPTIONAL=()
if [ -n "${CONDUCTOR_REQUIRED_ROOTS:-}" ]; then
    for _r in $(printf '%s' "$CONDUCTOR_REQUIRED_ROOTS" | tr ',' ' '); do
        case " ${ROOT_NAMES[*]-} " in
            *" $_r "*) REQUIRED["$_r"]=1 ;;
            *) fail "CONDUCTOR_REQUIRED_ROOTS names '$_r', which copies-manifest.json does not declare (declared: ${ROOT_NAMES[*]-<none>})" ;;
        esac
    done
    _req_src="CONDUCTOR_REQUIRED_ROOTS"
else
    for _n in "${ROOT_NAMES[@]}"; do
        _v="${ROOT_VIA[$_n]}"
        if [ "$_v" = "env" ] || [ "$_v" = "repo_root" ] || [ "${_v%(=repo_root)}" != "$_v" ]; then
            REQUIRED["$_n"]=1
        fi
    done
    _req_src="default: roots set by CONDUCTOR_<NAME>_ROOT, plus this checkout"
fi
_req_list=""
for _n in "${ROOT_NAMES[@]}"; do [ -n "${REQUIRED[$_n]:-}" ] && _req_list="$_req_list $_n"; done
echo "REQUIRED ROOTS (${_req_src}):${_req_list:- <none>}"
echo

for _n in "${ROOT_NAMES[@]}"; do
    if [ -z "${ROOT[$_n]}" ] || [ ! -d "${ROOT[$_n]}" ]; then
        if [ -z "${REQUIRED[$_n]:-}" ]; then
            ABSENT_OPTIONAL["$_n"]=1
            oskip "root '$_n' (${ROOT[$_n]:-<unresolved>}) is optional for this run and absent — every assertion over it is unmade; name it in CONDUCTOR_REQUIRED_ROOTS to require it"
        elif [ "${STRICT:-0}" = "1" ]; then
            fail "root '$_n' is REQUIRED for this run but is MISSING at '${ROOT[$_n]:-<unresolved>}' — under STRICT=1 an unreachable required root is a failure, not a skip"
        else
            skip "root '$_n' (${ROOT[$_n]:-<unresolved>}) is required but not present — every assertion over it is unmade"
        fi
    fi
done

# ---------------------------------------------------------------------------
# A. Manifest self-consistency
# ---------------------------------------------------------------------------
# Root resolution above can already have set FAIL, so A reports on ITS OWN
# result rather than on the global flag — otherwise an unrelated earlier failure
# silently deletes A's PASS line.
FAIL_BEFORE_A="$FAIL"
DUPES="$(jq -r '[.gates[].id] | group_by(.) | map(select(length>1) | .[0]) | join(" ")' "$MANIFEST")"
[ -z "$DUPES" ] || fail "A: duplicate gate ids in manifest: $DUPES"

BAD_SAT="$(jq -r '[.gates[] | select((.satisfied as $s | $satnames | index($s)) == null) | .id] | join(" ")' \
    --argjson satnames "$(jq -c '[.satisfied_values | keys[]]' "$MANIFEST")" "$MANIFEST")"
[ -z "$BAD_SAT" ] || fail "A: gates reference an undefined satisfied_values class: $BAD_SAT"

BAD_APP="$(jq -r '[.gates[] | select(.applicability != "always" and .applicability != "dev_or_absent") | .id] | join(" ")' "$MANIFEST")"
[ -z "$BAD_APP" ] || fail "A: gates with an unknown applicability: $BAD_APP"

# Version 2 moves gates, it never loses one.
V2_ODD="$(jq -r '([.gates[].id] | sort) as $one | .process_versions["2"] as $two | ([$two.phase_exits[]?[]] | sort) as $all
    | ($two.own_gates // {} | keys) as $own | (($one - $all) + ($all - $one - $own) + ($own - $all)
       + ($two.design_review.gates - $one) + [$all | group_by(.)[] | select(length > 1)[0]]) | join(" ")' "$MANIFEST")" || V2_ODD="(not readable)"
[ -z "$V2_ODD" ] || fail "A: process version 2 loses, repeats or does not define: $V2_ODD"

[ "$FAIL" -eq "$FAIL_BEFORE_A" ] && pass "A: manifest is self-consistent ($(jq '.gates|length' "$MANIFEST") gates)"

# ---------------------------------------------------------------------------
# B. Manifest <-> hook PHASE_GATES table
# ---------------------------------------------------------------------------
HOOK="$REPO_ROOT/hooks/scripts/post-state-write.sh"
if [ ! -f "$HOOK" ]; then
    skip "B: hook table — hooks/scripts/post-state-write.sh not found in $REPO_ROOT"
else
    # Extract the PHASE_GATES heredoc-ish block: lines of the form <phase>:<csv> between
    # PHASE_GATES=" and the closing quote.
    HOOK_TABLE="$(awk '/^PHASE_GATES="/{f=1;next} f&&/^"/{f=0} f&&/^[0-9]/{print}' "$HOOK")"
    HOOK_PAIRS="$(printf '%s\n' "$HOOK_TABLE" | awk -F: 'NF==2{n=split($2,a,","); for(i=1;i<=n;i++){gsub(/ /,"",a[i]); if(a[i]!="") print a[i]":"$1}}' | sort)"
    MAN_PAIRS="$(jq -r '.gates[] | "\(.id):\(.phase_exit)"' "$MANIFEST" | sort)"
    if [ "$HOOK_PAIRS" = "$MAN_PAIRS" ]; then
        pass "B: hook PHASE_GATES matches the manifest (id:phase for all $(printf '%s\n' "$MAN_PAIRS" | wc -l | tr -d ' ') gates)"
    else
        fail "B: hook PHASE_GATES diverges from the manifest:"
        diff <(printf '%s\n' "$MAN_PAIRS") <(printf '%s\n' "$HOOK_PAIRS") | sed 's/^/      /' >&2 || true
    fi

    # B3. The same for process version 2: its table, the gates of the design review and the sections.
    HOOK_V2="$(awk '/^PHASE_GATES_V2="/{f=1;next} f&&/^"/{f=0} f&&/^[0-9]/{print}' "$HOOK" \
        | awk -F: 'NF==2{n=split($2,a,","); for(i=1;i<=n;i++){gsub(/ /,"",a[i]); if(a[i]!="") print a[i]":"$1}}' | sort)"
    MAN_V2="$(jq -r '.process_versions["2"].phase_exits // {} | to_entries[] | .key as $p | .value[] | "\(.):\($p)"' "$MANIFEST" | sort)"
    if [ -z "$MAN_V2" ] || [ -z "$HOOK_V2" ]; then
        fail "B3: the process version 2 table could not be read from the manifest or from $HOOK"
    elif [ "$HOOK_V2" = "$MAN_V2" ]; then
        pass "B3: hook PHASE_GATES_V2 matches the manifest (id:phase for all $(printf '%s\n' "$MAN_V2" | wc -l | tr -d ' ') gates)"
    else
        fail "B3: hook PHASE_GATES_V2 diverges from the manifest:"
        diff <(printf '%s\n' "$MAN_V2") <(printf '%s\n' "$HOOK_V2") | sed 's/^/      /' >&2 || true
    fi
    HOOK_REVIEW="$(sed -n 's/^DESIGN_REVIEW_GATES="\(.*\)"$/\1/p' "$HOOK" | tr -s ' ' '\n' | grep -v '^$' | sort | tr '\n' ' ')|$(sed -n "s/^DESIGN_REVIEW_SECTIONS='\(.*\)'\$/\1/p" "$HOOK")"
    MAN_REVIEW="$(jq -r '.process_versions["2"].design_review | "\(.gates // [] | sort | join(" ")) |\(.sections | tojson)"' "$MANIFEST")"
    if [ "$HOOK_REVIEW" = "$MAN_REVIEW" ]; then
        pass "B3: the gates and sections of the design review match the manifest"
    else
        fail "B3: design review in the hook [$HOOK_REVIEW] != manifest [$MAN_REVIEW]"
    fi

    # The fail-closed domain list must match too.
    HOOK_DOMAINS="$(grep -E '^KNOWN_NON_DEV_DOMAINS=' "$HOOK" | sed 's/.*="//; s/"$//' | tr -s ' ' '\n' | grep -v '^$' | sort | tr '\n' ' ')"
    MAN_DOMAINS="$(jq -r '.known_non_dev_domains | sort | join(" ")' "$MANIFEST") "
    if [ "$HOOK_DOMAINS" = "$MAN_DOMAINS" ]; then
        pass "B: KNOWN_NON_DEV_DOMAINS matches the manifest"
    else
        fail "B: KNOWN_NON_DEV_DOMAINS [$HOOK_DOMAINS] != manifest [$MAN_DOMAINS]"
    fi

    # B2 (D38). The SHED SET itself must match the manifest's `dev_or_absent`
    # gates. This was the one enforcement-relevant table in the hook that no
    # instrument asserted: `grep -n _gate_applicable` over this script returned
    # nothing, while the two tables above were checked. The gap was exploitable
    # in one character -- adding `|post_pentest` to the case arm makes a security
    # gate sheddable by declaring "domain": "soc", and the 4500-case suite stayed
    # green because its shed coverage only reached phase 3.
    #
    # Read the case arm, not the whole function: the arm is the decision. A gate
    # listed here that the manifest does not declare `dev_or_absent` is a widened
    # shed; a gate the manifest declares that is missing here is enforcement the
    # manifest promises and the hook does not deliver. Both directions fail.
    HOOK_SHED="$(sed -n '/^_gate_applicable()/,/^}/p' "$HOOK" \
        | grep -E '^[[:space:]]*[a-z_|]+\)[[:space:]]*;;[[:space:]]*$' \
        | head -1 | sed 's/[[:space:]]*//g; s/);;$//' \
        | tr '|' '\n' | grep -v '^$' | sort | tr '\n' ' ')"
    MAN_SHED="$(jq -r '[.gates[] | select(.applicability == "dev_or_absent") | .id] | sort | join(" ")' "$MANIFEST") "
    if [ -z "${HOOK_SHED// /}" ]; then
        fail "B2: could not extract the shed set from _gate_applicable in $HOOK — the assertion must never pass vacuously"
    elif [ "$HOOK_SHED" = "$MAN_SHED" ]; then
        pass "B2: _gate_applicable's shed set matches the manifest's dev_or_absent gates [$MAN_SHED]"
    else
        fail "B2: _gate_applicable sheds [$HOOK_SHED] but the manifest declares dev_or_absent [$MAN_SHED]"
    fi
fi

# ---------------------------------------------------------------------------
# C. Manifest <-> dev schema verification_status keys (bidirectional)
# ---------------------------------------------------------------------------
DEV_SCHEMA=""
for cand in "$REPO_ROOT/schemas/conductor-state.schema.json" "${DEV_ROOT:-}/schemas/conductor-state.schema.json"; do
    [ -f "$cand" ] && { DEV_SCHEMA="$cand"; break; }
done
if [ -z "$DEV_SCHEMA" ] && [ -n "${ABSENT_OPTIONAL[dev]:-}" ]; then
    oskip "C: dev schema verification_status keys — not in $REPO_ROOT/schemas, and the optional dev root is absent"
elif [ -z "$DEV_SCHEMA" ]; then
    skip "C: dev schema verification_status keys — conductor-state.schema.json not reachable (looked in $REPO_ROOT/schemas and ${DEV_ROOT:-<dev root unresolved>}/schemas)"
else
    SCHEMA_KEYS="$(jq -r --argjson skip "$(jq -c '.non_gate_verification_status_keys' "$MANIFEST")" \
        '.properties.verification_status.properties | keys[] | select(. as $k | ($skip | index($k)) == null)' \
        "$DEV_SCHEMA" | sort)"
    MAN_VS_KEYS="$(jq -r '.gates[] | select(.kind=="verification_status") | .id' "$MANIFEST" | sort)"
    if [ "$SCHEMA_KEYS" = "$MAN_VS_KEYS" ]; then
        pass "C: dev schema verification_status keys match the manifest ($(printf '%s\n' "$MAN_VS_KEYS" | wc -l | tr -d ' ') typed gates)"
    else
        fail "C: dev schema verification_status keys diverge from the manifest (< manifest, > schema):"
        diff <(printf '%s\n' "$MAN_VS_KEYS") <(printf '%s\n' "$SCHEMA_KEYS") | sed 's/^/      /' >&2 || true
    fi

    # Root properties the hook reads must exist in a schema with additionalProperties:false.
    ROOT_NEEDED="domain spec_alignment builder_readback hardening adversarialReview adversarial_review"
    if [ "$(jq -r 'if has("additionalProperties") then (.additionalProperties|tostring) else "unset" end' "$DEV_SCHEMA")" = "false" ]; then
        MISSING=""
        for k in $ROOT_NEEDED; do
            jq -e --arg k "$k" '.properties | has($k)' "$DEV_SCHEMA" >/dev/null 2>&1 || MISSING="$MISSING $k"
        done
        if [ -z "$MISSING" ]; then
            pass "C: dev schema declares every gate-bearing root property"
        else
            fail "C: dev schema has additionalProperties:false but is missing root properties:$MISSING"
        fi
    else
        pass "C: dev schema root is open (additionalProperties not false) — no root property assertion needed"
    fi
fi

# ---------------------------------------------------------------------------
# D/E. Manifest canonical-eight <-> canonical prose lists
# ---------------------------------------------------------------------------
CANON8="$(jq -r '[.gates[] | select(.canonical_eight) | .id] | sort | join(" ")' "$MANIFEST")"
CANON8_N="$(jq -r '[.gates[] | select(.canonical_eight)] | length' "$MANIFEST")"
[ "$CANON8_N" -eq 8 ] || fail "D: manifest marks $CANON8_N gates canonical_eight, expected 8"

# Parse ids out of the fenced code block that follows the canonical list.
# Anchored on the <!-- gate-contract-canonical-eight --> comment where present —
# a marker that exists to be found, rather than a sentence someone may reword.
# Falls back to the historical sentence match so an un-anchored copy still parses.
CANON_ANCHOR='<!-- gate-contract-canonical-eight -->'
_parse_fenced_ids() {
    local file="$1" pat='Verification gates the kernel recognizes'
    if grep -qF "$CANON_ANCHOR" "$file" 2>/dev/null; then
        pat="$CANON_ANCHOR"
    fi
    awk -v pat="$pat" '
        index($0, pat) { armed=1 }
        armed && /^```$/ { if (inblk) { exit } else { inblk=1; next } }
        armed && inblk { print }
    ' "$file" | tr ',' '\n' | tr -d ' ' | grep -E '^[a-z_]+$' | sort | tr '\n' ' ' | sed 's/ $//'
}

check_prose() {
    local label="$1" file="$2" ids
    if [ ! -f "$file" ]; then
        skip "D: $label — $file not reachable"
        return
    fi
    ids="$(_parse_fenced_ids "$file")"
    if [ -z "$ids" ]; then
        fail "D: $label — could not parse the canonical gate list out of $file"
        return
    fi
    if [ "$ids" = "$CANON8" ]; then
        pass "D: $label canonical list matches the manifest canonical_eight"
    else
        fail "D: $label canonical list [$ids] != manifest canonical_eight [$CANON8]"
    fi
}

# The canonical chain is ENUMERATED FROM copies-manifest.json — one source, its
# declared mirrors, and every declared consumer. It is never hardcoded and never
# described as a pair: the consumer bp_dev/commands/conduct.md was missing from
# every revision before NC-18 precisely because the list was written by hand.
# The iteration count is asserted against the manifest's own arithmetic, so a
# partial read fails instead of quietly asserting less (A8 Step 5 doctrine).
if [ "$COPIES_OK" != "1" ]; then
    skip "D: canonical chain — copies-manifest.json unreadable, so the chain cannot be enumerated"
else
    CHAIN_EXPECTED="$(jq -r '1 + ((.canonical_source.mirrored_to // []) | length) + (.canonical_consumers | length)' "$COPIES_MANIFEST")"
    CHAIN_SEEN=0
    while IFS=$'\t' read -r _croot _cpath; do
        [ -n "$_croot" ] || continue
        CHAIN_SEEN=$((CHAIN_SEEN + 1))
        if [ -n "${ABSENT_OPTIONAL[$_croot]:-}" ]; then
            oskip "D: $_croot $_cpath — optional root '$_croot' is absent"
            continue
        fi
        if [ -z "${ROOT[$_croot]:-}" ]; then
            skip "D: $_croot $_cpath — root '$_croot' did not resolve"
            continue
        fi
        check_prose "$_croot $_cpath" "${ROOT[$_croot]}/$_cpath"
    done < <(jq -r '.canonical_source as $s
                    | ( [ {root: $s.root, path: $s.path} ]
                      + [ ($s.mirrored_to // [])[] | {root: ., path: $s.path} ]
                      + [ .canonical_consumers[] | {root: .root, path: .path} ] )[]
                    | "\(.root)\t\(.path)"' "$COPIES_MANIFEST")
    if [ "$CHAIN_SEEN" -eq "$CHAIN_EXPECTED" ]; then
        pass "D: canonical chain enumerated in full from copies-manifest.json ($CHAIN_SEEN files: 1 source + $(jq -r '(.canonical_source.mirrored_to // []) | length' "$COPIES_MANIFEST") mirror(s) + $(jq -r '.canonical_consumers | length' "$COPIES_MANIFEST") consumer(s))"
    else
        fail "D: enumerated $CHAIN_SEEN canonical-chain files but copies-manifest.json declares $CHAIN_EXPECTED — a partial read asserts less than it claims"
    fi
fi

API_MD="${KERNEL_ROOT:-$REPO_ROOT}/API.md"
API_LINE=""
if [ -f "$API_MD" ]; then
    if grep -qF "$CANON_ANCHOR" "$API_MD" 2>/dev/null; then
        API_LINE="$(grep -A1 -m1 -F "$CANON_ANCHOR" "$API_MD" | tail -1)"
    elif grep -q "Verification gate definitions" "$API_MD"; then
        API_LINE="$(grep -m1 "Verification gate definitions" "$API_MD")"
    fi
fi
if [ ! -f "$API_MD" ]; then
    skip "E: kernel API.md gate list — $API_MD not reachable"
elif [ -z "$API_LINE" ]; then
    skip "E: kernel API.md gate list — no anchored or 'Verification gate definitions' line present in this version"
else
    API_IDS="$(printf '%s\n' "$API_LINE" \
        | sed 's/.*(\(.*\)).*/\1/' | tr ',' '\n' | tr -d ' ' | grep -E '^[a-z_]+$' | sort | tr '\n' ' ' | sed 's/ $//')"
    if [ "$API_IDS" = "$CANON8" ]; then
        pass "E: kernel API.md gate list matches the manifest canonical_eight"
    else
        fail "E: kernel API.md gate list [$API_IDS] != manifest canonical_eight [$CANON8]"
    fi
fi

# ---------------------------------------------------------------------------
# F. Cross-repo byte identity (R4) — over EVERY declared repo, not a hardcoded pair
#
# The repo set is DECLARED in gate-contract.json's own `byte_identical_across`,
# whose entries are `<repo-name>/<repo-relative-path>`. ABSOLUTE PATHS NEVER
# ENTER THAT FILE (NC-10): the repo-name is mapped to filesystem paths here BY
# CONTENT — every present root (and this checkout) whose plugin.json "name"
# equals the repo-name with any leading "bulletproof-" dropped. Directory names
# play no part, so a checkout cloned as `.kernel-pinned` or `work/<anything>`
# still resolves. A name that no present root identifies as is a FAILURE when
# every declared root is present — otherwise the field is decorative, which is
# the same defect NC-15 rejected a recorded-checksum sidecar file for. When
# declared roots are absent it is a skip: optional-absent roots give an
# optional skip, a required-absent root has already failed above under STRICT=1.
#
# $REPO_ROOT is always in the comparison set and is its reference: the tree under
# edit is the one that has just diverged, and a run must state what it compared
# itself against.
# ---------------------------------------------------------------------------
declare -a BIA_DIRS=()      # filesystem paths of every root identified as a declared repo
declare -a BIA_PATHS=()     # distinct repo-relative paths declared
F_READY=1
F_OPTIONAL_GAP=0            # 1 = some declared repo could not be located because optional roots are absent

# The plugin name a checkout declares: .claude-plugin/plugin.json, else plugin.json.
_plugin_name() {
    local f
    for f in "$1/.claude-plugin/plugin.json" "$1/plugin.json"; do
        if [ -f "$f" ]; then jq -r '.name // empty' "$f" 2>/dev/null; return 0; fi
    done
    return 0
}

if [ "$COPIES_OK" != "1" ]; then
    skip "F: cross-repo byte identity — copies-manifest.json unreadable, so no repo name maps to a path"
    F_READY=0
else
    # Identify every present root, and this checkout, by the plugin it declares.
    declare -A NAME_DIRS=()     # plugin name -> newline-separated paths
    declare -A ID_SEEN=()       # canonical path -> 1
    _absent_opt="" _absent_req=""
    for _n in "${ROOT_NAMES[@]}"; do
        if [ -z "${ROOT[$_n]}" ] || [ ! -d "${ROOT[$_n]}" ]; then
            if [ -n "${ABSENT_OPTIONAL[$_n]:-}" ]; then _absent_opt="$_absent_opt $_n"; else _absent_req="$_absent_req $_n"; fi
        fi
    done
    for _p in "$REPO_ROOT" $(for _n in "${ROOT_NAMES[@]}"; do [ -d "${ROOT[$_n]}" ] && printf '%s\n' "$_n"; done); do
        [ "$_p" = "$REPO_ROOT" ] || _p="${ROOT[$_p]}"
        _cp="$(_canon "$_p")"
        [ -z "${ID_SEEN[$_cp]:-}" ] || continue
        ID_SEEN["$_cp"]=1
        _pn="$(_plugin_name "$_p")"
        [ -n "$_pn" ] && NAME_DIRS["$_pn"]="${NAME_DIRS[$_pn]:-}${_p}"$'\n'
    done
    while IFS= read -r _entry; do
        [ -n "$_entry" ] || continue
        case "$_entry" in
            /*|*'~'*) fail "F: byte_identical_across entry '$_entry' is an absolute or home-relative path; entries are <repo-name>/<repo-relative-path> (NC-10)"; F_READY=0; continue ;;
            */*) : ;;
            *)   fail "F: byte_identical_across entry '$_entry' is not of the form <repo-name>/<repo-relative-path>"; F_READY=0; continue ;;
        esac
        _repo="${_entry%%/*}"; _rel="${_entry#*/}"
        _pname="${_repo#bulletproof-}"
        case " ${BIA_PATHS[*]-} " in *" $_rel "*) : ;; *) BIA_PATHS+=("$_rel") ;; esac
        if [ -z "${NAME_DIRS[$_pname]:-}" ]; then
            if [ -n "$_absent_req" ]; then
                skip "F: no present root identifies as plugin '$_pname' (byte_identical_across repo '$_repo'); required root(s) absent:$_absent_req"
            elif [ -n "$_absent_opt" ]; then
                oskip "F: no present root identifies as plugin '$_pname' (byte_identical_across repo '$_repo'); optional root(s) absent:$_absent_opt"
                F_OPTIONAL_GAP=1
            else
                fail "F: byte_identical_across names repo '$_repo', but no root declared in copies-manifest.json (nor this checkout) carries a plugin.json named '$_pname'"
                F_READY=0
            fi
            continue
        fi
        while IFS= read -r _d; do
            [ -n "$_d" ] || continue
            case $'\n'"$(printf '%s\n' ${BIA_DIRS[@]+"${BIA_DIRS[@]}"})"$'\n' in *$'\n'"$_d"$'\n'*) : ;; *) BIA_DIRS+=("$_d") ;; esac
        done <<< "${NAME_DIRS[$_pname]}"
    done < <(jq -r '.byte_identical_across[]' "$MANIFEST")
fi

_byte_identity() {
    local rel="$1"
    local -a cmpset=() seen=() named=()
    local p cp ref="" refdir="" n_present=0 diverged=0
    for p in "$REPO_ROOT" ${BIA_DIRS[@]+"${BIA_DIRS[@]}"}; do
        cp="$(_canon "$p")"
        case " ${seen[*]-} " in *" $cp "*) continue ;; esac
        seen+=("$cp"); cmpset+=("$p")
    done
    for p in "${cmpset[@]}"; do
        if [ ! -f "$p/$rel" ]; then
            skip "F: cross-repo byte identity of $rel in $(basename "$p") — absent from that root ($p)"
            continue
        fi
        n_present=$((n_present + 1))
        named+=("$(basename "$p")")
        if [ -z "$ref" ]; then ref="$p/$rel"; refdir="$p"; continue; fi
        if ! cmp -s "$ref" "$p/$rel"; then
            fail "F: $rel DIVERGES across repos — $p/$rel != $refdir/$rel:"
            diff "$refdir/$rel" "$p/$rel" | head -40 | sed 's/^/      /' >&2 || true
            diverged=1
        fi
    done
    if [ "$n_present" -lt 2 ]; then
        if [ "$F_OPTIONAL_GAP" = "1" ]; then
            oskip "F: cross-repo byte identity of $rel — only $n_present present root carries it; the other repos live in absent optional roots"
        else
            skip "F: cross-repo byte identity of $rel — fewer than two roots carry it (present in $n_present)"
        fi
        return
    fi
    [ "$diverged" -eq 0 ] && pass "F: $rel is byte-identical across $n_present repos (${named[*]})"
    return 0
}

if [ "$F_READY" = "1" ]; then
    for _rel in ${BIA_PATHS[@]+"${BIA_PATHS[@]}"}; do
        _byte_identity "$_rel"
    done
    # This script is an `identical_everywhere` path in copies-manifest.json, but
    # it is not one of gate-contract.json's own copies, so byte_identical_across
    # — which describes THAT file's copies — does not name it. It is asserted
    # explicitly over the same repo set: the checker and the contract it checks
    # must travel together, or a mirror silently runs an older checker.
    _byte_identity "scripts/check-gate-contract.sh"
fi

# post-state-write.sh is identical EXCEPT the SCHEMA_FILE line, which names each
# repo's own schema. Compare with that line normalised out rather than skipping.
_HOOK_A="${KERNEL_ROOT:-}/hooks/scripts/post-state-write.sh"
_HOOK_B="${DEV_ROOT:-}/hooks/scripts/post-state-write.sh"
if { [ ! -f "$_HOOK_A" ] || [ ! -f "$_HOOK_B" ]; } && { [ -n "${ABSENT_OPTIONAL[kernel]:-}" ] || [ -n "${ABSENT_OPTIONAL[dev]:-}" ]; }; then
    oskip "F: cross-repo identity of hooks/scripts/post-state-write.sh — the optional kernel or dev root is absent"
elif [ ! -f "$_HOOK_A" ] || [ ! -f "$_HOOK_B" ]; then
    skip "F: cross-repo identity of hooks/scripts/post-state-write.sh — sibling checkout absent"
elif diff <(grep -v '^SCHEMA_FILE=' "$_HOOK_A") <(grep -v '^SCHEMA_FILE=' "$_HOOK_B") >/dev/null; then
    pass "F: post-state-write.sh is identical across both repos (modulo the SCHEMA_FILE line)"
else
    fail "F: post-state-write.sh DIVERGES across repos beyond the SCHEMA_FILE line:"
    diff <(grep -v '^SCHEMA_FILE=' "$_HOOK_A") <(grep -v '^SCHEMA_FILE=' "$_HOOK_B") | head -40 | sed 's/^/      /' >&2 || true
fi

# ---------------------------------------------------------------------------
echo
if [ "$OSKIP_N" -gt 0 ]; then
    echo "::notice::check-gate-contract.sh skipped ${OSKIP_N} item(s) because OPTIONAL roots are absent (not a failure, even under STRICT=1):"
    printf '%s' "$OSKIP_LIST" | while IFS= read -r line; do
        [ -n "$line" ] && echo "::notice::  - $line"
    done
fi
if [ "$SKIP_N" -gt 0 ]; then
    LEVEL="warning"
    [ "${STRICT:-0}" = "1" ] && LEVEL="error"
    echo "::${LEVEL}::check-gate-contract.sh made NO assertion for ${SKIP_N} item(s):"
    printf '%s' "$SKIP_LIST" | while IFS= read -r line; do
        [ -n "$line" ] && echo "::${LEVEL}::  - $line"
    done
    if [ "${STRICT:-0}" = "1" ]; then
        echo "STRICT=1: an unmade assertion is a failure. Make every list reachable (check the sibling checkout) or drop STRICT."
        FAIL=1
    fi
fi
if [ "$FAIL" -ne 0 ]; then
    echo "GATE CONTRACT CHECK: FAILED"
    exit 1
fi
echo "GATE CONTRACT CHECK: OK"
