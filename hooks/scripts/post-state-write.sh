#!/usr/bin/env bash
# PostToolUse hook: validate conductor-state.json after Write/Edit
# Reads tool input from stdin, checks if the written file is conductor-state.json
# If so, validates against the bundled schema AND enforces phase transition gates
#
# The gate table below is the runtime mirror of schemas/gate-contract.json.
# The manifest is NOT read here on purpose: this hook runs inside arbitrary target
# projects where the plugin's schemas/ directory may not be resolvable, and it must
# stay jq-only. scripts/check-gate-contract.sh asserts in CI that this table, the
# JSON schemas, and the canonical prose lists all agree with the manifest.
#
# Exit codes:
#   0 = allowed (pass, advisory tier, or hook error — fail-open)
#   2 = blocked (mandatory gate not passed for a blocking tier). The block JSON
#       {"decision":"block","reason":...} goes to stdout and the reason to stderr.
#       Claude Code shows a PostToolUse hook's stderr to Claude on exit 2; exit 1
#       is a non-blocking error that older harness versions do not surface.

# On a line of its own: in an inherited POSIX mode, bash before 5.1 cannot parse the `< <(...)` further down.
set +o posix
set -euo pipefail

# The folder of $1 without a process: on a busy machine `dirname` can fail, and the hook would stop without judging.
_dir_of() { case "$1" in */*) _DIR="${1%/*}"; [ -n "$_DIR" ] || _DIR="/" ;; *) _DIR="." ;; esac; }
_dir_of "${BASH_SOURCE[0]}"
SCRIPT_DIR="$(cd "$_DIR" && pwd)"
PLUGIN_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
SCHEMA_FILE="$PLUGIN_ROOT/schemas/workflow-state.schema.json"

# ---------------------------------------------------------------------------
# Deferred systemMessage buffer.
# A PostToolUse hook may emit at most ONE JSON object on stdout. Schema warnings,
# notices and gate advisories are accumulated here and flushed once at
# exit. A block decision short-circuits and prints only the block object.
# ---------------------------------------------------------------------------
_MSGS="" _EVENTS=()
_note() { _MSGS="${_MSGS}${_MSGS:+ }$1"; }
# _block <json>: deliver a block decision and stop. The JSON (built by jq) goes to
# stdout, its reason to stderr, exit 2 -- see "Exit codes" above.
# BLOCK_HINT, when set, is added to the reason.
BLOCK_HINT=""
_block() {
    local out why
    out="$(printf '%s' "$1" | jq -ce --arg h "$BLOCK_HINT" '.reason += $h' 2>/dev/null)" \
        && why="$(printf '%s' "$out" | jq -re '.reason' 2>/dev/null)" || {
        # jq fails: the block stands all the same
        why="Phase transition blocked: jq failed while the reason was put together. Write the state again to see it."
        out="{\"decision\":\"block\",\"reason\":\"$why\"}"
    }
    printf '%s\n' "$out"
    printf '%s\n' "$why" >&2
    # A refusal must not wait for a sink that hangs: a hook that is stopped for taking too long refuses nothing. After
    # five seconds at most the event goes on by itself.
    if [ "${#_EVENTS[@]}" -gt 0 ]; then
        local sender end=$((SECONDS + 5))
        _send_events </dev/null >/dev/null 2>&1 &
        sender=$!
        while [ "$SECONDS" -lt "$end" ] && kill -0 "$sender" 2>/dev/null; do sleep 0.1 || true; done
    fi
    exit 2
}
_flush_notes() {
    [ -n "$_MSGS" ] || return 0
    jq -cn --arg m "$_MSGS" '{systemMessage: $m}' 2>/dev/null \
        || printf '{"systemMessage": "%s"}\n' "$(printf '%s' "$_MSGS" | tr -d '"\\')"
    _MSGS=""
}

# Audit events of the gate check. They are sent after the phase is saved: a sink may answer later than this hook may
# run, and the emitter writes its result into the state file.
_send_events() {
    local i emitter="$SCRIPT_DIR/lib/audit_emitter.py" err
    [ "${#_EVENTS[@]}" -gt 0 ] && [ -f "$emitter" ] && command -v python3 &>/dev/null || return 0
    for (( i=0; i<${#_EVENTS[@]}; i+=3 )); do
        err="$(python3 "$emitter" "${_EVENTS[i]}" --event "${_EVENTS[i+1]}" --payload "${_EVENTS[i+2]}" 2>&1 >/dev/null)" || true
        _surface_audit_alerts "$err"
    done
    _EVENTS=()
}

# Read tool input from stdin. The builtin is slow with megabytes, but no process that can fail: it reads what cat left.
INPUT="$(cat 2>/dev/null)" && [ -n "$INPUT" ] || { IFS= read -r -d '' _REST || true; INPUT="$INPUT$_REST"; }

# Extract file_path from the tool input JSON. jq refuses half a surrogate pair, which the written text may hold: then Python.
FILE_PATH="" _READ=""
if command -v jq &>/dev/null; then
    FILE_PATH="$(printf '%s' "$INPUT" | jq -r '.tool_input.file_path // .tool_input.filePath // empty' 2>/dev/null)" && _READ=1
fi
if [ -z "$_READ" ]; then
    FILE_PATH="$(printf '%s' "$INPUT" | python3 -I -c "
import json, sys
ti = json.loads(sys.stdin.buffer.read()).get('tool_input', {})
print(ti.get('file_path', ti.get('filePath', '')))
" 2>/dev/null)" && _READ=1
fi
if [ -z "$_READ" ]; then
    shopt -s nocasematch
    case "$INPUT" in
        *conductor-state.json*|*workflow-state.json*)
            _WHY="The phase gates were NOT checked: the input of this hook names a state file, but neither jq nor python3 could read it."
            if command -v jq &>/dev/null; then
                printf '{"decision":"block","reason":"%s"}\n' "$_WHY Write the state again."
                printf '%s\n' "$_WHY Write the state again." >&2
                exit 2
            fi
            printf '{"systemMessage":"%s"}\n' "$_WHY Install jq (REQ-E-06)."
            exit 0 ;;
    esac
    shopt -u nocasematch
fi

# Only the two names that the schemas define, whatever way leads there: on a disk that ignores case another spelling is the
# same file, and a link may lead to one. Asked is whether it IS that file, so a file that only looks like it is left alone.
_find_state_file() {
    local at="$1" to name i
    for (( i=0; i<40; i++ )); do
        case "${at##*/}" in conductor-state.json|workflow-state.json) FILE_PATH="$at"; return 0 ;; esac
        _dir_of "$at"
        for name in conductor-state.json workflow-state.json; do
            if [ "$_DIR/$name" -ef "$at" ]; then FILE_PATH="$_DIR/$name"; return 0; fi
        done
        [ -L "$at" ] || return 1
        to="$(readlink "$at" 2>/dev/null)" && [ -n "$to" ] || {
            _note "The phase gates were NOT checked: $at is a link, and where it leads could not be read. If it is a state file, write it again."
            return 1
        }
        case "$to" in /*) at="$to" ;; *) at="$_DIR/$to" ;; esac
    done
    return 1
}
_find_state_file "$FILE_PATH" || { _flush_notes; exit 0; }

# File must exist to validate
if [ ! -f "$FILE_PATH" ]; then
    exit 0
fi

# Where a state file that is a link leads: the phase on record is kept beside the real file, so that a write through the
# link and one to the file itself are judged by one record. The last folder on the way in which it has a state file's
# name counts; a target of another name keeps the link's own folder.
_dir_of "$FILE_PATH"; LINK_DIR="$_DIR" REAL_DIR="$_DIR"
_find_real_dir() {
    local at="$FILE_PATH" to i
    for (( i=0; i<40; i++ )); do
        [ -L "$at" ] || return 0
        to="$(readlink "$at" 2>/dev/null)" && [ -n "$to" ] || {
            _note "Where the link $at leads could not be read, so the phase on record in $REAL_DIR counts."
            return 0
        }
        _dir_of "$at"
        case "$to" in /*) at="$to" ;; *) at="$_DIR/$to" ;; esac
        case "${at##*/}" in conductor-state.json|workflow-state.json) _dir_of "$at"; REAL_DIR="$_DIR" ;; esac
    done
}
_find_real_dir

# Two state files that both name a run: nothing passes in this folder (lib/state_runs.py says why and what to do).
# Python starts only when both files are there. A check that cannot run is reported, like every other one here.
_one_run() {
    local dir a b said rc=0
    _dir_of "$1"; dir="$_DIR"; a="$dir/conductor-state.json"; b="$dir/workflow-state.json"
    { [ -e "$a" ] || [ -L "$a" ]; } && { [ -e "$b" ] || [ -L "$b" ]; } || return 0
    said="$(python3 -I "$SCRIPT_DIR/lib/state_runs.py" "$dir" 2>/dev/null)" || rc=$?
    [ "$rc" -eq 0 ] && return 0
    [ "$rc" -eq 3 ] && _block "$(jq -cn --arg r "$said" '{decision:"block", reason:("Blocked: " + $r + ".")}')"
    _note "NOT CHECKED whether two state files name a run in $dir (lib/state_runs.py, exit $rc): with two, the phase on record may be the other run's."
}

# Validate JSON syntax first, but ask about two runs before: a file that cannot be read may name one
if command -v jq &>/dev/null; then
    _one_run "$FILE_PATH"
    [ "$REAL_DIR" -ef "$LINK_DIR" ] || _one_run "$REAL_DIR/conductor-state.json"
    if ! _JQ_SAID="$(jq empty "$FILE_PATH" 2>&1)"; then
        # Other tools may read what jq refuses (half a surrogate pair, a deep nesting): such a state goes on being used, so
        # it must not pass unchecked. What nothing can read (half-written, broken) opens no phase and is only reported.
        _JQ_SAID="$(printf '%s' "${_JQ_SAID:-it failed}" | LC_ALL=C tr -cd '\040-\176' | cut -c1-200)" || _JQ_SAID="it failed"
        if python3 -I -c '
import json, sys
sys.path.insert(0, sys.argv[2])
from state_runs import RUN_KEYS
try:
    state = json.loads(open(sys.argv[1], "rb").read(), parse_int=str)
except RecursionError:
    sys.exit(0)
sys.exit(0 if isinstance(state, dict) and any(state.get(k) not in (None, "") for k in RUN_KEYS) else 1)
' "$FILE_PATH" "$SCRIPT_DIR/lib" 2>/dev/null; then
            _block "$(jq -cn --arg f "$FILE_PATH" --arg e "$_JQ_SAID" '{decision:"block", reason:"The phase gates cannot be checked: jq cannot read \($f) (\($e)), but other tools can. Usual causes: half of a surrogate pair, such as a cut emoji (\\ud83d without its second half), or a very deep nesting. Write the state without it. If jq names no place in the file, write the state again."}')"
        fi
        _note "WARNING: ${FILE_PATH##*/} cannot be read as JSON (jq: $_JQ_SAID). The phase gates were NOT checked for this write, and its phase is not on record. Repair the file."
        _flush_notes
        exit 0
    fi
fi

# Validate against schema using python3 + jsonschema (if available)
if python3 -c "import os, sys; sys.path[:] = [p for p in sys.path if p and os.path.realpath(p) != os.getcwd()]; import jsonschema" 2>/dev/null && [ -f "$SCHEMA_FILE" ]; then
    # Paths go in through argv, never into the Python source: a quote in a
    # directory name must not be able to run code in this hook.
    VALIDATION_RESULT="$(python3 -c 'import os, sys; sys.path[:] = [p for p in sys.path if p and os.path.realpath(p) != os.getcwd()]
import json, sys
try:
    from jsonschema import validate, ValidationError
    with open(sys.argv[1]) as f:
        instance = json.load(f)
    with open(sys.argv[2]) as f:
        schema = json.load(f)
    validate(instance=instance, schema=schema)
    print("valid")
except ValidationError as e:
    print(f"invalid: {e.message}")
except Exception as e:
    print(f"error: {e}")
' "$FILE_PATH" "$SCHEMA_FILE" 2>/dev/null)" || true

    case "$VALIDATION_RESULT" in
        valid)
            # Silent success
            ;;
        invalid:*)
            REASON="${VALIDATION_RESULT#invalid: }"
            _note "WARNING: conductor-state.json schema validation failed: ${REASON}"
            ;;
        *)
            # Schema validation not critical — don't block
            _note "NOT CHECKED against the schema: ${VALIDATION_RESULT:-python3 failed}."
            ;;
    esac
elif command -v jq &>/dev/null && [ -f "$SCHEMA_FILE" ]; then
    # Fallback: basic required field check with jq
    MISSING="$(jq -r '
        [
            (if .project_name then empty else "project_name" end),
            (if .initiated_at then empty else "initiated_at" end),
            (if .last_updated then empty else "last_updated" end),
            (if .current_phase then empty else "current_phase" end),
            (if .current_step then empty else "current_step" end),
            (if .task_queue then empty else "task_queue" end),
            (if .completed_tasks then empty else "completed_tasks" end),
            (if .verification_status then empty else "verification_status" end)
        ] | join(", ")
    ' "$FILE_PATH" 2>/dev/null)" || _note "NOT CHECKED whether required fields are missing: jq failed."

    if [ -n "$MISSING" ]; then
        _note "WARNING: conductor-state.json missing required fields: ${MISSING}"
    fi
fi

# ============================================================================
# PHASE TRANSITION GATE ENFORCEMENT
# Blocks invalid phase transitions for blocking tiers (STANDARD/MAJOR/CRITICAL).
# Advisory warnings only for MINOR/TRIVIAL.
# Fail-open on any error in this section's own logic.
# ============================================================================

# Phase gates: which gates must be satisfied before transitioning FROM this phase.
# Runtime mirror of schemas/gate-contract.json (contract_version 2.0.0), process version 1.
#
# NOTE (intentional): there are no fractional rows (0.5 / 2.5 / 3.5 / 5.5 / 5.6 / 5.7).
# Fractional phases are sub-steps; their gates fire at the parent integer phase exit
# (post_supply_chain is authored at 5.7 and gates the exit of phase 5). That exit is
# the write that leaves the parent phase: N -> N+1 directly, or N.x -> N+1 when the
# workflow went through a sub-step. A move between sub-steps of the same phase
# enforces nothing.
PHASE_GATES="
1:post_ciso,post_extraction
2:spec_alignment,post_architect,post_qa
3:builder_readback,post_implementation,hardening,adversarial_review
4:pre_release,post_pentest
5:post_documentation,post_supply_chain
6:post_deployment
7:completeness_validation
"
# The same for a run of process version 2, which exists in the dev domain only.
PHASE_GATES_V2="
1:phase1_ready,post_ciso
2:spec_alignment,post_architect,post_qa,post_extraction
3:builder_readback,post_implementation,hardening,adversarial_review
4:pre_release,post_pentest
5:post_documentation,post_supply_chain
6:post_deployment
7:completeness_validation
"
# Of those, the gates that one design review passes, and the sections it has to cover.
DESIGN_REVIEW_GATES=" post_extraction post_architect spec_alignment "
DESIGN_REVIEW_SECTIONS='["requirements","security","architecture","alignment"]'
ACTIVE_GATES="$PHASE_GATES" PROCESS=1 PLAN_COUNTS=""

# Optional phases (gate-contract.json, post_deployment: "Phase 6 is optional; if never
# entered, no 6-exit transition occurs and the gate never fires"). A forward jump
# that passes OVER an optional phase (5 -> 7) does not leave it, so that phase's exit
# gates are dropped from the jump's range -- but ONLY when nothing shows the phase was
# ever entered (_phase_entered). Every other phase in the range keeps its gates, and a
# transition out of the optional phase itself (6 -> 7, 6.5 -> 7) is enforced as before.
OPTIONAL_PHASES=" 6 "

# A list of gates is never read through a here-string or a subshell: when either fails, as with a full disk, the list is
# empty and reads as "no gate required". The functions below set variables, and lists are split by the shell itself.

# Record that phase $1 was observed. Sticky: never removed by this hook, so a later
# rollback (6 -> 5) cannot hide that the phase ran. Never writes through a symlink.
# Fail-open: never blocks a state write.
_mark_phase_entered() {
    local m
    m="$CACHE_DIR/phase_entered_$1"  # kept beside the phase cache
    [ -e "$m" ] || [ -L "$m" ] && return 0
    : 2>/dev/null > "$m" || true
    chmod 600 "$m" 2>/dev/null || true
    return 0
}

# True when anything shows optional phase $1 was entered. FAILS CLOSED: any signal
# counts, and only the absence of every signal lets its gates drop.
#   1. This hook observed a write at that phase (the marker; a symlink counts too).
#      This is the primary signal: it comes from every state write the hook saw, not
#      from a record a workflow may or may not keep.
#   2. The state records the phase: verification_status_phase_<N> or
#      phase_<N>_completed_at set, or <N> listed in phases_completed /
#      completed_phases.
#   3. Any exit gate of the phase has a recorded status, whatever its value: a gate
#      that was started is judged, so a failed or skipped one still blocks.
# A state record can only ADD enforcement here, never remove it: absent records prove
# nothing (state history and handoffs are optional, and many runs keep neither).
# With no phase on record for this run (a new clone, a deleted cache, another run's folder) the marker may be
# elsewhere or gone, so its absence shows nothing either: the phase counts as entered.
_phase_entered() {
    local n="$1" state_file="$2" g m said
    [ -z "${ASK_OPTIONAL:-}" ] || return 0
    for m in "$CACHE_DIR/phase_entered_$n" "$LINK_CACHE/phase_entered_$n"; do
        { [ -e "$m" ] || [ -L "$m" ]; } && return 0
    done
    said="$(jq --arg n "$n" '
        (.["verification_status_phase_" + $n]? != null)
        or (.["phase_" + $n + "_completed_at"]? != null)
        or ([(.phases_completed?, .completed_phases?) | arrays | .[]
             | select((type == "number" and . == ($n | tonumber))
                      or (type == "string" and test("^\\s*0*" + $n + "(\\.0*)?\\s*$")))]
            | length > 0)' "$state_file" 2>/dev/null)" || return 0
    [ "$said" = "false" ] || return 0  # when jq fails, nothing shows that the phase was not entered
    _gates_for_range "$n" "$n"
    for g in ${RANGE_GATES//,/ }; do
        [ "$(_gate_status "$state_file" "$g")" != "null" ] && return 0
    done
    return 1
}

# $1 comma list of gates, $2 prev phase, $3 curr phase, $4 state file.
# Sets KEPT_GATES, the list without the exit gates of each optional phase the
# jump passes OVER (strictly between intpart($2) and intpart($3)) that was never
# entered, and SKIPPED_OPTIONAL, "<phase>:<gate>,..." naming what was dropped (empty when nothing was).
_drop_unentered_optional() {
    local from="${2%%.*}" to="${3%%.*}" n g
    KEPT_GATES="" SKIPPED_OPTIONAL=""
    local drop=","
    for n in $OPTIONAL_PHASES; do
        [ "$from" -lt "$n" ] && [ "$to" -gt "$n" ] || continue
        _phase_entered "$n" "$4" && continue
        _gates_for_range "$n" "$n"
        [ -z "$RANGE_GATES" ] && continue
        drop="${drop}${RANGE_GATES},"
        SKIPPED_OPTIONAL="${SKIPPED_OPTIONAL}${SKIPPED_OPTIONAL:+,}${n}:${RANGE_GATES}"
    done
    for g in ${1//,/ }; do
        case "$drop" in *",${g},"*) continue ;; esac
        KEPT_GATES="${KEPT_GATES}${KEPT_GATES:+,}${g}"
    done
}

# Domains that are explicitly known NOT to be dev. Anything else — including an
# absent, empty, null or unrecognised domain — is treated as dev (fail closed).
# Kernel schema: domain "Absence defaults to 'dev' for backward compatibility".
KNOWN_NON_DEV_DOMAINS=" soc clue clue-soc "

# A7 / NC-13. Initiators that identify a DEV workflow. A state that declares a
# known non-dev domain while one of these authored it is the hazard NC-13 names:
# self-declared applicability with no cross-check is an honour system, not an
# access-control decision. The list is explicit and the check FAILS OPEN — an
# absent, empty or unrecognised initiator is never a mismatch, because the field
# does not exist in any state file written before A7 and a note on absence would
# fire on every write of every workflow immediately.
DEV_WORKFLOW_INITIATORS=" conductor-dev:conduct bulletproof-conductor-dev:conduct "

# False for a number that no phase has: past 8 (what follows phase 7), or longer than 16 characters. Asked before anything
# is computed with it: bash would wrap it around to another phase, or count up to it until the hook is stopped.
_phase_in_range() {
    case "$1" in ""|*[!0-9.[:space:]]*) return 0 ;; esac  # no number: _norm_phase has the say
    [ "${#1}" -le 16 ] || return 1
    local p="${1//[[:space:]]/}"
    p="${p%%.*}"
    [ "$((10#0$p))" -le 8 ]
}

# Normalise a phase token: trim whitespace, accept only integers or decimals,
# then CANONICALISE so that every spelling of one phase produces one token.
# Anything else (empty, "phase_4_verification", "3;rm -rf") normalises to "".
#
# H1: "3.0", "03" and "3" are the same phase. Before canonicalisation they were
# carried through verbatim and the PHASE_GATES lookup (grep "^${PREV}:") matched
# no row, so a transition out of "3.0" enforced nothing — silent unenforcement.
#   3.0 -> 3 | 03 -> 3 | 2.50 -> 2.5 | 0.5 -> 0.5 | 3.00 -> 3
_norm_phase() {
    local p="${1:-}"
    _phase_in_range "$p" || return 0
    p="${p//[[:space:]]/}"
    [[ "$p" =~ ^[0-9]+(\.[0-9]+)?$ ]] || return 0
    local int="${p%%.*}" frac=""
    [[ "$p" == *.* ]] && frac="${p#*.}"
    int=$((10#$int))                       # strip leading zeros
    frac="${frac%"${frac##*[!0]}"}"        # strip trailing zeros
    if [ -n "$frac" ]; then
        printf '%s.%s' "$int" "$frac"
    else
        printf '%s' "$int"
    fi
    return 0
}

# True when $1 > $2. Both arguments must already be canonical (_norm_phase).
# Pure bash: compare integer parts, then zero-padded fractional parts.
_phase_gt() {
    local ai bi af bf
    ai="${1%%.*}"; bi="${2%%.*}"
    af=""; bf=""
    [[ "$1" == *.* ]] && af="${1#*.}"
    [[ "$2" == *.* ]] && bf="${2#*.}"
    if [ "$ai" -ne "$bi" ]; then
        [ "$ai" -gt "$bi" ]
        return
    fi
    while [ "${#af}" -lt "${#bf}" ]; do af="${af}0"; done
    while [ "${#bf}" -lt "${#af}" ]; do bf="${bf}0"; done
    [ -z "$af" ] && return 1
    [ "$((10#0$af))" -gt "$((10#0$bf))" ]
}

# Sets RANGE_GATES: the gates required to leave every integer phase in [$1 .. $2], comma-joined.
_gates_for_range() {
    local row
    RANGE_GATES=""
    for row in $ACTIVE_GATES; do
        [ "${row%%:*}" -lt "$1" ] || [ "${row%%:*}" -gt "$2" ] || RANGE_GATES="${RANGE_GATES}${RANGE_GATES:+,}${row#*:}"
    done
}

# Returns 1 when jq fails, which is no state without a phase ("none"), and 2 for a number that no phase has.
# N3 shape coverage. Resolves:
#   {"current_phase": {"number": 3}}  -> 3      (canonical object form)
#   {"current_phase": 4}              -> 4      (bare integer, kernel oneOf[2])
#   {"current_phase": "phase_4_x"}    -> ""     (bare STRING, kernel oneOf[1])
#
# !!! KNOWN-UNENFORCED SHAPE !!!
# A bare-STRING current_phase is schema-legal (workflow-state.schema.json
# current_phase.oneOf[1]) and resolves to NO phase number here, so NO gate is
# enforced across such a transition. This is deliberate and tested
# (tests/test-gate-contract.sh :: bare_string_current_phase_is_unenforced):
# a string phase id carries no ordering, so there is no "previous phase" row to
# look up. Legacy state files only. Tracked as REQ-E-10 — do not silently
# "fix" this by string-matching phase names; that would invent an ordering the
# schema does not define.
_read_phase() {
    local raw
    raw="$(jq -rn '[inputs] | if . == [] then "none" else .[] | (.current_phase?.number? // (.current_phase? | numbers) // "none")
                   | if type == "number" and (. < 0 or . >= 9) then "99" else . end end' "$1" 2>/dev/null)" && [ -n "$raw" ] || return 1
    _phase_in_range "$raw" || return 2
    _norm_phase "$raw"
}

_read_tier() {
    local raw
    raw="$(jq -r '(.tier? // (.governance?|objects|.conductor_tier?) // "") | if type == "string" then . else "" end' "$1" 2>/dev/null)" || raw=""
    case "$raw" in
        # CRITICAL is in the kernel tier enum (not the dev enum, REQ-E-09). It is
        # listed explicitly so it maps to blocking by name, not by fall-through.
        TRIVIAL|MINOR|STANDARD|MAJOR|CRITICAL) printf '%s' "$raw" ;;
        *) printf 'MAJOR' ;;   # unknown / absent / non-string tier -> fail closed
    esac
}

# True for the two tiers whose gates only warn. Any other word, and none, is blocking.
_is_advisory() { case "$1" in MINOR|TRIVIAL) return 0 ;; esac; return 1; }

# Read a gate's status, failing closed on non-string values.
# An object/array/boolean/number under a gate path can never satisfy a gate: it is
# rendered as "<non-string:TYPE>" so the block reason names what was actually found.
_gate_status() {
    local state_file="$1" gate="$2" expr said round
    if [ "$PROCESS" = 2 ]; then
        case "$gate" in phase1_ready) _phase1_status "$state_file"; return 0 ;; esac
        case "$DESIGN_REVIEW_GATES" in *" $gate "*)
            expr=".verification_status?.\"${gate}\"?"
            [ "$gate" != "spec_alignment" ] || expr='.spec_alignment?.verdict?'
            said="$(_gate_text "$state_file" "$expr")"
            if _gate_satisfied "$said" "$gate" blocking; then
                round="$(_design_round "$state_file" "$gate")" || round="(the recorded design review could not be read)"
                said="$said${round:+ $round}"
            fi
            printf '%s' "$said"
            return 0 ;;
        esac
    fi
    case "$gate" in
        # ALIGNED counts only when the critic's last recorded review of Phase 2 (review-budget.py round) says so.
        # A round without a verdict (an older kernel) does not: the reviewer may have said AMBIGUOUS.
        spec_alignment)      expr='.spec_alignment?.verdict? as $said
            | ([.review_budget?.gates?[]? | objects | select(.gate? == "spec_alignment" and (.phase? | tostring) == "2") | .history? | arrays | .[] | objects]
               | sort_by(.at? | tostring) | last) as $last
            | if $said != "ALIGNED" then $said
              elif $last == null then "ALIGNED without a recorded review"
              elif ($last.reviewer? | tostring | ascii_downcase | split(":") | last) != "critic" then "ALIGNED without a review by the critic"
              elif $last.verdict? != "ALIGNED" then "ALIGNED against the last recorded review"
              else $said end' ;;
        builder_readback)    expr='.builder_readback?.verdict?' ;;
        hardening)           expr='.hardening?.status?' ;;
        adversarial_review)  expr='(.adversarialReview?.status? // .adversarial_review?.status?)' ;;
        *)                   expr=".verification_status?.\"${gate}\"?" ;;
    esac
    _gate_text "$state_file" "$expr"
}

_gate_text() {
    jq -r "( $2 ) as \$v
           | if   \$v == null        then \"null\"
             elif (\$v|type) == \"string\" then \$v
             else \"<non-string:\" + (\$v|type) + \">\" end" \
        "$1" 2>/dev/null || printf '<unreadable: jq failed>'
}

# The files that the kernel's scripts keep about a run, beside the real state file. A link on the way there counts as none.
_runs_file() {
    RUNS_FILE="$REAL_DIR/.conductor/runs/$1"
    [ ! -L "$REAL_DIR/.conductor" ] && [ ! -L "$REAL_DIR/.conductor/runs" ] && [ ! -L "$RUNS_FILE" ] && [ -f "$RUNS_FILE" ]
}

# The names of a run, as scripts/record-run.py (_identities) reads them; without any it is the run without a name.
JQ_RUN='def ids: [.workflow_id?, .initiated_at?, .session_started_at?, .started_at?, .created_at? | strings | select(. != "")]
            | if . == [] then [""] else . end;
        def shares($a; $b): any($a[]; . as $x | $b | index([$x]) != null);'

_sha_of() {
    local said
    if command -v shasum >/dev/null 2>&1; then said="$(shasum -a 256 < "$1" 2>/dev/null)" || return 1
    else said="$(sha256sum < "$1" 2>/dev/null)" || return 1; fi
    said="${said%% *}"
    [ "${#said}" -eq 64 ] && printf '%s' "$said"
}

# Process version 2, the way out of phase 1: "true" when record-run.py phase1-check found this run ready and what it and
# POST-CISO read is as it was: the source, BRD-tracker.json, docs/security-review.md and the security and privacy rules (id,
# kind and text; the rest of a rule is added in phase 2). What the state itself says about it is never asked.
_phase1_status() {
    local said tracker source review design="$REAL_DIR/.conductor/design.json"
    [ -f "$design" ] || design=/dev/null
    _runs_file design-phase1.json || { printf 'not on record'; return 0; }
    said="$(jq -rn --slurpfile s "$1" --slurpfile r "$RUNS_FILE" --slurpfile d "$design" "$JQ_RUN"'
        def plan: [.[]? | objects | select(.kind == "security" or .kind == "privacy") | {id, kind, rule}] | sort;
        ($s[0] | ids) as $ids
        | [$r[0].workflows? | objects | .[] | objects | select(.workflow? as $w | $ids | index([$w]) != null)] as $mine
        | if $mine == [] then "not on record"
          elif any($mine[]; .phase1_ready? != true) then "false"
          elif ($mine | length) > 1 or any($mine[]; [.tracker_sha256?, .source?.sha256?, .security_review_sha256?, .source?.path?] | any(.[]; type != "string"))
            or ($mine[0].security_plan? | type) != "array" then "not readable"
          elif ($mine[0].security_plan | plan) != ($d[0].rules? | plan)
          then "out of date (a security or privacy rule changed after the check)"
          else $mine[0] | "\(.tracker_sha256) \(.source.sha256) \(.security_review_sha256) \(.source.path)" end' 2>/dev/null)" || said="not readable"
    case "$said" in "not "*|"out of date "*|false|"") printf '%s' "${said:-not readable}"; return 0 ;; esac
    tracker="${said%% *}"; said="${said#* }"; source="${said%% *}"; said="${said#* }"; review="${said%% *}"; said="${said#* }"
    case "/$said/" in //*|*/../*) printf 'not readable'; return 0 ;; esac
    if [ "$(_sha_of "$REAL_DIR/BRD-tracker.json")" != "$tracker" ]; then printf 'out of date (BRD-tracker.json changed after the check)'
    elif [ "$(_sha_of "$REAL_DIR/$said")" != "$source" ]; then printf 'out of date (the source changed after the check)'
    elif [ "$(_sha_of "$REAL_DIR/docs/security-review.md")" != "$review" ]; then printf 'out of date (docs/security-review.md changed after the check)'
    else printf 'true'; fi
}

# Process version 2: why the last recorded design review of this run does not back gate $2; nothing when it does. Only the
# copy in review-rounds.json is asked: what somebody writes into the state is no review. Nor is a round of another phase.
_design_round() {
    _runs_file review-rounds.json || { printf 'without a recorded design review'; return 0; }
    jq -rn --slurpfile s "$1" --slurpfile r "$RUNS_FILE" --arg g "$2" --argjson need "$DESIGN_REVIEW_SECTIONS" '
        def named($k): .[$k]? | strings | select(. != "");
        def same($a; $b; $keys): [$keys[] as $k | ($a | named($k)) as $x | ($b | named($k)) as $y | $x == $y];
        ($r[0].run? // {}) as $run
        | (same($s[0]; $run; ["workflow_id", "initiated_at"])
           | if . == [] then same($s[0]; $run; ["session_started_at", "started_at", "created_at"])[:1] else . end) as $same
        | ([$r[0].review_budget?.gates?["2:design_review"]? | objects | . as $of | $of.history? | arrays | .[] | objects
            | . + {_of: $of.source_round?}] | sort_by(.at? | tostring) | last) as $last
        | if $same == [] or ($same | all | not) or $last == null then "without a recorded design review"
          elif ($last.reviewer? | tostring | ascii_downcase | split(":") | last) != "critic" then "without a design review by the critic"
          elif $last.verdict? != "PASS" or $last.alignment? != "ALIGNED" then "against the last recorded design review"
          elif ($last.sections? | type) != "array" or ($need - $last.sections) != [] then "with a design review that lacks a section (\($need - ($last.sections? | arrays // []) | join(", ")))"
          elif ($last.round? | type) != "number" or ($last._of? | objects | .[$g]?) != $last.round then "without being named by the last recorded design review"
          else empty end' 2>/dev/null
}

# A run keeps the process version it began with. Sets PROCESS and ACTIVE_GATES for this write, and PLAN_COUNTS when a plan that
# its own builder recorded is enough to build. record-run.py writes the pin; here it is only read.
_process_version() {
    local said pin="" file="$REAL_DIR/.conductor/runs/gate-status.json"
    said="$(jq -r 'if type == "object" and has("process_version") then .process_version else 1 end
                   | if . == 1 then "1" elif . == 2 then "2" else "other" end' "$1" 2>/dev/null)" || said="other"
    [ "$said" != "other" ] || _refuse_version "process_version in the state must be the number 1 or 2, or absent, which is 1."
    if _runs_file gate-status.json; then
        pin="$(jq -rn --argjson v "$said" --slurpfile s "$1" --slurpfile p "$file" "$JQ_RUN"'
            def words: type == "array" and all(.[]; type == "string");
            ($s[0] | ids) as $ids
            | if ($p | length) != 1 or ($p[0] | type) != "object" then "unreadable" else $p[0] end
            | if . == "unreadable" then . else
                [to_entries[] | select(.key | startswith("_process_version:")) | .value] as $pins
                | if any($pins[]; type != "object" or (.version != 1 and .version != 2) or (.workflows | words | not)) then "unreadable"
                  else ([$pins[] | select(.version != $v and shares((.workflows | if . == [] then [""] else . end); $ids))] | first) as $other
                  | if $other != null then "other \($other.version)"
                    elif has("_major_runs") and ((._major_runs | words | not) or shares(._major_runs; $ids)) then "major"
                    else "fits" end end end' 2>/dev/null)" && [ -n "$pin" ] || pin="unreadable"
    elif [ -e "$file" ] || [ -L "$file" ] || [ -L "$REAL_DIR/.conductor" ] || [ -L "$REAL_DIR/.conductor/runs" ]; then
        pin="unreadable"
    fi
    case "$pin" in
        "other "*) _refuse_version "This run began with process version ${pin#other } and keeps it (the state says $said). Put process_version back; only a new workflow can have another." ;;
        unreadable) [ "$said" = 1 ] || _refuse_version "$file cannot be read, so nothing shows which process version the run began with. A person looks at it, then deletes it." ;;
    esac
    [ "$said" = 2 ] && [ "$DOMAIN" = "dev" ] || return 0
    PROCESS=2 ACTIVE_GATES="$PHASE_GATES_V2"
    [ "$TIER" != "STANDARD" ] || [ "$pin" = "major" ] || PLAN_COUNTS=1
}

_refuse_version() {
    BLOCK_HINT=""
    _block "$(jq -cn --arg r "$1" '{decision:"block", reason:"Process version refused: \($r)"}')"
}

# CISO C2 — fail-closed domain guard.
# Dev-domain-only gates are enforced when .domain is "dev", absent, empty, null, or
# any unrecognised value. They are shed ONLY when .domain is an explicitly known
# non-dev domain. Comparison is trimmed and case-insensitive ("DEV", " Dev " -> dev).
# The EFFECTIVE domain: "dev" for absent/empty/null/unrecognised values (fail
# closed), otherwise the matched known non-dev domain in canonical lower case.
# Single source of truth for both the gate guard and the H2 downgrade check.
_effective_domain() {
    local domain
    domain="$(jq -r '(.domain? // "") | if type == "string" then . else "" end' "$1" 2>/dev/null)" || domain=""
    domain="$(printf '%s' "$domain" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]')"
    [ -z "$domain" ] && { printf 'dev'; return 0; }
    case "$KNOWN_NON_DEV_DOMAINS" in
        *" ${domain} "*) printf '%s' "$domain"; return 0 ;;
    esac
    printf 'dev'
}

# A7 Step 3 (consumer half of NC-13). The producer is commands/conduct.md in both
# dev roots, which writes verification_status.workflow_initiator at state init.
# Returns the trimmed, lower-cased initiator, or the empty string when the field
# is absent, empty, null or not a string — all of which mean "nothing to compare".
# Returns 1 when it could not be read.
_workflow_initiator() {
    local v
    v="$(jq -r '(.verification_status.workflow_initiator? // "") | if type == "string" then . else "" end' "$1" 2>/dev/null)" || return 1
    printf '%s' "$v" | tr '[:upper:]' '[:lower:]' | tr -d '[:space:]'
}

_gate_applicable() {
    local gate="$1" state_file="$2"
    case "$gate" in
        hardening|adversarial_review) ;;
        *) return 0 ;;
    esac
    [ "$DOMAIN" = "dev" ]   # non-dev -> shed
}

# $1 = observed status, $2 = gate id, $3 = blocking|advisory
_gate_satisfied() {
    local status="$1" gate="$2" mode="$3"
    case "$gate" in
        spec_alignment)     [ "$status" = "ALIGNED" ] ;;
        builder_readback)   [ "$status" = "PROCEED" ] || { [ "$status" = "PLAN_RECORDED" ] && [ -n "$PLAN_COUNTS" ]; } ;;
        phase1_ready)       [ "$status" = "true" ] ;;
        # conduct.md: "Never record a skipped gate as a pass." skipped_unavailable
        # and skipped_operator_override must NOT satisfy either of these.
        hardening)          [ "$status" = "completed" ] ;;
        adversarial_review) [ "$status" = "completed" ] ;;
        *)
            # CISO C1: "skipped" is NOT satisfying on a blocking path. It stays
            # satisfying on the advisory path only, where verification-gates.md
            # defines skip as the legitimate MINOR/TRIVIAL gate mode and nothing
            # is ever blocked anyway.
            if [ "$status" = "pass" ] || [ "$status" = "advisory_pass_with_findings" ]; then
                return 0
            fi
            [ "$mode" = "advisory" ] && [ "$status" = "skipped" ]
            ;;
    esac
}

# NC-5 support: the identity of the state write currently being processed.
#
# A digest of (mtime_ns, size, sha256-of-first-4KiB) of the state file, taken at
# evaluation time. Two hook copies firing on the SAME write see the same file with
# the same mtime, size and content, so they compute the SAME id; a genuinely later
# write changes at least one of the three and computes a different one. All three
# inputs are needed — a same-size rewrite with an identical 4KiB prefix would
# otherwise collide.
#
# Prints the EMPTY STRING on any failure (no sha tool, no usable stat, unreadable
# file). Callers treat an empty id as "no write identity known" and fall back to
# the pre-A2 behaviour, which is what A2 Step 4 requires: a degraded environment
# must never block, crash or downgrade.
_write_identity() {
    local f="$1" sha meta head_hash blob
    if command -v shasum >/dev/null 2>&1; then
        sha="shasum -a 256"
    elif command -v sha256sum >/dev/null 2>&1; then
        sha="sha256sum"
    else
        printf ''; return 0
    fi
    # BSD/macOS first (%Fm is mtime with fractional seconds), then GNU. The two
    # are mutually exclusive: `stat -c` is rejected outright by BSD stat, and
    # `stat -f` means "filesystem" to GNU stat, so each failure is total and the
    # fallback is unambiguous.
    meta="$(stat -f '%Fm %z' "$f" 2>/dev/null)" || meta=""
    [ -n "$meta" ] || meta="$(stat -c '%.9Y %s' "$f" 2>/dev/null)" || meta=""
    [ -n "$meta" ] || { printf ''; return 0; }
    # shellcheck disable=SC2086  # $sha is a fixed internal value, deliberately split
    head_hash="$(head -c 4096 "$f" 2>/dev/null | $sha 2>/dev/null)" || head_hash=""
    head_hash="${head_hash%% *}"
    [ -n "$head_hash" ] || { printf ''; return 0; }
    # shellcheck disable=SC2086
    blob="$(printf '%s %s' "$meta" "$head_hash" | $sha 2>/dev/null)" || blob=""
    blob="${blob%% *}"
    case "$blob" in
        ""|*[!0-9a-f]*) printf '' ;;
        *)              printf '%s' "$blob" ;;
    esac
    return 0
}

# True when $1 is a usable write identity: lower-case hex, at least 16 chars.
# Anchored by construction — the `*[!0-9a-f]*` arm rejects ANY position, unlike a
# prefix glob. A cache field that fails this is "unknown", never "trusted".
_valid_write_id() {
    case "${1:-}" in
        ""|*[!0-9a-f]*) return 1 ;;
    esac
    [ "${#1}" -ge 16 ]
}

# Which run a state file names, as one word for the phase record: `initiated_at`, else `session_started_at` (the schema's
# other name for it), and `workflow_id`. Empty when it has none of them as text. scripts/record-run.py (_run_token) builds the same.
_run_token() {
    jq -r 'def text: strings | select(test("\\S"));
           [([.initiated_at, .session_started_at | text] | .[:1][]), (.workflow_id | text)]
           | if . == [] then empty else . end | join("\n") | @base64' "$1" 2>/dev/null || true
}

# H3: write the cache atomically — mktemp in the cache dir, then mv -f into place,
# so a concurrent reader sees either the whole old line or the whole new one and
# never a half-written token. The symlink check is repeated immediately before the
# replace: mv -f REPLACES a symlink rather than writing through it, but a symlink
# planted after the earlier read would otherwise survive as the cache path.
#
# A2/NC-5: the line carries SIX fields, not three —
#   <phase> <tier> <domain> <prev_phase> <write_id> <run>
# Field 6 is the run that the line belongs to (_run_token); a state without an id leaves it out, as older copies do.
# Fields 4 and 5 are what make concurrent evaluation order-independent. Field 4 is
# the phase this write transitioned FROM (normalised exactly as field 1, literal
# "-" when there was none); field 5 identifies the write that advanced the cache.
# A peer copy that finds its own write's id in field 5 takes field 4 as PREV_PHASE
# and re-evaluates the same transition under its own table instead of concluding
# "no transition". Three fields could not express this: field 1 is the phase the
# cache moved TO, and there was nowhere to record the phase it moved FROM.
#
# $1 phase, $2 tier, $3 effective domain, $4 prev phase, $5 write id, $6 run.
# Returns 1 when the line is not in place. The record itself is not read back: a peer copy may have replaced it by now.
_write_cache() {
    local tmp line
    line="$(printf '%s %s %s %s %s%s' "$1" "$2" "$3" "${4:--}" "${5:--}" "${6:+ $6}")"
    [ ! -d "$PHASE_CACHE_FILE" ] || return 1  # mv would put the line into the folder
    tmp="$(mktemp "${CACHE_DIR}/.phase.XXXXXX" 2>/dev/null)" || return 1
    if printf '%s\n' "$line" 2>/dev/null > "$tmp" && [ "$(cat "$tmp" 2>/dev/null)" = "$line" ]; then
        chmod 600 "$tmp" 2>/dev/null || true
        if { [ ! -L "$PHASE_CACHE_FILE" ] || rm -f "$PHASE_CACHE_FILE" 2>/dev/null; } \
           && mv -f "$tmp" "$PHASE_CACHE_FILE" 2>/dev/null; then
            return 0
        fi
    fi
    rm -f "$tmp" 2>/dev/null || true
    return 1
}

# What the record is about: phase, tier, domain and run of the state file as it is now, as one line.
_state_facts() {
    local phase
    phase="$(_read_phase "$1")" || return 1
    printf '%s %s %s %s' "$phase" "$(_read_tier "$1")" "$(_effective_domain "$1")" "$(_run_token "$1")"
}

# The one end of a write that passed. $1 is what was judged (as _state_facts prints it), the rest as for _write_cache.
# It ends in exactly one of:
#   saved     the record holds the judged phase, and the state still says the same. Compared are the four facts, not the
#             file: the audit emitter and formatters rewrite it without changing them.
#   marked    the hook says that the phase is not on record, and NOT_SAVED_FILE keeps an older record from counting until
#             a save succeeds. Where that file cannot be put, the older record is deleted, or there is no folder for one.
#   blocked   neither is possible.
# When another write came in between whose own hook has already saved it, the record is right and nothing is left to do.
_save_phase() {
    local judged="$1" now _p _t _d _x _y _r why
    shift
    why="could not be saved in $PHASE_CACHE_FILE (folder or file not writable, or disk full)"
    if [ "$(_state_facts "$STATE_FILE")" = "$judged" ]; then
        if _write_cache "$@"; then
            # Asked again: a write that landed since then may have been saved before this one took its place.
            now="$(_state_facts "$STATE_FILE")" || now=""
            if [ "$now" = "$judged" ]; then
                rm -f "$NOT_SAVED_FILE" 2>/dev/null || true
                if [ -d "$NOT_SAVED_FILE" ]; then
                    _note "The phase is saved, but $NOT_SAVED_FILE is a folder, so every write is judged from phase 1 on: delete the folder."
                elif [ -e "$NOT_SAVED_FILE" ] || [ -L "$NOT_SAVED_FILE" ]; then
                    _note "The phase is saved, but $NOT_SAVED_FILE cannot be deleted, so every write is judged from phase 1 on: delete it."
                fi
                return 0
            fi
            why="is not on record: the state file changed, or could not be read again, while its phase was saved"
        else
            rm -f "$PHASE_CACHE_FILE" 2>/dev/null || true
        fi
    else
        why="is not on record: the state file changed, or could not be read again, while it was checked"
    fi
    case "$why" in "is not on record"*)
        now="$(_state_facts "$STATE_FILE")" || now=""
        if [ -n "$now" ] && [ ! -e "$NOT_SAVED_FILE" ] && [ ! -L "$NOT_SAVED_FILE" ] \
           && read -r _p _t _d _x _y _r 2>/dev/null < "$PHASE_CACHE_FILE" && [ "$_p $_t $_d $_r" = "$now" ]; then
            return 0
        fi ;;
    esac
    { [ -e "$NOT_SAVED_FILE" ] || [ -L "$NOT_SAVED_FILE" ] || : > "$NOT_SAVED_FILE"; } 2>/dev/null || true
    if [ ! -e "$NOT_SAVED_FILE" ] && [ ! -L "$NOT_SAVED_FILE" ] && { [ -e "$CACHE_DIR" ] || [ -L "$CACHE_DIR" ]; }; then
        rm -f "$PHASE_CACHE_FILE" 2>/dev/null || true
        if [ ! -d "$CACHE_DIR" ] || [ ! -x "$CACHE_DIR" ] || [ -e "$PHASE_CACHE_FILE" ] || [ -L "$PHASE_CACHE_FILE" ]; then
            BLOCK_HINT=""
            _block "$(jq -cn --arg f "$PHASE_CACHE_FILE" --arg m "$NOT_SAVED_FILE" '{decision:"block", reason:"The phase of this write could not be saved, and the older one on record could not be marked as outdated: \($m) cannot be created. Repair the folders and delete \($f) before the next write of the state."}')"
        fi
    fi
    _note "The phase of this write $why. Until a save succeeds every write is judged from phase 1 on, with the gates of STANDARD at least and that of phase 6."
}

# Note one out-of-band audit event for the existing audit_emitter wiring; _send_events sends it.
# Fail-open: the emitter is opt-in and never blocks a state write. Its output is
# discarded except ALERT lines (see _surface_audit_alerts).
# $1 state file, $2 event type, $3 compact JSON payload.
_emit_adhoc_audit() {
    _EVENTS+=("$1" "$2" "${3:-{\}}")
}

# True when git says so, or when a .git is in a folder above: a git that fails must not read as "no repository".
_in_repository() {
    [ ! -e "$1/.git" ] && ! git -C "$1" rev-parse --git-dir &>/dev/null || return 0
    local dir
    dir="$(cd "$1" 2>/dev/null && pwd -P)" && [ -n "$dir" ] || return 0
    while [ -n "$dir" ]; do
        [ ! -e "$dir/.git" ] || return 0
        dir="${dir%/*}"
    done
    return 1
}

# _ratchet_dirty <state-dir>: exit 0 when the state directory holds a change that
# is not one of the workflow's own files. `git status -z --untracked-files=all`
# lists every changed or untracked FILE (no collapsed directories, no quoting),
# with paths relative to the repository root. Excluded, compared whole:
#   conductor-state.json, workflow-state.json  the state files the hook enforces
#   .conductor/change-log.jsonl                conductor-dev's change tracker
#   .conductor-cache/...                       the hook's and emitter's cache
#   .conductor-phase-not-saved                 the hook's note on a failed save
#   the audit emitter's fallback files, in the exact forms it writes them:
#     .conductor-audit-outbox.json, .conductor-audit-outbox.lock,
#     .conductor-audit-outbox.spill-<32 hex>.json,
#     <either>.<8 mkstemp chars>.tmp, <either>.corrupt-<time>-<pid>
# A rename or copy (status R or C) is two paths, the destination and then its
# source in the next NUL-separated field; both are judged, so moving a tracked
# file onto an excluded name still counts as the change to its source.
# $2 is the other folder of a state file reached through a link: of its files, only the state file that was just written,
# the cache, the note and the emitter's are excluded, too.
_ratchet_dirty() {
    local dir="$1" prefix entry path src=0 whole="" other=""
    local re='^\.conductor-audit-outbox\.(json|lock|spill-[0-9a-f]{32}\.json)$'
    local re_tmp='^\.conductor-audit-outbox\.(json|spill-[0-9a-f]{32}\.json)\.([a-z0-9_]{8}\.tmp|corrupt-[0-9]+-[0-9]+)$'
    prefix="$(git -C "$dir" rev-parse --show-prefix 2>/dev/null)" || prefix=""
    if [ ! "$dir" -ef "$2" ] && [ "$(git -C "$dir" rev-parse --show-toplevel 2>/dev/null)" = "$(git -C "$2" rev-parse --show-toplevel 2>/dev/null)" ]; then
        other="$(git -C "$2" rev-parse --show-prefix 2>/dev/null)" || other=""
    fi
    while IFS= read -r -d '' entry; do
        [ "$entry" != "/" ] || { whole=1; continue; }  # after the last line of a git that did not fail
        if [ "$src" = 1 ]; then
            src=0
            path="$entry"                     # the source of the rename or copy above
        else
            case "${entry:0:2}" in R?|C?|?R|?C) src=1 ;; esac
            path="${entry:3}"
        fi
        if [ -n "$other" ] && [[ "$path" == "$other"* ]]; then
            case "${path#"$other"}" in .conductor-cache|.conductor-cache/*|.conductor-phase-not-saved|.conductor-audit-outbox.*)
                path="${path#"$other"}" ;;
            conductor-state.json|workflow-state.json)
                [ ! "$2/${path#"$other"}" -ef "$FILE_PATH" ] || continue ;;
            esac
        fi
        path="${path#"$prefix"}"
        case "$path" in
            conductor-state.json|workflow-state.json|.conductor/change-log.jsonl) continue ;;
            .conductor-cache|.conductor-cache/*|.conductor-phase-not-saved) continue ;;
        esac
        if [[ "$path" =~ $re ]] || [[ "$path" =~ $re_tmp ]]; then
            continue
        fi
        return 0
    done < <(git -C "$dir" status --porcelain -z --untracked-files=all -- . 2>/dev/null && printf '/\0')
    [ -n "$whole" ] || _note "NOT CHECKED whether everything is committed: git status failed in $dir."
    return 1
}

# The emitter prints `audit_emitter: ALERT: ...` on stderr when audit events
# were lost or could not be saved. Its usual record, audit_sink.last_error, lives
# in the state file, which may be what could not be written, so ALERT lines are
# also shown to the operator here (at most 3, 300 printable ASCII characters
# each; anything else is dropped). Not `head`: it stops reading early, which fails
# the pipe, and then the text is lost.
_surface_audit_alerts() {
    local alerts
    case $'\n'"$1" in *$'\n'"audit_emitter: ALERT: "*) ;; *) return 0 ;; esac
    alerts="$(printf '%s\n' "$1" | sed -n 's/^audit_emitter: ALERT: //p' | sed -n '1,3p' | LC_ALL=C tr -cd '\040-\176\n' | cut -c1-300 | tr '\n' ' ')" || alerts=""
    _note "AUDIT EVENTS AT RISK: ${alerts:-the text of the alert could not be read}"
    return 0
}

# Wrap gate enforcement in a function so errors fail-open
_enforce_phase_gates() {
    # jq is required for gate enforcement. Its absence disables enforcement
    # entirely, so say so loudly rather than degrading in silence (REQ-E-06).
    if ! command -v jq &>/dev/null; then
        _note "WARNING: jq not found — conductor phase-transition gate enforcement is DISABLED for this session. Install jq (REQ-E-06)."
        return 0
    fi

    local STATE_FILE="$FILE_PATH"

    # Taken before anything of the state is read. It tells a peer copy's line for this same write from an earlier one.
    local CURR_WRITE_ID
    CURR_WRITE_ID="$(_write_identity "$STATE_FILE")" || CURR_WRITE_ID=""

    local CURR_PHASE TIER MODE
    CURR_PHASE="$(_read_phase "$STATE_FILE")" || {
        [ "$?" -ne 2 ] || _block '{"decision":"block","reason":"Blocked: current_phase in the state file is a number that no phase has. The phases go from 0 to 8, with sub-steps such as 3.5. Write the state with the phase that the run is in."}'
        _block '{"decision":"block","reason":"The phase gates cannot be checked: the phase could not be read from the state file. Write the state again."}'
    }

    # ---- D39: an unparseable phase disables enforcement. Say so. --------------
    # `_read_phase` yields empty for a bare-string phase, an object with no
    # `.number`, or an absent `current_phase`. Every one of those is LEGAL:
    # workflow-state.schema.json declares current_phase as `oneOf [object,
    # string]` with `required: []` and `additionalProperties: true`. The whole
    # enforcement block below is
    # then skipped, so the write enforced nothing, warned nothing, and
    # exited 0 -- a schema-valid state file silently turning the gates off.
    #
    # This is NOT fixed by string-matching phase names to invent an ordering the
    # schema does not define (REQ-E-10 is right about that, and the ordering is
    # genuinely absent). What is fixed here is the SILENCE. Advisory by design:
    # the state is legal, so blocking it would break legacy files; but an
    # operator must be able to see that this write was not gated.
    #
    # TIER is read BEFORE this block so the phase_unparseable event carries the
    # state's real tier, not "unread".
    TIER="$(_read_tier "$STATE_FILE")"
    [ -n "$TIER" ] || TIER="MAJOR"
    if [ -z "$CURR_PHASE" ]; then
        local RAW_PHASE
        RAW_PHASE="$(jq -c '(.current_phase? // "<absent>")' "$STATE_FILE" 2>/dev/null || printf '<unreadable>')"
        _note "GATES NOT ENFORCED: current_phase ${RAW_PHASE} carries no usable phase number, so this write was NOT gated — no phase transition can be detected and no exit gate was evaluated. This state shape is schema-valid and carries no ordering (REQ-E-10), so it is not blocked; it is reported because enforcement being off is never silent."
        _emit_adhoc_audit "$STATE_FILE" phase_unparseable \
            "$(jq -cn --arg r "$RAW_PHASE" --arg t "${TIER:-unread}" \
                '{current_phase_raw:$r, tier:$t, enforcement:"skipped_no_usable_phase", blocked:false}' 2>/dev/null)"
    fi
    MODE="blocking"
    ! _is_advisory "$TIER" || MODE="advisory"

    # H4 fix: per-project cache (no /tmp symlink race vector).
    # One place per project, whatever SESSION_DIR says: with two, a session would believe the older record.
    local STATE_DIR="$REAL_DIR"
    local CACHE_DIR="${STATE_DIR}/.conductor-cache"
    if [ ! -d "$CACHE_DIR" ]; then
        # Without the folder there is no phase on record: judged below, never skipped.
        { mkdir -p "$CACHE_DIR" && chmod 700 "$CACHE_DIR"; } 2>/dev/null || true
    fi
    # A file of this version's own: an older copy of this hook (conductor-dev) goes on with conductor_last_phase, names no
    # run there and saves even what this one blocks, so its line proves nothing here.
    local PHASE_CACHE_FILE="${CACHE_DIR}/conductor_run_phase" OLDER_FILE="${CACHE_DIR}/conductor_last_phase"
    local NOT_SAVED_FILE="${STATE_DIR}/.conductor-phase-not-saved"
    # Older versions kept the record of a write through a link beside the link. It is only read: that a phase was entered
    # counts from both places, and a record there that is newer than the one here makes this one doubtful.
    local LINK_CACHE="${LINK_DIR}/.conductor-cache" LEFT_BEHIND=""
    if [ ! "$LINK_DIR" -ef "$STATE_DIR" ] && { [ "$LINK_CACHE/conductor_run_phase" -nt "$PHASE_CACHE_FILE" ] \
       || [ "$LINK_DIR/.conductor-phase-not-saved" -nt "$PHASE_CACHE_FILE" ]; }; then
        LEFT_BEHIND=1
    fi
    # Refuse to follow symlinks for the cache file: one that cannot be removed is not read
    if [ -L "$PHASE_CACHE_FILE" ]; then
        rm -f "$PHASE_CACHE_FILE" 2>/dev/null || true
    fi
    # H2: the cache line is "<phase> <tier> <domain> <prev_phase> <write_id> <run>". The
    # tier and domain fields are the enforcement baseline the PREVIOUS write was
    # judged under, so a write cannot both move phase and downgrade the rules it is
    # judged by. A line that lacks a field was cut or damaged: it counts as no record (DOUBT below).
    local PREV_PHASE="" PREV_TIER="" PREV_DOMAIN=""
    local CACHE_PREV_PHASE="" CACHE_WRITE_ID="" CACHE_RUN="" RECORD_PHASE=""
    if [ -f "$PHASE_CACHE_FILE" ] && [ ! -L "$PHASE_CACHE_FILE" ]; then
        local _p _t _d _pp _w _r
        # SIX names, not three. `read` funnels every field past the LAST name into
        # that last name, so `read -r _p _t _d` against a five-field line set
        # _d="dev 3 <write_id>" — and the prefix glob below then ACCEPTED it as a
        # domain, silently disabling the H2 dev -> non-dev guard. Naming all six
        # fields is what makes field 3 mean field 3.
        read -r _p _t _d _pp _w _r 2>/dev/null < "$PHASE_CACHE_FILE" || true
        CACHE_RUN="${_r:-}"
        # Symmetric with _read_phase: the cache holds a phase token written by a
        # previous run, so it gets the same normalisation and the same rejection
        # of anything that is not an integer/decimal.
        PREV_PHASE="$(_norm_phase "${_p:-}")"
        RECORD_PHASE="$PREV_PHASE"  # PREV_PHASE may become field 4 below
        case "${_t:-}" in
            TRIVIAL|MINOR|STANDARD|MAJOR|CRITICAL) PREV_TIER="$_t" ;;
        esac
        # ANCHORED full-string test, never a prefix glob. The old `[a-z0-9-]*)`
        # matched anything merely STARTING with an allowed character, so malformed
        # field-3 values were adopted as domains rather than rejected.
        case "${_d:-}" in
            ""|*[!a-z0-9-]*) PREV_DOMAIN="" ;;
            *)               PREV_DOMAIN="$_d" ;;
        esac
        # Field 4: the phase the recorded write transitioned FROM. Normalised
        # exactly as field 1; the literal "-" is not numeric and so falls out as
        # the empty string, which is precisely "no recorded origin".
        CACHE_PREV_PHASE="$(_norm_phase "${_pp:-}")"
        # Field 5: the identity of the write that advanced the cache. Absent or
        # malformed means "no write identity known" -> behave as before A2.
        if _valid_write_id "${_w:-}"; then
            CACHE_WRITE_ID="$_w"
        fi
    fi

    # ---- NC-5: concurrent hook evaluation is order-independent -----------------
    # conductor-kernel and conductor-dev BOTH ship this hook and BOTH register it
    # as a PostToolUse handler on Write|Edit, so both fire on the same state write,
    # share this cache file, and take no lock. Whichever finishes first advances
    # the cache to CURR_PHASE; without the two fields below the second copy reads
    # PREV_PHASE == CURR_PHASE, concludes "no transition occurred", and enforces
    # NOTHING — so any gate present only in the second copy's PHASE_GATES table is
    # never evaluated. Harmless only while the tables stay identical, and silently
    # nondeterministic the moment they do not.
    #
    # A cache entry whose write_id equals the write being processed RIGHT NOW was
    # written by a peer copy evaluating THIS SAME WRITE, not by an earlier write.
    # In that case field 4 is the real PREV_PHASE, and this copy re-evaluates the
    # same transition the first copy evaluated — under its own table.
    if [ -n "$CACHE_WRITE_ID" ] && [ -n "$CURR_WRITE_ID" ] \
       && [ "$CACHE_WRITE_ID" = "$CURR_WRITE_ID" ]; then
        PREV_PHASE="$CACHE_PREV_PHASE"
    fi

    # THE RULE: a phase record counts only when it is whole, names this run, and no save has failed since it was written.
    # With any doubt (DOUBT) nothing of it is used, tier and domain included: the write is judged from phase 1 on, with
    # the gates of STANDARD at least, those of the dev domain and that of phase 6, until one write has passed and is saved.
    local RUN DOUBT="" ASK_OPTIONAL="" NOT_SAVED="" PHASE_1_FIRST=""
    RUN="$(_run_token "$STATE_FILE")"
    if [ -z "$RUN" ] || [ "$RUN" != "$CACHE_RUN" ] || [ -z "$RECORD_PHASE" ] || [ -z "$PREV_TIER" ] || [ -z "$PREV_DOMAIN" ] \
       || [ -e "$NOT_SAVED_FILE" ] || [ -L "$NOT_SAVED_FILE" ] || [ -n "$LEFT_BEHIND" ]; then
        DOUBT=1
    fi
    if [ ! -d "$CACHE_DIR" ] || [ ! -w "$CACHE_DIR" ] || [ ! -x "$CACHE_DIR" ] || [ -d "$PHASE_CACHE_FILE" ] || [ -L "$PHASE_CACHE_FILE" ]; then
        DOUBT=1
        NOT_SAVED=1
    fi
    if [ -n "$CURR_PHASE" ] && [ -n "$DOUBT" ]; then
        PREV_PHASE=1 PREV_TIER="" PREV_DOMAIN="" CACHE_PREV_PHASE="" RECORD_PHASE="" ASK_OPTIONAL=1
        _phase_gt 1 "$CURR_PHASE" && PREV_PHASE="$CURR_PHASE"
        if [ -n "$NOT_SAVED" ]; then
            BLOCK_HINT=" The phase cannot be saved, so this and every later write is judged from phase 1 on, with the gates of STANDARD at least and that of phase 6. Repair that first: $CACHE_DIR has to be a folder that the hook can write to, and ${PHASE_CACHE_FILE##*/} in it a file."
        elif [ -z "$RUN" ]; then
            BLOCK_HINT=" Every write is judged from phase 1 on, because the state has no \`initiated_at\` that shows whose the phase on record is: add it, as text, with the time the run started."
        elif [ -e "$NOT_SAVED_FILE" ] || [ -L "$NOT_SAVED_FILE" ]; then
            BLOCK_HINT=" This write is judged from phase 1 on, because the phase of an earlier write is not on record. That lasts until one write has passed and is saved: $PHASE_CACHE_FILE has to be a file that can be replaced, and the disk not full."
        else
            BLOCK_HINT=" This write is judged from phase 1 on, because no phase is on record for this run (a new clone, a deleted record, another run or an older version). That lasts until one write has passed."
        fi
        # Nothing shows that the tier or the domain was not lowered just now.
        if [ "$PREV_PHASE" != "$CURR_PHASE" ]; then
            PREV_DOMAIN="dev"
            if [ "$MODE" = "advisory" ]; then
                MODE="blocking"
                PHASE_1_FIRST=1
                [ -n "$NOT_SAVED" ] || BLOCK_HINT="${BLOCK_HINT} With no phase on record the gates of STANDARD are asked at every tier. A $TIER run does not need them: write its state once in phase 1, then in its phase."
            fi
        fi
    fi

    # ---- Optional phases: remember every one this hook has seen ----------------
    # Recorded before any gate is judged, on every write (a blocked one included): the phase of this write, and both
    # phases that the record names. Before this version's first save the older versions' line is asked as well (field 1
    # or 4, e.g. "5 ... 6 <id>" after a 6 -> 5 rollback). The lines and the mark beside a link are asked every time: they
    # can only add the gate. The mark is made here too, so that a later write to the real file itself knows it.
    local _op _seen _of _o1 _o4 _rest _older=("") _asked=("")
    [ -e "$PHASE_CACHE_FILE" ] || _asked+=("$OLDER_FILE")
    [ "$LINK_DIR" -ef "$STATE_DIR" ] || _asked+=("$LINK_CACHE/conductor_run_phase" "$LINK_CACHE/conductor_last_phase")
    for _of in "${_asked[@]}"; do
        [ -f "$_of" ] && [ ! -L "$_of" ] || continue
        _o1="" _o4=""
        read -r _o1 _rest _rest _o4 _rest 2>/dev/null < "$_of" || true
        _older+=("$(_norm_phase "$_o1")" "$(_norm_phase "$_o4")")
    done
    for _op in $OPTIONAL_PHASES; do
        for _seen in "$CURR_PHASE" "$RECORD_PHASE" "$CACHE_PREV_PHASE" "${_older[@]}"; do
            [ -n "$_seen" ] && [ "${_seen%%.*}" = "$_op" ] && _mark_phase_entered "$_op"
        done
        if [ -e "$LINK_CACHE/phase_entered_$_op" ] || [ -L "$LINK_CACHE/phase_entered_$_op" ]; then
            _mark_phase_entered "$_op"
        fi
    done

    local DOMAIN
    DOMAIN="$(_effective_domain "$STATE_FILE")"
    [ -n "$DOMAIN" ] || DOMAIN="dev"
    _process_version "$STATE_FILE"
    case "$PREV_TIER" in MAJOR|CRITICAL) PLAN_COUNTS="" ;; esac

    # ---- A7 Step 3/4: cross-check the DECLARED domain against who authored it --
    # _effective_domain cannot tell a genuine SOC workflow from a dev workflow
    # that simply declares "domain": "soc" — and declaring it sheds the dev-domain
    # gates. This is the only place the two facts meet, so it is checked here, on
    # every write, not only on transitions: the mismatch is a misconfiguration
    # that stays true until someone fixes it.
    #
    # Fail open on absence (Step 4). No note, no audit event, no failure when the
    # field is missing — which is every state file written before A7. Loudness is
    # reserved for the mismatch, which is the actual hazard; a note on absence
    # would fire on every write of every workflow and train operators to ignore it.
    local INITIATOR
    INITIATOR="$(_workflow_initiator "$STATE_FILE")" || {
        INITIATOR=""
        [ "$DOMAIN" = "dev" ] || _note "NOT CHECKED whether a dev workflow started this run of domain '${DOMAIN}': the state could not be read again."
    }
    if [ -n "$INITIATOR" ] && [ "$DOMAIN" != "dev" ]; then
        case "$DEV_WORKFLOW_INITIATORS" in
            *" ${INITIATOR} "*)
                _note "DOMAIN/INITIATOR MISMATCH: state declares domain '${DOMAIN}' (a known non-dev domain, which sheds the dev-domain gates) but was initiated by '${INITIATOR}', a dev workflow. The dev-domain gates are being shed on a workflow that a dev initiator authored. Not blocked — recorded."
                _emit_adhoc_audit "$STATE_FILE" domain_initiator_mismatch \
                    "$(jq -cn --arg d "$DOMAIN" --arg i "$INITIATOR" --arg p "$CURR_PHASE" \
                        '{effective_domain:$d, workflow_initiator:$i, phase:$p, blocked:false}' 2>/dev/null)"
                ;;
        esac
    fi

    # ---- H2: same-write downgrade guard ---------------------------------------
    # A write that moves phase must be judged under at least the rules the previous
    # write was judged under. Lowering the tier out of a blocking class, or moving
    # off the dev domain, in the SAME write that advances the phase would otherwise
    # shed the gates on the way past them.
    if [ -n "$PREV_PHASE" ] && [ -n "$CURR_PHASE" ] && [ "$PREV_PHASE" != "$CURR_PHASE" ]; then
        # Judged from phase 1, a change without a phase step would not be on record: only a write in phase 1 helps.
        local NEW_RUN=""
        [ -z "$BLOCK_HINT" ] || NEW_RUN=" "
        [ -z "$BLOCK_HINT" ] || [ -n "$NOT_SAVED" ] || NEW_RUN=" If the tier and the domain are this run's own, write its state once in phase 1, then in its phase."
        if [ -n "$PREV_TIER" ] && ! _is_advisory "$PREV_TIER" && [ "$MODE" = "advisory" ]; then
            _block "$(jq -cn --arg pt "$PREV_TIER" --arg nt "$TIER" --arg f "$PREV_PHASE" --arg t "$CURR_PHASE" \
                '{decision:"block", reason:"Phase transition blocked: tier downgraded from \($pt) to \($nt) in the same write that moves phase \($f) -> \($t). Reclassify without moving phase, then transition."}')"
        fi
        if [ "$PREV_DOMAIN" = "dev" ] && [ "$DOMAIN" != "dev" ]; then
            BLOCK_HINT="${BLOCK_HINT}${NEW_RUN}"
            _block "$(jq -cn --arg n "$NEW_RUN" --arg nd "$DOMAIN" --arg f "$PREV_PHASE" --arg t "$CURR_PHASE" \
                '{decision:"block", reason:"Phase transition blocked: domain changed from dev to \($nd) in the same write that moves phase \($f) -> \($t), which sheds the dev-domain gates.\(if $n == "" then " Change domain without moving phase, then transition." else "" end)"}')"
        fi
    elif [ -n "$PREV_PHASE" ]; then
        # Reclassification WITHOUT movement is legitimate (the tier can be revised
        # as scope becomes clear). It is still recorded, so the evidence trail shows
        # when the rules changed and under which phase.
        if { [ -n "$PREV_TIER" ] && [ "$PREV_TIER" != "$TIER" ]; } \
           || { [ -n "$PREV_DOMAIN" ] && [ "$PREV_DOMAIN" != "$DOMAIN" ]; }; then
            _note "RECLASSIFIED: tier ${PREV_TIER:-unknown} -> ${TIER}, domain ${PREV_DOMAIN:-unknown} -> ${DOMAIN} at phase ${CURR_PHASE} (no phase movement, allowed)."
            _emit_adhoc_audit "$STATE_FILE" tier_reclassified \
                "$(jq -cn --arg pt "$PREV_TIER" --arg nt "$TIER" --arg pd "$PREV_DOMAIN" --arg nd "$DOMAIN" --arg p "$CURR_PHASE" \
                    '{from_tier:$pt, to_tier:$nt, from_domain:$pd, to_domain:$nd, phase:$p, moved_phase:false}' 2>/dev/null)"
        fi
    fi

    # Detect phase transition
    if [ -n "$PREV_PHASE" ] && [ -n "$CURR_PHASE" ] && [ "$PREV_PHASE" != "$CURR_PHASE" ]; then
        local REQUIRED_GATES="" RANGE_GATES="" FORWARD=1

        if ! _phase_gt "$CURR_PHASE" "$PREV_PHASE"; then
            # H5: backward move (rollback). Exit gates describe leaving a phase
            # forward; enforcing them on a rollback deadlocks the recovery path —
            # the gates that are failing are exactly why the operator is rolling
            # back. Record it loudly, never block. The git ratchet is skipped for
            # the same reason.
            FORWARD=0
            _note "ROLLBACK: phase moved backward ${PREV_PHASE} -> ${CURR_PHASE}; exit gates are NOT enforced on a backward transition (tier ${TIER})."
            _emit_adhoc_audit "$STATE_FILE" phase_rollback \
                "$(jq -cn --arg f "$PREV_PHASE" --arg t "$CURR_PHASE" \
                    '{from_phase:$f, to_phase:$t, enforcement:"skipped_backward_transition"}' 2>/dev/null)"
        elif [[ "$PREV_PHASE" == *.* ]]; then
            # Fractional source phase: a sub-step with no row of its own. Its
            # gates fire at the parent integer phase exit, and THIS is that
            # exit when the move crosses an integer boundary: N -> N.5 enforces
            # nothing for phase N (the range [N .. N-1] is empty), so N.5 -> N+1
            # is the only write that can. It enforces every integer phase in
            # [intpart(PREV) .. intpart(CURR)-1], exactly like the integer case
            # below. A move between sub-steps of one phase (3.5 -> 3.7) leaves
            # the range empty and enforces nothing.
            _gates_for_range "${PREV_PHASE%%.*}" "$(( ${CURR_PHASE%%.*} - 1 ))"
            REQUIRED_GATES="$RANGE_GATES"
        else
            # H6: a multi-phase jump leaves several phases behind at once. Every
            # integer phase in [PREV .. intpart(CURR)-1] contributes its exit
            # gates, so 1 -> 4 cannot launder past the phase-2 and phase-3 gates.
            _gates_for_range "$PREV_PHASE" "$(( ${CURR_PHASE%%.*} - 1 ))"
            REQUIRED_GATES="$RANGE_GATES"
        fi

        # Optional phase passed over (5 -> 7 with Phase 6 never entered): its exit
        # gates do not apply, because the phase was never left. See OPTIONAL_PHASES
        # and _phase_entered for what counts as "entered"; any doubt keeps the gate.
        if [ "$FORWARD" -eq 1 ] && [ -n "$REQUIRED_GATES" ]; then
            local SKIPPED_OPTIONAL KEPT_GATES
            _drop_unentered_optional "$REQUIRED_GATES" "$PREV_PHASE" "$CURR_PHASE" "$STATE_FILE"
            REQUIRED_GATES="$KEPT_GATES"
            if [ -n "$SKIPPED_OPTIONAL" ]; then
                _note "OPTIONAL PHASE SKIPPED: the transition ${PREV_PHASE} -> ${CURR_PHASE} passes over optional phase(s) never entered [${SKIPPED_OPTIONAL}], so their exit gates are not enforced (gate-contract.json: if never entered, no exit transition occurs). Every other gate in the range is enforced (tier ${TIER})."
                _emit_adhoc_audit "$STATE_FILE" optional_phase_skipped \
                    "$(jq -cn --arg s "$SKIPPED_OPTIONAL" --arg f "$PREV_PHASE" --arg t "$CURR_PHASE" --arg m "$MODE" \
                        '{skipped:($s|split(",")), from_phase:$f, to_phase:$t, mode:$m, blocked:false}' 2>/dev/null)"
            fi
        fi

        # ---- A7 Step 2: shedding is no longer silent (CISO C9 / C10) ----------
        # _gate_applicable is consulted per gate inside BOTH enforcement loops
        # below as `... || continue`, and it said nothing. Rollback
        # emits phase_rollback, re-tier emits
        # tier_reclassified.
        #
        # The shed is one of two enforcement-reducing paths. The other is an
        # unparseable `current_phase`, which skips the entire enforcement block
        # and is reachable with a schema-valid state file; it is announced at
        # the `[ -z "$CURR_PHASE" ]` guard above. Both are loud.
        #
        # The shed set is derived HERE, from the same REQUIRED_GATES both loops
        # iterate, rather than accumulated inside them. Two reasons, both
        # load-bearing:
        #   1. ONE message and ONE audit event per write, by construction. The
        #      loops run in mutually exclusive branches, so accumulating in each
        #      would need a join point anyway.
        #   2. It survives the blocking loop's `exit 2`. A write that sheds the
        #      dev-domain gates and then blocks on an always-applicable gate
        #      would otherwise report the block and lose the shed entirely --
        #      and that write is precisely the interesting one.
        # Blocking is not required here; silence was the defect.
        if [ "$FORWARD" -eq 1 ] && [ -n "$REQUIRED_GATES" ]; then
            local SHED_LIST="" _sg
            for _sg in ${REQUIRED_GATES//,/ }; do
                _gate_applicable "$_sg" "$STATE_FILE" \
                    || SHED_LIST="${SHED_LIST}${SHED_LIST:+,}${_sg}"
            done
            if [ -n "$SHED_LIST" ]; then
                _note "GATES SHED: effective domain '${DOMAIN}' is a known non-dev domain, so the dev-domain-only gates [${SHED_LIST}] are NOT enforced for the transition ${PREV_PHASE} -> ${CURR_PHASE} (tier ${TIER}). Every always-applicable gate is still enforced."
                _emit_adhoc_audit "$STATE_FILE" gate_shed \
                    "$(jq -cn --arg d "$DOMAIN" --arg s "$SHED_LIST" --arg f "$PREV_PHASE" \
                            --arg t "$CURR_PHASE" --arg m "$MODE" \
                        '{effective_domain:$d, shed_gates:($s|split(",")), from_phase:$f, to_phase:$t, mode:$m, blocked:false}' 2>/dev/null)"
            fi
        fi

        if [ "$FORWARD" -eq 0 ]; then
            : # rollback: nothing to enforce
        elif [ "$MODE" = "blocking" ]; then
            if [ -n "$REQUIRED_GATES" ]; then

                local MISSING_GATES="" HINT="" REVIEW_HINT="" PHASE1_HINT="" CISO_HINT=""
                for gate in ${REQUIRED_GATES//,/ }; do
                    _gate_applicable "$gate" "$STATE_FILE" || continue

                    local STATUS
                    STATUS="$(_gate_status "$STATE_FILE" "$gate")"

                    if ! _gate_satisfied "$STATUS" "$gate" "$MODE"; then
                        MISSING_GATES="${MISSING_GATES}${MISSING_GATES:+, }gate $gate is $STATUS"
                        case "$PROCESS:$gate:$STATUS" in
                        2:phase1_ready:*)
                            PHASE1_HINT=" phase1_ready is a record, not a value in the state: run the kernel's record-run.py phase1-check --source <requirements file>, and again after every change to that file, to BRD-tracker.json, to docs/security-review.md or to a security or privacy rule; a changed security plan goes through POST-CISO first." ;;
                        2:post_qa:*|2:builder_readback:*) ;;
                        2:post_ciso:*)
                            CISO_HINT=" post_ciso is its own check, no design review passes it: dispatch conductor-kernel:critic at checkpoint POST-CISO on the security review, have the security officer fix what it finds, then run phase1-check again." ;;
                        2:spec_alignment:*|2:post_extraction:*|2:post_architect:*)
                            REVIEW_HINT=" post_extraction, post_architect and spec_alignment are passed together by one design review: dispatch conductor-kernel:critic for it on the current design, then record its report with the kernel's review-budget.py round --phase 2 --gate design_review. Never record a review that did not take place." ;;
                        1:spec_alignment:"ALIGNED "*)
                            REVIEW_HINT=" ALIGNED counts only when the critic's last recorded review says it, also in a run that an older version started. Dispatch conductor-kernel:critic in spec-alignment mode on the current architecture, then record its answer with the kernel's review-budget.py round --state <state file> --findings <findings file> --phase 2 --gate spec_alignment --reviewer conductor-kernel:critic --verdict <its verdict>. If that script does not know --verdict, update conductor-kernel to 0.7.2 or later first. Never record a review that did not take place." ;;
                        esac
                        # A gate of an optional phase that only the marker shows as entered: say how to go on.
                        local _op
                        for _op in $OPTIONAL_PHASES; do
                            _gates_for_range "$_op" "$_op"
                            case ",$RANGE_GATES," in *",$gate,"*)
                                # One way out at a time: a folder to repair or phase 1 to write comes first.
                                [ -z "$ASK_OPTIONAL" ] || [ -n "$NOT_SAVED$PHASE_1_FIRST" ] || HINT=" With no phase of this run on record nothing shows whether this run was in phase $_op, so its gate is asked for. If the run was never in phase $_op, write its state once in phase $((_op - 1)), then go on."
                                [ -e "$CACHE_DIR/phase_entered_$_op" ] && HINT=" Phase $_op counts as entered because $CACHE_DIR/phase_entered_$_op is there. If this run was never in phase $_op, an earlier run left that file: have the operator delete it."
                                if [ ! "$LINK_DIR" -ef "$STATE_DIR" ] && [ -e "$LINK_CACHE/phase_entered_$_op" ]; then
                                    HINT=" Phase $_op counts as entered because of phase_entered_$_op in $LINK_CACHE and $CACHE_DIR. If this run was never in phase $_op, an earlier run left it: have the operator delete it in both folders."
                                fi ;;
                            esac
                        done
                    fi
                done
                # Every missing gate at once. Do NOT update the phase cache: at PREV_PHASE the block persists
                [ -z "$MISSING_GATES" ] || _block "$(jq -cn --arg g "$MISSING_GATES" --arg p "$PREV_PHASE" --arg c "$CURR_PHASE" --arg t "$TIER" --arg h "$HINT$PHASE1_HINT$CISO_HINT$REVIEW_HINT" \
                    '{decision:"block", reason:"Phase transition blocked: \($g). The gate contract needs each of them satisfied on the way from phase \($p) to \($c) (tier \($t)).\($h)"}')"
            fi

            # --- Git ratcheting: uncommitted changes block phase transitions ---
            # M1: the write that TRIGGERS this hook dirties conductor-state.json,
            # and the hook's own cache dir is workflow scratch. Counting either as
            # "uncommitted work" makes every transition in a repo that tracks the
            # state file unsatisfiable. Exclude both; everything else still ratchets.
            #
            # M2: the pathspec list was exclusion-only, which does NOT
            # limit scope — git status still reported the whole repository. When the
            # project root is a SUBDIRECTORY of a shared repo (e.g. a single skill
            # inside ~/.claude/skills, which holds ~40 unrelated skills), the check
            # saw every unrelated dirty file and no phase transition could ever pass
            # without committing other people's work. Added a positive '.' pathspec
            # so the ratchet scopes to STATE_DIR, which is what "everything else"
            # above always meant. No-op when project root == repo root.
            #
            # M1b: conductor-dev's change-tracker.sh appends to
            # .conductor/change-log.jsonl on every Write/Edit in the same PostToolUse
            # round as this hook, so a repo that tracks the log could never pass a
            # transition. Exclude exactly that file; the rest of .conductor/ ratchets.
            #
            # The hook enforces BOTH state basenames (conductor-state.json and
            # workflow-state.json), so the triggering write can dirty either one.
            # Exclude both, as M1 already does for the first; otherwise a repo
            # tracking workflow-state.json can never pass.
            #
            # When .conductor-cache cannot be written, the audit emitter keeps its
            # outbox beside the state file. Exactly the names it creates are
            # excluded (see _ratchet_dirty). Each excluded path is compared whole,
            # as a file, so a directory named like an excluded file, or a name
            # built to fit a pattern, still ratchets.
            # Through a link, both its folder and that of the real file are asked.
            local _rd _other
            for _rd in "$STATE_DIR" "$LINK_DIR"; do
                _other="$LINK_DIR"; [ "$_rd" != "$LINK_DIR" ] || _other="$STATE_DIR"
                if _in_repository "$_rd"; then
                    if _ratchet_dirty "$_rd" "$_other"; then
                        # Do NOT update the phase cache
                        _block "$(jq -cn --arg c "$CURR_PHASE" \
                            '{decision:"block", reason:"Phase transition blocked: uncommitted changes detected. Commit before advancing to phase \($c)."}')"
                    fi
                fi
                [ ! "$STATE_DIR" -ef "$LINK_DIR" ] || break
            done

        else
            # Advisory only for MINOR/TRIVIAL — check gates but only warn
            if [ -n "$REQUIRED_GATES" ]; then
                local WARNINGS=""

                for gate in ${REQUIRED_GATES//,/ }; do
                    _gate_applicable "$gate" "$STATE_FILE" || continue

                    local STATUS
                    STATUS="$(_gate_status "$STATE_FILE" "$gate")"

                    if ! _gate_satisfied "$STATUS" "$gate" "$MODE"; then
                        WARNINGS="${WARNINGS}gate '${gate}' is '${STATUS}'; "
                    fi
                done

                if [ -n "$WARNINGS" ]; then
                    _note "ADVISORY: Phase transition from ${PREV_PHASE} to ${CURR_PHASE} has unchecked gates: ${WARNINGS}Consider completing these before proceeding."
                fi
            fi
        fi
    fi

    # Save the enforcement baseline for the next write (only reached if this write
    # was allowed): phase, tier and effective domain, plus the phase this write
    # transitioned FROM and the identity of this write — written atomically.
    #
    # PREV_PHASE is recorded as it stood AT EVALUATION TIME, which is exactly the
    # value this copy judged the transition against. For a peer's line on this same
    # write that is already field 4, so a peer copy writing after this one
    # reproduces the identical line and a third copy still re-evaluates the
    # same transition. The write is idempotent across any number of copies.
    #
    # A write that did not pass has left through _block: the record stays, and the block persists.
    if [ -n "$CURR_PHASE" ]; then
        _save_phase "$CURR_PHASE $TIER $DOMAIN $RUN" "$CURR_PHASE" "$TIER" "$DOMAIN" "$PREV_PHASE" "$CURR_WRITE_ID" "$RUN"
    fi

    return 0
}

# Run gate enforcement — any error in this block fails open (exit 0)
_enforce_phase_gates || true
_send_events

# ============================================================================
# AUDIT EMITTER — send opted-in events to external SIEM (Wazuh, etc.)
# Fail-open: emitter errors NEVER block the state write.
# ============================================================================
EMITTER="$SCRIPT_DIR/lib/audit_emitter.py"
if [ -x "$EMITTER" ] && command -v python3 &>/dev/null; then
    _AUDIT_ERR="$(python3 "$EMITTER" "$FILE_PATH" 2>&1 >/dev/null)" || true
    _surface_audit_alerts "$_AUDIT_ERR"
fi

_flush_notes
exit 0
