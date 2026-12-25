#!/usr/bin/env bash
# gemini-validate.sh: one Gemini validation of an agent's work, under the validation budget.
#
# Usage:  gemini-validate.sh <project_root> <agent_name> <prompt-file>
#
# Runs scripts/agy-print.sh on the prompt file. When the project has a conductor-state.json,
# scripts/review-budget.py runs it, ends it at its wall-clock budget and records a budget hit
# in that file under the gate "gemini-<agent>", <agent> being the part of the name after the
# last colon. The prompt file is removed however the script ends, once all three arguments
# are given: it can hold the evidence of the review.
#
# Output: agy-print.sh's own (Gemini's answer or a VERDICT: ERROR block), then a last line
#         AGY_EXIT=<status>. The script ends with the same status:
#         0 answered, 2 usage or state error, 3 no usable answer, 124 budget hit,
#         125 and 128+N as agents/gemini-validator.md says.
#
# Why a script: the agent used to work out the helper's path in the command itself. A guard
# that reads commands before they run can refuse a program whose path the shell computes, and
# then no validation ran at all. This file finds its neighbours by its own location.
# CONDUCTOR_KERNEL_ROOT, when set, names another kernel whose helpers are used.

set -u

PROMPT_FILE=""
finish() { # finish STATUS
    if [ -n "$PROMPT_FILE" ]; then rm -f -- "$PROMPT_FILE"; fi
    printf 'AGY_EXIT=%s\n' "$1"
    exit "$1"
}

if [ "$#" -ne 3 ]; then
    printf 'VERDICT: ERROR\nSUMMARY: usage: gemini-validate.sh <project_root> <agent_name> <prompt-file>\n'
    finish 2
fi

PROJECT_ROOT="$1"
AGENT_SHORT="${2##*:}"
PROMPT_FILE="$3"
case "$AGENT_SHORT" in
    '' | *[!A-Za-z0-9._-]*)
        printf 'VERDICT: ERROR\nSUMMARY: not an agent name (letters, digits, dot, dash and underscore)\n'
        finish 2
        ;;
esac

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KERNEL="${CONDUCTOR_KERNEL_ROOT:-${HERE%/scripts}}"
if [ ! -f "$KERNEL/scripts/agy-print.sh" ]; then
    printf 'VERDICT: ERROR\nSUMMARY: agy-print.sh not found under %s\n' "$KERNEL"
    finish 3
fi

STATE="$PROJECT_ROOT/conductor-state.json"
if [ -f "$KERNEL/scripts/review-budget.py" ] && [ -f "$STATE" ]; then
    PHASE="$(jq -r '.current_phase.number // .current_phase // 0' "$STATE" 2>/dev/null)"
    case "$PHASE" in '' | *[!0-9.]*) PHASE=0 ;; esac
    python3 "$KERNEL/scripts/review-budget.py" run --state "$STATE" --phase "$PHASE" \
        --gate "gemini-$AGENT_SHORT" --label gemini-validator -- \
        bash "$KERNEL/scripts/agy-print.sh" "$PROMPT_FILE"
    RC=$?
else
    bash "$KERNEL/scripts/agy-print.sh" "$PROMPT_FILE"
    RC=$?
fi
finish "$RC"
