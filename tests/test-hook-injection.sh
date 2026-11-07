#!/usr/bin/env bash
# test-hook-injection.sh — regression tests for shell-to-Python source injection
# in the shared hook code (hooks/scripts/post-state-write.sh and
# hooks/scripts/lib/state-utils.sh). Shipped byte-identical by conductor-kernel
# and conductor-dev.
#
# Before the fix both files spliced shell variables (the written file's path,
# the schema path, a jq-style field name) into `python3 -c "..."` source between
# single quotes. A directory name containing a quote therefore ran arbitrary
# Python inside a hook that fires with no permission prompt. The fix passes
# every value through argv to a quoted heredoc, so the source never changes.
#
# Each case plants a payload that would `touch` a marker file in the working
# directory and asserts that (a) the marker was NOT created and (b) the hook
# still did its real job on the same path (validation ran / the field was read),
# so a "fix" that merely skips the work fails too.
#
# Exit 0 = all pass, 1 = any failure.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
HOOK="$ROOT/hooks/scripts/post-state-write.sh"
UTILS="$ROOT/hooks/scripts/lib/state-utils.sh"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); echo "PASS: $1"; }
bad() { FAIL=$((FAIL + 1)); echo "FAIL: $1"; }

TMP="$(mktemp -d)"
cleanup() { [ -n "${TMP:-}" ] && [ -d "$TMP" ] && find "$TMP" -depth -delete 2>/dev/null; }
trap cleanup EXIT

# A directory name that closes the Python string literal, runs os.system, and
# reopens it. Valid as a single path component (no slash).
# shellcheck disable=SC2016
PAYLOAD="X' if __import__('os').system('touch PWNED') else 'X"
EVIL_DIR="$TMP/$PAYLOAD"
mkdir -p "$EVIL_DIR"

# --- 1. post-state-write.sh: FILE_PATH reaches the jsonschema validator -------
if python3 -c "import jsonschema" 2>/dev/null; then
    # Schema-INVALID on purpose in both repos' schemas (schema_version is an
    # enum), so a working validator must print a schema warning for this path.
    printf '%s\n' '{"schema_version":"not-a-version","project_name":"inj"}' > "$EVIL_DIR/conductor-state.json"
    INPUT="$(jq -cn --arg p "$EVIL_DIR/conductor-state.json" '{tool_name:"Write",tool_input:{file_path:$p}}')"
    OUT="$(cd "$TMP" && printf '%s' "$INPUT" | bash "$HOOK" 2>/dev/null)"
    if [ -e "$TMP/PWNED" ]; then
        bad "post-state-write: quote in the state file's directory executed code (PWNED created)"
        rm -f "$TMP/PWNED"
    else
        ok "post-state-write: quote in the state file's directory did not execute code"
    fi
    case "$OUT" in
        *"schema validation failed"*) ok "post-state-write: schema validation still ran on the quoted path" ;;
        *) bad "post-state-write: schema validation did not run on the quoted path (out: ${OUT:0:200})" ;;
    esac
else
    echo "SKIP: post-state-write jsonschema path (python3 jsonschema not installed)"
fi

# --- 2/3. state-utils.sh python fallback (no jq on PATH) ----------------------
# Build a PATH that has python3, the coreutils the helpers need and `touch` (so a
# successful injection is observable), but no jq.
NOJQ="$TMP/nojq-bin"
BASH_BIN="$(command -v bash)"
mkdir -p "$NOJQ"
for b in python3 dirname touch; do
    src="$(command -v "$b")" || { bad "state-utils: $b not found"; continue; }
    ln -s "$src" "$NOJQ/$b"
done

cat > "$EVIL_DIR/conductor-state.json" <<'JSON'
{"project_name":"inj","tier":"STANDARD","current_phase":{"number":2,"name":"design"},"current_step":{"number":1,"name":"s","status":"in_progress"},"completed_tasks":[]}
JSON

GOT="$(cd "$EVIL_DIR" && PATH="$NOJQ" "$BASH_BIN" -c '. "$1"; command -v jq >/dev/null && echo JQ_PRESENT; read_state_field ".current_phase.name"' _ "$UTILS" 2>/dev/null)"
if [ -e "$EVIL_DIR/PWNED" ]; then
    bad "state-utils read_state_field: quote in the state path executed code"
    rm -f "$EVIL_DIR/PWNED"
else
    ok "state-utils read_state_field: quote in the state path did not execute code"
fi
[ "$GOT" = "design" ] && ok "state-utils read_state_field: python fallback still reads the field" \
    || bad "state-utils read_state_field: expected 'design', got '${GOT:0:120}'"

# The field argument is the second injection point in read_state_field.
# shellcheck disable=SC2016
FIELD_PAYLOAD=".x'.lstrip() if __import__('os').system('touch PWNED') else '"
(cd "$EVIL_DIR" && PATH="$NOJQ" "$BASH_BIN" -c '. "$1"; read_state_field "$2"' _ "$UTILS" "$FIELD_PAYLOAD" >/dev/null 2>&1)
if [ -e "$EVIL_DIR/PWNED" ]; then
    bad "state-utils read_state_field: quote in the field name executed code"
    rm -f "$EVIL_DIR/PWNED"
else
    ok "state-utils read_state_field: quote in the field name did not execute code"
fi

SUM="$(cd "$EVIL_DIR" && PATH="$NOJQ" "$BASH_BIN" -c '. "$1"; get_status_summary' _ "$UTILS" 2>/dev/null)"
if [ -e "$EVIL_DIR/PWNED" ]; then
    bad "state-utils get_status_summary: quote in the state path executed code"
    rm -f "$EVIL_DIR/PWNED"
else
    ok "state-utils get_status_summary: quote in the state path did not execute code"
fi
case "$SUM" in
    *"Project: inj"*"Phase 2: design"*) ok "state-utils get_status_summary: python fallback still summarises" ;;
    *) bad "state-utils get_status_summary: unexpected summary '${SUM:0:200}'" ;;
esac

echo "test-hook-injection: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
