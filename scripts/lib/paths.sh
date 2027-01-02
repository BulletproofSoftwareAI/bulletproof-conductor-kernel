#!/bin/bash
# scripts/lib/paths.sh
#
# Shared path resolution for the kernel. Source this instead of hardcoding
# any absolute path.
#
# The kernel makes NO assumption about where sibling plugins live on disk.
# Every externally-owned path resolves in this order:
#
#   1. An explicit environment override, if the operator set one.
#   2. A conventional, XDG-ish location the operator can create.
#   3. A kernel-local fallback inside the plugin directory.
#
# Nothing here depends on a particular checkout layout (e.g. "~/Code/..").
#
# Usage:
#     . "${CLAUDE_PLUGIN_ROOT:-...}/scripts/lib/paths.sh"
#     db="$(kernel_audit_db_path)"

# --- kernel root -------------------------------------------------------------

# Resolve the kernel's own directory. CLAUDE_PLUGIN_ROOT is set by Claude Code
# when the kernel runs as an installed plugin; otherwise derive it from this
# file's location so the scripts also work from a plain git checkout.
kernel_root() {
  if [ -n "${CLAUDE_PLUGIN_ROOT:-}" ] && [ -d "${CLAUDE_PLUGIN_ROOT}" ]; then
    printf '%s\n' "${CLAUDE_PLUGIN_ROOT}"
    return 0
  fi
  local this_dir
  this_dir="$( cd "$( dirname "${BASH_SOURCE[0]}" )" && pwd )"
  # scripts/lib -> scripts -> <kernel root>
  ( cd "${this_dir}/../.." && pwd )
}

# --- kernel-owned state ------------------------------------------------------

# Where the kernel keeps data it owns. Operators may relocate this wholesale.
kernel_state_dir() {
  if [ -n "${CONDUCTOR_STATE_DIR:-}" ]; then
    printf '%s\n' "${CONDUCTOR_STATE_DIR}"
    return 0
  fi
  printf '%s\n' "${XDG_STATE_HOME:-$HOME/.local/state}/conductor-kernel"
}

# --- governance audit trail --------------------------------------------------

# Path to the governance-plugin audit database.
#
# governance-plugin is an OPTIONAL dependency. When it is not installed, audit
# emission degrades to a local JSONL fallback (see kernel_audit_fallback_path)
# rather than failing.
#
# Resolution order. Steps 2, 3, 5 and 6 mirror governance-plugin's own resolver
# (governance/lib/paths.py: audit_db_path / data_dir), so a default governance
# install is found without configuration. <root>/state/audit.db and an XDG
# path alone are not enough: governance writes neither, so the kernel would never
# find the real database.
#   1. $AUDIT_DB_OVERRIDE                     — explicit operator override
#   2. $GOVERNANCE_AUDIT_DB                   — governance's own override
#   3. $GOVERNANCE_DATA_DIR/audit.db          — governance's data-dir override
#   4. $GOVERNANCE_PLUGIN_ROOT/state/audit.db — legacy layout; only if it exists
#   5. <config>/plugins/data/governance-*/audit.db, first that exists
#      (<config> = $CLAUDE_CONFIG_DIR or ~/.claude; governance's marketplace
#      install data dir, "governance@<marketplace>" with unsafe chars as "-")
#   6. <config>/governance/audit.db           — governance's non-cache default
#   Otherwise: step 6's path (callers test for existence).
kernel_audit_db_path() {
  if [ -n "${AUDIT_DB_OVERRIDE:-}" ]; then
    printf '%s\n' "${AUDIT_DB_OVERRIDE}"
    return 0
  fi
  if [ -n "${GOVERNANCE_AUDIT_DB:-}" ]; then
    printf '%s\n' "${GOVERNANCE_AUDIT_DB}"
    return 0
  fi
  if [ -n "${GOVERNANCE_DATA_DIR:-}" ]; then
    printf '%s\n' "${GOVERNANCE_DATA_DIR}/audit.db"
    return 0
  fi
  if [ -n "${GOVERNANCE_PLUGIN_ROOT:-}" ] && [ -f "${GOVERNANCE_PLUGIN_ROOT}/state/audit.db" ]; then
    printf '%s\n' "${GOVERNANCE_PLUGIN_ROOT}/state/audit.db"
    return 0
  fi
  local config_dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}" candidate
  for candidate in "$config_dir"/plugins/data/governance-*/audit.db; do
    if [ -f "$candidate" ]; then
      printf '%s\n' "$candidate"
      return 0
    fi
  done
  if [ -f "$config_dir/governance/audit.db" ]; then
    printf '%s\n' "$config_dir/governance/audit.db"
    return 0
  fi
  printf '%s\n' "$config_dir/governance/audit.db"
}

# Local append-only fallback used when the audit DB is unavailable. Keeping
# events here keeps them when governance-plugin is missing.
kernel_audit_fallback_path() {
  if [ -n "${CONDUCTOR_AUDIT_FALLBACK:-}" ]; then
    printf '%s\n' "${CONDUCTOR_AUDIT_FALLBACK}"
    return 0
  fi
  printf '%s\n' "$(kernel_root)/.audit-fallback.jsonl"
}

# Append one event to the JSONL fallback. Used by kernel_audit_emit when the
# audit DB is absent or its INSERT fails, instead of dropping it. Returns
# non-zero when the fallback file cannot be written.
# Usage: kernel_audit_fallback_append <event_type> <payload_json> [event_id] [timestamp]
#
# The line is built by json.dumps, never by string splicing: a payload that is
# not one JSON object (for example one spliced from a stream id holding a `"`)
# is kept as the string `payload_raw`, so it can neither break the line nor add
# keys to it.
kernel_audit_fallback_append() {
  local event_type="$1" payload_json="$2" event_id="${3:-}" ts="${4:-}" line
  [ -n "$event_id" ] || event_id="$(uuidgen 2>/dev/null || python3 -I -c 'import uuid;print(uuid.uuid4())')"
  [ -n "$ts" ] || ts="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  line="$(python3 -I -c '
import json, sys
event_id, ts, event_type, payload = sys.argv[1:5]
rec = {"event_id": event_id, "timestamp": ts, "event_type": event_type}
try:
    p = json.loads(payload)
    if not isinstance(p, dict):
        raise ValueError("not an object")
    rec["payload"] = p
except ValueError:
    rec["payload_raw"] = payload
print(json.dumps(rec, separators=(",", ":")))
' "$event_id" "$ts" "$event_type" "$payload_json")" || return 1
  local fallback
  fallback="$(kernel_audit_fallback_path)"
  # Owner-only, like the DB. A file that cannot be closed (another owner), or is a link (its target
  # keeps its mode), still takes the event: this is the last place for it.
  if [ -f "$fallback" ] && [ ! -L "$fallback" ]; then chmod -- go-rwx "$fallback" 2>/dev/null || true; fi
  ( umask 077; printf '%s\n' "$line" >> "$fallback" )
}

# Build a JSON object for an audit payload from (type, key, value) triples, so
# operator-supplied values (stream ids, reasons, paths) are escaped by json.dumps.
# Types: s = string, j = a JSON value (kept as a string when it does not parse),
# n = a number (null when it is not one).
# Usage: kernel_json s stream_id "$STREAM_ID" j pause_state "$PAUSE_STATE" n http_status "$CODE"
kernel_json() {
  python3 -I -c '
import json, sys
a, out = sys.argv[1:], {}
for i in range(0, len(a) - 2, 3):
    t, k, v = a[i], a[i + 1], a[i + 2]
    if t == "j":
        try:
            out[k] = json.loads(v)
        except ValueError:
            out[k] = v
    elif t == "n":
        try:
            out[k] = int(v)
        except ValueError:
            try:
                out[k] = float(v)
            except ValueError:
                out[k] = None
    else:
        out[k] = v
print(json.dumps(out, separators=(",", ":")))
' "$@"
}

# Write one stream-mode audit event. Every stream script's audit_emit calls this.
#
# The event goes to the audit DB when the DB file exists and the INSERT succeeds
# (a locked DB is waited on for up to 2 s). Otherwise -- no DB file, no
# audit_events table or a wrong schema, a read-only file, a lock held past the
# wait, an INSERT that writes no row (a trigger doing RAISE(IGNORE)) -- it goes
# to the JSONL fallback, with the DB error noted on stderr.
# Before the INSERT, all access of group and others is taken off the DB and its
# side files (-wal, -shm, -journal). The owner's bits stay as they are: a
# read-only DB stays read-only. SQLite gives new side files the mode of the DB.
# When that fails (another owner, a side file that is a link), the DB is not
# written and the event goes to the fallback. A DB reached through a link is
# written only when it is closed already: the mode of a link's target is never
# changed. ACLs are neither read nor changed.
# Running `sqlite3 ... 2>/dev/null || true` would lose the event of an existing
# DB whose INSERT failed and still return success.
#
# When the fallback cannot be written either, the event is lost: this says so on
# stderr ("AUDIT EVENT LOST") and returns 1. It never returns success silently.
# Under `set -e` a plain `audit_emit ...` statement then stops the script.
#
# Values reach Python through argv, never through its source, and the INSERT
# uses bound parameters.
# Usage: kernel_audit_emit <event_type> <payload_json> [event_id]
kernel_audit_emit() {
  local event_type="$1" payload_json="$2" event_id="${3:-}" audit_db ts session_id db_error
  [ -n "$event_id" ] || event_id="$(uuidgen 2>/dev/null || python3 -I -c 'import uuid;print(uuid.uuid4())')"
  ts="$(date -u +"%Y-%m-%dT%H:%M:%SZ")"
  session_id="${STREAM_AUDIT_SESSION_ID:-$(uuidgen 2>/dev/null || python3 -I -c 'import uuid;print(uuid.uuid4())')}"
  audit_db="$(kernel_audit_db_path)"
  if [ -f "$audit_db" ]; then
    if db_error="$(python3 -I -c '
import json, os, sqlite3, stat, sys
db, event_id, ts, session_id, event_type, payload = sys.argv[1:7]
try:
    detail = json.dumps({"payload": json.loads(payload)})
except ValueError:
    detail = json.dumps({"payload_raw": payload})
def owner_only(path):
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(st.st_mode):
        raise RuntimeError(f"{path} is not a regular file")
    if stat.S_IMODE(st.st_mode) & 0o077:
        if linked:
            raise RuntimeError(f"{path} is open to other users and reached through a link, so its mode is not changed")
        os.chmod(path, stat.S_IMODE(st.st_mode) & 0o700)
try:
    # SQLite keeps the side files beside the real file, not beside a link to it.
    linked = os.path.islink(db)
    db = os.path.realpath(db)
    # The DB first: a side file created from then on takes its closed mode.
    for suffix in ("", "-wal", "-shm", "-journal"):
        owner_only(db + suffix)
    con = sqlite3.connect(db, timeout=2.0)
    with con:
        cur = con.execute(
            "INSERT INTO audit_events (event_id, timestamp, audit_session_id, event_type,"
            " agent_id, detail, outcome, human_user_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (event_id, ts, session_id, event_type, "conductor-kernel:stream", detail,
             "success", "kernel"))
        # A trigger doing RAISE(IGNORE) (or INSERT OR IGNORE semantics) makes the
        # statement succeed with no row written: that is a lost event, not success.
        if cur.rowcount != 1:
            raise RuntimeError(f"INSERT wrote {cur.rowcount} rows, not 1")
    con.close()
except Exception as e:
    print(f"{type(e).__name__}: {e}")
    sys.exit(1)
' "$audit_db" "$event_id" "$ts" "$session_id" "$event_type" "$payload_json" 2>&1)"; then
      return 0
    fi
    db_error="audit DB insert failed (${db_error:-unknown error})"
  else
    db_error="audit DB not found"
  fi
  if kernel_audit_fallback_append "$event_type" "$payload_json" "$event_id" "$ts" 2>/dev/null; then
    if [ "$db_error" != "audit DB not found" ]; then
      printf 'conductor-kernel: %s; event %s written to the JSONL fallback %s\n' \
        "$db_error" "$event_type" "$(kernel_audit_fallback_path)" >&2
    fi
    return 0
  fi
  printf 'conductor-kernel: AUDIT EVENT LOST: %s (%s; JSONL fallback %s not writable)\n' \
    "$event_type" "$db_error" "$(kernel_audit_fallback_path)" >&2
  return 1
}

# --- Qdrant ------------------------------------------------------------------

# Qdrant REST endpoint. 6333 is Qdrant's documented default; operators who
# remap the host port set QDRANT_URL.
kernel_qdrant_url() {
  printf '%s\n' "${QDRANT_URL:-http://localhost:6333}"
}

# --- skill index -------------------------------------------------------------

# Directories scanned when building the skill index. The kernel's own skills
# are always included; operators add more via CONDUCTOR_SKILL_DIRS
# (colon-separated), which is how a sibling plugin's skills get indexed.
kernel_skill_dirs() {
  printf '%s\n' "$(kernel_root)/skills"
  if [ -n "${CONDUCTOR_SKILL_DIRS:-}" ]; then
    printf '%s\n' "${CONDUCTOR_SKILL_DIRS}" | tr ':' '\n' | while IFS= read -r d; do
      [ -n "$d" ] && printf '%s\n' "$d"
    done
  fi
}

# Where the generated skill index is written.
kernel_skill_index_path() {
  if [ -n "${CONDUCTOR_SKILL_INDEX:-}" ]; then
    printf '%s\n' "${CONDUCTOR_SKILL_INDEX}"
    return 0
  fi
  printf '%s\n' "$(kernel_state_dir)/skill-index.json"
}
