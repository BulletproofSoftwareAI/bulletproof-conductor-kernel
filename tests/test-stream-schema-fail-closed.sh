#!/usr/bin/env bash
# test-stream-schema-fail-closed.sh — stream-state-mutate.sh stores nothing it
# could not schema-check.
#
# The script validates the mutated state against schemas/stream-state.schema.json
# before the Qdrant upsert. When the `jsonschema` module was missing, or the
# schema file could not be loaded, the check answered {"ok": true} with an
# advisory note and the unvalidated document was stored. It now refuses the
# mutation (KER-SS-002, exit 2) and performs no upsert.
#
# Network: none. `curl` is a stub on a temporary PATH that plays Qdrant: it
# records "<METHOD> <url>" per call, answers 200, and returns a stored state for
# the point GET. `jsonschema` is controlled through PYTHONPATH with two
# stand-in packages: one that raises ImportError (module not installed) and one
# whose validate() accepts or rejects on a marker, so the result does not depend
# on what the machine running the test has installed.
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

# --- curl stub: a Qdrant that accepts everything -------------------------------
mkdir -p "$TMP/bin" "$TMP/home"
cat > "$TMP/bin/curl" <<'STUB'
#!/usr/bin/env bash
method=GET; url=""
while [ $# -gt 0 ]; do
  case "$1" in
    -X) method="$2"; shift 2 ;;
    -H|--data|-d|-w) shift 2 ;;
    http://*|https://*) url="$1"; shift ;;
    *) shift ;;
  esac
done
printf '%s %s\n' "$method" "$url" >> "$CURL_LOG"
case "$method $url" in
  "GET "*/points/*) printf '%s\n__HTTP__:200' '{"result":{"payload":{"schema_version":"3.0","domain":"soc","stream_id":"s-schema","subscriptions":[{"source":"x","kind":"webhook","authentication":{"kind":"shared_secret","secret_ref":"env://UNSET_IN_TEST","verification_field":"token"}}]}}}' ;;
  *) printf '%s\n__HTTP__:200' '{"result":true,"status":"ok"}' ;;
esac
STUB
chmod +x "$TMP/bin/curl"

# --- stand-ins for the jsonschema module ---------------------------------------
mkdir -p "$TMP/py-absent/jsonschema" "$TMP/py-present/jsonschema"
printf '%s\n' 'raise ImportError("simulated: jsonschema is not installed")' > "$TMP/py-absent/jsonschema/__init__.py"
cat > "$TMP/py-present/jsonschema/__init__.py" <<'PY'
class ValidationError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message
def validate(instance, schema):
    if "__reject__" in instance:
        raise ValidationError("Additional properties are not allowed ('__reject__' was unexpected)")
PY

# --- a second kernel tree whose schema file cannot be loaded ---------------------
mkdir -p "$TMP/kernel/lib/stream" "$TMP/kernel/scripts/lib" "$TMP/kernel/schemas"
cp "$ROOT/lib/stream/stream-state-mutate.sh" "$TMP/kernel/lib/stream/"
cp "$ROOT/scripts/lib/paths.sh" "$TMP/kernel/scripts/lib/"
printf '%s\n' '{ this is not JSON' > "$TMP/kernel/schemas/stream-state.schema.json"

export HOME="$TMP/home"
export AUDIT_DB_OVERRIDE="$TMP/no-such-dir/audit.db"   # never exists
export CONDUCTOR_AUDIT_FALLBACK="$TMP/audit-fallback.jsonl"
export QDRANT_URL="http://qdrant.test:6333"
unset QDRANT_API_KEY GOVERNANCE_PLUGIN_ROOT GOVERNANCE_AUDIT_DB GOVERNANCE_DATA_DIR 2>/dev/null || true

MUT='[{"op":"add","path":"/stream_name","value":"renamed"}]'
MUT_REJECT='[{"op":"add","path":"/__reject__","value":true}]'

# run <label> <kernel root> <PYTHONPATH dir> <mutation>: sets OUT, RC, LOG.
run() {
  LOG="$TMP/curl-$1.log"; : > "$LOG"
  OUT="$(PATH="$TMP/bin:$PATH" CURL_LOG="$LOG" PYTHONPATH="$3" \
    bash "$2/lib/stream/stream-state-mutate.sh" --stream-id s-schema --mutation "$4" 2>/dev/null)"
  RC=$?
}
upserts() { grep -c '^PUT .*/points?wait=true$' "$LOG" || true; }
field() { printf '%s' "$OUT" | python3 -c 'import json,sys; print(json.load(sys.stdin).get(sys.argv[1]))' "$1" 2>/dev/null; }

# refused <label>: exit 2, ok:false, KER-SS-002, and nothing was upserted.
refused() {
  local why=""
  [ "$RC" -eq 2 ] || why+="exit=$RC (want 2); "
  [ "$(field ok)" = "False" ] || why+="ok=$(field ok) (want False); "
  [ "$(field error_code)" = "KER-SS-002" ] || why+="error_code=$(field error_code) (want KER-SS-002); "
  [ "$(upserts)" = "0" ] || why+="$(upserts) upsert(s) reached Qdrant; "
  [ -z "$why" ] && ok "$1" || bad "$1 — $why"
}

run no-module "$ROOT" "$TMP/py-absent" "$MUT"
refused "jsonschema not installed -> the mutation is refused and not stored"
grep -q 'jsonschema' <<<"$(field message)" \
  && ok "jsonschema not installed -> the message names the missing module" \
  || bad "jsonschema not installed -> message does not say why: $(field message)"

run bad-schema "$TMP/kernel" "$TMP/py-present" "$MUT"
refused "schema file cannot be loaded -> the mutation is refused and not stored"
printf '%s' "$OUT" | python3 -c 'import json,sys; json.load(sys.stdin)' 2>/dev/null \
  && ok "schema file cannot be loaded -> the refusal is valid JSON" \
  || bad "schema file cannot be loaded -> output is not valid JSON: $(printf '%s' "$OUT" | head -c 200)"

run invalid "$ROOT" "$TMP/py-present" "$MUT_REJECT"
refused "control: a validator that rejects the state -> KER-SS-002, not stored"

run valid "$ROOT" "$TMP/py-present" "$MUT"
{ [ "$RC" -eq 0 ] && [ "$(field ok)" = "True" ] && [ "$(upserts)" = "1" ]; } \
  && ok "control: a validator that accepts the state -> stored with one upsert" \
  || bad "control: valid mutation gave exit=$RC ok=$(field ok) upserts=$(upserts)"

echo "test-stream-schema-fail-closed: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
