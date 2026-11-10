#!/usr/bin/env bash
# test-stream-audit-fallback.sh — no stream-mode audit event may be silently dropped.
#
# README/INSTALL say stream-mode audit falls back to a local JSONL file when the
# governance audit DB is absent. Earlier, only stream-init.sh and
# stream-handle-event.sh did; stream-pause, -resume, -health, -spawn-workflow
# and -state-mutate ran `[ -f "$audit_db" ] && ... || return 0` and lost the
# event. Each case below runs one script with no audit DB and asserts that the
# fallback file gained exactly the event that script emits.
#
# Network: no n8n key is set (the scripts take their manual path), and the one
# script that needs Qdrant (state-mutate, also called by spawn-workflow) talks to
# a throwaway mock bound to 127.0.0.1 on an ephemeral port, stopped on exit.
#
# Exit 0 = all pass, 1 = any failure.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
STREAM="$ROOT/lib/stream"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); echo "PASS: $1"; }
bad() { FAIL=$((FAIL + 1)); echo "FAIL: $1"; }

TMP="$(mktemp -d)"
MOCK_PID=""
cleanup() {
    [ -n "$MOCK_PID" ] && kill "$MOCK_PID" 2>/dev/null
    [ -n "${LOCK_PID:-}" ] && kill "$LOCK_PID" 2>/dev/null
    [ -n "${TMP:-}" ] && chmod -R u+w "$TMP" 2>/dev/null
    [ -n "${TMP:-}" ] && [ -d "$TMP" ] && find "$TMP" -depth -delete 2>/dev/null
}
trap cleanup EXIT

# --- Qdrant mock: 200 for everything; GET of a point returns a valid stream state.
cat > "$TMP/mock.py" <<'PY'
import json, sys
from http.server import BaseHTTPRequestHandler, HTTPServer

STATE = {"schema_version": "3.0", "domain": "soc", "stream_id": "s-fallback",
         "subscriptions": [{"source": "x", "kind": "webhook",
                            "authentication": {"kind": "shared_secret",
                                               "secret_ref": "env://STREAM_FALLBACK_TEST_UNSET",
                                               "verification_field": "token"}}]}

class H(BaseHTTPRequestHandler):
    def _ok(self, body):
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
    def do_GET(self):
        self._ok({"result": {"payload": STATE}})
    def do_PUT(self):
        n = int(self.headers.get("Content-Length") or 0)
        self.rfile.read(n)
        self._ok({"result": True, "status": "ok"})
    def log_message(self, *a):
        pass

srv = HTTPServer(("127.0.0.1", 0), H)
with open(sys.argv[1], "w") as f:
    f.write(str(srv.server_address[1]))
srv.serve_forever()
PY
python3 "$TMP/mock.py" "$TMP/port" &
MOCK_PID=$!
for _ in $(seq 1 300); do [ -s "$TMP/port" ] && break; sleep 0.1; done
PORT="$(cat "$TMP/port" 2>/dev/null)"
[ -n "$PORT" ] || { bad "mock Qdrant did not start"; echo "test-stream-audit-fallback: $PASS passed, $FAIL failed"; exit 1; }

export HOME="$TMP/home"
mkdir -p "$HOME"
export AUDIT_DB_OVERRIDE="$TMP/no-such-dir/audit.db"   # never exists
export QDRANT_URL="http://127.0.0.1:$PORT"
unset N8N_API_KEY GOVERNANCE_PLUGIN_ROOT GOVERNANCE_AUDIT_DB GOVERNANCE_DATA_DIR 2>/dev/null || true

# run_case <label> <expected event_type> <script> [args...]
run_case() {
    local label="$1" want="$2"; shift 2
    local fb="$TMP/fb-$label.jsonl"
    : > "$fb"
    CONDUCTOR_AUDIT_FALLBACK="$fb" bash "$@" >/dev/null 2>&1
    if grep -q "\"event_type\":\"$want\"" "$fb"; then
        ok "$label: no audit DB -> '$want' written to the JSONL fallback"
    else
        bad "$label: no audit DB -> '$want' was dropped (fallback has $(wc -l < "$fb" | tr -d ' ') lines)"
    fi
}

run_case pause   stream.pause          "$STREAM/stream-pause.sh"  --stream-id s-fallback --reason test
run_case resume  stream.resume         "$STREAM/stream-resume.sh" --stream-id s-fallback
run_case health  stream.health_checked "$STREAM/stream-health.sh" --stream-id s-fallback
run_case mutate  stream.state_mutate   "$STREAM/stream-state-mutate.sh" --stream-id s-fallback \
    --mutation '[{"op":"add","path":"/spawned_workflow_ids/-","value":{"workflow_id":"wfm-test","state_file_path":"/tmp/x.json","trigger_event_id":"evt-test","spawned_at":"2026-11-04T00:00:00Z","outcome":"pending"}}]'
# The stored state has no spawned_workflow_ids yet. The first append must create
# the list with or without the optional jsonpatch module: RFC 6902 refuses to
# append to an absent list, which lost this mutation and its audit event.
if CONDUCTOR_AUDIT_FALLBACK="$TMP/fb-first-append.jsonl" bash "$STREAM/stream-state-mutate.sh" --stream-id s-fallback \
    --mutation '[{"op":"add","path":"/spawned_workflow_ids/-","value":{"workflow_id":"wfm-first","state_file_path":"/tmp/x.json","trigger_event_id":"evt-test","spawned_at":"2026-11-04T00:00:00Z","outcome":"pending"}}]' 2>/dev/null \
    | python3 -c 'import json,sys; d=json.load(sys.stdin); assert d["ok"] is True and [w["workflow_id"] for w in d["state"]["spawned_workflow_ids"]] == ["wfm-first"], d' 2>/dev/null; then
    ok "mutate: the first append creates spawned_workflow_ids ($(python3 -c 'import jsonpatch' 2>/dev/null && echo "jsonpatch installed" || echo "built-in patcher"))"
else
    bad "mutate: the first append to an absent spawned_workflow_ids did not produce the list"
fi
printf '%s\n' '{"domain":"soc","description":"fallback test"}' > "$TMP/wf.json"
run_case spawn   stream.spawn_workflow "$STREAM/stream-spawn-workflow.sh" --stream-id s-fallback \
    --workflow-def "$TMP/wf.json"
# --trigger-event-id is optional; spawn then records trigger_event_id null in the
# parent stream-state. The schema typed it string-only, so the parent mutation
# always failed validation and the spawned workflow was never recorded.
run_case spawn-records-parent stream.state_mutate "$STREAM/stream-spawn-workflow.sh" --stream-id s-fallback \
    --workflow-def "$TMP/wf.json"

# Positive control for the harness: stream-handle-event.sh already fell back
# before the fix. An auth failure (unresolvable env:// reference) emits
# stream.event_auth_failure.
printf '%s\n' '{"event":{"source":"x"},"auth":{"token":"t"},"subscription":{"source":"x","kind":"webhook","authentication":{"kind":"shared_secret","secret_ref":"env://STREAM_FALLBACK_TEST_UNSET","verification_field":"token"}}}' > "$TMP/ev.json"
printf '#!/usr/bin/env bash\nexec bash "%s" --stream-id s-fallback --stdin < "%s"\n' \
    "$STREAM/stream-handle-event.sh" "$TMP/ev.json" > "$TMP/handle-event-stdin.sh"
run_case handle-event-control stream.event_auth_failure "$TMP/handle-event-stdin.sh"

# --- The DB file EXISTS but the INSERT fails ---------------------------------
# Earlier the scripts ran `sqlite3 ... 2>/dev/null || true`, so an
# existing DB that refused the row (no audit_events table / wrong schema, a
# read-only file, a lock held by another writer such as governance-plugin)
# dropped the event: not in the DB, not in the fallback. Each case must land the
# event in the DB or in the fallback. "good" is the control: the row is in the DB.
SCHEMA_SQL="CREATE TABLE audit_events (event_id TEXT, timestamp TEXT, audit_session_id TEXT, event_type TEXT, agent_id TEXT, detail TEXT, outcome TEXT, human_user_id TEXT);"
LOCK_PID=""
mkdb() { # <kind> <label> -> prints the DB path
    local p="$TMP/db-$1-$2.db"
    case "$1" in
        noschema) sqlite3 "$p" "CREATE TABLE other(x);" ;;
        wrongschema) sqlite3 "$p" "CREATE TABLE audit_events (id INTEGER PRIMARY KEY, note TEXT);" ;;
        readonly) sqlite3 "$p" "$SCHEMA_SQL"; chmod 444 "$p" ;;
        locked|good) sqlite3 "$p" "$SCHEMA_SQL" ;;
    esac
    printf '%s' "$p"
}
where_landed() { # <db> <fallback> <event_type>
    local n
    n="$(sqlite3 "$1" "SELECT count(*) FROM audit_events WHERE event_type='$3';" 2>/dev/null || echo 0)"
    if [ "${n:-0}" -gt 0 ] 2>/dev/null; then echo db; return; fi
    if grep -q "\"event_type\":\"$3\"" "$2" 2>/dev/null; then echo fallback; return; fi
    echo dropped
}
# db_case <kind> <label> <expected event_type> <script> [args...]
db_case() {
    local kind="$1" label="$2" want="$3"; shift 3
    local db fb where
    db="$(mkdb "$kind" "$label")"
    fb="$TMP/fb-$kind-$label.jsonl"
    : > "$fb"
    if [ "$kind" = locked ]; then
        python3 -c 'import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1], isolation_level=None); c.execute("BEGIN EXCLUSIVE"); open(sys.argv[2],"w").write("1"); time.sleep(120)' \
            "$db" "$TMP/locked-$label" &
        LOCK_PID=$!
        for _ in $(seq 1 100); do [ -s "$TMP/locked-$label" ] && break; sleep 0.1; done
    fi
    AUDIT_DB_OVERRIDE="$db" CONDUCTOR_AUDIT_FALLBACK="$fb" bash "$@" >/dev/null 2>&1
    if [ -n "$LOCK_PID" ]; then kill "$LOCK_PID" 2>/dev/null; wait "$LOCK_PID" 2>/dev/null; LOCK_PID=""; fi
    chmod u+w "$db" 2>/dev/null
    where="$(where_landed "$db" "$fb" "$want")"
    if [ "$kind" = good ]; then
        if [ "$where" = db ]; then ok "[$kind] $label: '$want' written to the audit DB"
        else bad "[$kind] $label: '$want' not in the audit DB (landed: $where)"; fi
    elif [ "$where" = dropped ]; then
        bad "[$kind] $label: '$want' DROPPED (not in the DB, not in the fallback)"
    else
        ok "[$kind] $label: '$want' landed in the $where"
    fi
}

INIT_CFG='{"domain":"soc","subscriptions":[{"source":"x","kind":"webhook","authentication":{"kind":"none","audit_warning_acknowledged":true}}],"budget":{"per_event":{"max_input_tokens":1,"max_output_tokens":1,"max_cost_usd":0.01},"per_stream_hour":{"max_total_cost_usd":0.1,"max_total_dispatches":1}}}'
printf '%s\n' "$INIT_CFG" > "$TMP/init.json"
MUT='[{"op":"add","path":"/spawned_workflow_ids/-","value":{"workflow_id":"wfm-db","state_file_path":"/tmp/x.json","trigger_event_id":"evt-db","spawned_at":"2026-11-04T00:00:00Z","outcome":"pending"}}]'

for kind in good noschema wrongschema readonly locked; do
    db_case "$kind" pause  stream.pause          "$STREAM/stream-pause.sh"  --stream-id s-fallback --reason test
    db_case "$kind" resume stream.resume         "$STREAM/stream-resume.sh" --stream-id s-fallback
    db_case "$kind" health stream.health_checked "$STREAM/stream-health.sh" --stream-id s-fallback
    db_case "$kind" mutate stream.state_mutate   "$STREAM/stream-state-mutate.sh" --stream-id s-fallback --mutation "$MUT"
    db_case "$kind" spawn  stream.spawn_workflow "$STREAM/stream-spawn-workflow.sh" --stream-id s-fallback --workflow-def "$TMP/wf.json"
    db_case "$kind" init   stream.init.attempt   "$STREAM/stream-init.sh" --config "$TMP/init.json" --dry-run
    db_case "$kind" handle-event stream.event_auth_failure "$TMP/handle-event-stdin.sh"
done

# --- Both the DB and the fallback fail: never success in silence ------------
# lost_case <label> <script> [args...]: the DB has no audit_events table and the
# fallback path's directory does not exist. stderr must say the event was lost.
lost_case() {
    local label="$1"; shift
    local db err rc=0
    db="$(mkdb noschema "lost-$label")"
    err="$TMP/err-lost-$label.txt"
    AUDIT_DB_OVERRIDE="$db" CONDUCTOR_AUDIT_FALLBACK="$TMP/no-such-dir/fb.jsonl" bash "$@" >/dev/null 2>"$err" || rc=$?
    if grep -q "AUDIT EVENT LOST" "$err"; then
        ok "$label: DB and fallback both failing is reported on stderr (rc=$rc)"
    else
        bad "$label: DB and fallback both failed but stderr does not say the event was lost (rc=$rc): $(head -c 200 "$err")"
    fi
    if [ "$rc" -eq 0 ]; then
        bad "$label: returned success although its audit event was lost"
    else
        ok "$label: does not return success when its audit event was lost"
    fi
}
lost_case pause  "$STREAM/stream-pause.sh"  --stream-id s-fallback --reason test
lost_case resume "$STREAM/stream-resume.sh" --stream-id s-fallback
lost_case health "$STREAM/stream-health.sh" --stream-id s-fallback
lost_case mutate "$STREAM/stream-state-mutate.sh" --stream-id s-fallback --mutation "$MUT"
lost_case spawn  "$STREAM/stream-spawn-workflow.sh" --stream-id s-fallback --workflow-def "$TMP/wf.json"
lost_case handle-event "$TMP/handle-event-stdin.sh"
# init audits with `|| true` (it records the attempt before calling n8n), so only
# the stderr report is required of it.
err="$TMP/err-lost-init.txt"
AUDIT_DB_OVERRIDE="$(mkdb noschema lost-init)" CONDUCTOR_AUDIT_FALLBACK="$TMP/no-such-dir/fb.jsonl" \
    bash "$STREAM/stream-init.sh" --config "$TMP/init.json" --dry-run >/dev/null 2>"$err" || true
if grep -q "AUDIT EVENT LOST" "$err"; then ok "init: DB and fallback both failing is reported on stderr"
else bad "init: DB and fallback both failed but stderr does not say so: $(head -c 200 "$err")"; fi

# --- INSERTs that write no row, hostile ids, a briefly locked DB ------------
# A trigger doing RAISE(IGNORE) makes the INSERT "succeed" with no row.
# That is a lost event: it must go to the fallback, with the reason on stderr.
db="$TMP/db-ignore.db"; fb="$TMP/fb-ignore.jsonl"; err="$TMP/err-ignore.txt"
sqlite3 "$db" "$SCHEMA_SQL CREATE TRIGGER swallow BEFORE INSERT ON audit_events BEGIN SELECT RAISE(IGNORE); END;"
AUDIT_DB_OVERRIDE="$db" CONDUCTOR_AUDIT_FALLBACK="$fb" \
    bash "$STREAM/stream-pause.sh" --stream-id s-ignore --reason test >/dev/null 2>"$err" || true
case "$(where_landed "$db" "$fb" stream.pause)" in
    fallback) ok "RAISE(IGNORE) trigger: the event that wrote no row went to the fallback" ;;
    *) bad "RAISE(IGNORE) trigger: event landed '$(where_landed "$db" "$fb" stream.pause)', not in the fallback" ;;
esac
grep -q "rows, not 1" "$err" && ok "RAISE(IGNORE) trigger: stderr says the INSERT wrote no row" \
    || bad "RAISE(IGNORE) trigger: stderr does not report it: $(head -c 200 "$err")"

# An operator-supplied stream id holding `"`, a control character or a
# JSON fragment must not break the fallback line or add keys to it.
fb="$TMP/fb-quote.jsonl"
HOSTILE_ID="$(printf 'a"},"event_type":"forged","x":{"y":"\001\nz')"
AUDIT_DB_OVERRIDE="$TMP/no-such-dir/audit.db" CONDUCTOR_AUDIT_FALLBACK="$fb" \
    bash "$STREAM/stream-pause.sh" --stream-id "$HOSTILE_ID" --reason 'r"x' >/dev/null 2>&1 || true
if python3 -c '
import json, sys
lines = [l for l in open(sys.argv[1]) if l.strip()]
assert len(lines) == 1, f"{len(lines)} lines"
rec = json.loads(lines[0])
assert sorted(rec) == ["event_id", "event_type", "payload", "timestamp"], sorted(rec)
assert rec["event_type"] == "stream.pause", rec["event_type"]
assert rec["payload"]["stream_id"] == sys.argv[2], rec["payload"]
assert sorted(rec["payload"]) == ["pause_state", "stream_id"], sorted(rec["payload"])
assert rec["payload"]["pause_state"]["reason"] == "r\"x", rec["payload"]["pause_state"]
' "$fb" "$HOSTILE_ID" 2>"$TMP/err-quote.txt"; then
    ok "hostile stream id: one valid fallback line, no forged keys, the id kept verbatim"
else
    bad "hostile stream id: fallback line wrong: $(head -c 200 "$TMP/err-quote.txt") line=$(head -c 200 "$fb")"
fi
# The fallback writer itself: a payload that is not one JSON object is kept as a string.
fb="$TMP/fb-raw.jsonl"
( . "$ROOT/scripts/lib/paths.sh"; CONDUCTOR_AUDIT_FALLBACK="$fb" kernel_audit_fallback_append \
    t.raw '{"a":"b"},"event_type":"forged"' id1 2026-11-05T00:00:00Z )
if python3 -c '
import json, sys
rec = json.loads(open(sys.argv[1]).read())
assert rec["event_type"] == "t.raw" and "payload" not in rec and rec["payload_raw"].startswith("{"), rec
' "$fb" 2>/dev/null; then ok "fallback writer: a spliced payload is kept as payload_raw, event_type not forged"
else bad "fallback writer: spliced payload changed the line: $(head -c 200 "$fb")"; fi

# A lock held for less than the documented 2 s wait is waited out: the
# event lands in the DB, not the fallback. The holder releases 1 s after it has
# the lock, so a wait of 0 s fails and the 2 s wait succeeds.
db="$(mkdb good lockwait)"; fb="$TMP/fb-lockwait.jsonl"
python3 -c 'import sqlite3,sys,time; c=sqlite3.connect(sys.argv[1],isolation_level=None); c.execute("BEGIN EXCLUSIVE"); open(sys.argv[2],"w").write("1"); time.sleep(1.0); c.execute("COMMIT")' \
    "$db" "$TMP/locked-lockwait" &
LOCK_PID=$!
for _ in $(seq 1 100); do [ -s "$TMP/locked-lockwait" ] && break; sleep 0.05; done
AUDIT_DB_OVERRIDE="$db" CONDUCTOR_AUDIT_FALLBACK="$fb" \
    bash "$STREAM/stream-pause.sh" --stream-id s-lockwait --reason test >/dev/null 2>&1 || true
wait "$LOCK_PID" 2>/dev/null; LOCK_PID=""
case "$(where_landed "$db" "$fb" stream.pause)" in
    db) ok "lock held 1 s (< 2 s wait): the INSERT waited and the event is in the DB" ;;
    *) bad "lock held 1 s: event landed '$(where_landed "$db" "$fb" stream.pause)' instead of the DB (the 2 s wait is not honoured)" ;;
esac

echo "test-stream-audit-fallback: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
