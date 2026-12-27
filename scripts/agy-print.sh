#!/usr/bin/env bash
# agy-print.sh — run one agy (Antigravity / Gemini) print-mode prompt from a
# file and print the model's response on stdout. Never prints an empty result:
# if agy produced nothing usable, stdout carries a "VERDICT: ERROR" block and
# the exit status is 3.
#
# Usage:  agy-print.sh <prompt-file>
#
# Exit:   0  agy answered; stdout is the cleaned response
#         2  usage error (also prints a VERDICT: ERROR block)
#         3  agy unavailable, failed, timed out or answered with nothing
#
# Environment (all optional):
#   AGY_BIN             path to the agy binary (default: PATH lookup, then ~/.local/bin/agy)
#   CONDUCTOR_VALIDATION_BUDGET_SECONDS  wall-clock budget of one validation
#                       (default 300; the review_budget section of
#                       lib/budget-defaults.yaml documents why). agy is killed
#                       at the budget, and its own print timeout is set 10 s
#                       earlier so it can end cleanly first.
#   AGY_PRINT_TIMEOUT   agy --print-timeout value (default: budget - 10 s)
#   AGY_OUTER_TIMEOUT   hard kill after N seconds (default: the budget). It can
#                       only shorten the kill: 0, a negative or non-numeric value,
#                       or one above the budget is replaced by the budget.
#   AGY_MAX_PROMPT_BYTES  refuse prompts larger than this (default 524288; macOS ARG_MAX is 1 MiB)
#
# Why this file exists: the gemini-validator agent resolved the
# binary with `AGY="$(command -v agy || ...)"`. When `agy` is a shell alias,
# `command -v agy` prints the alias DEFINITION ("alias agy='<path>/agy ...'"),
# not a path. Executing that string failed with "no such file or directory",
# `2>/dev/null` hid the error, and every validation came back empty. This script runs under bash, where a
# non-interactive shell loads no aliases, and resolves the binary with
# `type -P`, which only ever returns a file path. It also checks the result is
# executable before using it.
#
# Subscription only: GEMINI_API_KEY and GOOGLE_API_KEY are
# removed from agy's environment so a call can never fall through to a metered
# API key.

set -u

emit_error() {
    # $1 = one-line reason
    printf 'VERDICT: ERROR\nSUMMARY: agy/Gemini returned no usable output — %s\n' "$1"
}

if [ "$#" -ne 1 ]; then
    emit_error "usage: agy-print.sh <prompt-file>"
    exit 2
fi

PROMPT_FILE="$1"
if [ ! -f "$PROMPT_FILE" ] || [ ! -r "$PROMPT_FILE" ]; then
    emit_error "prompt file not found or unreadable: $PROMPT_FILE"
    exit 2
fi

PROMPT_BYTES=$(wc -c <"$PROMPT_FILE" | tr -d '[:space:]')
MAX_BYTES="${AGY_MAX_PROMPT_BYTES:-524288}"
if [ "$PROMPT_BYTES" -eq 0 ]; then
    emit_error "prompt file is empty: $PROMPT_FILE"
    exit 2
fi
if [ "$PROMPT_BYTES" -gt "$MAX_BYTES" ]; then
    emit_error "prompt is ${PROMPT_BYTES} bytes, over the ${MAX_BYTES}-byte limit (argument-size limit); truncate the evidence"
    exit 2
fi

# --- resolve the binary: a real executable file, never an alias or function ---
AGY=""
if [ -n "${AGY_BIN:-}" ]; then
    AGY="$AGY_BIN"
else
    AGY="$(type -P agy 2>/dev/null || true)"
    [ -n "$AGY" ] || AGY="$HOME/.local/bin/agy"
fi
if [ ! -f "$AGY" ] || [ ! -x "$AGY" ]; then
    emit_error "agy binary not found or not executable at '$AGY' (set AGY_BIN)"
    exit 3
fi

BUDGET="${CONDUCTOR_VALIDATION_BUDGET_SECONDS:-300}"
case "$BUDGET" in
    ''|*[!0-9]*) emit_error "CONDUCTOR_VALIDATION_BUDGET_SECONDS must be a whole number of seconds, got '$BUDGET'"; exit 2 ;;
esac
BUDGET=$((10#$BUDGET))
if [ "$BUDGET" -lt 1 ] || [ "$BUDGET" -gt 3600 ]; then
    emit_error "CONDUCTOR_VALIDATION_BUDGET_SECONDS must be from 1 to 3600, got $BUDGET"
    exit 2
fi
if [ "$BUDGET" -gt 20 ]; then DEFAULT_PRINT="$((BUDGET - 10))s"; else DEFAULT_PRINT="${BUDGET}s"; fi
PRINT_TIMEOUT="${AGY_PRINT_TIMEOUT:-$DEFAULT_PRINT}"
# AGY_OUTER_TIMEOUT can only shorten the outer kill: 0 would switch timeout(1)
# off, and a value above the budget would outlive it. Anything that is not a
# whole number from 1 to the budget is replaced by the budget.
OUTER_TIMEOUT="${AGY_OUTER_TIMEOUT:-}"
outer_clamped() {
    printf 'agy-print.sh: AGY_OUTER_TIMEOUT=%s %s; using the validation budget, %s s\n' "$OUTER_TIMEOUT" "$1" "$BUDGET" >&2
    OUTER_TIMEOUT="$BUDGET"
}
case "$OUTER_TIMEOUT" in
    '') OUTER_TIMEOUT="$BUDGET" ;;
    *[!0-9]*) outer_clamped "is not a whole number of seconds" ;;
    *)
        if [ "${#OUTER_TIMEOUT}" -gt 5 ] || [ "$((10#$OUTER_TIMEOUT))" -gt "$BUDGET" ]; then
            outer_clamped "is above the budget"
        elif [ "$((10#$OUTER_TIMEOUT))" -lt 1 ]; then
            outer_clamped "would switch the outer kill off"
        else
            OUTER_TIMEOUT="$((10#$OUTER_TIMEOUT))"
        fi ;;
esac

# The budget line agy-print.sh and gemini-review.sh print on a timeout;
# scripts/review-budget.py records a validation that prints it as a cap hit.
budget_line() {
    printf 'BUDGET: validation exceeded its wall-clock budget of %s s\n' "$OUTER_TIMEOUT"
}

TIMEOUT_CMD=()
if command -v timeout >/dev/null 2>&1; then
    TIMEOUT_CMD=(timeout "$OUTER_TIMEOUT")
elif command -v gtimeout >/dev/null 2>&1; then
    TIMEOUT_CMD=(gtimeout "$OUTER_TIMEOUT")
fi
# Neither exists on a stock macOS. Then a watchdog loop in this shell enforces
# the same limit (below), so the budget never depends on coreutils.

WORK="$(mktemp -d -t agy-print.XXXXXX)" || { emit_error "mktemp failed"; exit 3; }
trap 'rm -rf "$WORK"' EXIT
OUT="$WORK/stdout"
ERR="$WORK/stderr"
LOG="$WORK/agy.log"

# The prompt goes in as ONE argument read from the file: no eval, no
# re-interpretation of $, backticks or quotes inside the evidence.
# agy has no stdin prompt for text print mode (verified with agy 1.3.0).
#
# No --dangerously-skip-permissions: the prompt carries agent output, so an
# injected instruction must not get agy's tools auto-approved. The preamble
# keeps agy answering from the text; a tool attempt it makes anyway is denied
# in print mode and comes back empty, which is reported as ERROR below.
NO_TOOLS_PREAMBLE='Do not use any tools. Do not read, write or run anything. Answer only from the text below.'
PROMPT="$NO_TOOLS_PREAMBLE

$(cat "$PROMPT_FILE")"

AGY_CMD=(env -u GEMINI_API_KEY -u GOOGLE_API_KEY
    ${TIMEOUT_CMD[@]+"${TIMEOUT_CMD[@]}"}
    "$AGY"
        --print-timeout "$PRINT_TIMEOUT"
        --log-file "$LOG"
        --output-format text
        -p "$PROMPT")

# Every descendant of a pid (children, grandchildren ...), from one ps snapshot.
# ps -A -o pid= -o ppid= works on macOS, the BSDs and procps, so the watchdog
# does not depend on pkill.
descendants_of() {
    ps -A -o pid= -o ppid= 2>/dev/null | awk -v root="$1" '
        { parent[$1] = $2; pids[NR] = $1 }
        END {
            want[root] = 1
            do {
                added = 0
                for (i = 1; i <= NR; i++) {
                    p = pids[i]
                    if (!(p in want) && (parent[p] in want)) { want[p] = 1; added = 1 }
                }
            } while (added)
            for (p in want) if (p != root) print p
        }'
}
if [ "${#TIMEOUT_CMD[@]}" -gt 0 ]; then
    "${AGY_CMD[@]}" </dev/null >"$OUT" 2>"$ERR"
    RC=$?
else
    # A simple command in the background is exec'd directly (env then execs
    # agy), so AGY_PID is agy itself and the kill reaches it.
    "${AGY_CMD[@]}" </dev/null >"$OUT" 2>"$ERR" &
    AGY_PID=$!
    STARTED=$SECONDS
    KILLED=0
    while kill -0 "$AGY_PID" 2>/dev/null; do
        if [ $((SECONDS - STARTED)) -ge "$OUTER_TIMEOUT" ]; then
            KILLED=1
            KIDS="$(descendants_of "$AGY_PID")"
            # shellcheck disable=SC2086  # word splitting of the pid list is intended
            kill -TERM "$AGY_PID" $KIDS 2>/dev/null
            sleep 2
            KIDS="$KIDS $(descendants_of "$AGY_PID")"
            # shellcheck disable=SC2086
            kill -KILL "$AGY_PID" $KIDS 2>/dev/null
            break
        fi
        sleep 1
    done
    wait "$AGY_PID" 2>/dev/null
    RC=$?
    # Killed by the watchdog: report it the way timeout(1) does, whatever exit
    # status the killed process managed to return.
    [ "$KILLED" -eq 1 ] && RC=124
fi

# agy's own lines, matched as WHOLE lines only. Shapes come from agy 1.3.0
# (captured 2026-10-06 from a live `--print-timeout 1s` run and from the
# format strings in the agy binary):
#   [agy] print timeout after %s with turn in progress; returning partial output
#   root agent idle; waiting up to %s for %d background task(s)
# Every agy-originated message carries the "[agy] " tag.
AGY_OWN_LINE_RE='^(\[agy\] .*|root agent idle; waiting up to [^ ]+ for [0-9]+ background task\(s\))$'
AGY_TIMEOUT_RE='^\[agy\] print timeout after [^ ]+ with turn in progress; returning partial output$'
AGY_LOG_TIMEOUT_RE='\] Print mode: print timeout after [^ ]+ with turn in progress'

# Strip ONLY a leading block and a trailing block made of agy's own lines (or
# blank lines). Lines inside the body are never touched, even if they match,
# so a model answer that quotes or resembles these lines is kept verbatim.
CLEAN="$(AGY_RE="$AGY_OWN_LINE_RE" LC_ALL=C awk '
    BEGIN { re = ENVIRON["AGY_RE"] }  # ENVIRON, not -v: -v would eat the backslashes
    { line[NR] = $0 }
    END {
        first = 1
        while (first <= NR && (line[first] ~ re || line[first] ~ /^[[:space:]]*$/)) first++
        last = NR
        while (last >= first && (line[last] ~ re || line[last] ~ /^[[:space:]]*$/)) last--
        for (i = first; i <= last; i++) print line[i]
    }' "$OUT")"
CLEAN_TRIMMED="$(printf '%s' "$CLEAN" | LC_ALL=C tr -d '[:space:]')"

reason_from_logs() {
    local r
    r="$(grep -hiE 'RESOURCE_EXHAUSTED|quota|PERMISSION_DENIED|timeout|not logged|unauthori[sz]ed|error' "$ERR" "$LOG" "$OUT" 2>/dev/null | grep -v 'not logged into Antigravity' | tail -1 | cut -c1-300)"
    # No keyword match: fall back to the last non-blank stderr line (agy's own
    # argument errors, e.g. "flags provided but not defined: -o").
    [ -n "$r" ] || r="$(grep -v '^[[:space:]]*$' "$ERR" 2>/dev/null | tail -1 | cut -c1-300)"
    printf '%s' "${r:-no error text in stdout, stderr or the agy log}"
}

if [ "$RC" -eq 124 ] || [ "$RC" -eq 137 ]; then
    emit_error "killed after ${OUTER_TIMEOUT}s outer timeout (exit $RC)"
    budget_line
    exit 3
fi
if [ "$RC" -ne 0 ]; then
    emit_error "agy exited $RC: $(reason_from_logs)"
    exit 3
fi
# agy's print timeout exits 0 and prints whatever partial answer it has. A
# partial answer is not a verdict (it can be a truncated "VERDICT: PASS"), so
# agy's exact timeout line on stderr, or its timeout entry in the log, is an
# ERROR no matter what stdout holds. A model answer that happens to start with
# "Error: " is NOT treated as a failure.
if grep -qE "$AGY_TIMEOUT_RE" "$ERR" 2>/dev/null || grep -qE "$AGY_LOG_TIMEOUT_RE" "$LOG" 2>/dev/null; then
    emit_error "agy print timeout (--print-timeout $PRINT_TIMEOUT) with the turn still in progress; partial output discarded: $(grep -hE "$AGY_TIMEOUT_RE" "$ERR" 2>/dev/null | tail -1 | cut -c1-200)"
    budget_line
    exit 3
fi
if [ -z "$CLEAN_TRIMMED" ]; then
    emit_error "empty response after removing agy's own lines (exit 0): $(reason_from_logs)"
    exit 3
fi

printf '%s\n' "$CLEAN"
exit 0
