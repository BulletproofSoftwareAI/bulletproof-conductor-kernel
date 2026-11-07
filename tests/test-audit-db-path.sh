#!/usr/bin/env bash
# test-audit-db-path.sh — the kernel finds the governance audit DB where
# governance-plugin actually writes it.
#
# governance-plugin resolves its DB as $GOVERNANCE_AUDIT_DB, else
# <data dir>/audit.db with <data dir> = $GOVERNANCE_DATA_DIR, $CLAUDE_PLUGIN_DATA,
# <config>/plugins/data/governance-<marketplace>/ (marketplace install) or
# <config>/governance/ (governance/lib/paths.py). An earlier kernel looked only at $GOVERNANCE_PLUGIN_ROOT/state/audit.db and
# $XDG_STATE_HOME/governance-plugin/state/audit.db, so with governance installed
# verify-audit-emission.sh exited 77 (SKIP) and stream audit went to the JSONL
# fallback. Each case builds a governance-style layout under a throwaway HOME and
# asserts scripts/lib/paths.sh and scripts/verify-audit-emission.sh find it, and
# that scripts/code-mode-audit-mcp.py's resolver agrees.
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

mkdb() { mkdir -p "$(dirname "$1")"; : > "$1"; chmod 600 "$1"; }

# resolve <env assignments...> : print kernel_audit_db_path under a clean env
resolve() {
    env -i PATH="$PATH" "$@" bash -c '. "$1/scripts/lib/paths.sh"; kernel_audit_db_path' _ "$ROOT"
}
resolve_py() {
    env -i PATH="$PATH" "$@" python3 - "$ROOT/scripts/code-mode-audit-mcp.py" <<'PY'
import ast, os, sys
from pathlib import Path
src = open(sys.argv[1]).read()
fn = next(n for n in ast.parse(src).body
          if isinstance(n, ast.FunctionDef) and n.name == "_governance_audit_db")
ns = {"os": os, "Path": Path}
exec(compile(ast.Module(body=[fn], type_ignores=[]), "resolver", "exec"), ns)
print(ns["_governance_audit_db"]())
PY
}
verify_rc() {
    env -i PATH="$PATH" "$@" bash "$ROOT/scripts/verify-audit-emission.sh" >/dev/null 2>&1
    echo $?
}

# 1. Marketplace install: <HOME>/.claude/plugins/data/governance-<market>/audit.db
H1="$TMP/h1"
DB1="$H1/.claude/plugins/data/governance-bulletproofsoftware-ai/audit.db"
mkdb "$DB1"
got="$(resolve HOME="$H1")"
[ "$got" = "$DB1" ] && ok "marketplace data dir is found by paths.sh" || bad "marketplace data dir: got '$got'"
got="$(resolve_py HOME="$H1")"
[ "$got" = "$DB1" ] && ok "marketplace data dir is found by code-mode-audit-mcp.py" || bad "mcp resolver: got '$got'"
rc="$(verify_rc HOME="$H1")"
[ "$rc" = "0" ] && ok "verify-audit-emission.sh passes (0) against the marketplace layout" \
    || bad "verify-audit-emission.sh exited $rc against the marketplace layout (77 = not found)"

# 2. CLAUDE_CONFIG_DIR relocates <config>
C2="$TMP/cfg2"
DB2="$C2/plugins/data/governance-mkt/audit.db"
mkdb "$DB2"
got="$(resolve HOME="$TMP/empty" CLAUDE_CONFIG_DIR="$C2")"
[ "$got" = "$DB2" ] && ok "CLAUDE_CONFIG_DIR is honoured" || bad "CLAUDE_CONFIG_DIR: got '$got'"

# 3. Non-cache default <config>/governance/audit.db
H3="$TMP/h3"
DB3="$H3/.claude/governance/audit.db"
mkdb "$DB3"
got="$(resolve HOME="$H3")"
[ "$got" = "$DB3" ] && ok "<config>/governance/audit.db is found" || bad "non-cache default: got '$got'"

# 4. governance's own overrides
got="$(resolve HOME="$TMP/empty" GOVERNANCE_AUDIT_DB="$TMP/x/a.db")"
[ "$got" = "$TMP/x/a.db" ] && ok "GOVERNANCE_AUDIT_DB is honoured" || bad "GOVERNANCE_AUDIT_DB: got '$got'"
got="$(resolve HOME="$TMP/empty" GOVERNANCE_DATA_DIR="$TMP/dd")"
[ "$got" = "$TMP/dd/audit.db" ] && ok "GOVERNANCE_DATA_DIR is honoured" || bad "GOVERNANCE_DATA_DIR: got '$got'"

# 5. AUDIT_DB_OVERRIDE still wins over everything
got="$(resolve HOME="$H1" GOVERNANCE_AUDIT_DB="$TMP/x/a.db" AUDIT_DB_OVERRIDE="$TMP/o.db")"
[ "$got" = "$TMP/o.db" ] && ok "AUDIT_DB_OVERRIDE wins" || bad "AUDIT_DB_OVERRIDE: got '$got'"

# 6. Negative control: nothing installed -> verify SKIPs with 77
rc="$(verify_rc HOME="$TMP/nothing")"
[ "$rc" = "77" ] && ok "control: no governance install -> verify-audit-emission.sh SKIPs (77)" \
    || bad "control: expected 77 with nothing installed, got $rc"

echo "test-audit-db-path: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
