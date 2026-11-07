#!/usr/bin/env bash
# lib/stream/stream-resume.sh — kernel.stream.resume implementation (REQ-KER-013)
#
# Reactivates the n8n workflow (active=true) and clears pause_state.
# Mirror of stream-pause.sh.

set -euo pipefail

SCRIPT_DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
KERNEL_ROOT="$( cd "$SCRIPT_DIR/../.." && pwd )"
# shellcheck source=scripts/lib/paths.sh
. "$KERNEL_ROOT/scripts/lib/paths.sh"

STREAM_ID=""

usage() {
  cat <<'USAGE'
stream-resume.sh — kernel.stream.resume wrapper

USAGE:
  stream-resume.sh --stream-id <id>
USAGE
}

while [ $# -gt 0 ]; do
  case "$1" in
    --stream-id) STREAM_ID="$2"; shift 2 ;;
    -h|--help) usage; exit 0 ;;
    *) echo "{\"ok\":false,\"error_code\":\"INVALID-ARG\",\"message\":\"unknown arg $1\"}"; exit 1 ;;
  esac
done

[ -n "$STREAM_ID" ] || { echo '{"ok":false,"error_code":"INVALID-ARG","message":"--stream-id required"}'; exit 1; }

audit_emit() {
  # Audit DB, else the JSONL fallback; says so on stderr and returns 1 only
  # when both fail (scripts/lib/paths.sh: kernel_audit_emit).
  kernel_audit_emit "$1" "$2"
}

RESUMED_AT="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
audit_emit "stream.resume" "$(kernel_json s stream_id "$STREAM_ID" s resumed_at "$RESUMED_AT")" >/dev/null

N8N_URL="${N8N_URL:-http://localhost:5679}"
if [ -z "${N8N_API_KEY:-}" ]; then
  cat <<MANUAL
{"ok":true,"manual_n8n":true,"stream_id":"$STREAM_ID","resumed_at":"$RESUMED_AT","note":"State recorded. n8n active=true toggle must be invoked from MCP context or set N8N_API_KEY."}
MANUAL
  exit 0
fi

RESP="$(curl -sS -w '\n__HTTP__:%{http_code}' \
  -X POST "$N8N_URL/api/v1/workflows/$STREAM_ID/activate" \
  -H "X-N8N-API-KEY: $N8N_API_KEY" 2>&1 || true)"
HTTP_CODE="$(printf '%s' "$RESP" | sed -n 's/.*__HTTP__:\([0-9]*\)/\1/p' | tail -1)"

case "$HTTP_CODE" in
  200|204) printf '{"ok":true,"stream_id":"%s","resumed_at":"%s"}\n' "$STREAM_ID" "$RESUMED_AT" ;;
  401|403) audit_emit "stream.n8n_unauthorized" "$(kernel_json s tool activate n http_status "$HTTP_CODE")" >/dev/null
           echo '{"ok":false,"error_code":"KER-SI-004","message":"n8n unauthorized"}'; exit 3 ;;
  404) echo "{\"ok\":false,\"error_code\":\"KER-SE-001\",\"message\":\"stream not found: $STREAM_ID\"}"; exit 2 ;;
  *)   echo "{\"ok\":false,\"error_code\":\"KER-SI-001\",\"message\":\"n8n activate failed HTTP ${HTTP_CODE:-0}\"}"; exit 1 ;;
esac
