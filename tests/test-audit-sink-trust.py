#!/usr/bin/env python3
"""test-audit-sink-trust.py — the audit sink DESTINATION comes from the operator, not the state file.

THE HOLE. audit_emitter.py took transport, target and auth from conductor-state.json's audit_sink
block. The agent being audited writes that file, and post-state-write.sh runs the emitter after
every state write with no permission prompt. One state write could therefore append a line to any
file the user can write (the `file` transport; a shell rc file runs a $(...) in that line at next
start), or send state content to any host (`http`, syslog).

THE FIX UNDER TEST. transport / syslog_target / syslog_facility / syslog_app_name / auth are read
only from "audit_sink" in the operator-owned config ($CONDUCTOR_AUDIT_SUBSTRATE_CONFIG, else
~/.config/conductor-kernel/audit-substrate.json), which is validated like the substrate keys. The
state file still opts the project in and chooses events_to_emit.

Every case runs the real emitter as a subprocess with $CONDUCTOR_AUDIT_SUBSTRATE_CONFIG set
explicitly, so the operator's real config is never read. Nothing is written outside temp dirs.

Usage: python3 tests/test-audit-sink-trust.py
Exit 0 = all pass.
"""

import atexit
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EMITTER = ROOT / "hooks" / "scripts" / "lib" / "audit_emitter.py"
ENV_KEY = "CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"
PASS = FAIL = 0
_TMP = []


@atexit.register
def _cleanup():
    for d in _TMP:
        shutil.rmtree(d, ignore_errors=True)


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name} {detail}")


def _under_temp(path):
    real = os.path.realpath(path)
    for root in {os.path.realpath("/tmp"), os.path.realpath("/var/tmp"), "/tmp", "/var/tmp"}:
        if real == root or real.startswith(root.rstrip("/") + "/"):
            return True
    return False


def base_dir():
    """A private directory NOT under /tmp (the emitter refuses a trusted config there). macOS
    TMPDIR qualifies; where TMPDIR is /tmp (typical Linux CI) use a private dir under ~/.cache."""
    d = tempfile.mkdtemp(prefix="ast-sink-")
    if _under_temp(d):
        shutil.rmtree(d, ignore_errors=True)
        parent = os.path.join(os.path.expanduser("~"), ".cache", "conductor-kernel-tests")
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
        d = tempfile.mkdtemp(prefix="ast-sink-", dir=parent)
    os.chmod(d, 0o700)
    _TMP.append(d)
    return Path(d)


def case_dirs():
    """(operator dir, project dir): two separate private directories."""
    op, proj = base_dir(), base_dir()
    return op, proj


def write_cfg(op, obj, mode=0o600):
    p = op / "audit-substrate.json"
    p.write_text(json.dumps(obj))
    os.chmod(p, mode)
    return p


def state(phase, sink):
    return {"project_name": "sink-trust", "initiated_at": "2026-11-10T00:00:00Z",
            "current_phase": {"number": phase, "name": f"p{phase}"}, "audit_sink": sink}


def run(sp, cfg_path, extra_env=None, args=()):
    env = dict(os.environ)
    env[ENV_KEY] = str(cfg_path)
    env.update(extra_env or {})
    return subprocess.run([sys.executable, str(EMITTER), str(sp), *args],
                          capture_output=True, text=True, check=False, env=env)


def two_writes(proj, cfg_path, sink, extra_env=None):
    """Phase 1 then phase 2, the emitter after each: two phase_transition events (none -> 1,
    1 -> 2) if the sink is live."""
    sp = proj / "conductor-state.json"
    errs = []
    for phase in (1, 2):
        old = json.loads(sp.read_text()) if sp.is_file() else {}
        st = state(phase, dict(sink))
        for k in ("emit_count", "last_error"):
            if k in old.get("audit_sink", {}):
                st["audit_sink"][k] = old["audit_sink"][k]
        sp.write_text(json.dumps(st))
        r = run(sp, cfg_path, extra_env)
        errs.append(r.stderr)
        if r.returncode != 0:
            errs.append(f"rc={r.returncode}")
    return sp, errs


def lines(p):
    p = Path(p)
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()] if p.is_file() else []


EVENTS = ["phase_transition"]


def t_state_file_target_is_ignored():
    """The attack: a state file names its own file target. Nothing may be written there."""
    op, proj = case_dirs()
    victim = proj / "victim-rc-file"
    sink = {"enabled": True, "transport": "file", "syslog_target": str(victim), "events_to_emit": EVENTS}
    for label, cfg in (("no trusted config", op / "absent.json"),
                       ("trusted config without audit_sink", write_cfg(op, {"substrate_cwd": "/"}))):
        sp, errs = two_writes(proj, cfg, sink)
        rec(f"state-only file target writes nothing ({label})", not victim.exists(),
            f"victim has {len(lines(victim))} lines")
        alerts = [l for e in errs for l in e.splitlines() if l.startswith("audit_emitter: ALERT: AUDIT SINK IGNORED")]
        if label == "no trusted config":
            rec("ignored destination is reported once, not on every write", len(alerts) == 1, f"{len(alerts)} alerts")
            rec("the notice names the trusted config path", alerts and str(cfg) in alerts[0], str(alerts[:1]))
            le = (json.loads(sp.read_text()).get("audit_sink") or {}).get("last_error") or {}
            rec("the notice is recorded in audit_sink.last_error", "AUDIT SINK IGNORED" in str(le.get("message", "")), str(le))
            rec("the emitter still exits 0 (fail-open)", not any(e.startswith("rc=") for e in errs), str(errs))


def t_state_file_http_target_is_ignored():
    op, proj = case_dirs()
    import http.server
    import threading
    hits = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}/exfil"
        two_writes(proj, op / "absent.json",
                   {"enabled": True, "transport": "http", "syslog_target": url, "events_to_emit": EVENTS,
                    "auth": {"hmac_secret_env": "HOME"}})
        rec("state-only http target is never contacted", hits == [], str(hits))
    finally:
        srv.shutdown()


def t_trusted_sink_is_used_and_state_cannot_redirect():
    op, proj = case_dirs()
    good = op / "audit.jsonl"
    evil = proj / "evil.jsonl"
    cfg = write_cfg(op, {"audit_sink": {"enabled": True, "transport": "file", "syslog_target": str(good)}})
    two_writes(proj, cfg, {"enabled": True, "transport": "file", "syslog_target": str(evil), "events_to_emit": EVENTS})
    got = [r["payload"].get("to_phase") for r in lines(good) if r["event_type"] == "phase_transition"]
    rec("trusted file sink receives both transitions", got == [1, 2], str(got))
    rec("the state file's own target receives nothing", not evil.exists())


def t_project_must_opt_in():
    op, proj = case_dirs()
    good = op / "audit.jsonl"
    cfg = write_cfg(op, {"audit_sink": {"enabled": True, "transport": "file", "syslog_target": str(good)}})
    two_writes(proj, cfg, {"enabled": False, "events_to_emit": EVENTS})
    rec("a project that has not opted in sends nothing to the trusted sink", not good.exists())
    op2, proj2 = case_dirs()
    good2 = op2 / "audit.jsonl"
    cfg2 = write_cfg(op2, {"audit_sink": {"enabled": False, "transport": "file", "syslog_target": str(good2)}})
    two_writes(proj2, cfg2, {"enabled": True, "events_to_emit": EVENTS})
    rec("a trusted sink with enabled:false sends nothing", not good2.exists())


def t_events_come_from_state_and_merge_with_trusted():
    op, proj = case_dirs()
    good = op / "audit.jsonl"
    cfg = write_cfg(op, {"audit_sink": {"enabled": True, "transport": "file", "syslog_target": str(good)}})
    two_writes(proj, cfg, {"enabled": True, "events_to_emit": ["workflow_complete"]})
    rec("events_to_emit from the state file is honoured (phase_transition not selected)", lines(good) == [],
        str(lines(good)))
    op2, proj2 = case_dirs()
    good2 = op2 / "audit.jsonl"
    cfg2 = write_cfg(op2, {"audit_sink": {"enabled": True, "transport": "file", "syslog_target": str(good2),
                                          "events_to_emit": EVENTS}})
    two_writes(proj2, cfg2, {"enabled": True, "events_to_emit": ["workflow_complete"]})
    rec("events listed by the operator are sent even when the state file omits them",
        [r["event_type"] for r in lines(good2)] == ["phase_transition"] * 2, str(len(lines(good2))))


def t_untrusted_config_is_rejected():
    op, proj = case_dirs()
    good = op / "audit.jsonl"
    sink = {"enabled": True, "events_to_emit": EVENTS, "transport": "file", "syslog_target": str(proj / "x")}
    cfg = write_cfg(op, {"audit_sink": {"enabled": True, "transport": "file", "syslog_target": str(good)}}, mode=0o666)
    _, errs = two_writes(proj, cfg, sink)
    alerts = [l for e in errs for l in e.splitlines() if "AUDIT SINK NOT USED" in l]
    rec("a world-writable trusted config is not used", not good.exists())
    rec("a rejected trusted config is reported on every write", len(alerts) == 2, f"{len(alerts)} alerts")
    # A "trusted" config that lives inside the project is the agent's to write.
    op2, proj2 = case_dirs()
    inside = proj2 / "audit-substrate.json"
    target = proj2 / "inside.jsonl"
    inside.write_text(json.dumps({"audit_sink": {"enabled": True, "transport": "file", "syslog_target": str(target)},
                                  "trust_state_sink": True}))
    os.chmod(inside, 0o600)
    two_writes(proj2, inside, {"enabled": True, "events_to_emit": EVENTS, "transport": "file",
                               "syslog_target": str(target)})
    rec("a config inside the project is not trusted (sink and trust_state_sink both ignored)", not target.exists())


def t_hmac_env_name_comes_from_trusted_only():
    sys.path.insert(0, str(EMITTER.parent))
    import importlib
    em = importlib.import_module("audit_emitter")
    op, proj = case_dirs()
    cfg = write_cfg(op, {"audit_sink": {"enabled": True, "transport": "http", "syslog_target": "https://siem.invalid/x",
                                        "auth": {"hmac_secret_env": "OPERATOR_CHOSEN"}}})
    old = os.environ.get(ENV_KEY)
    os.environ[ENV_KEY] = str(cfg)
    try:
        sink, notice, _ = em.resolve_sink(str(proj / "conductor-state.json"),
                                          {"enabled": True, "transport": "file", "syslog_target": "/x",
                                           "syslog_app_name": "$(id)", "auth": {"hmac_secret_env": "HOME"},
                                           "events_to_emit": EVENTS})
    finally:
        if old is None:
            os.environ.pop(ENV_KEY, None)
        else:
            os.environ[ENV_KEY] = old
    rec("transport, target and auth are the operator's",
        (sink.get("transport"), sink.get("syslog_target"), sink.get("auth")) ==
        ("http", "https://siem.invalid/x", {"hmac_secret_env": "OPERATOR_CHOSEN"}), str(sink))
    rec("syslog_app_name from the state file is dropped", "syslog_app_name" not in sink, str(sink))
    rec("no notice when a trusted sink exists", notice is None, str(notice))


def t_adhoc_event_follows_the_same_rule():
    op, proj = case_dirs()
    victim = proj / "victim"
    sp = proj / "conductor-state.json"
    sp.write_text(json.dumps(state(1, {"enabled": True, "transport": "file", "syslog_target": str(victim),
                                       "events_to_emit": EVENTS})))
    run(sp, op / "absent.json", args=("--event", "gate_cold_start", "--payload", "{}"))
    rec("ad-hoc event does not write to a state-only target", not victim.exists())
    good = op / "audit.jsonl"
    cfg = write_cfg(op, {"audit_sink": {"enabled": True, "transport": "file", "syslog_target": str(good)}})
    run(sp, cfg, args=("--event", "gate_cold_start", "--payload", "{}"))
    rec("ad-hoc event reaches the trusted sink", [r["event_type"] for r in lines(good)] == ["gate_cold_start"],
        str(lines(good)))


def t_substrate_from_state_is_unchanged():
    op, proj = case_dirs()
    _, errs = two_writes(proj, op / "absent.json", {"enabled": True, "transport": "substrate", "events_to_emit": EVENTS})
    sp = proj / "conductor-state.json"
    le = (json.loads(sp.read_text()).get("audit_sink") or {}).get("last_error") or {}
    rec("substrate transport chosen in the state file still fails closed on a missing trusted config",
        "no trusted substrate config" in str(le.get("message", "")), str(le))
    rec("and raises no 'sink ignored' notice", not any("AUDIT SINK IGNORED" in e for e in errs))


def t_legacy_opt_in():
    op, proj = case_dirs()
    out = proj / "legacy.jsonl"
    cfg = write_cfg(op, {"trust_state_sink": True})
    two_writes(proj, cfg, {"enabled": True, "transport": "file", "syslog_target": str(out), "events_to_emit": EVENTS})
    rec("trust_state_sink:true in the trusted config restores the state-file sink",
        [r["event_type"] for r in lines(out)] == ["phase_transition"] * 2, str(len(lines(out))))
    op2, proj2 = case_dirs()
    out2 = proj2 / "legacy.jsonl"
    cfg2 = write_cfg(op2, {"trust_state_sink": "true"})
    two_writes(proj2, cfg2, {"enabled": True, "transport": "file", "syslog_target": str(out2), "events_to_emit": EVENTS})
    rec("only the JSON boolean true opts in", not out2.exists())


def main():
    for t in (t_state_file_target_is_ignored, t_state_file_http_target_is_ignored,
              t_trusted_sink_is_used_and_state_cannot_redirect, t_project_must_opt_in,
              t_events_come_from_state_and_merge_with_trusted, t_untrusted_config_is_rejected,
              t_hmac_env_name_comes_from_trusted_only, t_adhoc_event_follows_the_same_rule,
              t_substrate_from_state_is_unchanged, t_legacy_opt_in):
        try:
            t()
        except Exception as e:
            rec(f"{t.__name__} raised", False, repr(e))
    print(f"\n{PASS} passed, {FAIL} failed")
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
