#!/usr/bin/env bash
# Behavioural tests for scripts/agy-print.sh (the agy runner used by the
# gemini-validator and pentest-coordinator agents).
#
# Offline by default: every case points AGY_BIN at a fake agy written into a
# temp dir, so no model is called. Pass --live to add one real agy call
# (subscription login; the helper strips metered API keys).
#
#   bash tests/test-agy-print.sh          # offline cases
#   bash tests/test-agy-print.sh --live   # offline cases + one real agy call

set -u
HERE="$(cd "$(dirname "$0")" && pwd)"
ROOT="$(cd "$HERE/.." && pwd)"
HELPER="$ROOT/scripts/agy-print.sh"
LIVE=0
[ "${1:-}" = "--live" ] && LIVE=1

T="$(mktemp -d -t agy-print-test.XXXXXX)"
trap 'rm -rf "$T"' EXIT
PASS=0
FAIL=0

ok()   { PASS=$((PASS + 1)); printf 'ok   %s\n' "$1"; }
bad()  { FAIL=$((FAIL + 1)); printf 'FAIL %s\n' "$1"; printf '     %s\n' "$2"; }

# make_fake NAME BODY  -> writes an executable fake agy at $T/NAME
make_fake() {
    printf '#!/usr/bin/env bash\n%s\n' "$2" >"$T/$1"
    chmod +x "$T/$1"
}

run() {
    # run AGY_BIN PROMPT_FILE [extra env...] ; sets OUT and RC
    local bin="$1" pf="$2"
    shift 2
    OUT="$(env "$@" AGY_BIN="$bin" AGY_OUTER_TIMEOUT="${AGY_OUTER_TIMEOUT:-20}" bash "$HELPER" "$pf" 2>&1)"
    RC=$?
}

printf 'Reply with: VERDICT: PASS\n' >"$T/prompt.txt"

# 1. Normal answer passes through, exit 0, and the flags the 2026-10-05
#    incident needed are on the command line.
make_fake ok 'printf "%s\n" "$@" >"'"$T"'/args.txt"; printf "VERDICT: PASS\nSUMMARY: fine\n"'
run "$T/ok" "$T/prompt.txt"
if [ "$RC" -eq 0 ] && printf '%s' "$OUT" | grep -q '^VERDICT: PASS$'; then ok "answer passes through (exit 0)"; else bad "answer passes through" "rc=$RC out=$OUT"; fi
# Default budget 300 s: agy gets a print timeout 10 s under it.
for flag in --print-timeout 290s --output-format text -p; do
    if grep -qx -- "$flag" "$T/args.txt"; then ok "passes $flag"; else bad "passes $flag" "$(tr '\n' ' ' <"$T/args.txt")"; fi
done
# No yolo: the prompt carries
# agent output, so agy must not auto-approve tools; a no-tools preamble leads it.
if grep -qx -- '--dangerously-skip-permissions' "$T/args.txt"; then bad "never passes --dangerously-skip-permissions" "found it"; else ok "never passes --dangerously-skip-permissions"; fi
FIRST_PROMPT_LINE="$(awk 'f { print; exit } $0 == "-p" { f = 1 }' "$T/args.txt")"
if [ "$FIRST_PROMPT_LINE" = "Do not use any tools. Do not read, write or run anything. Answer only from the text below." ]; then ok "prompt starts with the no-tools preamble"; else bad "prompt starts with the no-tools preamble" "$FIRST_PROMPT_LINE"; fi
if grep -qx 'Reply with: VERDICT: PASS' "$T/args.txt"; then ok "prompt file text follows the preamble"; else bad "prompt file text follows the preamble" "$(tr '\n' ' ' <"$T/args.txt")"; fi
if grep -qx -- '-o' "$T/args.txt"; then bad "never passes -o" "found -o"; else ok "never passes -o"; fi

# 2. Empty stdout is ERROR, never empty, exit 3.
make_fake empty 'exit 0'
run "$T/empty" "$T/prompt.txt"
if [ "$RC" -eq 3 ] && printf '%s' "$OUT" | grep -q '^VERDICT: ERROR$'; then ok "empty output -> VERDICT: ERROR (exit 3)"; else bad "empty output -> ERROR" "rc=$RC out=$OUT"; fi

# 2b. Without auto-approval a tool attempt is denied and agy answers with
#     nothing (2026-09-25 shape); that must be ERROR, not an empty pass.
make_fake denied 'echo "jetski: no output produced — a tool required the command permission" >&2; exit 0'
run "$T/denied" "$T/prompt.txt"
if [ "$RC" -eq 3 ] && printf '%s' "$OUT" | grep -q '^VERDICT: ERROR$'; then ok "denied tool attempt -> VERDICT: ERROR (exit 3)"; else bad "denied tool attempt -> ERROR" "rc=$RC out=$OUT"; fi

# Real agy 1.3.0 line shapes (captured 2026-10-06 from `agy --print-timeout 1s`
# and from the format strings in the agy binary):
#   stderr, exit 0:  [agy] print timeout after 1s with turn in progress; returning partial output
#   idle line:       root agent idle; waiting up to %s for %d background task(s)
AGY_TIMEOUT_LINE='[agy] print timeout after 9m0s with turn in progress; returning partial output'
AGY_IDLE_LINE='root agent idle; waiting up to 5m0s for 2 background task(s)'

# 3. A real leading preamble block and a trailing idle line are stripped; the answer survives.
make_fake pre 'printf "%s\n" "[agy] resuming conversation 1234" "'"$AGY_IDLE_LINE"'" "VERDICT: FAIL" "SUMMARY: Tools were missing" "'"$AGY_IDLE_LINE"'"'
run "$T/pre" "$T/prompt.txt"
if [ "$RC" -eq 0 ] && ! printf '%s' "$OUT" | grep -qE '^\[agy\]|^root agent idle' && [ "$(printf '%s' "$OUT" | head -1)" = "VERDICT: FAIL" ] && printf '%s' "$OUT" | grep -q 'Tools were missing'; then ok "real preamble block + trailing idle line stripped, answer kept"; else bad "preamble stripping" "rc=$RC out=$OUT"; fi

# 3b. Body lines that merely LOOK like preamble words are kept verbatim.
BODY_LINES=("VERDICT: PASS" "Tools: none" "Resources verified" "Prompts reviewed" "Hook ran on save" "Server-side validation was tested" "Server returned 200" "Loading the config is covered" "[INFO] noted" "The log said root agent idle; waiting up to 5m0s for 2 background task(s) mid-run" "SUMMARY: fine")
printf '%s\n' "${BODY_LINES[@]}" >"$T/body.expected"
make_fake body 'cat "'"$T"'/body.expected"'
run "$T/body" "$T/prompt.txt"
if [ "$RC" -eq 0 ] && [ "$OUT" = "$(cat "$T/body.expected")" ]; then ok "body lines resembling preamble words preserved exactly"; else bad "body lines preserved" "rc=$RC out=$OUT"; fi

# 3c. An idle line in the MIDDLE of the body is kept (only leading/trailing blocks are agy's).
make_fake mididle 'printf "%s\n" "VERDICT: PASS" "'"$AGY_IDLE_LINE"'" "SUMMARY: fine"'
run "$T/mididle" "$T/prompt.txt"
if [ "$RC" -eq 0 ] && [ "$(printf '%s' "$OUT" | sed -n 2p)" = "$AGY_IDLE_LINE" ]; then ok "idle-shaped line inside the body kept"; else bad "mid-body idle kept" "rc=$RC out=$OUT"; fi

# 4. Only the idle line (validation that launched background tasks) is ERROR.
make_fake waiting 'printf "%s\n" "'"$AGY_IDLE_LINE"'"'
run "$T/waiting" "$T/prompt.txt"
if [ "$RC" -eq 3 ] && printf '%s' "$OUT" | grep -q '^VERDICT: ERROR$'; then ok "idle-line-only output -> ERROR"; else bad "idle-only -> ERROR" "rc=$RC out=$OUT"; fi

# 5. Non-zero exit is ERROR and the reason is surfaced.
make_fake die 'echo "flags provided but not defined: -o" >&2; exit 2'
run "$T/die" "$T/prompt.txt"
if [ "$RC" -eq 3 ] && printf '%s' "$OUT" | grep -q 'agy exited 2' && printf '%s' "$OUT" | grep -q 'flags provided'; then ok "non-zero exit -> ERROR with reason"; else bad "non-zero exit -> ERROR" "rc=$RC out=$OUT"; fi

# 6. Real agy print timeout: exit 0, partial stdout, exact stderr line -> ERROR
#    (a partial answer is not a verdict, even if it starts "VERDICT: PASS").
make_fake tmo 'printf "VERDICT: PASS\nCOMPLETION: 10" ; echo "'"$AGY_TIMEOUT_LINE"'" >&2; exit 0'
run "$T/tmo" "$T/prompt.txt"
if [ "$RC" -eq 3 ] && printf '%s' "$OUT" | grep -q '^VERDICT: ERROR$' && printf '%s' "$OUT" | grep -q 'print timeout' && ! printf '%s' "$OUT" | grep -q '^VERDICT: PASS$'; then ok "real agy print timeout (exit 0 + partial output) -> ERROR"; else bad "agy print timeout -> ERROR" "rc=$RC out=$OUT"; fi

# 6b. Timeout with nothing on stdout -> ERROR.
make_fake tmo0 'echo "'"$AGY_TIMEOUT_LINE"'" >&2; exit 0'
run "$T/tmo0" "$T/prompt.txt"
if [ "$RC" -eq 3 ] && printf '%s' "$OUT" | grep -q 'print timeout'; then ok "real agy print timeout, empty stdout -> ERROR"; else bad "agy timeout empty -> ERROR" "rc=$RC out=$OUT"; fi

# 6c. A model answer that starts "Error: " is an answer, not an agy failure (finding 4).
make_fake errans 'printf "%s\n" "Error: the claim is wrong — exit code 2 is not documented" "VERDICT: FAIL" "SUMMARY: claim false"'
run "$T/errans" "$T/prompt.txt"
if [ "$RC" -eq 0 ] && [ "$(printf '%s' "$OUT" | head -1)" = "Error: the claim is wrong — exit code 2 is not documented" ] && printf '%s' "$OUT" | grep -q '^VERDICT: FAIL$'; then ok "answer starting 'Error: ' preserved (exit 0)"; else bad "'Error: ' answer preserved" "rc=$RC out=$OUT"; fi

# 6d. A stderr line that only mentions a timeout (not agy's exact line) does not fail a good answer.
make_fake noise 'echo "note: timeout settings loaded" >&2; echo "VERDICT: PASS"'
run "$T/noise" "$T/prompt.txt"
if [ "$RC" -eq 0 ] && printf '%s' "$OUT" | grep -q '^VERDICT: PASS$'; then ok "unrelated stderr mentioning timeout does not fail the answer"; else bad "stderr noise" "rc=$RC out=$OUT"; fi

# 7. Outer timeout kills a hung agy.
if command -v timeout >/dev/null 2>&1 || command -v gtimeout >/dev/null 2>&1; then
    make_fake hang 'sleep 30'
    AGY_OUTER_TIMEOUT=2 run "$T/hang" "$T/prompt.txt"
    if [ "$RC" -eq 3 ] && printf '%s' "$OUT" | grep -q 'outer timeout'; then ok "hung agy killed by outer timeout"; else bad "outer timeout" "rc=$RC out=$OUT"; fi
else
    ok "outer timeout (skipped: no timeout/gtimeout on this host)"
fi

# 7b. The validation budget (CONDUCTOR_VALIDATION_BUDGET_SECONDS) is the
#     default outer limit: a hung agy ends at the budget, and the output
#     carries the budget line review-budget.py records as a cap hit.
make_fake hang2 'exec sleep 30'
START=$SECONDS
OUT="$(env -u AGY_OUTER_TIMEOUT -u AGY_PRINT_TIMEOUT CONDUCTOR_VALIDATION_BUDGET_SECONDS=2 AGY_BIN="$T/hang2" bash "$HELPER" "$T/prompt.txt" 2>&1)"; RC=$?
TOOK=$((SECONDS - START))
if [ "$RC" -eq 3 ] && [ "$TOOK" -le 6 ] && printf '%s' "$OUT" | grep -qx 'BUDGET: validation exceeded its wall-clock budget of 2 s'; then
    ok "hung agy ends at the 2 s validation budget (${TOOK}s) with the budget line"
else
    bad "validation budget ends a hung agy" "rc=$RC took=${TOOK}s out=$OUT"
fi

# 7c. The print timeout follows the budget: budget - 10 s above 20 s, else the budget.
make_fake args2 'printf "%s\n" "$@" >"'"$T"'/args2.txt"; printf "VERDICT: PASS\n"'
env -u AGY_PRINT_TIMEOUT CONDUCTOR_VALIDATION_BUDGET_SECONDS=60 AGY_BIN="$T/args2" bash "$HELPER" "$T/prompt.txt" >/dev/null 2>&1
if grep -qx -- '50s' "$T/args2.txt"; then ok "budget 60 s -> --print-timeout 50s"; else bad "budget 60 -> print timeout 50s" "$(tr '\n' ' ' <"$T/args2.txt" | cut -c1-200)"; fi
env -u AGY_PRINT_TIMEOUT CONDUCTOR_VALIDATION_BUDGET_SECONDS=15 AGY_BIN="$T/args2" bash "$HELPER" "$T/prompt.txt" >/dev/null 2>&1
if grep -qx -- '15s' "$T/args2.txt"; then ok "budget 15 s -> --print-timeout 15s"; else bad "budget 15 -> print timeout 15s" "$(tr '\n' ' ' <"$T/args2.txt" | cut -c1-200)"; fi

# 7d. An invalid budget is an error before agy runs, never a silent default.
OUT="$(CONDUCTOR_VALIDATION_BUDGET_SECONDS=soon AGY_BIN="$T/args2" bash "$HELPER" "$T/prompt.txt" 2>&1)"; RC=$?
if [ "$RC" -eq 2 ] && printf '%s' "$OUT" | grep -q 'CONDUCTOR_VALIDATION_BUDGET_SECONDS'; then ok "invalid budget -> exit 2 naming the variable"; else bad "invalid budget" "rc=$RC out=$OUT"; fi

# 7e. Without timeout/gtimeout (a stock macOS) the budget still holds: the
#     helper's own watchdog ends a hung agy. PATH is narrowed to the tools the
#     helper needs, without timeout and gtimeout.
NOTO="$T/no-timeout-bin"
mkdir -p "$NOTO"
for tool in env bash sh wc tr mktemp rm cat awk grep tail cut sleep chmod mkdir head sed ps; do
    p="$(command -v "$tool" 2>/dev/null)" && ln -sf "$p" "$NOTO/$tool"
done
make_fake hang3 'sleep 30 & echo "$!" >"'"$T"'/hang3-child.pid"; sleep 30'
START=$SECONDS
OUT="$(env -u AGY_OUTER_TIMEOUT -u AGY_PRINT_TIMEOUT PATH="$NOTO" CONDUCTOR_VALIDATION_BUDGET_SECONDS=2 AGY_BIN="$T/hang3" "$(command -v bash)" "$HELPER" "$T/prompt.txt" 2>&1)"; RC=$?
TOOK=$((SECONDS - START))
if [ ! -e "$NOTO/timeout" ] && [ ! -e "$NOTO/gtimeout" ] && [ "$RC" -eq 3 ] && [ "$TOOK" -le 8 ] && printf '%s' "$OUT" | grep -q 'outer timeout' && printf '%s' "$OUT" | grep -qx 'BUDGET: validation exceeded its wall-clock budget of 2 s'; then
    ok "no timeout binary: the watchdog ends a hung agy at the budget (${TOOK}s)"
else
    bad "watchdog without timeout(1)" "rc=$RC took=${TOOK}s out=$OUT"
fi
# ... and, with no pkill on PATH either, its background child as well.
sleep 1
CHILD="$(cat "$T/hang3-child.pid" 2>/dev/null)"
if [ ! -e "$NOTO/pkill" ] && [ -n "$CHILD" ] && ! kill -0 "$CHILD" 2>/dev/null; then
    ok "no timeout binary, no pkill: the watchdog kills the hung agy's child too"
else
    bad "watchdog child kill" "child=$CHILD still alive or pkill on PATH"
    [ -n "$CHILD" ] && kill "$CHILD" 2>/dev/null
fi
make_fake quick 'printf "VERDICT: PASS\n"'
OUT="$(env -u AGY_OUTER_TIMEOUT PATH="$NOTO" AGY_BIN="$T/quick" "$(command -v bash)" "$HELPER" "$T/prompt.txt" 2>&1)"; RC=$?
if [ "$RC" -eq 0 ] && printf '%s' "$OUT" | grep -qx 'VERDICT: PASS'; then ok "no timeout binary: a quick answer passes through"; else bad "watchdog path, quick answer" "rc=$RC out=$OUT"; fi

# 7f. AGY_OUTER_TIMEOUT can only shorten the outer kill: 0 (timeout(1) treats
#     it as "no limit"), a value above the budget, a negative or a non-number is
#     replaced by the budget, with a note on stderr. A slow agy ends at the 2 s budget.
make_fake slow 'sleep 8; echo "VERDICT: PASS"'
for v in 0 60 -5 soon; do
    START=$SECONDS
    OUT="$(env -u AGY_PRINT_TIMEOUT CONDUCTOR_VALIDATION_BUDGET_SECONDS=2 AGY_OUTER_TIMEOUT="$v" AGY_BIN="$T/slow" bash "$HELPER" "$T/prompt.txt" 2>&1)"; RC=$?
    TOOK=$((SECONDS - START))
    if [ "$RC" -eq 3 ] && [ "$TOOK" -le 6 ] && printf '%s' "$OUT" | grep -qx 'BUDGET: validation exceeded its wall-clock budget of 2 s' && printf '%s' "$OUT" | grep -q "AGY_OUTER_TIMEOUT=$v .*using the validation budget, 2 s"; then
        ok "AGY_OUTER_TIMEOUT=$v is clamped to the 2 s budget (${TOOK}s)"
    else
        bad "AGY_OUTER_TIMEOUT=$v clamped to the budget" "rc=$RC took=${TOOK}s out=$OUT"
    fi
done
START=$SECONDS
OUT="$(env -u AGY_PRINT_TIMEOUT PATH="$NOTO" CONDUCTOR_VALIDATION_BUDGET_SECONDS=2 AGY_OUTER_TIMEOUT=0 AGY_BIN="$T/slow" "$(command -v bash)" "$HELPER" "$T/prompt.txt" 2>&1)"; RC=$?
TOOK=$((SECONDS - START))
if [ "$RC" -eq 3 ] && [ "$TOOK" -le 8 ] && printf '%s' "$OUT" | grep -qx 'BUDGET: validation exceeded its wall-clock budget of 2 s'; then
    ok "no timeout binary: AGY_OUTER_TIMEOUT=0 is clamped to the 2 s budget too (${TOOK}s)"
else
    bad "watchdog path, AGY_OUTER_TIMEOUT=0 clamped" "rc=$RC took=${TOOK}s out=$OUT"
fi
make_fake args3 'printf "%s\n" "$@" >"'"$T"'/args3.txt"; printf "VERDICT: PASS\n"'
OUT="$(env -u AGY_PRINT_TIMEOUT CONDUCTOR_VALIDATION_BUDGET_SECONDS=60 AGY_OUTER_TIMEOUT=007 AGY_BIN="$T/args3" bash "$HELPER" "$T/prompt.txt" 2>&1)"; RC=$?
if [ "$RC" -eq 0 ] && printf '%s' "$OUT" | grep -qx 'VERDICT: PASS' && ! printf '%s' "$OUT" | grep -q 'AGY_OUTER_TIMEOUT'; then ok "AGY_OUTER_TIMEOUT below the budget is kept, no note"; else bad "AGY_OUTER_TIMEOUT below the budget kept" "rc=$RC out=$OUT"; fi

# 8. Metered API keys never reach agy. Variable names are assembled so this
#    file contains no literal credential-variable assignment.
make_fake envdump 'env | cut -d= -f1 >"'"$T"'/env.txt"; echo "VERDICT: PASS"'
K1="GEMINI_API""_KEY"; K2="GOOGLE_API""_KEY"
run "$T/envdump" "$T/prompt.txt" "$K1=dummy-not-a-key" "$K2=dummy-not-a-key"
if [ "$RC" -eq 0 ] && ! grep -qx "$K1" "$T/env.txt" && ! grep -qx "$K2" "$T/env.txt"; then ok "Gemini/Google API-key variables stripped from agy env"; else bad "API-key vars stripped" "rc=$RC vars=$(grep -E 'API' "$T/env.txt" | tr '\n' ' ')"; fi

# 9. The prompt reaches agy byte-for-byte as one argument (no eval of $, `, quotes).
printf '%s\n' 'He said "hi" and $(touch '"$T"'/pwned) `id` $HOME '"'"'q'"'" >"$T/nasty.txt"
make_fake echoarg 'while [ $# -gt 0 ]; do if [ "$1" = "-p" ]; then printf "%s\n" "$2" >"'"$T"'/got.txt"; fi; shift; done; echo "VERDICT: PASS"'
run "$T/echoarg" "$T/nasty.txt"
{ printf '%s\n\n' 'Do not use any tools. Do not read, write or run anything. Answer only from the text below.'; cat "$T/nasty.txt"; } >"$T/nasty.expected"
if [ "$RC" -eq 0 ] && cmp -s "$T/nasty.expected" "$T/got.txt" && [ ! -e "$T/pwned" ]; then ok "prompt passed verbatim, nothing evaluated"; else bad "prompt verbatim" "rc=$RC got=$(cat "$T/got.txt" 2>/dev/null)"; fi

# 10. Missing / empty / oversized prompt file -> ERROR, agy not called.
run "$T/ok" "$T/does-not-exist.txt"
if [ "$RC" -eq 2 ] && printf '%s' "$OUT" | grep -q '^VERDICT: ERROR$'; then ok "missing prompt file -> ERROR"; else bad "missing prompt" "rc=$RC out=$OUT"; fi
: >"$T/empty.txt"
run "$T/ok" "$T/empty.txt"
if [ "$RC" -eq 2 ] && printf '%s' "$OUT" | grep -q 'empty'; then ok "empty prompt file -> ERROR"; else bad "empty prompt" "rc=$RC out=$OUT"; fi
head -c 2000 /dev/zero | tr '\0' 'a' >"$T/big.txt"
run "$T/ok" "$T/big.txt" AGY_MAX_PROMPT_BYTES=1000
if [ "$RC" -eq 2 ] && printf '%s' "$OUT" | grep -q 'limit'; then ok "oversized prompt -> ERROR"; else bad "oversized prompt" "rc=$RC out=$OUT"; fi

# 11. Bad AGY_BIN (e.g. an alias string, the original bug) -> ERROR, not empty.
run "alias agy='/x/agy --dangerously-skip-permissions'" "$T/prompt.txt"
if [ "$RC" -eq 3 ] && printf '%s' "$OUT" | grep -q 'not found or not executable'; then ok "alias-text binary -> ERROR, not silent empty"; else bad "alias-text binary" "rc=$RC out=$OUT"; fi

# 12. Without AGY_BIN, resolution yields a real file even when the calling
#     shell defines agy as an alias (zsh -c with an alias, then the helper).
if command -v zsh >/dev/null 2>&1; then
    mkdir -p "$T/bin" && cp "$T/ok" "$T/bin/agy"
    OUT="$(PATH="$T/bin:$PATH" zsh -c 'alias agy="/nonexistent/agy --x"; bash "$1" "$2"' _ "$HELPER" "$T/prompt.txt" 2>&1)"; RC=$?
    if [ "$RC" -eq 0 ] && printf '%s' "$OUT" | grep -q '^VERDICT: PASS$'; then ok "resolves real binary when caller has an agy alias"; else bad "alias-shell resolution" "rc=$RC out=$OUT"; fi
fi

# 13. Static regression: no agent resolves agy with `command -v agy`.
if grep -rn 'AGY="\$(command -v agy' "$ROOT/agents" >/dev/null 2>&1; then
    bad "no agent uses command -v agy" "$(grep -rn 'AGY="\$(command -v agy' "$ROOT/agents")"
else
    ok "no agent resolves agy with command -v"
fi

# 14. Optional live call.
if [ "$LIVE" -eq 1 ]; then
    printf 'Reply with exactly these two lines and nothing else:\nVERDICT: PASS\nSUMMARY: live agy-print check\n' >"$T/live.txt"
    OUT="$(AGY_OUTER_TIMEOUT=300 AGY_PRINT_TIMEOUT=4m bash "$HELPER" "$T/live.txt" 2>&1)"; RC=$?
    printf '     live output: %s\n' "$(printf '%s' "$OUT" | tr '\n' '|')"
    if [ "$RC" -eq 0 ] && printf '%s' "$OUT" | grep -q 'VERDICT: PASS'; then ok "live agy call returns a verdict"; else bad "live agy call" "rc=$RC out=$OUT"; fi

    # Real agy print timeout: 1 s is too short for this prompt.
    printf 'Write a 1500 word essay on rivers, then end with VERDICT: PASS\n' >"$T/live-tmo.txt"
    OUT="$(AGY_OUTER_TIMEOUT=120 AGY_PRINT_TIMEOUT=1s bash "$HELPER" "$T/live-tmo.txt" 2>&1)"; RC=$?
    printf '     live timeout output: %s\n' "$(printf '%s' "$OUT" | tr '\n' '|')"
    if [ "$RC" -eq 3 ] && printf '%s' "$OUT" | grep -q '^VERDICT: ERROR$' && printf '%s' "$OUT" | grep -q 'print timeout'; then ok "live agy print timeout -> ERROR"; else bad "live agy print timeout" "rc=$RC out=$OUT"; fi
fi

printf '\n%d passed, %d failed\n' "$PASS" "$FAIL"
[ "$FAIL" -eq 0 ]
