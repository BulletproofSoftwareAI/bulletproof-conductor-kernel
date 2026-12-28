#!/usr/bin/env python3
"""
audit_emitter.py — Emit conductor audit events to external SIEM (Wazuh, Splunk, syslog).

Triggered by PostToolUse hook after a successful conductor-state.json write.
Compares the new state against the cached prior state, identifies new audit
events, filters by audit_sink.events_to_emit[], and emits each as JSON over
the configured transport.

WHERE THE SINK IS CONFIGURED. conductor-state.json is written by the agent the
audit trail is about, so it does NOT choose where audit records go. The
destination (`transport`, `syslog_target`, `syslog_facility`, `syslog_app_name`,
`auth`) is read from the "audit_sink" object of the operator-owned config
outside every project (see "Trusted operator config" below):
$CONDUCTOR_AUDIT_SUBSTRATE_CONFIG, else
~/.config/conductor-kernel/audit-substrate.json. The state file still opts the
project in (`enabled`) and picks `events_to_emit`; its transport, target and
auth keys are ignored, with a one-time notice. See resolve_sink().

The trusted file's "audit_sink" and the state file's use the same key names
(keys marked T are honoured only in the trusted file):

    "audit_sink": {
        "enabled": true,
        "transport": "syslog-udp",     # T  syslog-udp | syslog-tcp | syslog-tls | http | file
        "syslog_target": "wazuh.example.com:514",   # T  host:port for syslog; URL for http; path for file
        "syslog_facility": "local0",   # T  optional, default local0
        "syslog_app_name": "conductor", # T  optional, default conductor
        "events_to_emit": [
            "phase_transition",
            "gate_pass",
            "gate_block",
            "gate_decision",
            "kill_switch",
            "escalation",
            "nhi_spawn",
            "nhi_terminate",
            "handoff",
            "gemini_validation",
            "review_cap_hit",
            "prohibited_behavior",
            "recovery_attempt",
            "recovery_success",
            "recovery_exhausted",
            "cost_threshold",
            "workflow.tier_classified",
            "compliance_overview_generated",
            "workflow_complete"
        ],
        "auth": {
            "hmac_secret_env": "CONDUCTOR_AUDIT_HMAC_SECRET"  # T  for http transport
        },
        "emit_count": 0,
        "last_error": null
    }

Fail-open: emitter errors NEVER block the state write. Failures are recorded
in audit_sink.last_error but execution continues.

Exit codes:
    0 = success (or fail-open after error)
    Always 0 — emitter must never break the hook.

Usage:
    python3 audit_emitter.py <state-file-path>

The cache directory ($STATE_DIR/.conductor-cache/) holds:
    - prior_state.json: snapshot of state at previous emit (for diff)
    - audit-outbox.json: computed events not yet sent, oldest first (see Outbox)
    - audit-outbox.lock: the lock every emitter on this state file takes; it
      also holds the outbox counter (see Outbox)
When the cache cannot be written, the queue and its snapshot are kept in
$STATE_DIR/.conductor-audit-outbox.json instead (see Outbox).
"""

import errno
import fcntl
import hashlib
import hmac
import json
import logging
import logging.handlers
import os
import socket
import sys
import tempfile
import time
import uuid
import urllib.request
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

# ---------- Severity mapping ----------
SEVERITY_BY_EVENT = {
    "prohibited_behavior":  "critical",
    "kill_switch":          "critical",
    "escalation":           "error",
    "gate_block":           "error",
    "review_cap_stop":      "error",
    "review_cap_hit":       "warning",
    "recovery_exhausted":   "error",
    "cost_threshold":       "warning",
    "gate_cold_start":      "warning",
    "gemini_validation_fail": "warning",
    "gate_decision":        "info",
    "gate_pass":            "info",
    "phase_transition":     "info",
    "workflow.tier_classified": "info",
    "nhi_spawn":            "info",
    "nhi_terminate":        "info",
    "handoff":              "info",
    "gemini_validation":    "info",
    "recovery_attempt":     "notice",
    "recovery_success":     "notice",
    "compliance_overview_generated": "notice",
    "workflow_complete":    "notice",
}

SYSLOG_SEVERITY = {
    "critical": logging.CRITICAL,
    "error":    logging.ERROR,
    "warning":  logging.WARNING,
    "notice":   25,            # syslog NOTICE between WARNING(30) and INFO(20)
    "info":     logging.INFO,
}


# ---------- Helpers ----------
def safe_load_json(path):
    try:
        with open(path) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None


def safe_get(d, *keys, default=None):
    for k in keys:
        if not isinstance(d, dict):
            return default
        d = d.get(k)
        if d is None:
            return default
    return d


def list_diff(prior, current):
    """Return items in current that are not in prior (by full equality)."""
    prior = prior or []
    current = current or []
    prior_set = {json.dumps(p, sort_keys=True) for p in prior}
    return [c for c in current if json.dumps(c, sort_keys=True) not in prior_set]


# ---------- Event detection ----------
def detect_events(prior, current):
    """Compare prior and current state, return list of new audit events."""
    events = []
    project = current.get("project_name", "unknown")

    # Phase transition
    prior_phase = safe_get(prior, "current_phase", "number")
    curr_phase = safe_get(current, "current_phase", "number")
    if prior_phase != curr_phase and curr_phase is not None:
        events.append({
            "event_type": "phase_transition",
            "payload": {
                "project": project,
                "from_phase": prior_phase,
                "to_phase": curr_phase,
                "phase_name": safe_get(current, "current_phase", "name"),
            }
        })

    # Tier classification: the first tier of a workflow, and every change of it
    if current.get("tier") and prior.get("tier") != current["tier"]:
        events.append({
            "event_type": "workflow.tier_classified",
            "payload": {"project": project, "from_tier": prior.get("tier"),
                        **{key: current.get("tier" + field) for key, field in (
                            ("tier", ""), ("score", "_score"), ("rationale", "_rationale"),
                            ("signals", "_signals"), ("override", "_override"))}},
        })

    # Verification gate transitions
    prior_vs = safe_get(prior, "verification_status", default={}) or {}
    curr_vs = safe_get(current, "verification_status", default={}) or {}
    if isinstance(prior_vs, dict) and isinstance(curr_vs, dict):
        for gate, new_status in curr_vs.items():
            if gate == "advisory_findings" or gate == "completeness_report_path":
                continue
            old_status = prior_vs.get(gate)
            if old_status != new_status and new_status is not None:
                if new_status == "pass":
                    events.append({
                        "event_type": "gate_pass",
                        "payload": {"project": project, "gate": gate, "status": new_status},
                    })
                elif new_status == "fail":
                    events.append({
                        "event_type": "gate_block",
                        "payload": {"project": project, "gate": gate, "status": new_status},
                    })
                events.append({
                    "event_type": "gate_decision",
                    "payload": {"project": project, "gate": gate, "from": old_status, "to": new_status},
                })

    # NHI lifecycle (new instances or status transitions)
    prior_nhi = {n.get("nhi_id"): n for n in (prior.get("agent_instances") or [])}
    curr_nhi = {n.get("nhi_id"): n for n in (current.get("agent_instances") or [])}
    for nhi_id, n in curr_nhi.items():
        if nhi_id not in prior_nhi:
            events.append({
                "event_type": "nhi_spawn",
                "payload": {"project": project, "nhi_id": nhi_id, "agent": n.get("agent"),
                            "parent_nhi_id": n.get("parent_nhi_id")},
            })
        elif prior_nhi[nhi_id].get("status") != n.get("status") and n.get("status") in ("completed", "failed", "killed"):
            events.append({
                "event_type": "nhi_terminate",
                "payload": {"project": project, "nhi_id": nhi_id, "agent": n.get("agent"),
                            "status": n.get("status"),
                            "tools_used_count": len(n.get("tools_used") or [])},
            })
            if n.get("status") == "killed":
                events.append({
                    "event_type": "kill_switch",
                    "payload": {"project": project, "nhi_id": nhi_id, "agent": n.get("agent")},
                })

    # Handoffs
    new_handoffs = list_diff(prior.get("handoff_history"), current.get("handoff_history"))
    for h in new_handoffs:
        events.append({
            "event_type": "handoff",
            "payload": {"project": project,
                        "handoff_id": h.get("handoff_id"),
                        "source": h.get("source_agent"),
                        "target": h.get("target_agent"),
                        "status": h.get("status")},
        })

    # Gemini validations
    new_validations = list_diff(prior.get("gemini_validations"), current.get("gemini_validations"))
    for v in new_validations:
        verdict = v.get("verdict")
        events.append({
            "event_type": "gemini_validation_fail" if verdict in ("FAIL", "PARTIAL") else "gemini_validation",
            "payload": {"project": project,
                        "validation_id": v.get("validation_id"),
                        "agent_validated": v.get("agent_validated"),
                        "verdict": verdict,
                        "completion_pct": v.get("completion_pct"),
                        "issues_count": len(v.get("issues") or [])},
        })

    # Review budget cap hits (scripts/review-budget.py): a review gate ran out of
    # rounds or an external validation ran out of time. Each one either carried
    # open findings forward or stopped the run; both are recorded.
    prior_hits = safe_get(prior, "review_budget", "cap_hits") or []
    curr_hits = safe_get(current, "review_budget", "cap_hits") or []
    if isinstance(prior_hits, list) and isinstance(curr_hits, list):
        for h in list_diff(prior_hits, curr_hits):
            if not isinstance(h, dict):
                continue
            events.append({
                "event_type": "review_cap_stop" if h.get("action") == "stop" else "review_cap_hit",
                "payload": {"project": project,
                            "kind": h.get("kind"),
                            "phase": h.get("phase"),
                            "gate": h.get("gate"),
                            "limit": h.get("limit"),
                            "used": h.get("used"),
                            "action": h.get("action"),
                            "finding_ids": h.get("finding_ids"),
                            "reason": h.get("reason")},
            })

    # Failed tasks (any new failed task is an escalation event)
    new_failures = list_diff(prior.get("failed_tasks"), current.get("failed_tasks"))
    for f in new_failures:
        events.append({
            "event_type": "escalation",
            "payload": {"project": project,
                        "step": f.get("step"),
                        "name": f.get("name"),
                        "agent": f.get("agent"),
                        "failure_type": f.get("failure_type"),
                        "retry_count": f.get("retry_count")},
        })

    # Cost threshold breach
    prior_exceeded = safe_get(prior, "cost_tracking", "budget_exceeded", default=False)
    curr_exceeded = safe_get(current, "cost_tracking", "budget_exceeded", default=False)
    if not prior_exceeded and curr_exceeded:
        events.append({
            "event_type": "cost_threshold",
            "payload": {"project": project,
                        "budget_limit_usd": safe_get(current, "cost_tracking", "budget_limit_usd"),
                        "estimated_cost_usd": safe_get(current, "cost_tracking", "estimated_cost_usd")},
        })

    # Recovery events
    new_recoveries = list_diff(safe_get(prior, "recovery", "recovery_history") or [],
                                safe_get(current, "recovery", "recovery_history") or [])
    for r in new_recoveries:
        et = r.get("event_type", "recovery_attempt").replace("recovery.", "recovery_")
        events.append({
            "event_type": et,
            "payload": {"project": project,
                        "step": r.get("step"),
                        "failure_category": r.get("failure_category"),
                        "strategy": r.get("strategy"),
                        "outcome": r.get("outcome")},
        })

    # Workflow completion
    prior_step_status = safe_get(prior, "current_step", "status")
    curr_step_status = safe_get(current, "current_step", "status")
    curr_phase_num = safe_get(current, "current_phase", "number")
    if (prior_step_status != "completed" and curr_step_status == "completed"
            and (curr_phase_num == 7 or curr_phase_num == "7")):
        events.append({
            "event_type": "workflow_complete",
            "payload": {"project": project,
                        "tier": current.get("tier"),
                        "completed_tasks": len(current.get("completed_tasks") or [])},
        })

    return events


# ---------- Emission transports ----------
def build_event_record(event, audit_session_id, source_host):
    """Wrap a detected event with envelope metadata for SIEM ingestion."""
    severity = SEVERITY_BY_EVENT.get(event["event_type"], "info")
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "event_type": event["event_type"],
        "severity": severity,
        "source": "conductor-kernel",
        "source_host": source_host,
        "audit_session_id": audit_session_id,
        "schema_version": "1.0",
        "payload": event["payload"],
    }


def emit_syslog(record, sink_config):
    """Emit a single record via syslog (UDP/TCP/TLS)."""
    target = sink_config.get("syslog_target", "")
    if ":" in target:
        host, port_s = target.rsplit(":", 1)
        try:
            port = int(port_s)
        except ValueError:
            port = 514
    else:
        host, port = target, 514

    transport = sink_config.get("transport", "syslog-udp")
    facility_name = sink_config.get("syslog_facility", "local0")
    app_name = sink_config.get("syslog_app_name", "conductor")

    facility = getattr(logging.handlers.SysLogHandler, f"LOG_{facility_name.upper()}", logging.handlers.SysLogHandler.LOG_LOCAL0)
    severity = SYSLOG_SEVERITY.get(record["severity"], logging.INFO)

    if transport == "syslog-udp":
        sock_type = socket.SOCK_DGRAM
    else:
        sock_type = socket.SOCK_STREAM

    handler = logging.handlers.SysLogHandler(
        address=(host, port),
        facility=facility,
        socktype=sock_type,
    )
    if transport == "syslog-tls":
        # Wrap socket with TLS
        import ssl
        try:
            ctx = ssl.create_default_context()
            # create_default_context() still permits TLS 1.0/1.1 on some builds.
            # Both are deprecated (RFC 8996) and this socket carries audit
            # records (CodeQL py/insecure-protocol).
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.check_hostname = True
            ctx.verify_mode = ssl.CERT_REQUIRED
            handler.socket = ctx.wrap_socket(handler.socket, server_hostname=host)
        except (ssl.SSLError, OSError) as e:
            handler.close()
            raise RuntimeError(f"TLS wrap failed: {e}")

    logger = logging.getLogger("conductor.audit")
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(logging.DEBUG)

    # RFC 5424-ish: APP-NAME PROCID JSON-payload
    msg = f"{app_name} {os.getpid()} {json.dumps(record, separators=(',', ':'))}"
    logger.log(severity, msg)
    handler.close()


_ALLOWED_HTTP_SCHEMES = {"http", "https"}


def emit_http(record, sink_config):
    """Emit via HTTP POST (e.g., Wazuh API, generic webhook).

    Target URL is audit_sink.syslog_target of the trusted operator config (see resolve_sink).
    Scheme is allowlisted to http(s) only — rejects file://, ftp://, gopher://, etc. that
    would otherwise let urllib.urlopen exfiltrate the audit payload or read local files.
    """
    target = sink_config.get("syslog_target")
    if not target:
        raise ValueError("http transport requires syslog_target as URL")

    # Allowlist scheme before urlopen (SSRF/local-file mitigation)
    from urllib.parse import urlparse
    parsed = urlparse(target)
    if parsed.scheme not in _ALLOWED_HTTP_SCHEMES:
        raise ValueError(
            f"http transport rejected target scheme '{parsed.scheme}' — allowed: {sorted(_ALLOWED_HTTP_SCHEMES)}"
        )

    payload = json.dumps(record).encode("utf-8")
    headers = {"Content-Type": "application/json", "User-Agent": "conductor-audit/1.0"}

    # Optional HMAC signature
    auth_cfg = sink_config.get("auth") or {}
    secret_env = auth_cfg.get("hmac_secret_env")
    if secret_env:
        secret = os.environ.get(secret_env)
        if secret:
            sig = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
            headers["X-Conductor-Signature"] = f"sha256={sig}"

    req = urllib.request.Request(target, data=payload, headers=headers, method="POST")  # noqa: S310 -- scheme allowlisted above
    # Errors reach last_error and the operator's systemMessage, and the text of
    # an HTTP error can come from the sink (reason phrase, body, a malformed
    # status line, a redirect target). So the error is a fixed text: the status
    # code when one was parsed, otherwise the exception's class name only.
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:  # noqa: S310 -- scheme allowlisted above
            status = resp.status
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"HTTP {e.code} from the audit sink") from None
    except Exception as e:
        why = type(e).__name__
        reason = getattr(e, "reason", None)
        if isinstance(reason, BaseException):
            why += f" ({type(reason).__name__})"
        raise RuntimeError(f"{why} from the audit sink") from None
    if status >= 400:
        raise RuntimeError(f"HTTP {status} from the audit sink")


def emit_file(record, sink_config):
    """Emit by appending JSON-line to a file (for Wazuh agent file monitor)."""
    target = sink_config.get("syslog_target")
    if not target:
        raise ValueError("file transport requires syslog_target as path")

    target = os.path.expanduser(target)
    os.makedirs(os.path.dirname(target), exist_ok=True)
    with open(target, "a") as f:
        f.write(json.dumps(record) + "\n")


# ---------- Trusted operator config: substrate interpreter / cwd (and the sink destination) ----------
#
# SECURITY. The substrate transport EXECUTES a program. Until
# this fix it took that program (`substrate_python`) and its working directory (`substrate_cwd`) from
# conductor-state.json's audit_sink block, and post-state-write.sh runs this emitter after every
# state write with no permission prompt — so anything able to write a conductor-state.json could make
# the hook execute an arbitrary binary from an arbitrary directory.
#
# conductor-state.json is now NEVER consulted for either value. They come only from an operator-owned
# config file outside every project:
#
#     $CONDUCTOR_AUDIT_SUBSTRATE_CONFIG   (if set, the ONLY path tried; must be absolute)
#     ~/.config/conductor-kernel/audit-substrate.json   (otherwise)
#
#     {"substrate_python": "/abs/path/.venv/bin/python", "substrate_cwd": "/abs/dir"}
#
# The config file, the interpreter and the cwd each must be: an absolute path whose realpath is NOT
# under the project (the state file's directory, or the nearest enclosing git root) nor under /tmp or
# /var/tmp; owned by the current uid or root; not group- or world-writable (nor its parent directory).
# The interpreter must be an executable regular file; the cwd a directory. Anything else raises
# SubstrateTrustError, which the caller records in audit_sink.last_error and continues: fail-open for
# the state write, fail-closed for exec. The CLI runs with `python -I` so neither the cwd nor
# PYTHON* environment variables can put a planted module on sys.path.
SUBSTRATE_CONFIG_ENV = "CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"
DEFAULT_SUBSTRATE_CONFIG = os.path.join("~", ".config", "conductor-kernel", "audit-substrate.json")
_SUBSTRATE_CONFIG_MAX_BYTES = 65536


class SubstrateTrustError(Exception):
    """The substrate interpreter/cwd could not be taken from a trusted source; nothing is executed."""


def _is_under(path, root):
    root = root.rstrip("/") or "/"
    return path == root or path.startswith(root + "/") or root == "/"


def _project_roots(state_path):
    """Directories a state writer is assumed to control: the state file's directory and the nearest
    enclosing git root (so a state file in a sub-directory still protects the whole repo)."""
    state_dir = os.path.realpath(os.path.dirname(os.path.abspath(state_path)))
    roots = [state_dir]
    d = state_dir
    while True:
        if os.path.exists(os.path.join(d, ".git")):
            if d not in roots:
                roots.append(d)
            break
        parent = os.path.dirname(d)
        if parent == d:
            break
        d = parent
    return roots


def _forbidden_roots(state_path):
    temp_roots = {os.path.realpath(p) for p in ("/tmp", "/var/tmp")} | {"/tmp", "/var/tmp"}
    return sorted(temp_roots) + _project_roots(state_path)


def _require_trusted_path(label, raw, state_path, kind):
    """Validate one trusted path. kind: 'config' (readable regular file), 'exe' (executable regular
    file) or 'dir'. Returns the realpath on success; raises SubstrateTrustError otherwise."""
    import stat as _stat

    if not isinstance(raw, str) or not raw or "\x00" in raw:
        raise SubstrateTrustError(f"{label} is missing or not a string")
    if not os.path.isabs(raw):
        raise SubstrateTrustError(f"{label} {raw!r} is not an absolute path")
    real = os.path.realpath(raw)
    for root in _forbidden_roots(state_path):
        if _is_under(real, root):
            # Reason first: update_emit_count truncates last_error to 200 chars.
            raise SubstrateTrustError(f"{label} resolves under forbidden root {root!r}: {raw!r} -> {real!r}")
    uid = os.getuid()
    for path, what in ((real, label), (os.path.dirname(real), f"{label} parent directory")):
        try:
            st = os.stat(path)
        except OSError as e:
            raise SubstrateTrustError(f"{what} {path!r} is not accessible: {e}")
        if st.st_uid not in (uid, 0):
            raise SubstrateTrustError(f"{what} {path!r} is owned by uid {st.st_uid}, not {uid} or root")
        if st.st_mode & (_stat.S_IWGRP | _stat.S_IWOTH):
            raise SubstrateTrustError(f"{what} {path!r} is group- or world-writable")
        if path == real:
            if kind == "dir" and not _stat.S_ISDIR(st.st_mode):
                raise SubstrateTrustError(f"{what} {path!r} is not a directory")
            if kind in ("exe", "config") and not _stat.S_ISREG(st.st_mode):
                raise SubstrateTrustError(f"{what} {path!r} is not a regular file")
            if kind == "exe" and not os.access(path, os.X_OK):
                raise SubstrateTrustError(f"{what} {path!r} is not executable")
    return real


def trusted_config_path():
    """Path of the operator-owned config: $CONDUCTOR_AUDIT_SUBSTRATE_CONFIG, else the default."""
    override = os.environ.get(SUBSTRATE_CONFIG_ENV)
    return override if override else os.path.expanduser(DEFAULT_SUBSTRATE_CONFIG)


def load_trusted_config(state_path, cfg_path):
    """Read and validate the operator-owned config at `cfg_path` (which must exist). Returns the
    parsed JSON object; raises SubstrateTrustError when the file fails any trust check."""
    real_cfg = _require_trusted_path("substrate config", cfg_path, state_path, "config")
    try:
        with open(real_cfg, "rb") as f:
            raw = f.read(_SUBSTRATE_CONFIG_MAX_BYTES + 1)
    except OSError as e:
        raise SubstrateTrustError(f"substrate config {cfg_path!r} is unreadable: {e}")
    if len(raw) > _SUBSTRATE_CONFIG_MAX_BYTES:
        raise SubstrateTrustError(f"substrate config {cfg_path!r} exceeds {_SUBSTRATE_CONFIG_MAX_BYTES} bytes")
    try:
        cfg = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as e:
        raise SubstrateTrustError(f"substrate config {cfg_path!r} is not valid JSON: {e}")
    if not isinstance(cfg, dict):
        raise SubstrateTrustError(f"substrate config {cfg_path!r} is not a JSON object")
    return cfg


def resolve_substrate_exec(state_path):
    """Return (python_bin, cwd) for the substrate CLI from the trusted operator config ONLY.

    `python_bin` is returned as configured (not resolved) so a venv interpreter keeps its venv; its
    realpath has been validated. Raises SubstrateTrustError when no valid trusted config exists."""
    cfg_path = trusted_config_path()
    if not os.path.lexists(cfg_path):
        raise SubstrateTrustError(
            f"no trusted substrate config at {cfg_path!r}; conductor-state.json audit_sink."
            "substrate_python/substrate_cwd are ignored, so nothing was executed"
        )
    cfg = load_trusted_config(state_path, cfg_path)
    python_bin = cfg.get("substrate_python")
    cwd = cfg.get("substrate_cwd")
    _require_trusted_path("substrate_python", python_bin, state_path, "exe")
    real_cwd = _require_trusted_path("substrate_cwd", cwd, state_path, "dir")
    return python_bin, real_cwd


# ---------- Sink destination: trusted operator config, never the state file ----------
#
# SECURITY. conductor-state.json is written by the agent whose actions the audit trail records, and
# post-state-write.sh runs this emitter after every state write with no permission prompt. Until this
# fix the emitter took the whole audit_sink block from that file, so one state write could:
#   - point the `file` transport at any path the user can write (a shell rc file: the appended JSON
#     line carries state strings, and bash and zsh both run a $(...) inside it at next start);
#   - point `http` / syslog at any host and ship state content there, outside the permission system;
#   - name any environment variable as the HMAC key (`auth.hmac_secret_env`) for a body it receives.
#
# The destination now comes ONLY from "audit_sink" in the trusted operator config (the same file,
# found and validated the same way, that holds substrate_python / substrate_cwd):
#
#     {"audit_sink": {"enabled": true, "transport": "file",
#                     "syslog_target": "/var/log/conductor/audit.jsonl"}}
#
# What the state file still decides, because neither can redirect a record:
#   - `enabled`: a project emits only when BOTH the trusted config and its state file say so, so a
#     machine-wide sink does not start receiving events from projects that never opted in;
#   - `events_to_emit`: which event types (the trusted config may list more; the two are merged);
#   - `transport: "substrate"` with no trusted "audit_sink": kept as before, because that transport
#     has no target and its program and cwd already come only from the trusted config.
#
# LEGACY OPT-IN. An operator who accepts the risk above can put `"trust_state_sink": true` in the
# trusted config; the state file's audit_sink is then used as it was before this fix. It is UNSAFE
# by construction and exists for migration and for the tests of the queueing logic.
#
# A state file that still carries a destination and is now ignored gets a notice: an ALERT line on
# stderr (post-state-write.sh shows those to the operator) and audit_sink.last_error, once per
# project (a marker in .conductor-cache). A trusted config that exists but fails a trust check is
# reported on every run until it is fixed. Neither ever blocks the state write.
SINK_TRUSTED_KEYS = ("transport", "syslog_target", "syslog_facility", "syslog_app_name", "auth")
SINK_NOTICE_MARKER = "audit-sink-migration-noticed"


def _str_list(v):
    return [e for e in v if isinstance(e, str)] if isinstance(v, list) else []


def resolve_sink(state_path, state_sink):
    """Return (sink, notice, repeat): the sink the emitter may use, a message for the operator (or
    None), and whether that message repeats on every run (a rejected trusted config) or is shown
    once (a state-file destination that is now ignored)."""
    state_sink = state_sink if isinstance(state_sink, dict) else {}
    opted_in = bool(state_sink.get("enabled"))
    state_events = _str_list(state_sink.get("events_to_emit"))
    cfg_path = trusted_config_path()
    cfg, problem = None, None
    if os.path.lexists(cfg_path):
        try:
            cfg = load_trusted_config(state_path, cfg_path)
        except SubstrateTrustError as e:
            problem = str(e)
    if cfg is not None and cfg.get("trust_state_sink") is True:
        return dict(state_sink), None, False
    trusted = cfg.get("audit_sink") if cfg is not None else None
    if isinstance(trusted, dict):
        sink = {k: trusted[k] for k in SINK_TRUSTED_KEYS if k in trusted}
        sink["enabled"] = trusted.get("enabled") is True and opted_in
        sink["events_to_emit"] = list(dict.fromkeys(state_events + _str_list(trusted.get("events_to_emit"))))
        return sink, None, False
    if state_sink.get("transport") == "substrate":
        return {"enabled": opted_in, "transport": "substrate", "events_to_emit": state_events}, None, False
    if not opted_in:
        return {"enabled": False}, None, False
    if problem:
        return {"enabled": False}, (
            f"AUDIT SINK NOT USED: the trusted config {cfg_path} was rejected ({problem[:160]}); "
            "no audit events are being sent"), True
    if state_sink.get("syslog_target"):
        return {"enabled": False}, (
            "AUDIT SINK IGNORED: audit_sink transport/target/auth in conductor-state.json are no "
            "longer used (the agent can write that file), so no audit events are being sent. Move "
            f"them to \"audit_sink\" in {cfg_path} (see SECURITY.md)"), False
    return {"enabled": False}, None, False


def effective_sink(state_path, current):
    """The sink for this run (see resolve_sink), after telling the operator about an ignored or
    rejected configuration. Never raises: fail-open for the state write, closed for sending."""
    try:
        sink, notice, repeat = resolve_sink(state_path, (current or {}).get("audit_sink"))
    except Exception as e:
        print(f"audit_emitter: ALERT: {printable(f'audit sink not resolved ({e}); nothing sent')}",
              file=sys.stderr)
        return {"enabled": False}
    if notice:
        marker = os.path.join(cache_dir(state_path), SINK_NOTICE_MARKER)
        if repeat or not os.path.lexists(marker):
            print(f"audit_emitter: ALERT: {printable(notice)}", file=sys.stderr)
            if not repeat:
                try:
                    update_emit_count(state_path, 0, notice)
                except Exception:
                    pass
                try:
                    make_cache_dir(state_path)
                    with os.fdopen(os.open(marker, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as f:
                        f.write(datetime.now(timezone.utc).isoformat() + "\n")
                except OSError:
                    pass
    return sink


def emit_substrate(record, sink_config, state_path):
    """Emit by recording the event as a hash-chained row on the substrate-orchestrator audit chain.

    Shells out to the substrate's `conduct_audit` CLI (the conductor->substrate adapter), which appends
    one HMAC-anchored, hash-linked row to the immutable audit_events chain — the same chain
    audit.verify_chain() checks. This makes a conductor state-transition independently tamper-evident,
    not just recorded in the on-disk conductor-state.json.

    Config (audit_sink in conductor-state.json):
        "transport": "substrate"

    The interpreter and working directory are NOT read from conductor-state.json (any
    substrate_python/substrate_cwd there is ignored) — see resolve_substrate_exec() and the SECURITY
    note above it for the operator-owned config they come from and the checks applied.

    The event_type/severity/payload come from the record this emitter already built; the conductor's
    audit_session_id rides as the chain's pipeline_run_id so all of a workflow's events are queryable by
    one id. Raises on an untrusted config or a non-zero CLI exit so the caller records it in
    audit_sink.last_error (fail-open — a substrate that is down NEVER blocks the conductor state
    write; fail-closed — nothing runs unless the trusted config validates)."""
    import shlex
    import subprocess

    python_bin, cwd = resolve_substrate_exec(state_path)

    payload = dict(record.get("payload") or {})
    # Fold the SIEM envelope's severity/source into the chained payload so the row is self-describing.
    payload.setdefault("severity", record.get("severity"))
    payload.setdefault("source", record.get("source"))

    cmd = [
        python_bin, "-I", "-m", "substrate_orchestrator.conduct_audit",
        "--event", record["event_type"],
        "--run-id", str(record.get("audit_session_id") or ""),
        "--stage-id", str(payload.get("phase_name") or payload.get("gate") or record["event_type"]),
        "--payload", json.dumps(payload),
        "--principal", "conductor",
    ]
    proc = subprocess.run(
        cmd, cwd=cwd, capture_output=True, text=True, timeout=15,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"substrate conduct_audit exited {proc.returncode}: "
            f"{(proc.stderr or proc.stdout or '').strip()[:200]} (cmd: {shlex.join(cmd)})"
        )


def emit_event(record, sink_config, state_path=None):
    """Dispatch to the configured transport. `state_path` is required by the substrate transport
    (it bounds which directories a trusted interpreter/cwd may live in); without it that transport
    fails closed."""
    transport = sink_config.get("transport", "syslog-udp")
    if transport in ("syslog-udp", "syslog-tcp", "syslog-tls"):
        emit_syslog(record, sink_config)
    elif transport == "http":
        emit_http(record, sink_config)
    elif transport == "file":
        emit_file(record, sink_config)
    elif transport == "substrate":
        if not state_path:
            raise SubstrateTrustError("substrate transport needs the state path; nothing was executed")
        emit_substrate(record, sink_config, state_path)
    else:
        raise ValueError(f"unknown transport: {transport}")


# ---------- Cache management ----------
def cache_dir(state_path):
    return os.path.join(os.path.dirname(state_path), ".conductor-cache")


def make_cache_dir(state_path):
    """Create the cache folder where it is missing: other users can pass through to a name they know, not list it.
    One that is there keeps its mode, and so does one in which there is something already: lib/cache_folder.py looks at it."""
    path = cache_dir(state_path)
    before = os.umask(0o077)
    try:
        os.umask(before & 0o077)  # one that takes the owner's own rights would shut the kernel out, too
        os.makedirs(path, mode=0o700)
    except FileExistsError:
        return
    finally:
        os.umask(before)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if not os.listdir(fd):
            os.fchmod(fd, 0o711)  # apart, since the umask narrows the mode of makedirs
    except OSError:
        pass  # it stays closed until the next state write
    finally:
        os.close(fd)


def state_dir(state_path):
    return os.path.dirname(state_path) or "."


def _fsync_dir(path):
    """fsync a directory so a rename inside it survives a power loss. Best effort:
    some platforms and filesystems do not allow a directory to be opened or synced."""
    try:
        fd = os.open(path, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def write_json_atomic(path, obj, mode=0o600, indent=None):
    """Write `obj` as JSON to `path`: a temp file with a unique name in the same
    directory (two writers never share one), flushed and fsynced, chmod `mode`,
    renamed over `path`, then the directory fsynced. Raises on failure and leaves
    no temp file behind. The temp name starts with the target's basename, so the
    hook's dirty-tree check excludes it with the same pathspec as the target."""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=os.path.basename(path) + ".", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(obj, f, indent=indent)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _fsync_dir(d)


# ---------- Outbox: computed events that are not yet sent ----------
#
# The diff mode derives events by comparing the prior_state snapshot with the
# current state. Keeping the old snapshot after a failed send is not enough: the
# next write diffs it against whatever the state is THEN, so an event whose
# condition changed again in between (a gate that failed and then passed, an
# agent spawned and then killed, phase 1->2->3, a budget flag that flipped back)
# would never be derived again. So every computed record goes into a durable
# FIFO outbox, saved TOGETHER with the snapshot it was derived from, and the
# outbox is sent oldest first, stopping at the first failed send.
#
# Where the queue lives. Normally in .conductor-cache/audit-outbox.json, next to
# prior_state.json. When that cannot be written (a read-only cache, a non-file in
# the way, an unreadable outbox left in place), the queue AND the snapshot go to
# one file beside the state file, $STATE_DIR/.conductor-audit-outbox.json, so
# the snapshot never advances past events that are not saved (the next write
# would re-derive A->C and lose B's events, such as a gate_block whose gate passed
# before the cache was repaired). The fallback is on the same filesystem as the
# cache, so it does not help on a full disk. It is a separate file, not a field
# inside the state file: whatever writes the state file next (the conductor
# agent) replaces its content and need not preserve an unknown field. A queue
# with nowhere to be saved is still sent in this run; the snapshot does not
# advance, and last_error (or, when the state file cannot be rewritten either,
# an ALERT line on stderr that the hook shows the operator) says the events were
# not saved. Records found in either home (and in spill files) are merged by
# event_id, never discarded. A successful save to the cache removes the
# fallback file, once it has been read. When neither home can be written, the
# queue and the states it was derived from go to a spill file instead (below),
# which later runs read like a home.
#
# Order, without a clock. Each run that holds the lock takes the next value of
# a counter kept in the lock file itself: a small JSON header with `c` (the last
# counter taken), `d` (the home holding the newest snapshot, and the counter of
# the run that derived it) and `skip` (counters after `d` with no state to keep:
# a run that saved no snapshot and held nothing). A run writes its counter back
# before it reads the state file, and all runs serialise on the lock, so counter
# order is the order in which they read it, whatever the clock does. Every queue
# file records the counter of the run that saved it (`seq`) and of the snapshot
# it holds (`snap_seq`). Without a valid header (deleted, torn, never written)
# the counter continues from the highest one in any readable queue file, and the
# newest snapshot is the readable one with the highest `snap_seq`; while any
# snapshot is then unreadable, nothing is derived (below).
#
# A run derives events only when it can read the newest snapshot and has every
# state taken since: each counter after the snapshot is either in `skip` or held
# (`pending`, with its counter) in a queue file that can be read. When the
# newest snapshot is unreadable, or a counter is missing while some queue file
# cannot be read (it may hold that state), the run derives nothing and holds
# the current state too, with its counter, in whichever home it can write. Once
# everything needed can be read the held states are diffed in counter order
# from the newest snapshot, so each transition is derived once. A counter that
# is missing while every file can be read is gone (its file was deleted, or
# torn and moved aside): the run queues an `audit_events_lost` record for it
# and goes on. After PENDING_KEEP distinct held states the run stops waiting: it
# diffs from the newest snapshot it can read through the held states, and
# queues an `audit_events_lost` record (reason, count, first and last counter);
# transitions recorded only in the unreadable file are then not derived.
# Consecutive held states that differ only in emit_count/last_error count once.
#
# Event ids depend on the snapshot a record was diffed from and on the counter
# (or held-state id) of that snapshot, so a state that recurs byte for byte (a
# writer that drops emit_count and last_error) gives new ids, while re-deriving
# from the same snapshot gives the same ids.
#
# Concurrency. Parallel PostToolUse hooks run several emitters on one state
# file. Every emitter takes an exclusive flock on .conductor-cache/audit-outbox.lock
# (or $STATE_DIR/.conductor-audit-outbox.lock when the cache is unwritable)
# around load, diff, save, send and the state-file writeback, waiting at most
# LOCK_WAIT_SECONDS. After flock, and before every outbox write, the emitter
# checks that the locked inode is still the file at the lock path; a lock file
# deleted or replaced while held means another emitter may own the outbox, so
# the holder writes its queue and held states to a spill file instead and stops
# sending. An emitter that cannot get the lock in time keeps the state it read
# in a uniquely named spill file, marked with the counter it saw plus one half,
# and the next lock holder diffs it in counter order. Such a state is never
# taken as already diffed, since it may have been read after a newer counter
# was taken; when it was in fact older than the snapshot it is diffed after, its
# transitions are derived again (duplicates, with new ids). When no spill file
# can be written either, it diffs from the snapshot on disk and sends at once,
# ahead of older queued events, rather than drop them. The header is in both
# lock files when both have been used; the one with the higher counter wins.
# Every temporary file has a unique name, so writers never collide on one.
#
# Delivery is at least once, with a stable event_id. A record leaves the outbox
# only after its send succeeded, and its event_id joins the `delivered` list,
# which enqueue and flush both consult: an event re-derived from a snapshot that
# could not advance, or merged back from an old home or spill file, is not sent
# again. The ids of held states already diffed are kept in the same list.
# `delivered` keeps the last DELIVERED_KEEP ids and, beyond them, every id that
# a queue file still present held when it was last read or written (`pins`, per
# file name; a file that cannot be read keeps the ids it held when it last
# could be), so a copy that could not be removed or read cannot bring a sent
# record back however many events follow. Past PIN_KEEP such older ids the
# oldest are kept and the run says so: the others may then be sent twice. The
# remaining windows: a crash between a successful send and the outbox rewrite
# (that record is sent again with the same event_id, so a SIEM can de-duplicate
# it); a crash between saving the queue and writing the lock header (the next
# run may report that run's counter as lost, or re-derive with other ids); and
# the late states of busy emitters described under Concurrency.
#
# Durable here means: the outbox, the fallback file and the snapshot are written
# to a temp file that is fsynced before the atomic rename, and the directory is
# fsynced after it. A killed emitter leaves either the old or the new file, never
# a torn one; a power loss after the emitter returns keeps what it wrote, on
# filesystems that honour fsync (some network and FUSE mounts do not).
#
# A queue file (outbox, fallback or spill) that cannot be opened or read (mode
# 000, another owner) is left in place: never written over, never deleted, and
# read again on every run, so its events are sent once it becomes readable
# (after the events sent meanwhile; each once, by event_id).
# Until then every run reports it as UNRECOVERED. A torn file (not JSON) is moved
# aside to <name>.corrupt-<time>-<pid>, every complete record in it is recovered
# and queued again, and last_error and stderr say how many were recovered and
# how many were lost (known when the file's header survived, since `count` is
# written before the records). Either kind of loss also queues one
# `audit_events_lost` record (severity error), so it reaches the sink and is not
# hidden when a later clean write clears last_error.
#
# Bound: OUTBOX_LIMIT records. Past it the OLDEST queued records are dropped and
# replaced by one `audit_events_dropped` record at the head of the queue, whose
# payload counts them (`dropped`, `dropped_by_type`, first/last dropped
# timestamps). The drop is also counted in the outbox file (`dropped_total`),
# written to audit_sink.last_error, and logged on stderr. It is never silent.
OUTBOX_FILE = "audit-outbox.json"
FALLBACK_FILE = ".conductor-audit-outbox.json"
LOCK_FILE = "audit-outbox.lock"
FALLBACK_LOCK_FILE = ".conductor-audit-outbox.lock"
SPILL_PREFIX = "audit-spill-"
FALLBACK_SPILL_PREFIX = ".conductor-audit-outbox.spill-"
OUTBOX_LIMIT = 1000
DELIVERED_KEEP = 2000     # event_ids of sent records kept per queue file, newest last
PENDING_KEEP = 100        # distinct states held while something needed cannot be read
PIN_KEEP = 20000          # older delivered ids kept because a queue file still holds them
COUNTER_SPAN = 5000       # counters after the newest snapshot that are checked one by one
SNAP_SEQ_FIELD = "_audit_snap_seq"   # in prior_state.json: the counter of the run that derived it
LOCK_WAIT_SECONDS = 3.0
DROPPED_EVENT = "audit_events_dropped"
LOST_EVENT = "audit_events_lost"
SEVERITY_BY_EVENT.setdefault(DROPPED_EVENT, "error")
SEVERITY_BY_EVENT.setdefault(LOST_EVENT, "error")


_LOCK_PATHS = {}   # locked fd -> the lock path it was opened at


def lock_is_current(fd):
    """True while the inode `fd` holds the lock on is still the file at its lock
    path. A lock file that was deleted or replaced (by a cleanup job, an editor or
    a user) leaves `fd` locking an inode no other emitter will ever open."""
    path = _LOCK_PATHS.get(fd)
    if path is None:
        return False
    try:
        a, b = os.fstat(fd), os.stat(path)
    except OSError:
        return False
    return (a.st_dev, a.st_ino) == (b.st_dev, b.st_ino)


def acquire_lock(state_path):
    """Take the exclusive outbox lock, waiting up to LOCK_WAIT_SECONDS.
    Returns (fd, None) when held; (None, "busy: ...") when another emitter held it
    past the wait; (None, "unavailable: ...") when no lock file could be opened.
    After flock succeeds the locked inode is checked against the file now at the
    lock path; if the file was removed or replaced in between, the lock guards
    nothing, so it is dropped and the file at the path is locked instead."""
    candidates = [os.path.join(cache_dir(state_path), LOCK_FILE),
                  os.path.join(state_dir(state_path), FALLBACK_LOCK_FILE)]
    try:
        make_cache_dir(state_path)
    except OSError:
        pass
    deadline = time.monotonic() + LOCK_WAIT_SECONDS
    while True:
        fd, path, errs = None, None, []
        for p in candidates:
            try:
                fd = os.open(p, os.O_RDWR | os.O_CREAT, 0o600)
                path = p
                break
            except OSError as e:
                errs.append(f"{os.path.basename(p)}: {e.strerror or e}")
        if fd is None:
            return None, "unavailable: audit outbox lock could not be opened (" + "; ".join(errs) + ")"
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    os.close(fd)
                    return None, f"unavailable: audit outbox lock failed ({e})"
            if time.monotonic() >= deadline:
                os.close(fd)
                return None, f"busy: audit outbox lock not acquired within {LOCK_WAIT_SECONDS:g} s"
            time.sleep(0.02)
        _LOCK_PATHS[fd] = path
        if lock_is_current(fd):
            return fd, None
        release_lock(fd)
        if time.monotonic() >= deadline:
            return None, f"busy: audit outbox lock file kept changing for {LOCK_WAIT_SECONDS:g} s"


def _parse_head(data):
    try:
        h = json.loads(data.decode("utf-8")) if data.strip() else None
    except ValueError:
        return None
    if not isinstance(h, dict) or type(h.get("c")) is not int or h["c"] < 0:
        return None
    d = h.get("d")
    if not (isinstance(d, dict) and d.get("home") in ("primary", "fallback")
            and type(d.get("seq")) is int):
        d = None
    skip = h.get("skip") if isinstance(h.get("skip"), list) else []
    return {"c": h["c"], "d": d and {"home": d["home"], "seq": d["seq"]},
            "skip": [x for x in skip if type(x) is int]}


def read_head(state_path, fd=None):
    """The outbox counter header (see the Outbox comment), from the held lock
    `fd` and from the lock files at both lock paths; the one with the higher
    counter wins. None when none holds a valid header."""
    heads = []
    if fd is not None:
        try:
            heads.append(_parse_head(os.pread(fd, 1 << 20, 0)))
        except OSError:
            pass
    held = _LOCK_PATHS.get(fd)
    for p in (os.path.join(cache_dir(state_path), LOCK_FILE),
              os.path.join(state_dir(state_path), FALLBACK_LOCK_FILE)):
        if p == held or not os.path.isfile(p):
            continue
        try:
            with open(p, "rb") as f:
                heads.append(_parse_head(f.read(1 << 20)))
        except OSError:
            pass
    heads = [h for h in heads if h]
    return max(heads, key=lambda h: h["c"]) if heads else None


def write_head(fd, head):
    """Write the header into the held lock file. Returns None, or an error text."""
    data = json.dumps(head, sort_keys=True).encode()
    try:
        os.pwrite(fd, data, 0)
        os.ftruncate(fd, len(data))
        os.fsync(fd)
        return None
    except OSError as e:
        return e.strerror or str(e)


def release_lock(fd):
    if fd is None:
        return
    _LOCK_PATHS.pop(fd, None)
    try:
        fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _salvage_records(text):
    """Recover every complete record object from a damaged outbox text.
    Returns (records, expected_count or None)."""
    import re
    count = None
    m = re.search(r'"count":\s*(\d+)', text[:300])
    if m:
        count = int(m.group(1))
    m = re.search(r'"records":\s*\[', text)
    if not m:
        return [], count
    dec = json.JSONDecoder()
    i, out = m.end(), []
    while True:
        while i < len(text) and text[i] in " \t\r\n,":
            i += 1
        if i >= len(text) or text[i] != "{":
            break
        try:
            obj, i = dec.raw_decode(text, i)
        except ValueError:
            break
        if isinstance(obj, dict) and obj.get("event_type"):
            out.append(obj)
    return out, count


def _loss(path, reason, recovered, lost, moved_to, left_in_place, ident):
    """Describe queued events that could not be read back, for an
    `audit_events_lost` record. `ident` makes its event_id stable, so a file that
    stays unreadable across runs is reported to the sink once."""
    return {"file": os.path.basename(path), "reason": reason[:120], "recovered": recovered,
            "lost": lost, "moved_to": moved_to, "left_in_place": left_in_place,
            "event_id": hashlib.sha256(("lost\0" + ident).encode()).hexdigest()[:32]}


def _held_key(state):
    """A held state, ignoring the emitter's own writeback (emit_count, last_error)."""
    s = dict(state)
    sink = dict(s.get("audit_sink") or {})
    sink.pop("emit_count", None)
    sink.pop("last_error", None)
    s["audit_sink"] = sink
    return json.dumps(s, sort_keys=True, default=str)


def _spans(v):
    """Valid [low, high] counter spans from a queue file."""
    return [list(x) for x in v if isinstance(x, list) and len(x) == 2
            and all(type(y) is int for y in x) and x[0] <= x[1]] if isinstance(v, list) else []


def _spans_add(spans, more):
    out = []
    for a, b in sorted(_spans(spans) + _spans(more)):
        if out and a <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _held_counters(p):
    """The counters a held state stands for: its own, unless it is a busy
    emitter's (a half), and those of the identical states merged into it."""
    own = [[p["at"], p["at"]]] if type(p.get("at")) is int else []
    return _spans_add(p.get("also"), own)


def _valid_held(p):
    return (isinstance(p, dict) and isinstance(p.get("state"), dict)
            and type(p.get("at")) in (int, float) and p["at"] == p["at"]
            and abs(p["at"]) < 1e21)


def _merge_pending(held, done=()):
    """Held states in counter order. A state already diffed (its id in `done`)
    is left out; the same state from two files counts once; a state that repeats
    the previous one, ignoring emit_count/last_error, is merged into it, with
    its counters."""
    out, last, where = [], None, {}
    for p in sorted(held, key=lambda p: (p["at"], str(p.get("id") or ""))):
        hid = p.get("id") if isinstance(p.get("id"), str) else None
        if hid is not None and hid in done:
            continue
        if hid is not None and hid in where:
            i = where[hid]
            out[i] = dict(out[i], also=_spans_add(out[i].get("also"), _held_counters(p)))
            continue
        k = _held_key(p["state"])
        if out and k == last:
            out[-1] = dict(out[-1], also=_spans_add(out[-1].get("also"), _held_counters(p)))
        else:
            out.append(p)
            last = k
        if hid is not None:
            where[hid] = len(out) - 1
    return out


def _int(v):
    return v if type(v) is int else 0


def _read_queue_file(path, move_aside=True):
    """Read one queue file (outbox, fallback or spill). Returns (data, note, info).
    data is None when the file is absent or holds nothing readable. info is None
    when the file was absent or read cleanly, else {"blocked": bool, "loss":
    dict or None}; blocked means the file is still at `path` unread, so it must
    never be written over or deleted. A file that cannot be opened or read (any
    OSError: mode 000, another owner) is left in place, unread and untouched, and
    reported on every run until it can be read. A file that reads but does not
    parse (torn) is moved aside, never overwritten, and its complete records are
    recovered. Anything that is not a regular file is left alone and reported."""
    name = os.path.basename(path)
    if not os.path.lexists(path):
        return None, None, None
    if os.path.islink(path) or not os.path.isfile(path):
        return None, f"audit outbox {name} is not a regular file; left in place, not read", \
            {"blocked": False, "loss": None}
    st = None
    try:
        st = os.stat(path)
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError as e:
        why = e.strerror or str(e)
        note = (f"audit outbox {name} unreadable ({why}): left in place, not overwritten; "
                "its queued events (count unknown) are UNRECOVERED, LOST unless it becomes readable")
        ident = f"{path}\0{st.st_ino}\0{st.st_size}\0{st.st_mtime_ns}" if st else path
        return None, note, {"blocked": True,
                            "loss": _loss(path, f"unreadable: {why}", 0, None, None, True, ident)}
    try:
        data = json.loads(text)
        if not isinstance(data, dict) or not isinstance(data.get("records"), list):
            raise ValueError("no records list")
    except ValueError as e:
        recovered, count = _salvage_records(text)
        aside = f"{path}.corrupt-{int(time.time())}-{os.getpid()}"
        moved, moved_to = "", None
        if move_aside:
            try:
                os.replace(path, aside)
                moved, moved_to = f"; moved to {os.path.basename(aside)}", os.path.basename(aside)
            except OSError as e2:
                moved = f"; could not move it aside ({e2.strerror or e2}), left in place, not overwritten"
        lost = max(count - len(recovered), 0) if count is not None else None
        if lost is not None:
            tally = f"recovered {len(recovered)} of {count} queued events, {lost} LOST"
        else:
            tally = f"recovered {len(recovered)} queued events, an unknown number LOST"
        note = f"audit outbox {name} unreadable ({str(e)[:60]}): {tally}{moved}"
        loss = None
        if lost != 0:
            ident = f"{path}\0" + hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()
            loss = _loss(path, f"torn: {str(e)[:60]}", len(recovered), lost, moved_to,
                         moved_to is None, ident)
        return ({"records": recovered, "seq": 0, "delivered": [], "dropped_total": 0,
                 "lost_total": lost or 0}, note,
                {"blocked": moved_to is None, "loss": loss})
    data.setdefault("seq", 0)
    data.setdefault("dropped_total", 0)
    data.setdefault("lost_total", 0)
    if not isinstance(data.get("delivered"), list):
        data["delivered"] = []
    return data, None, None


class Outbox:
    """The queue of computed records not yet sent, with the snapshot they were
    derived from. Call load() and save() only while holding acquire_lock(), and
    set `lock_fd` to the fd it returned."""

    def __init__(self, state_path):
        self.state_path = state_path
        self.primary = os.path.join(cache_dir(state_path), OUTBOX_FILE)
        self.fallback = os.path.join(state_dir(state_path), FALLBACK_FILE)
        self.prior_path = os.path.join(cache_dir(state_path), "prior_state.json")
        self.records = []
        self.delivered = []
        self.seq = 0
        self.dropped_total = 0
        self.lost_total = 0
        self.prior = {}
        self.prior_in_fallback = False
        self.fallback_present = False
        self.fallback_read = False     # the fallback was read, so it may be removed
        self.blocked = set()           # "primary"/"fallback": unreadable, never written over
        self.unreadable = []           # names of files that exist and could not be read
        self.wait = False              # derive nothing yet (see the comment above)
        self.stand_in = False          # the newest snapshot is unreadable: `prior` is an older one
        self.pending = []              # held states, in counter order: [{"at", "id", "state"}]
        self.prior_seq = 0             # counter of the run that derived `prior`
        self.base_home = None          # the home whose snapshot `prior` is
        self.home_snap = {}            # home -> snap_seq it was loaded or saved with
        self.gap = None                # counters after `prior` with no readable held state
        self.missing = []              # those, when every file could be read: gone
        self.max_seen = 0              # highest counter in any readable queue file
        self.run_seq = None            # this run's counter
        self.pins = {}                 # file name -> ids it held when last read or written
        self.consumed = []             # ids of held states diffed by this run, not yet saved
        self.unsaved = None            # the held states this run diffed, until saved
        self.held = False              # this run's state was held
        self.r_kept = False            # this run's state was saved, held or as a snapshot
        self.snap_saved = False        # this run's snapshot was saved in a home
        self.snap_home = None          # the home its snapshot was last saved in
        self.spill_path = None         # the spill file used as the home, when neither could be
        self.losses = []
        self.notes = []
        self.spills = []
        self.home = None          # "primary", "fallback" or None after save()
        self.lock_fd = None
        self.lock_lost = False

    # -- load ------------------------------------------------------------
    def _spill_paths(self):
        import glob
        out = sorted(glob.glob(os.path.join(glob.escape(cache_dir(self.state_path)), SPILL_PREFIX + "*.json")))
        out += sorted(glob.glob(os.path.join(glob.escape(state_dir(self.state_path)), FALLBACK_SPILL_PREFIX + "*.json")))
        return out

    def _note_info(self, info):
        if info and info.get("loss"):
            self.losses.append(info["loss"])

    @staticmethod
    def _ids(records, held):
        return ({r.get("event_id") for r in records
                 if isinstance(r, dict) and isinstance(r.get("event_id"), str)}
                | {p.get("id") for p in held if isinstance(p, dict) and isinstance(p.get("id"), str)})

    def load(self, move_aside=True, head=None):
        """Read every home and spill file. `head` is the lock header (read_head),
        or None when there is none."""
        paths = {"primary": self.primary, "fallback": self.fallback}
        spill_paths = self._spill_paths()
        found, sources = {}, []
        for name, p in paths.items():
            data, note, info = _read_queue_file(p, move_aside)
            if note:
                self.notes.append(note)
            self._note_info(info)
            if info and info.get("blocked"):
                self.blocked.add(name)
                self.unreadable.append(os.path.basename(p))
            if data is not None:
                found[name] = data
                sources.append((p, data))
            if name == "fallback" and os.path.lexists(p):
                self.fallback_present = True
                self.fallback_read = data is not None and not (info and info.get("blocked"))
        for sp in spill_paths:
            data, note, info = _read_queue_file(sp, move_aside)
            if note:
                self.notes.append(note)
            self._note_info(info)
            if info and info.get("blocked"):
                self.unreadable.append(os.path.basename(sp))
            if data is not None:
                sources.append((sp, data))
            if info is None and data is not None:
                # Read cleanly: merged below and removed once the queue is saved.
                # A spill that could not be read is never removed.
                self.spills.append(sp)
        held_of = {p: [h for h in (data.get("pending") if isinstance(data.get("pending"), list) else [])
                       if _valid_held(h)] for p, data in sources}
        # Pins: kept for files still present (an unreadable one keeps the ids it
        # held when it was last read), replaced for the files read now.
        present = {os.path.basename(p) for p in list(paths.values()) + spill_paths if os.path.lexists(p)}
        for _, data in sources:
            pins = data.get("pins") if isinstance(data.get("pins"), dict) else {}
            for k, v in pins.items():
                if k in present and isinstance(v, list):
                    self.pins.setdefault(k, set()).update(x for x in v if isinstance(x, str))
        for p, data in sources:
            if os.path.lexists(p):
                self.pins[os.path.basename(p)] = self._ids(data["records"], held_of[p])
            else:
                self.pins.pop(os.path.basename(p), None)    # torn, moved aside
        delivered = []
        for _, data in sources:
            delivered.extend(x for x in data.get("delivered") or [] if isinstance(x, str))
        self.delivered = list(dict.fromkeys(delivered))
        done = set(self.delivered)
        homes = sorted(found.values(), key=lambda h: _int(h.get("seq")))
        seen = set(done)
        self.records = []
        for data in homes + [d for p, d in sources if p in spill_paths]:
            for r in data["records"]:
                eid = r.get("event_id")
                if eid not in seen:
                    self.records.append(r)
                    seen.add(eid)
        for data in homes:
            self.seq = max(self.seq, _int(data.get("seq")))
            self.dropped_total = max(self.dropped_total, int(data.get("dropped_total") or 0))
            self.lost_total += int(data.get("lost_total") or 0)
        for n, data in found.items():
            self.home_snap[n] = _int(data.get("snap_seq"))
        held = [h for hs in held_of.values() for h in hs]
        self.max_seen = max([self.seq] + [b for h in held for _, b in _held_counters(h)])
        # The snapshots: prior_state.json for the cache, prior_state in the fallback.
        prior_ok, prior = True, None
        if os.path.lexists(self.prior_path):
            try:
                with open(self.prior_path, encoding="utf-8") as f:
                    prior = json.load(f)
                if not isinstance(prior, dict):
                    raise ValueError("not a JSON object")
                own = prior.pop(SNAP_SEQ_FIELD, None)
                if type(own) is int:
                    self.home_snap["primary"] = own
            except OSError as e:
                prior_ok, prior = False, None
                self.unreadable.append("prior_state.json")
                self.notes.append(f"prior_state.json unreadable ({e.strerror or e}): left in place, not used")
            except ValueError as e:
                prior = None
                self.notes.append(f"prior_state.json is not a snapshot ({str(e)[:60]}); not used")
        # Each snapshot carries the counter of the run that derived it, in the same
        # file. The newest readable one is the base, unless the header names an
        # unreadable home whose snapshot is newer than every readable one.
        snaps = {}
        if isinstance(prior, dict):
            snaps["primary"] = (self.home_snap.get("primary", 0), prior)
        fb = found.get("fallback")
        if "fallback" not in self.blocked and fb is not None and isinstance(fb.get("prior_state"), dict):
            snaps["fallback"] = (self.home_snap.get("fallback", 0), fb["prior_state"])
        unread = {"primary": not prior_ok, "fallback": "fallback" in self.blocked}
        d = head["d"] if head else None
        base, base_seq, base_home = None, 0, None
        if snaps:
            base_home = max(snaps, key=lambda n: (snaps[n][0], n == (d or {}).get("home"), n == "fallback"))
            base_seq, base = snaps[base_home]
        if d:
            self.stand_in = unread[d["home"]] and d["seq"] > base_seq
        else:
            self.stand_in = any(unread.values())    # no header: an unreadable snapshot may be the newest
        self.prior = base if base is not None else {}
        self.prior_seq = base_seq
        self.base_home = base_home
        self.prior_in_fallback = base_home == "fallback"
        self.pending = _merge_pending([h for h in held if h.get("late") is True or h["at"] > base_seq], done)
        # Every counter after the newest snapshot must be skipped or held somewhere
        # readable. When that snapshot is gone (deleted, not unreadable), the
        # counters before it were diffed into it: an older base repeats them.
        floor = max(base_seq, d["seq"]) if d else base_seq
        if d and d["seq"] > base_seq and not self.stand_in:
            self.notes.append(f"the newest audit snapshot (counter {d['seq']}) is gone; diffed from an older "
                              f"one (counter {base_seq}), so some events may be sent again")
        c = head["c"] if head else None
        if head is not None and floor <= c and c - floor <= COUNTER_SPAN:
            have = set()
            for h in held:
                for a, b in _held_counters(h):
                    have.update(range(max(a, floor + 1), min(b, c) + 1))
            self.gap = sorted(set(range(floor + 1, c + 1)) - set(head["skip"]) - have)
        needed = None if self.stand_in else self.gap
        self.wait = self.stand_in or (bool(self.unreadable) and needed != [])
        if needed and not self.unreadable:
            self.missing = needed
        return self

    def hold(self, current):
        """Keep `current`, with this run's counter, to be diffed once everything
        needed can be read (see the comment above)."""
        entry = {"at": self.run_seq, "id": "h" + uuid.uuid4().hex, "state": current}
        self.pending = _merge_pending(self.pending + [entry])
        self.held = True
        why = ", ".join(dict.fromkeys(self.unreadable)) or "the newest snapshot"
        self.notes.append(f"{len(self.pending)} state writes held, not yet diffed: {why} cannot be read")

    def lost_record(self, reason, count, first, last, audit_session_id, source_host):
        """Queue one `audit_events_lost` record for state writes that are not
        diffed, so the loss reaches the sink."""
        r = build_event_record({"event_type": LOST_EVENT,
                                "payload": {"reason": reason, "count": count,
                                            "first_seq": first, "last_seq": last}},
                               audit_session_id, source_host)
        r["event_id"] = hashlib.sha256(f"held\0{reason}\0{first}\0{last}".encode()).hexdigest()[:32]
        if r["event_id"] not in set(self.delivered) | {x.get("event_id") for x in self.records}:
            self.records.append(r)

    def queue_losses(self, audit_session_id, source_host):
        """Queue one `audit_events_lost` record per queue file that could not be
        read back, so the loss reaches the sink, not only last_error (which the
        next clean write clears). Its event_id is stable per file, so a file that
        stays unreadable is reported once."""
        queued = {r.get("event_id") for r in self.records} | set(self.delivered)
        for loss in self.losses:
            loss = dict(loss)
            eid = loss.pop("event_id")
            if loss.get("left_in_place"):
                # Pinned while the file is there, so it is reported once however
                # many events follow.
                self.pins.setdefault(loss["file"], set()).add(eid)
            if eid in queued:
                continue
            r = build_event_record({"event_type": LOST_EVENT, "payload": loss},
                                   audit_session_id, source_host)
            r["event_id"] = eid
            self.records.append(r)
            queued.add(eid)

    # -- queue -----------------------------------------------------------
    def enqueue(self, new_records, audit_session_id, source_host):
        """Append records whose event_id is neither queued nor delivered, then
        apply the bound. Returns the number of records dropped by this call."""
        queued = {r.get("event_id") for r in self.records} | set(self.delivered)
        for r in new_records:
            if r.get("event_id") not in queued:
                self.records.append(r)
                queued.add(r.get("event_id"))
        recs = self.records
        if len(recs) <= OUTBOX_LIMIT:
            return 0
        marker = recs[0] if recs and recs[0].get("event_type") == DROPPED_EVENT else None
        body = recs[1:] if marker else recs
        n_drop = len(body) - (OUTBOX_LIMIT - 1)
        gone, body = body[:n_drop], body[n_drop:]
        if marker is None:
            marker = build_event_record(
                {"event_type": DROPPED_EVENT,
                 "payload": {"dropped": 0, "dropped_by_type": {}, "limit": OUTBOX_LIMIT,
                             "first_dropped_at": gone[0].get("timestamp")}},
                audit_session_id, source_host)
            marker["event_id"] = uuid.uuid4().hex
        payload = marker["payload"]
        payload["dropped"] = payload.get("dropped", 0) + n_drop
        by_type = payload.setdefault("dropped_by_type", {})
        for r in gone:
            by_type[r.get("event_type", "?")] = by_type.get(r.get("event_type", "?"), 0) + 1
        payload["last_dropped_at"] = gone[-1].get("timestamp")
        self.records = [marker] + body
        self.dropped_total += n_drop
        return n_drop

    # -- save ------------------------------------------------------------
    def _serial(self, name):
        """The queue file `name` will hold, and the pins once it is written.
        `count` precedes `records` so a torn file still says how many it held."""
        pins = {k: set(v) for k, v in self.pins.items()}
        pins[name] = self._ids(self.records, self.pending)
        delivered = list(dict.fromkeys(self.delivered + self.consumed))
        pinned = set().union(*pins.values())
        older = [x for x in delivered[:-DELIVERED_KEEP] if x in pinned]
        if len(older) > PIN_KEEP:
            note = (f"{len(older)} delivered ids are still held by queue files not yet removed; "
                    f"the oldest {PIN_KEEP} are kept, so the events of the others may be sent twice")
            if note not in self.notes:
                self.notes.append(note)
            older = older[:PIN_KEEP]
        obj = {"version": 3, "seq": self.seq, "snap_seq": self.prior_seq, "count": len(self.records),
               "dropped_total": self.dropped_total, "lost_total": self.lost_total,
               "records": self.records, "delivered": older + delivered[-DELIVERED_KEEP:]}
        kept = {k: sorted(v) for k, v in pins.items() if v}
        if kept:
            obj["pins"] = kept
        if self.pending:
            obj["pending"] = self.pending
        return obj, pins

    def _saved(self, home, pins, snap_seq, new):
        self.home, self.pins = home, pins
        self.home_snap[home] = snap_seq
        self.delivered = list(dict.fromkeys(self.delivered + self.consumed))
        self.consumed, self.unsaved = [], None
        if new:
            self.snap_saved = True
        if new or self.held:
            self.r_kept = True

    def _unsaved(self):
        return self.unsaved if self.unsaved is not None else self.pending

    def _check_lock(self):
        """True when this emitter no longer holds the outbox lock: the lock file
        was deleted or replaced since it was taken, so another emitter may hold a
        lock on the new file and own the outbox now."""
        if self.lock_fd is not None and not self.lock_lost and not lock_is_current(self.lock_fd):
            self.lock_lost = True
        return self.lock_lost

    def save(self, snapshot=None):
        """Persist the queue together with `snapshot` (the state the queue was
        derived up to; None keeps the loaded one). Tries the cache, then the
        fallback beside the state file; a home whose file could not be read is
        never written over. Returns a note, or None on a cache save. The snapshot
        is only ever written in the same home as the queue. If the lock was lost,
        nothing is written over: the queue goes to a spill file instead."""
        if self._check_lock():
            self.home = None
            # Marked late: the counters this run took may be taken again.
            held = [dict(p, late=True) for p in self._unsaved()]
            ok, note, _ = write_spill(self.state_path, self.records, self.delivered, held)
            return (("" if ok else "AUDIT EVENTS LOST: ")
                    + "audit outbox lock file was removed or replaced while held; "
                    "the outbox was not written over and sending stopped: " + note)
        if self.home == "spill":
            ok, note, _ = write_spill(self.state_path, self.records, self.delivered, self._unsaved(),
                                      path=self.spill_path)
            return None if ok else "AUDIT OUTBOX NOT SAVED: " + note
        self.seq = self.run_seq if self.run_seq is not None else self.seq + 1
        new = snapshot is not None
        snap = snapshot if new else self.prior
        snap_seq = self.seq if new else self.prior_seq
        move = not new and self.prior_in_fallback      # the fallback's snapshot moves to the cache
        err1 = f"{OUTBOX_FILE} is unreadable and was left in place"
        try_primary = "primary" not in self.blocked
        if try_primary and move and "prior_state.json" in self.unreadable:
            try_primary, err1 = False, "prior_state.json is unreadable and was left in place"
        if try_primary:
            try:
                make_cache_dir(self.state_path)
                obj, pins = self._serial(OUTBOX_FILE)
                obj["snap_seq"] = (snap_seq if new or move or self.base_home == "primary"
                                   else self.home_snap.get("primary", 0))
                write_json_atomic(self.primary, obj)
                if new or move:
                    write_json_atomic(self.prior_path, dict(snap, **{SNAP_SEQ_FIELD: snap_seq}))
                    self.prior, self.prior_seq, self.base_home = snap, snap_seq, "primary"
                    self.prior_in_fallback, self.snap_home = False, "primary"
                self._saved("primary", pins, obj["snap_seq"], new)
                if self.fallback_present and self.fallback_read:
                    try:
                        os.unlink(self.fallback)
                        self.fallback_present = self.fallback_read = False
                        self.pins.pop(FALLBACK_FILE, None)
                    except OSError:
                        pass
                self._drop_spills()
                return None
            except Exception as e1:
                err1 = str(e1)
        try:
            if "fallback" in self.blocked:
                raise OSError(f"{FALLBACK_FILE} is unreadable and was left in place")
            obj, pins = self._serial(FALLBACK_FILE)
            obj["prior_state"] = snap
            obj["snap_seq"] = snap_seq
            write_json_atomic(self.fallback, obj)
            self.prior, self.prior_seq, self.base_home = snap, snap_seq, "fallback"
            self.prior_in_fallback, self.snap_home = True, "fallback"
            self._saved("fallback", pins, snap_seq, new)
            self.fallback_present = self.fallback_read = True
            self._drop_spills()
            return (f"audit outbox not saved in .conductor-cache ({err1[:80]}); "
                    f"queue kept in {FALLBACK_FILE}")
        except Exception as e2:
            self.home = None
            why = f"AUDIT OUTBOX NOT SAVED ({err1[:60]}; fallback: {str(e2)[:60]})"
            ok, note, path = write_spill(self.state_path, self.records, self.delivered, self._unsaved())
            if not ok:
                return f"{why}; the snapshot was not advanced; {note}"
            # The spill file is this run's home: later runs read it like one.
            self.home, self.spill_path = "spill", path
            if self.held or self.unsaved is not None:
                self.r_kept = True
            self._drop_spills()
            return f"{why}; queue and held states kept in {os.path.basename(path)} instead"

    def _drop_spills(self):
        for sp in self.spills:
            try:
                os.unlink(sp)
                self.pins.pop(os.path.basename(sp), None)
            except OSError:
                pass
        self.spills = []

    # -- send ------------------------------------------------------------
    def flush(self, sink):
        """Send queued records oldest first; stop at the first failure so order
        holds. A sent record is removed, its event_id recorded as delivered, and
        the queue rewritten in its home. Stops without sending once the lock is
        lost (save() has spilled the queue). Returns (sent_event_ids, last_error)."""
        sent = []
        while self.records and not self.lock_lost:
            record = self.records[0]
            eid = record.get("event_id")
            try:
                emit_event(record, sink, self.state_path)
            except Exception as e:
                return sent, e
            self.records.pop(0)
            sent.append(eid)
            if eid is not None:
                self.delivered.append(eid)
            if self.home is not None or self._check_lock():
                note = self.save()
                if note and note not in self.notes:
                    self.notes.append(note)
        return sent, None

    def error_text(self, last_error, dropped, extra_notes=()):
        """Fold drops, notes and queue depth into the last_error text. Loud notes
        come first: update_emit_count keeps the first 2,000 characters. Never
        None while records remain queued. Loud notes are also printed as
        `audit_emitter: ALERT: ...` lines, which the hook shows the operator."""
        parts = []
        if dropped:
            msg = (f"audit outbox full ({OUTBOX_LIMIT}): dropped {dropped} oldest queued events "
                   f"(total dropped {self.dropped_total})")
            print(f"audit_emitter: ALERT: {printable(msg)}", file=sys.stderr)
            parts.append(msg)
        notes = [n for n in list(extra_notes) + self.notes if n]
        loud = [n for n in notes if is_loud(n)]
        for n in notes:
            print(f"audit_emitter: {'ALERT: ' if n in loud else ''}{printable(n)}", file=sys.stderr)
        parts.extend(loud)
        if self.records:
            parts.append(f"{len(self.records)} audit events queued, not yet delivered")
        parts.extend(n for n in notes if n not in loud)
        if last_error is not None:
            parts.append(str(last_error))
        return printable("; ".join(dict.fromkeys(parts)), 2000) or None


def printable(text, limit=600):
    """Printable ASCII only (anything else becomes '?'), at most `limit` chars:
    notes can carry paths and error text, and they end up in last_error, on
    stderr and in the hook's systemMessage."""
    out = "".join(c if " " <= c <= "~" else "?" for c in str(text))
    return out[:limit]


def is_loud(note):
    """A note that says events were, or may be, lost or not kept."""
    return any(w in note for w in ("LOST", "NOT SAVED", "UNRECOVERED", "lock file was removed"))


def write_spill(state_path, records, delivered=(), pending=(), path=None):
    """Save records (and held states) that could not be queued under the lock to
    a uniquely named spill file (cache first, then beside the state file), or
    over `path`, with the ids already delivered so the next lock holder does not
    send them again. Returns (ok, note, path)."""
    data = {"version": 3, "count": len(records), "records": records,
            "delivered": list(delivered)[-DELIVERED_KEEP:]}
    if pending:
        data["pending"] = list(pending)
    errs = []
    targets = [path] if path else [os.path.join(d, f"{prefix}{uuid.uuid4().hex}.json")
                                   for d, prefix in ((cache_dir(state_path), SPILL_PREFIX),
                                                     (state_dir(state_path), FALLBACK_SPILL_PREFIX))]
    for p in targets:
        try:
            write_json_atomic(p, data)
            what = f"{len(records)} audit events" + (f" and {len(pending)} held states" if pending else "")
            return True, f"{what} spilled to {os.path.basename(p)}; the next write sends them", p
        except Exception as e:
            errs.append(str(e)[:60])
    what = f"{len(records)} events" + (f" and {len(pending)} held states" if pending else "")
    return False, f"{what} neither queued nor spilled ({'; '.join(errs)})", None


def event_id_for(event, basis):
    """Stable id for `event` derived from `basis` (the snapshot it was diffed against)."""
    h = hashlib.sha256()
    h.update(basis.encode())
    h.update(b"\0")
    h.update(json.dumps(event, sort_keys=True, default=str).encode())
    return h.hexdigest()[:32]


# ---------- State writeback ----------
def update_emit_count(state_path, count, last_error=None):
    """Atomically update emit_count and last_error in the state file. last_error
    is cleared only when this run has nothing to report (no queued events)."""
    state = safe_load_json(state_path)
    if not state:
        return
    sink = state.setdefault("audit_sink", {})
    sink["emit_count"] = sink.get("emit_count", 0) + count
    if last_error:
        sink["last_error"] = {
            "message": str(last_error)[:2000],
            "at": datetime.now(timezone.utc).isoformat(),
        }
    elif "last_error" in sink:
        # Clear on a run that sent everything
        sink["last_error"] = None
    try:
        mode = os.stat(state_path).st_mode & 0o777
    except OSError:
        mode = 0o600
    write_json_atomic(state_path, state, mode=mode, indent=2)


def _record_result(state_path, count, message):
    try:
        update_emit_count(state_path, count, message)
    except Exception as e:
        # The state file could not be rewritten (a read-only state directory, a
        # full disk), so last_error cannot hold the message. The ALERT line on
        # stderr is the only place left: the hook shows it to the operator as a
        # systemMessage. Still fail-open.
        if message:
            print(f"audit_emitter: ALERT: {printable(f'audit_sink.last_error could not be written ({e}): {message}')}",
                  file=sys.stderr)
        else:
            print(f"audit_emitter: could not record emit result: {e}", file=sys.stderr)


def _session_id(current):
    # Audit session ID lives in governance block; fall back to a stable hash of project_name
    return (safe_get(current, "governance", "audit_session_id")
            or hashlib.sha256(
                (current.get("project_name", "") + str(current.get("initiated_at", ""))).encode()
            ).hexdigest()[:16])


def _derive(build, ob, current):
    """Records and snapshot for this run: the held states in counter order from
    the newest snapshot, then the current state. An ad-hoc build (snapshot None)
    adds its one record and leaves the held states as they are."""
    cur = {"at": ob.run_seq if ob.run_seq is not None else 0, "id": "h" + uuid.uuid4().hex,
           "state": current}
    prior, tag, records, snapshot = ob.prior, str(ob.prior_seq), [], None
    for p in ob.pending + [cur]:
        recs, snap = build(prior, p["state"], tag)
        records.extend(recs)
        if snap is None:
            return records, None
        prior = snapshot = snap
        tag = p.get("id") or str(p["at"])
    ob.unsaved = ob.pending + [cur]
    ob.consumed = [p["id"] for p in ob.unsaved if isinstance(p.get("id"), str)]
    ob.pending = []
    return records, snapshot


def _process_busy(state_path, build):
    """Another emitter holds the lock past the wait: keep the state this one
    read in a spill file for the lock holder (see Concurrency above)."""
    seen = read_head(state_path)
    current = safe_load_json(state_path)        # read after the counter was seen
    if not current:
        return []
    probe = build({}, current, "")
    if probe[1] is None:                        # ad-hoc: its one record
        if not probe[0]:
            return []
        ok, note, _ = write_spill(state_path, probe[0])
    else:
        at = (seen["c"] if seen else 0) + 0.5
        ok, note, _ = write_spill(state_path, [], pending=[
            {"at": at, "id": "h" + uuid.uuid4().hex, "late": True, "state": current}])
    if ok:
        print(f"audit_emitter: {printable(note)} (outbox busy)", file=sys.stderr)
        return []
    # Nowhere to keep it: diff from the snapshot on disk and send now if the
    # sink is up, even ahead of older events the lock holder is still sending.
    if probe[1] is None:
        new_records = probe[0]
    else:
        ob = Outbox(state_path).load(move_aside=False, head=read_head(state_path))
        new_records = build(ob.prior, current, str(ob.prior_seq))[0]
    if not new_records:
        return []
    sink = effective_sink(state_path, current)
    if not sink.get("enabled"):
        return []
    sent, failed = [], []
    for r in new_records:
        try:
            emit_event(r, sink, state_path)
            sent.append(r.get("event_id"))
        except Exception as e:
            failed.append(str(e)[:60])
    msg = (f"AUDIT OUTBOX NOT SAVED (outbox busy, {note}): sent {len(sent)} of "
           f"{len(new_records)} directly, out of order")
    if failed:
        msg = f"AUDIT EVENTS LOST: {len(failed)} of {len(new_records)} not sent ({failed[0]}); " + msg
    print(f"audit_emitter: ALERT: {printable(msg)}", file=sys.stderr)
    return sent


def process(state_path, build):
    """Queue, persist and send under the outbox lock.

    `build(prior, current, prior_tag)` returns (new_records, snapshot): the
    records this run adds and the snapshot to save with them (None keeps the
    loaded one). `prior_tag` names the snapshot `prior` (its counter, or the id
    of the held state it is) for the event-id basis. Returns the event_ids sent
    by this run."""
    fd, lock_note = acquire_lock(state_path)
    try:
        if fd is None and lock_note.startswith("busy"):
            return _process_busy(state_path, build)
        head = read_head(state_path, fd)
        ob = Outbox(state_path)
        ob.lock_fd = fd
        ob.load(head=head)
        ob.run_seq = max(head["c"] if head else 0, ob.max_seen) + 1
        new_head = {"c": ob.run_seq, "d": head["d"] if head else None,
                    "skip": list(head["skip"]) if head else []}
        head_err = write_head(fd, new_head) if fd is not None else None
        # The state file is read only after the counter is written (see above).
        current = safe_load_json(state_path)
        if not current:
            if fd is not None:
                new_head["skip"].append(ob.run_seq)
                write_head(fd, new_head)
            return []
        sink = effective_sink(state_path, current)
        if not sink.get("enabled"):
            # Not opted in, or no trusted destination: nothing is queued or sent.
            if fd is not None:
                new_head["skip"].append(ob.run_seq)
                write_head(fd, new_head)
            return []
        sid, host = _session_id(current), socket.gethostname()
        quiet = (not ob.records and not ob.notes and not ob.spills and not ob.fallback_present
                 and not ob.pending and not ob.wait and not ob.missing and fd is not None)
        if ob.wait and len(ob.pending) < PENDING_KEEP:
            new_records, snapshot = build(ob.prior, current, str(ob.prior_seq))
            if snapshot is not None:
                new_records, snapshot = [], None
                ob.hold(current)
        else:
            if ob.wait:
                names = ", ".join(dict.fromkeys(ob.unreadable))
                gap = ob.gap or []
                first, last = (gap[0], gap[-1]) if gap else (ob.prior_seq + 1, ob.run_seq - 1)
                ob.lost_record(f"stopped waiting for unreadable {names} after {len(ob.pending)} held state "
                               "writes; state writes kept only there are not diffed",
                               len(gap) if ob.gap is not None else None, first, last, sid, host)
                ob.notes.append(f"AUDIT EVENTS LOST: stopped waiting for unreadable {names} after "
                                f"{len(ob.pending)} held state writes; diffed from the newest snapshot "
                                f"that can be read (counter {ob.prior_seq})")
            elif ob.missing:
                m = ob.missing
                ob.lost_record(f"{len(m)} held state writes were removed before they could be read",
                               len(m), m[0], m[-1], sid, host)
                ob.notes.append(f"AUDIT EVENTS LOST: {len(m)} held state writes (counters {m[0]}-{m[-1]}) "
                                "were removed before they could be read; their transitions are not derived")
            new_records, snapshot = _derive(build, ob, current)
        quiet = quiet and not new_records
        ob.queue_losses(sid, host)
        dropped = ob.enqueue(new_records, sid, host)
        save_note = ob.save(snapshot)
        if fd is not None:
            # Before sending: a run killed while sending must not leave a stale header.
            if ob.snap_saved:
                new_head["d"] = {"home": ob.snap_home, "seq": ob.prior_seq}
            elif not ob.r_kept:
                new_head["skip"].append(ob.run_seq)
            floor = new_head["d"]["seq"] if new_head["d"] else 0
            new_head["skip"] = sorted(x for x in set(new_head["skip"]) if x > floor)[-COUNTER_SPAN:]
            head_err = write_head(fd, new_head) or head_err
        sent, last_error = ob.flush(sink)
        notes = [save_note]
        if fd is None:
            notes.append(lock_note[len("unavailable: "):])
        elif head_err:
            notes.append(f"audit outbox counter not written to the lock file ({head_err})")
        # Nothing to report: a snapshot that could not be saved only means the next
        # write diffs from the older one (this run's counter is skipped).
        if quiet and not sent and last_error is None and not head_err:
            return sent
        _record_result(state_path, len(sent), ob.error_text(last_error, dropped, notes))
        return sent
    finally:
        release_lock(fd)



# ---------- Ad-hoc single-event mode ----------
def emit_adhoc(state_path, event_type, payload):
    """Emit ONE caller-supplied event through the normal sink/allowlist path.

    Used by post-state-write.sh for events the state diff cannot see, for example
    `gate_shed` or `phase_unparseable`: the operator needs the evidence that a
    write went by without some or all of its gates.

    Does NOT touch the prior_state snapshot: this is an out-of-band observation,
    not a state diff, and consuming the snapshot here would swallow the real
    events on the next run.

    Allowlist: emitted when `events_to_emit` contains the event type itself, or
    `phase_transition` (the family it belongs to), so operators who opted into
    phase auditing get these events without a config change.

    Usage:
        python3 audit_emitter.py <state-file> --event <type> [--payload <json>]

    Always exits 0 — fail-open, like every other emitter path.
    """
    current = safe_load_json(state_path)
    if not current:
        return 0
    sink = effective_sink(state_path, current)
    if not sink.get("enabled"):
        return 0
    if sink.get("transport") != "substrate" and not sink.get("syslog_target"):
        return 0
    allowed = set(sink.get("events_to_emit") or [])
    # ENFORCEMENT-VISIBILITY events are not opt-in PER TYPE.
    #
    # These three exist for one purpose: to report that gate enforcement was
    # REDUCED on a write. gate_shed says dev-domain gates were dropped because a
    # non-dev domain was declared; domain_initiator_mismatch says a dev workflow
    # declared that domain; phase_unparseable says no gate was evaluated at all.
    # Requiring an operator to list them in events_to_emit meant an operator who
    # had explicitly turned auditing ON still got no record of enforcement being
    # turned OFF -- which is the one thing an audit trail exists to capture.
    #
    # The "phase_transition" allowance above is the same idea for operators who opted into phase auditing.
    #
    # The other two gates above are NOT touched and must not be. If `enabled` is
    # false or no transport/target is configured there is genuinely nowhere to
    # send the record; that is absent configuration, not a suppressed event.
    ENFORCEMENT_VISIBILITY = {
        "gate_shed",                   # dev-domain gates dropped for a non-dev domain
        "domain_initiator_mismatch",   # a dev initiator declared a non-dev domain
        "phase_unparseable",           # no usable phase -- nothing was gated at all
    }
    if (event_type not in allowed
            and "phase_transition" not in allowed
            and event_type not in ENFORCEMENT_VISIBILITY):
        return 0

    record = build_event_record({"event_type": event_type, "payload": payload},
                                _session_id(current), socket.gethostname())
    # An ad-hoc event is never re-derived, so its id is unique per call: two
    # identical events from parallel hooks are two events, not one.
    record["event_id"] = uuid.uuid4().hex

    def build(prior, _current, _prior_tag=""):
        # Through the outbox, so an ad-hoc event never overtakes events still
        # queued from an earlier failed send, and is itself kept if this send fails.
        return [record], None

    sent = process(state_path, build)
    return 1 if record["event_id"] in sent else 0


# ---------- Main ----------
def main():
    # Backward compatible: `audit_emitter.py <state-file>` is the diff mode.
    # `audit_emitter.py <state-file> --event T [--payload JSON]` is ad-hoc mode.
    if len(sys.argv) < 2:
        # Silent — emitter must not break anything
        sys.exit(0)

    state_path = sys.argv[1]
    if not os.path.isfile(state_path):
        sys.exit(0)

    argv = sys.argv[2:]
    if argv:
        adhoc_event = None
        adhoc_payload = {}
        i = 0
        while i < len(argv):
            if argv[i] == "--event" and i + 1 < len(argv):
                adhoc_event = argv[i + 1]
                i += 2
            elif argv[i] == "--payload" and i + 1 < len(argv):
                try:
                    adhoc_payload = json.loads(argv[i + 1]) or {}
                except Exception:
                    adhoc_payload = {"raw": argv[i + 1][:200]}
                i += 2
            else:
                # Unrecognised argument — fail-open, do nothing
                sys.exit(0)
        if not adhoc_event:
            sys.exit(0)
        try:
            emit_adhoc(state_path, adhoc_event, adhoc_payload)
        except Exception as e:
            print(f"audit_emitter: ad-hoc emit failed: {e}", file=sys.stderr)
        sys.exit(0)

    current = safe_load_json(state_path)
    if not current:
        sys.exit(0)

    # Destination from the trusted operator config; opt-in and event list from the state file.
    sink = effective_sink(state_path, current)
    if not sink.get("enabled"):
        # Silent — not opted in (effective_sink has already reported an ignored destination)
        sys.exit(0)

    # syslog/http/file transports route to `syslog_target`; the `substrate` transport records on the
    # local audit chain via the conduct_audit CLI and needs no target. Only require a target for the
    # target-bearing transports.
    if sink.get("transport") != "substrate" and not sink.get("syslog_target"):
        # Silent — incomplete config
        sys.exit(0)

    if not set(sink.get("events_to_emit") or []):
        # Operator opted in but selected zero events
        sys.exit(0)

    def build(prior, current, prior_tag=""):
        # The state is re-read under the lock, so parallel emitters diff in turn.
        allowed = set(sink.get("events_to_emit") or [])
        events = [e for e in detect_events(prior, current) if e["event_type"] in allowed
                  # Treat gemini_validation_fail as gemini_validation for filter purposes too
                  or (e["event_type"] == "gemini_validation_fail" and "gemini_validation" in allowed)
                  # A review cap stop is one kind of review cap hit; an operator who audits
                  # gate decisions also gets the cap hits that decided a gate.
                  or (e["event_type"] in ("review_cap_hit", "review_cap_stop")
                      and allowed & {"review_cap_hit", "gate_decision"})]
        sid, host = _session_id(current), socket.gethostname()
        # The snapshot's tag (the counter or held-state id it was taken at) is part
        # of the basis: a state that recurs byte for byte later still gets new
        # ids, and re-deriving from the same snapshot gives the same ids.
        basis = hashlib.sha256(json.dumps(prior, sort_keys=True, default=str).encode()).hexdigest()
        basis += f":{prior_tag}"
        records = []
        for event in events:
            record = build_event_record(event, sid, host)
            record["event_id"] = event_id_for(event, basis)
            records.append(record)
        # The snapshot advances only together with the queue that holds these
        # records (Outbox.save writes both in the same home, or neither).
        return records, current

    try:
        process(state_path, build)
    except Exception as e:
        print(f"audit_emitter: emit failed: {e}", file=sys.stderr)

    # Always exit 0 — fail-open
    sys.exit(0)


if __name__ == "__main__":
    main()
