#!/usr/bin/env bash
# gemini-validate.sh: one independent validation of an agent's work, under the validation budget.
#
# Usage:  gemini-validate.sh <project_root> <agent_name> <prompt-file>
#         gemini-validate.sh --check <project_root>   does the reviewer answer at all? One small question
#                                                     of at most 90 s, not recorded as a validation.
#
# Who validates: Google's Gemini through agy (scripts/agy-print.sh). Where agy is not installed,
# a separate Claude process (scripts/claude-validate.py). An agy that is installed but fails is
# an ERROR and never a reason to change over. CONDUCTOR_VALIDATOR=claude or =agy chooses one.
#
# <prompt-file>.claims, when there, holds what the builder said about its own work. agy gets it
# behind the prompt. The Claude reviewer, of the builder's own model family, never gets it.
#
# When the project has a conductor-state.json,
# scripts/review-budget.py runs the helper, ends it at its wall-clock budget and records a budget hit
# in that file under the gate "gemini-<agent>", <agent> being the part of the name after the
# last colon. Once all three arguments are given, both files are removed when the script ends,
# also when SIGTERM, SIGINT or SIGHUP stops it, but not after SIGKILL: they can hold the
# evidence of the review.
#
# Output: the helper's own (the answer or a VERDICT: ERROR block; a PASS of agy that its own entries
#         contradict is printed as FAIL, with the reason), then the lines REVIEWER: and INDEPENDENCE:,
#         and a last line AGY_EXIT=<status>, whoever validated.
#         The script ends with the same status:
#         0 answered, 2 usage or state error, 3 no usable answer, 124 budget hit,
#         125 and 128+N as agents/gemini-validator.md says.
#
# Why a script: the agent used to work out the helper's path in the command itself. A guard
# that reads commands before they run can refuse a program whose path the shell computes, and
# then no validation ran at all. This file finds its neighbours by its own location.
# CONDUCTOR_KERNEL_ROOT, when set, names another kernel whose helpers are used.

set -u

PROMPT_FILE=""
CHECK=""
REVIEWER=""
CHILD=""
ANSWER=""
clean() {
    if [ -n "$ANSWER" ]; then rm -f -- "$ANSWER"; fi
    if [ -n "$PROMPT_FILE" ]; then rm -f -- "$PROMPT_FILE" "$PROMPT_FILE.claims"; fi
}
# shellcheck disable=SC2329  # the traps call it
stopped() { # stopped STATUS: clean up, end the helper too
    clean
    if [ -n "$CHILD" ]; then kill -TERM "$CHILD" 2>/dev/null; fi
    exit "$1"
}
run() { # in the background, because bash runs no trap while it waits for a foreground command
    "$@" &
    CHILD=$!
    wait "$CHILD"
    RC=$?
    CHILD=""
}
judged() { # judged FILE: agy's answer; a PASS that the answer itself contradicts is a FAIL, as for the Claude reviewer
    # It follows the sections of the asked form. Prose is not judged: SUMMARY, and EVIDENCE with text on its own line.
    # LC_ALL=C: a byte that is no UTF-8 stops the awk of macOS. So no letter outside ASCII may stand in a [set].
    LC_ALL=C awk '{  # n: the line without list mark and formatting, u: the same in capitals
            n = $0; gsub(/[][*`\r]|✅|❌/, "", n)
            list = $0 ~ /^[ \t]*([-+*|]|•|[0-9]+[.)])[ \t]/; entry = list || n != $0
            sub(/^[ \t#>]*(([-+|]|•|[0-9]+[.)])[ \t]+)?/, "", n); u = toupper(n)
        }
        NR == FNR {
            if ((!list && (u ~ /^(ISSUES|SUMMARY|EVIDENCE)[ \t]*(:|$)/ || n ~ /^[A-Z_]+[ \t]*:/ || $0 ~ /^#/)) ||
                ((!list || section == "SUMMARY") && u ~ /^FINDING[ \t]*#?[0-9]+[ \t]*:/) ||
                (!list && section == "SUMMARY" && n ~ /^[A-Za-z_]+[ \t]*:[ \t]*$/)) {
                section = u; sub(/[ \t]*:.*/, "", section); sub(/[ \t]+$/, "", section)
                if (section == "EVIDENCE" && u ~ /:[ \t]*[^ \t]/) next
                if (section == "ISSUES" && u ~ /:[ \t]*(NONE|N\/A)[. \t]*$/) section = ""
            }
            if (u ~ /^(DELIVERABLES_FAILED|UNRESOLVED_COUNT|REGRESSED_COUNT)[ \t]*:[ \t]*0*[1-9]/) why = "it counts something that failed"
            if (u ~ /^COMPLETION[ \t]*:[ \t]*[0-9.]+[ \t]*(%|$)/ && substr(u, index(u, ":") + 1) + 0 < 100) why = "it is below 100%"
            if (section == "SUMMARY") next
            if (section == "ISSUES") {
                sub(/^[("_\047 \t]+/, "", u)
                sub(/^THERE (ARE|WERE|IS) /, "", u)
                if (u ~ /^NO /) { # up to four words may stand before the noun, but none that starts another statement
                    noun = "(ISSUES?|PROBLEMS?|CONCERNS?|FINDINGS?|DEFECTS?|BUGS?|GAPS?|ERRORS?|BLOCKERS?|STUBS?|PLACEHOLDERS?|MISSING (DELIVERABLES?|FILES?))"
                    if (match(u, "^NO ([A-Z-]+,? )?([A-Z-]+ )?([A-Z-]+ )?([A-Z-]+ )?" noun) && (u ~ "^NO " noun || substr(u, 1, RLENGTH) !~ / (OF|THE|FOR|TO) /)) {
                        u = "NONE" substr(u, RLENGTH + 1); sub(/^NONE (IN|WITH) /, "NONE. ", u)
                    }
                }
                if (list && u ~ /[A-Z0-9]/ && u !~ /^(NONE|N\/A|NOTHING|NOT APPLICABLE)( TO REPORT| AT THIS TIME| REMAIN(S|ING)?| (WERE |HAVE BEEN )?(FOUND|IDENTIFIED|DETECTED|NOTED|OBSERVED)|[ \t]*($|[-.,;:!()"_\047]|—|–))/) why = "it names an issue"
                next
            }
            # The first status decides; as a status, FAIL is followed by the end, a dash, a bracket or a bar, not by a word.
            # By a comma or semicolon only right after a name without spaces, and with no PASS in the line: "b.py: FAIL, missing".
            if (match(n, /(:|[ \t]-+|—|–|\|)[ \t]*((PASS(ED)?|RESOLVED)([^A-Za-z_]|$)|FAIL(ED)?([ \t]*($|[(|,;]|—|–|\.([ \t]|$))|[ \t]+-)|(UNRESOLVED|REGRESSED)([^A-Za-z_]|$))/)) {
                status = substr(n, RSTART, RLENGTH)
                if (status ~ /[,;]$/ && (substr(n, 1, RSTART - 1) ~ /[: \t]/ || n ~ /PASS/)) next
                if (entry && status ~ /FAIL/) why = "it failed an entry of its own list"
                if (u ~ /^FINDING/ && status ~ /UNRESOLVED|REGRESSED/) why = "it names a finding that is not resolved"
            }
            next
        }
        why != "" && u ~ /^VERDICT[ \t]*:[ \t]*PASS/ { print "VERDICT: FAIL"; print "NOTE: the reviewer said PASS although " why "; counted as FAIL"; next }
        { print }' "$1" "$1"
}
finish() { # finish STATUS
    clean
    case "$REVIEWER" in
        claude) printf 'REVIEWER: claude\nINDEPENDENCE: same model family as the builder\n' ;;
        agy)
            printf 'REVIEWER: agy\nREVIEWER_MODEL: not reported by agy\nINDEPENDENCE: another program than the builder\n'
            case "$1" in
                0 | 2) ;;
                *) printf 'gemini-validate.sh: agy gave no answer. To let a separate Claude validate instead, start Claude Code with CONDUCTOR_VALIDATOR=claude\n' >&2 ;;
            esac
            ;;
    esac
    printf 'AGY_EXIT=%s\n' "$1"
    exit "$1"
}

if [ "$#" -eq 2 ] && [ "$1" = --check ]; then
    CHECK=1
    if ! PROMPT_FILE="$(mktemp)" || ! printf 'TASK: say that you can be reached.\nEXPECTED DELIVERABLES:\n1. The evidence holds the word ready.\n\nEVIDENCE:\nready\n\nAnswer with the line VERDICT: PASS.\n' >"$PROMPT_FILE"; then
        printf 'VERDICT: ERROR\nSUMMARY: no temporary file for the question\n'
        finish 3
    fi
    export CONDUCTOR_VALIDATION_BUDGET_SECONDS=90
    set -- "$2" service-check "$PROMPT_FILE"
fi
if [ "$#" -ne 3 ]; then
    printf 'VERDICT: ERROR\nSUMMARY: usage: gemini-validate.sh <project_root> <agent_name> <prompt-file>\n'
    finish 2
fi

PROJECT_ROOT="$1"
AGENT_SHORT="${2##*:}"
PROMPT_FILE="$3"
trap clean EXIT
trap 'stopped 143' TERM
trap 'stopped 130' INT
trap 'stopped 129' HUP
case "$AGENT_SHORT" in
    '' | *[!A-Za-z0-9._-]*)
        printf 'VERDICT: ERROR\nSUMMARY: not an agent name (letters, digits, dot, dash and underscore)\n'
        finish 2
        ;;
esac

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
KERNEL="${CONDUCTOR_KERNEL_ROOT:-${HERE%/scripts}}"

# Installed is: AGY_BIN is set, or there is an agy where agy-print.sh looks, working or not.
case "${CONDUCTOR_VALIDATOR:-}" in
    agy | claude) REVIEWER="$CONDUCTOR_VALIDATOR" ;;
    '')
        REVIEWER=claude
        if [ -n "${AGY_BIN:-}" ] || type -P agy >/dev/null 2>&1 || [ -e "$HOME/.local/bin/agy" ] || [ -L "$HOME/.local/bin/agy" ]; then
            REVIEWER=agy
        fi
        ;;
    *)
        printf 'VERDICT: ERROR\nSUMMARY: CONDUCTOR_VALIDATOR must be agy or claude, or not set\n'
        finish 2
        ;;
esac
if [ "$REVIEWER" = claude ]; then
    HELPER="$KERNEL/scripts/claude-validate.py"
    COMMAND=(python3 "$HELPER" "$PROJECT_ROOT" "$PROMPT_FILE")
else
    HELPER="$KERNEL/scripts/agy-print.sh"
    COMMAND=(bash "$HELPER" "$PROMPT_FILE")
    if [ -s "$PROMPT_FILE.claims" ] && [ -f "$PROMPT_FILE" ]; then
        if ! { printf '\n\nAGENT SELF-REPORT (what the agent says about its own work, not evidence):\n' && cat -- "$PROMPT_FILE.claims"; } >>"$PROMPT_FILE"; then
            printf 'VERDICT: ERROR\nSUMMARY: the self-report could not be added to the prompt\n'
            finish 3
        fi
    fi
fi
if [ ! -f "$HELPER" ]; then
    printf 'VERDICT: ERROR\nSUMMARY: %s not found under %s\n' "${HELPER##*/}" "$KERNEL"
    finish 3
fi

if [ "$REVIEWER" = agy ] && ! ANSWER="$(mktemp)"; then
    printf 'VERDICT: ERROR\nSUMMARY: no temporary file for the answer\n'
    finish 3
fi

STATE="$PROJECT_ROOT/conductor-state.json"
if [ -z "$CHECK" ] && [ -f "$KERNEL/scripts/review-budget.py" ] && [ -f "$STATE" ]; then
    PHASE="$(jq -r '.current_phase.number // .current_phase // 0' "$STATE" 2>/dev/null)"
    case "$PHASE" in '' | *[!0-9.]*) PHASE=0 ;; esac
    COMMAND=(python3 "$KERNEL/scripts/review-budget.py" run --state "$STATE" --phase "$PHASE"
        --gate "gemini-$AGENT_SHORT" --label gemini-validator -- "${COMMAND[@]}")
fi
if [ -n "$ANSWER" ]; then
    run "${COMMAND[@]}" >"$ANSWER"
    if TEXT="$(judged "$ANSWER")"; then
        printf '%s\n' "$TEXT"
    elif [ "$RC" -eq 0 ]; then
        printf 'VERDICT: ERROR\nSUMMARY: the answer of agy could not be checked for contradictions\n'
        RC=3
    else # no answer that counts, only why there is none
        cat -- "$ANSWER"
    fi
else
    run "${COMMAND[@]}"
fi
finish "$RC"
