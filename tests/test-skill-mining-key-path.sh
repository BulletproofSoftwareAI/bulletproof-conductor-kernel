#!/usr/bin/env bash
# test-skill-mining-key-path.sh — the Qdrant key file default in
# scripts/lib/skill-mining-helpers.sh resolves under $HOME.
#
# sm__resolve_qdrant_key reads QDRANT_API_KEY from the environment, else from
# $QDRANT_ENV_FILE, else from <HOME>/.bulletproof-memory/.env. An earlier kernel
# wrote that default as "${QDRANT_ENV_FILE:-~/.bulletproof-memory/.env}". Inside
# double quotes the `~` is never expanded, so the loop tested the literal
# relative path ./~/.bulletproof-memory/.env, never found the key, and skill
# mining exited 2 with "QDRANT_API_KEY not found" unless the key was exported.
# Each case runs the resolver under a clean env with a throwaway HOME; the key
# values are dummies.
#
# Exit 0 = all pass, 1 = any failure.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); echo "PASS: $1"; }
bad() { FAIL=$((FAIL + 1)); echo "FAIL: $1"; }

TMP="$(mktemp -d)"
cleanup() { [ -n "${TMP:-}" ] && [ -d "$TMP" ] && find "$TMP" -depth -delete 2>/dev/null; }
trap cleanup EXIT

# resolve <cwd> <env assignments...> : run the resolver from <cwd> under a clean
# env; prints the key it found (or nothing), then a line "rc=<status>".
resolve() {
    local cwd="$1"; shift
    (cd "$cwd" && env -i PATH="$PATH" "$@" bash -c '
        . "$1/scripts/lib/skill-mining-helpers.sh"
        sm__resolve_qdrant_key; rc=$?; echo; echo "rc=$rc"' _ "$ROOT" 2>/dev/null)
}
flat() { printf '%s' "$1" | tr '\n' ' '; }

writekey() { mkdir -p "$(dirname "$1")"; printf 'OTHER=1\nQDRANT_API_KEY=%s\n' "$2" > "$1"; chmod 600 "$1"; }

# 1. Default path: <HOME>/.bulletproof-memory/.env is read with no override set.
H1="$TMP/h1"
writekey "$H1/.bulletproof-memory/.env" "dummy-from-home"
out="$(resolve "$TMP" HOME="$H1")"
[ "$(printf '%s\n' "$out" | head -n1)" = "dummy-from-home" ] \
    && ok "default key file under \$HOME is read" \
    || bad "default key file under \$HOME: got '$(flat "$out")'"

# 2. The literal '~' path is NOT what is read: a file at <cwd>/~/.bulletproof-memory/.env
#    (where the unexpanded default pointed) must not supply the key.
C2="$TMP/c2"
writekey "$C2/~/.bulletproof-memory/.env" "dummy-from-literal-tilde"
out="$(resolve "$C2" HOME="$TMP/empty")"
case "$out" in
    *dummy-from-literal-tilde*) bad "a literal './~/...' path supplied the key (tilde not expanded)" ;;
    *rc=1*) ok "a literal './~/...' path is not read" ;;
    *) bad "literal tilde case: unexpected output '$(flat "$out")'" ;;
esac

# 3. QDRANT_ENV_FILE still overrides the default.
writekey "$TMP/custom/key.env" "dummy-from-override"
out="$(resolve "$TMP" HOME="$H1" QDRANT_ENV_FILE="$TMP/custom/key.env")"
[ "$(printf '%s\n' "$out" | head -n1)" = "dummy-from-override" ] \
    && ok "QDRANT_ENV_FILE overrides the default" \
    || bad "QDRANT_ENV_FILE: got '$(flat "$out")'"

# 4. An exported QDRANT_API_KEY wins over any file.
out="$(resolve "$TMP" HOME="$H1" QDRANT_API_KEY="dummy-from-env")"
[ "$(printf '%s\n' "$out" | head -n1)" = "dummy-from-env" ] \
    && ok "exported QDRANT_API_KEY wins" \
    || bad "exported key: got '$(flat "$out")'"

# 5. Negative control: no key anywhere -> the resolver fails (rc=1).
out="$(resolve "$TMP" HOME="$TMP/nothing")"
case "$out" in
    *rc=1*) ok "control: no key anywhere -> resolver returns 1" ;;
    *) bad "control: expected rc=1 with no key, got '$(flat "$out")'" ;;
esac

echo "test-skill-mining-key-path: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
