#!/usr/bin/env bash
# Behavioural tests for scripts/gemini-validate.sh, and for how the agents call the agy
# helpers: with the path written out (Claude Code fills in ${CLAUDE_PLUGIN_ROOT} when it
# loads an agent), never through a shell variable or a search. A guard that reads commands
# before they run can refuse a program whose path the shell works out, and then the
# validation never runs.
#
#   bash tests/test-gemini-validate.sh     # offline: agy is a fake
#
# Its files are in one small folder under the system's temporary folder, left there.

set -u
unset CONDUCTOR_KERNEL_ROOT
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
SCRIPT="$ROOT/scripts/gemini-validate.sh"
T="$(mktemp -d -t gemini-validate-test.XXXXXX)"
PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); printf 'ok   %s\n' "$1"; }
bad() { FAIL=$((FAIL + 1)); printf 'FAIL %s\n     %s\n' "$1" "$2"; }

fake() { printf '#!/usr/bin/env bash\n%s\n' "$2" >"$T/$1"; chmod +x "$T/$1"; }
prompt() { printf 'Reply with: VERDICT: PASS\n' >"$T/prompt.txt"; }
run() { # run AGY_BIN args... ; sets OUT and RC
    local bin="$1"; shift
    OUT="$(AGY_BIN="$bin" CONDUCTOR_VALIDATION_BUDGET_SECONDS="${BUDGET:-20}" bash "$SCRIPT" "$@" 2>&1)"
    RC=$?
}
has() { printf '%s\n' "$OUT" | grep -q -- "$1"; }

fake good 'printf "VERDICT: PASS\nSUMMARY: fine\n"'
fake slow 'sleep 30'
mkdir "$T/plain" "$T/project"
printf '{"current_phase": {"number": 3}, "tier": "STANDARD"}\n' >"$T/project/conductor-state.json"

prompt; run "$T/good" "$T/plain" conductor-builder "$T/prompt.txt"
if [ "$RC" -eq 0 ] && has '^VERDICT: PASS$' && has '^AGY_EXIT=0$'; then ok "no state file: the answer and its exit status"; else bad "no state file" "rc=$RC out=$OUT"; fi
if [ ! -e "$T/prompt.txt" ]; then ok "the prompt file is removed"; else bad "the prompt file is removed" "still there"; fi

prompt; run "$T/good" "$T/project" conductor-builder "$T/prompt.txt"
if [ "$RC" -eq 0 ] && has '^VERDICT: PASS$' && has '^AGY_EXIT=0$'; then ok "with a state file: the answer passes through the budget runner"; else bad "with a state file" "rc=$RC out=$OUT"; fi

prompt; BUDGET=2 run "$T/slow" "$T/project" conductor-kernel:conductor-builder "$T/prompt.txt"
if [ "$RC" -eq 124 ] && has '^AGY_EXIT=124$' && jq -e '[.. | objects | select(.gate? == "gemini-conductor-builder" and (.phase? | tostring) == "3")] | length > 0' "$T/project/conductor-state.json" >/dev/null; then ok "a budget hit is recorded under the agent's short name and the phase"; else bad "a budget hit is recorded" "rc=$RC out=$OUT state=$(cat "$T/project/conductor-state.json")"; fi

prompt; run "$T/no-such-agy" "$T/plain" conductor-builder "$T/prompt.txt"
if [ "$RC" -eq 3 ] && has '^VERDICT: ERROR$' && has '^AGY_EXIT=3$'; then ok "no agy: ERROR, never a pass"; else bad "no agy" "rc=$RC out=$OUT"; fi

run "$T/good" "$T/plain" conductor-builder
if [ "$RC" -eq 2 ] && has '^VERDICT: ERROR$' && has '^AGY_EXIT=2$'; then ok "a missing argument is an ERROR"; else bad "a missing argument" "rc=$RC out=$OUT"; fi

prompt; run "$T/good" "$T/plain" 'a b;c' "$T/prompt.txt"
if [ "$RC" -eq 2 ] && has '^VERDICT: ERROR$' && [ ! -e "$T/prompt.txt" ]; then ok "an agent name that is none is an ERROR, and the prompt file is removed"; else bad "an agent name that is none" "rc=$RC out=$OUT"; fi

prompt; CONDUCTOR_KERNEL_ROOT="$T/nowhere" run "$T/good" "$T/plain" conductor-builder "$T/prompt.txt"
if [ "$RC" -eq 3 ] && has '^VERDICT: ERROR$' && has '^AGY_EXIT=3$' && [ ! -e "$T/prompt.txt" ]; then ok "a kernel without the helper is an ERROR, and the prompt file is removed"; else bad "a kernel without the helper" "rc=$RC out=$OUT"; fi

mkdir -p "$T/other/scripts"
printf 'echo from-the-other-kernel\n' >"$T/other/scripts/agy-print.sh"
prompt; CONDUCTOR_KERNEL_ROOT="$T/other" run "$T/good" "$T/plain" conductor-builder "$T/prompt.txt"
if [ "$RC" -eq 0 ] && has '^from-the-other-kernel$'; then ok "CONDUCTOR_KERNEL_ROOT names the kernel whose helpers run"; else bad "CONDUCTOR_KERNEL_ROOT names the kernel" "rc=$RC out=$OUT"; fi

run "$T/good" --check "$T/project"
if [ "$RC" -eq 0 ] && has '^AGY_EXIT=0$'; then ok "--check: a reviewer that answers"; else bad "--check: a reviewer that answers" "rc=$RC out=$OUT"; fi
BEFORE="$(cat "$T/project/conductor-state.json")"
run "$T/no-such-agy" --check "$T/project"
if [ "$RC" -eq 3 ] && has '^SUMMARY: ' && ! has 'VERDICT: PASS'; then ok "--check: a reviewer that cannot run is an ERROR with the reason"; else bad "--check: a reviewer that cannot run" "rc=$RC out=$OUT"; fi
if [ "$BEFORE" = "$(cat "$T/project/conductor-state.json")" ]; then ok "--check: nothing is written to the state"; else bad "--check: nothing is written to the state" "$(cat "$T/project/conductor-state.json")"; fi
mkdir "$T/broken"; printf 'no json\n' >"$T/broken/conductor-state.json"
run "$T/good" --check "$T/broken"
if [ "$RC" -eq 0 ]; then ok "--check: it goes past the validation budget and its state"; else bad "--check: it goes past the validation budget and its state" "rc=$RC out=$OUT"; fi

form() { # form COMPLETION FAILED ENTRY: an answer of agy in the form that the prompt asks for
    printf 'cat <<"END"\n%s\nCOMPLETION: %s\nDELIVERABLES_CHECKED: 2\nDELIVERABLES_PASSED: 2\nDELIVERABLES_FAILED: %s\n\nEVIDENCE:\n- app.py: PASS — there\n%b\nEND' "${4:-VERDICT: PASS}" "$1" "$2" "$3"
}
while IFS='|' read -r NAME PCT FAILED ENTRY; do # ENTRY is the rest of the line, with its own |
    fake contradicts "$(form "$PCT" "$FAILED" "$ENTRY")"
    for WHERE in plain project; do
        prompt; run "$T/contradicts" "$T/$WHERE" conductor-builder "$T/prompt.txt"
        if [ "$RC" -eq 0 ] && has '^VERDICT: FAIL$' && ! has '^VERDICT: PASS' && has 'counted as FAIL' && has '^AGY_EXIT=0$'; then ok "agy says PASS with $NAME ($WHERE): FAIL, and it says why"; else bad "agy says PASS with $NAME ($WHERE)" "rc=$RC out=$OUT"; fi
    done
done <<'CASES'
a failed count|100%|1|- b.py: PASS — there
a failed count in brackets|100%|[1]|- b.py: PASS — there
80 percent in brackets|[80]%|0|- b.py: PASS — there
a bold 80 percent|**80%**|0|- b.py: PASS — there
an indented failed entry|100%|0|  - b.py: FAIL — is missing
a numbered failed entry|100%|0|2. b.py: FAIL — is missing
a bold failed entry|100%|0|- **b.py**: **FAIL** — is missing
a bold failed entry without a list|100%|0|**b.py: FAIL**
a failed entry behind a dash|100%|0|- b.py - FAIL
a failed entry with a mark|100%|0|* `b.py`: ❌ FAIL (is missing)
a failed row of a table|100%|0|| b.py | FAIL | is missing |
an unresolved count|100%|0|UNRESOLVED_COUNT: 1
a regressed count|100%|0|REGRESSED_COUNT: [2]
a regressed finding|100%|0|FINDING #2: REGRESSED
a bold unresolved finding|100%|0|**FINDING #1**: UNRESOLVED
an issue|100%|0|ISSUES:\n- b.py:7 loses the last line
an issue that starts with its weight|100%|0|ISSUES:\n- CRITICAL: b.py loses a line
an issue after the word none|100%|0|ISSUES:\n- None of the tests ran
an issue that starts with no|100%|0|ISSUES:\n- No test covers b.py
an issue about missing handling|100%|0|ISSUES:\n- No error handling in b.py
issues that were not fixed|100%|0|ISSUES:\n- No issues were fixed
an issue that starts with nothing|100%|0|ISSUES:\n- Nothing in the evidence shows that b.py exists
an issue that starts with none in|100%|0|ISSUES:\n- None in b.py is implemented
an issue about concerns without handling|100%|0|ISSUES:\n- No handling of concerns
an issue about defects without a test|100%|0|ISSUES:\n- No tests cover the found defects
a failed entry before a comma|100%|0|- b.py: FAIL, is missing
a failed entry in bold before a comma|100%|0|- **b.py**: **FAILED**, missing
a failed entry before a semicolon|100%|0|- b.py: FAIL; is missing
a finding below the summary|100%|0|SUMMARY: fine\n\nFINDING #1: UNRESOLVED
a finding below the issues|100%|0|ISSUES:\n- None\n\nFINDING #1: UNRESOLVED
a count below the summary|100%|0|SUMMARY: fine\n- DELIVERABLES_FAILED: 1
entries below the summary|100%|0|SUMMARY: fine\n\n**Deliverables:**\n- b.py: FAIL
an issue below a bold heading|100%|0|**Issues**\n1. b.py loses a line
a failed entry under a heading|100%|0|## Evidence\n- b.py: FAIL - is missing
a failed entry after a finding's reason|100%|0|FINDING #1: RESOLVED\nEVIDENCE: it is there\nFINDING #2: UNRESOLVED
a failed entry|100%|0|- b.py: FAIL — is missing
80 percent|80%|0|- b.py: PASS — there
an unresolved finding|100%|0|FINDING #2: UNRESOLVED
CASES
fake whole "$(form 100% 0 '- b.py: PASS — its test for the word: FAIL is there')"
prompt; run "$T/whole" "$T/plain" conductor-builder "$T/prompt.txt"
if [ "$RC" -eq 0 ] && has '^VERDICT: PASS$' && ! has 'counted as FAIL' && has '^- b.py: PASS — its test for the word: FAIL is there$'; then ok "agy's PASS without a contradiction stays as it is"; else bad "agy's PASS without a contradiction" "rc=$RC out=$OUT"; fi
fake bold "$(form '80%' 0 '- b.py: PASS — there' '**VERDICT: PASS**')"
prompt; run "$T/bold" "$T/plain" conductor-builder "$T/prompt.txt"
if has '^VERDICT: FAIL$' && ! has 'VERDICT: PASS'; then ok "a bold PASS is turned into FAIL, too"; else bad "a bold PASS" "rc=$RC out=$OUT"; fi
while IFS= read -r ENTRY; do
    fake honest "$(form 100% 0 "$ENTRY")"
    prompt; run "$T/honest" "$T/plain" conductor-builder "$T/prompt.txt"
    if [ "$RC" -eq 0 ] && has '^VERDICT: PASS$' && ! has 'counted as FAIL'; then ok "stays PASS: $ENTRY"; else bad "stays PASS: $ENTRY" "rc=$RC out=$OUT"; fi
done <<'CASES'
- test run output: FAIL: 0, PASS: 12
- Note on exit words: FAIL is printed for a bad file
- b.py: PASS - an empty file gives: FAIL, as asked
FINDING #1: RESOLVED - it was: UNRESOLVED
UNRESOLVED_COUNT: 0
ISSUES:\n- none
ISSUES:\n- None.\n\nSUMMARY: fine\n- a remark
ISSUES:\n- No issues found.
ISSUES:\n- none\n\n## Summary\n- fine
— the end: FAIL - as a word in prose
ISSUES:\n- [None] — all is there
ISSUES:\n- (none)
ISSUES:\n- _None_
ISSUES:\n- "None"
ISSUES:\n- There are no issues.
ISSUES:\n- No issues to report
ISSUES:\n- No concerns
ISSUES:\n- No defects found
ISSUES:\n- No blocking issues were found
ISSUES:\n- No critical or major issues were found.
ISSUES:\n- No issues with the code
ISSUES:\n- No issues with the findings
ISSUES:\n- No issues remain.
ISSUES:\n- No issues at this time
ISSUES:\n- No bugs found
ISSUES:\n- No stubs or placeholders found.
ISSUES:\n- No missing deliverables
ISSUES:\n- There are none.
ISSUES: None\n- b.py could be shorter
ISSUES:\n- Not applicable
ISSUES:\n- None detected in the evidence
ISSUES:\n- No issues found in `a.py`.
ISSUES:\n- none\n\n**Summary:** `b.py` is **there**\n- a remark
ISSUES:\n- none\n\nSummary: all is there\n- a remark
ISSUES:\n- none\n\n**SUMMARY**\n- `b.py` is there
SUMMARY: `gate.sh` has the results: FAIL, PASS and ERROR.
SUMMARY: the word of `gate.sh` for a bad file: `FAIL`
EVIDENCE: `gate.sh:7` now returns the status: `FAIL`
- gate.sh returns the right status: FAIL, when a file is missing
- exit words - FAIL, PASS
- mode: FAIL-closed, as asked: PASS
COMPLETION: 5/5 (100%)
CASES
fake bytes "printf 'VERDICT: PASS\nCOMPLETION: 80%%\nSUMMARY: a \377 byte\n'"
prompt; run "$T/bytes" "$T/plain" conductor-builder "$T/prompt.txt"
if [ "$RC" -eq 0 ] && printf '%s\n' "$OUT" | LC_ALL=C grep -q '^VERDICT: FAIL$' && printf '%s\n' "$OUT" | LC_ALL=C grep -q '^SUMMARY: a .* byte$'; then ok "a byte that is no UTF-8 neither stops the judging nor loses the answer"; else bad "a byte that is no UTF-8" "rc=$RC out=$OUT"; fi
mkdir "$T/bin"
printf '#!/bin/bash\ncase "$*" in *"counted as FAIL"*) exit 2 ;; esac\nexec %s "$@"\n' "$(type -P awk)" >"$T/bin/awk"; chmod +x "$T/bin/awk"
prompt; PATH="$T/bin:$PATH" run "$T/good" "$T/plain" conductor-builder "$T/prompt.txt"
if [ "$RC" -eq 3 ] && has '^VERDICT: ERROR$' && ! has 'VERDICT: PASS' && has '^AGY_EXIT=3$'; then ok "an answer that cannot be judged is an ERROR, never a pass"; else bad "an answer that cannot be judged" "rc=$RC out=$OUT"; fi

for SIG in TERM INT HUP; do
    prompt; printf 'done\n' >"$T/prompt.txt.claims"; rm -f "$T/started"
    fake waits "touch '$T/started'; exec sleep 5"
    # Through python: a shell starts a background command with SIGINT ignored.
    AGY_BIN="$T/waits" python3 -c 'import os, signal, sys
signal.signal(signal.SIGINT, signal.SIG_DFL)
os.execvp("bash", ["bash"] + sys.argv[1:])' "$SCRIPT" "$T/plain" conductor-builder "$T/prompt.txt" >/dev/null 2>&1 &
    PID=$!
    for _ in $(seq 100); do [ -e "$T/started" ] && break; sleep 0.1; done
    kill -"$SIG" "$PID"; wait "$PID" 2>/dev/null; RC=$?
    if [ "$RC" -gt 128 ] && [ ! -e "$T/prompt.txt" ] && [ ! -e "$T/prompt.txt.claims" ]; then ok "SIG$SIG to the script alone: both files are removed"; else bad "SIG$SIG to the script alone" "rc=$RC $(ls "$T")"; fi
done

HITS="$(grep -n 'CONDUCTOR_KERNEL_ROOT' "$ROOT"/agents/*.md | cut -c1-120)"
if [ -z "$HITS" ]; then ok "no agent needs CONDUCTOR_KERNEL_ROOT"; else bad "no agent needs CONDUCTOR_KERNEL_ROOT" "$HITS"; fi
HITS="$(grep -nE '^[[:space:]]*(KERNEL=|(bash|sh|python3)[[:space:]]+"?\$\{?(KERNEL|CONDUCTOR_KERNEL_ROOT))' "$ROOT"/agents/*.md | cut -c1-120)"
if [ -z "$HITS" ]; then ok "no agent works out a helper's path in the shell"; else bad "no agent works out a helper's path in the shell" "$HITS"; fi
# shellcheck disable=SC2016  # the literal text of the agent files
HITS="$(grep -nE '^[[:space:]]*bash "\$\{CLAUDE_PLUGIN_ROOT\}/scripts/[a-z-]+\.sh" .*"\$[A-Z]' "$ROOT"/agents/*.md | cut -c1-120)"
if [ -z "$HITS" ]; then ok "no agent hands a shell a script and a variable"; else bad "no agent hands a shell a script and a variable" "$HITS"; fi
# shellcheck disable=SC2016
N="$(grep -c '^bash "${CLAUDE_PLUGIN_ROOT}/scripts/gemini-validate.sh" ' "$ROOT/agents/gemini-validator.md")"
if [ "$N" -eq 2 ]; then ok "both modes of the validator call the script"; else bad "both modes of the validator call the script" "$N of 2"; fi
# An apostrophe or a backtick in a shell comment reads as an open quote to such a guard.
HITS="$(awk 'FNR == 1 { inb = 0 } /^```(bash|sh)$/ { inb = 1; n = 0; call = 0; next }
    /^```$/ { if (inb && call) for (i = 1; i <= n; i++) print hit[i]; inb = 0; next }
    inb && /^#/ && /['"'"'`]/ { hit[++n] = FILENAME ":" FNR }
    inb && /scripts\/(agy-print|gemini-validate)\.sh"/ { call = 1 }' "$ROOT"/agents/*.md)"
if [ -z "$HITS" ]; then ok "no quote character in the comments of these commands"; else bad "no quote character in the comments of these commands" "$HITS"; fi
if [ -x "$ROOT/scripts/agy-print.sh" ]; then ok "agy-print.sh can be started directly"; else bad "agy-print.sh can be started directly" "no x bit"; fi

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
