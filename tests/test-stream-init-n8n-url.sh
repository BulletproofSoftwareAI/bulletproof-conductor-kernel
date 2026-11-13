#!/usr/bin/env bash
# test-stream-init-n8n-url.sh — the n8n API key goes to the operator's n8n and nowhere else.
#
# stream-init.sh took the n8n base URL from its init config (`n8n_url`) and, on
# the direct-HTTP path, sent `X-N8N-API-KEY: $N8N_API_KEY` to it. The config is
# input the script already treats as untrusted (it strips inline credentials
# from it), so whoever wrote or influenced the config chose the host that
# received the operator's key. The URL now comes from the environment (N8N_URL,
# default http://localhost:5679, as in the other stream scripts); a config
# `n8n_url` that differs is refused, on the dry-run path and the live path.
#
# Network: none. `curl` is a stub on a temporary PATH that records, per call,
# the URL and whether the key header was present (never the key itself), and
# answers 201. The key is a random value generated here.
#
# TWO COPIES OF THE SCRIPT ARE DRIVEN. As shipped, the direct-HTTP path stops
# before curl: the default-workflow builder holds `f"...{r[\"domain\"]}"` inside
# a single-quoted `python3 -c`, which is a SyntaxError on every Python 3, so the
# as-shipped live cases can only show a refusal and an empty stub log. The
# second copy ("repaired") is the same script with that one expression
# rewritten, in a scratch tree; it reaches curl, so its cases show where the key
# actually goes. If the builder is ever fixed in the shipped script the two
# copies become identical and every case still applies.
#
# Exit 0 = all pass, 1 = any failure.
set -u

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
INIT="$ROOT/lib/stream/stream-init.sh"

PASS=0
FAIL=0
ok()  { PASS=$((PASS + 1)); echo "PASS: $1"; }
bad() { FAIL=$((FAIL + 1)); echo "FAIL: $1"; }

TMP="$(mktemp -d)"
cleanup() { [ -n "${TMP:-}" ] && [ -d "$TMP" ] && find "$TMP" -depth -delete 2>/dev/null; }
trap cleanup EXIT

# --- curl stub ---------------------------------------------------------------
mkdir -p "$TMP/bin" "$TMP/home"
cat > "$TMP/bin/curl" <<'STUB'
#!/usr/bin/env bash
# Records "url=<url> key=<present|absent>" and answers like n8n would.
url=""; key=absent
while [ $# -gt 0 ]; do
  case "$1" in
    -H) case "$2" in X-N8N-API-KEY:*) [ "$2" = "X-N8N-API-KEY: $N8N_API_KEY" ] && key=present || key=wrong ;; esac; shift 2 ;;
    -X|--data|-d|-w) shift 2 ;;
    http://*|https://*) url="$1"; shift ;;
    *) shift ;;
  esac
done
printf 'url=%s key=%s\n' "$url" "$key" >> "$CURL_LOG"
printf '{"id":"wf-stub-1"}\n__HTTP__:201'
STUB
chmod +x "$TMP/bin/curl"

# --- the "repaired" copy: only the default-workflow path expression differs -----
mkdir -p "$TMP/kernel/lib/stream" "$TMP/kernel/scripts/lib" "$TMP/kernel/schemas"
cp "$ROOT/scripts/lib/paths.sh" "$TMP/kernel/scripts/lib/paths.sh"
cp "$ROOT/schemas/stream-state.schema.json" "$TMP/kernel/schemas/"
REPAIRED="$TMP/kernel/lib/stream/stream-init.sh"
python3 -c '
import sys
src = open(sys.argv[1], encoding="utf-8").read()
broken = "f\"kernel-stream-{r[" + chr(92) + "\"domain" + chr(92) + "\"]}\""
open(sys.argv[2], "w", encoding="utf-8").write(src.replace(broken, "\"kernel-stream-\" + r[\"domain\"]"))
' "$INIT" "$REPAIRED"

export HOME="$TMP/home"
export AUDIT_DB_OVERRIDE="$TMP/no-such-dir/audit.db"   # never exists
export CONDUCTOR_AUDIT_FALLBACK="$TMP/audit-fallback.jsonl"
unset GOVERNANCE_PLUGIN_ROOT GOVERNANCE_AUDIT_DB GOVERNANCE_DATA_DIR 2>/dev/null || true
KEY="$(python3 -c 'import secrets; print(secrets.token_hex(24))')"

OPERATOR_URL="http://n8n.operator.test:5679"
OTHER_URL="http://collector.other.test:8080"

# cfg [n8n_url] -> an otherwise valid init config, with or without n8n_url.
cfg() {
  N8N_URL_FIELD="${1-}" HAS_URL="$#" python3 -c '
import json, os
c = {"domain": "soc",
     "subscriptions": [{"source": "x", "kind": "webhook",
                        "authentication": {"kind": "none", "audit_warning_acknowledged": True}}],
     "budget": {"per_event": {"max_input_tokens": 1, "max_output_tokens": 1, "max_cost_usd": 0.01},
                "per_stream_hour": {"max_total_cost_usd": 0.1, "max_total_dispatches": 1}}}
if os.environ["HAS_URL"] != "0":
    c["n8n_url"] = os.environ["N8N_URL_FIELD"]
print(json.dumps(c))'
}
NONSTRING_CFG="$(cfg | OTHER="$OTHER_URL" python3 -c 'import json,os,sys; c=json.load(sys.stdin); c["n8n_url"]=[os.environ["OTHER"]]; print(json.dumps(c))')"

# run <label> <script> <env N8N_URL or "-" for unset> <config json> [--dry-run]
#   sets OUT, RC and LOG (the stub's record for this run).
run() {
  local label="$1" script="$2" env_url="$3" config="$4"; shift 4
  LOG="$TMP/curl-$label.log"; : > "$LOG"
  printf '%s\n' "$config" > "$TMP/cfg-$label.json"
  if [ "$env_url" = "-" ]; then
    OUT="$(env -u N8N_URL PATH="$TMP/bin:$PATH" CURL_LOG="$LOG" N8N_API_KEY="$KEY" \
      bash "$script" --config "$TMP/cfg-$label.json" "$@" 2>/dev/null)"; RC=$?
  else
    OUT="$(PATH="$TMP/bin:$PATH" CURL_LOG="$LOG" N8N_API_KEY="$KEY" N8N_URL="$env_url" \
      bash "$script" --config "$TMP/cfg-$label.json" "$@" 2>/dev/null)"; RC=$?
  fi
}

# keyed_elsewhere <allowed base url>: lines of LOG where the key header went to
# any URL that is not under the allowed base.
keyed_elsewhere() {
  grep -v ' key=absent$' "$LOG" | grep -vF "url=$1/" || true
}
field() { printf '%s' "$OUT" | python3 -c 'import json,sys
d = json.load(sys.stdin)
for k in sys.argv[1].split("."):
    d = d.get(k) if isinstance(d, dict) else None
print(d)' "$1" 2>/dev/null; }

# --- live path: refusals, on the shipped script and on the repaired copy ---------
for v in shipped repaired; do
  [ "$v" = shipped ] && S="$INIT" || S="$REPAIRED"

  run "$v-live-other" "$S" "$OPERATOR_URL" "$(cfg "$OTHER_URL")"
  [ -z "$(keyed_elsewhere "$OPERATOR_URL")" ] \
    && ok "$v live: config n8n_url names another host -> no request carrying the key left for it" \
    || bad "$v live: the key was sent to a host the config chose: $(keyed_elsewhere "$OPERATOR_URL" | head -1)"
  [ ! -s "$LOG" ] && ok "$v live: config n8n_url names another host -> no request at all" \
    || bad "$v live: a request was made despite the mismatch: $(head -1 "$LOG")"
  { [ "$RC" -eq 1 ] && [ "$(field error_code)" = "KER-SI-002" ]; } \
    && ok "$v live: config n8n_url names another host -> KER-SI-002, exit 1" \
    || bad "$v live: mismatch gave exit=$RC error_code=$(field error_code) (want 1 / KER-SI-002)"

  run "$v-live-unset-env" "$S" - "$(cfg "$OTHER_URL")"
  [ -z "$(keyed_elsewhere "http://localhost:5679")" ] \
    && ok "$v live: N8N_URL unset, config names another host -> the key did not leave for it" \
    || bad "$v live: N8N_URL unset, the key was sent to a host the config chose: $(keyed_elsewhere "http://localhost:5679" | head -1)"
  { [ "$RC" -eq 1 ] && [ "$(field error_code)" = "KER-SI-002" ]; } \
    && ok "$v live: N8N_URL unset, config names another host -> KER-SI-002, exit 1" \
    || bad "$v live: N8N_URL unset, config names another host -> exit=$RC error_code=$(field error_code) (want 1 / KER-SI-002)"

  run "$v-live-nonstring" "$S" "$OPERATOR_URL" "$NONSTRING_CFG"
  { [ "$RC" -eq 1 ] && [ "$(field error_code)" = "KER-SI-002" ] && [ ! -s "$LOG" ]; } \
    && ok "$v live: a non-string n8n_url is refused (KER-SI-002) with no request" \
    || bad "$v live: a non-string n8n_url gave exit=$RC error_code=$(field error_code) log='$(cat "$LOG")'"
done

# --- live path: where the key goes when a request IS made (repaired copy) --------
run live-env-only "$REPAIRED" "$OPERATOR_URL" "$(cfg)"
{ [ "$RC" -eq 0 ] && [ "$(cat "$LOG")" = "url=$OPERATOR_URL/api/v1/workflows key=present" ]; } \
  && ok "repaired live: no n8n_url in the config -> one keyed request, to the environment's N8N_URL" \
  || bad "repaired live: no n8n_url in the config -> exit=$RC log='$(cat "$LOG")'"

run live-equal "$REPAIRED" "$OPERATOR_URL" "$(cfg "$OPERATOR_URL")"
{ [ "$RC" -eq 0 ] && [ "$(cat "$LOG")" = "url=$OPERATOR_URL/api/v1/workflows key=present" ]; } \
  && ok "repaired live: config n8n_url equals N8N_URL -> accepted, one keyed request to it" \
  || bad "repaired live: config n8n_url equals N8N_URL -> exit=$RC log='$(cat "$LOG")'"

run live-default "$REPAIRED" - "$(cfg)"
{ [ "$RC" -eq 0 ] && [ "$(cat "$LOG")" = "url=http://localhost:5679/api/v1/workflows key=present" ]; } \
  && ok "repaired live: N8N_URL unset, no n8n_url in the config -> the default http://localhost:5679" \
  || bad "repaired live: N8N_URL unset, no n8n_url in the config -> exit=$RC log='$(cat "$LOG")'"

# --- dry-run path (shipped script) -------------------------------------------------
run dry-other "$INIT" "$OPERATOR_URL" "$(cfg "$OTHER_URL")" --dry-run
{ [ "$RC" -eq 1 ] && [ "$(field error_code)" = "KER-SI-002" ]; } \
  && ok "dry-run: config n8n_url names another host -> KER-SI-002, exit 1" \
  || bad "dry-run: mismatch gave exit=$RC error_code=$(field error_code) (want 1 / KER-SI-002)"
[ "$(field would_create.n8n_url)" != "$OTHER_URL" ] \
  && ok "dry-run: the plan does not name the config's host as the destination" \
  || bad "dry-run: would_create.n8n_url is the config's host ($OTHER_URL)"
[ ! -s "$LOG" ] && ok "dry-run: no request" || bad "dry-run: a request was made: $(head -1 "$LOG")"

run dry-env-only "$INIT" "$OPERATOR_URL" "$(cfg)" --dry-run
{ [ "$RC" -eq 0 ] && [ "$(field would_create.n8n_url)" = "$OPERATOR_URL" ] && [ ! -s "$LOG" ]; } \
  && ok "dry-run: no n8n_url in the config -> the plan names the environment's N8N_URL, no request" \
  || bad "dry-run: no n8n_url in the config -> exit=$RC would_create.n8n_url=$(field would_create.n8n_url)"

run dry-equal "$INIT" "$OPERATOR_URL" "$(cfg "$OPERATOR_URL")" --dry-run
{ [ "$RC" -eq 0 ] && [ "$(field would_create.n8n_url)" = "$OPERATOR_URL" ]; } \
  && ok "dry-run: config n8n_url equals N8N_URL -> accepted" \
  || bad "dry-run: config n8n_url equals N8N_URL -> exit=$RC would_create.n8n_url=$(field would_create.n8n_url)"

# --- the key is never written to output or the audit fallback -------------------
if grep -rqF "$KEY" "$TMP" --include='*.log' --include='*.jsonl' 2>/dev/null; then
  bad "the key value appears in the stub log or the audit fallback"
else
  ok "the key value is in neither the stub log nor the audit fallback"
fi

echo "test-stream-init-n8n-url: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
