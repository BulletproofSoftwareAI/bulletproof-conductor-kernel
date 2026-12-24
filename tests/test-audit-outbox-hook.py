#!/usr/bin/env python3
"""test-audit-outbox-hook.py — how hooks/scripts/post-state-write.sh treats the
audit emitter's files and messages (shipped byte-identical by conductor-kernel
and conductor-dev).

A. The dirty-tree ratchet ignores exactly the files the emitter writes beside the
   state file when .conductor-cache cannot be written (fallback outbox, lock,
   spill files, their temp files, torn copies moved aside), and nothing else:
   a file or directory that merely starts with `.conductor-audit-outbox`, or a
   modified tracked file with that prefix, still blocks a phase transition, and
   so does a tracked file renamed onto an excluded name (its source is judged).
B. ALERT lines the emitter prints on stderr (events lost, or the outbox not
   saved) reach the operator as the hook's systemMessage, from the diff-mode run
   and from the ad-hoc events, even when the state file, and with it
   audit_sink.last_error, cannot be rewritten; printable ASCII only.

The gate-contract helpers (a state with every gate satisfied, the hook runner)
come from tests/test-gate-contract.py. Exit 0 = all pass, 1 = any failure.
"""
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HOOK = ROOT / "hooks" / "scripts" / "post-state-write.sh"
EMITTER = ROOT / "hooks" / "scripts" / "lib" / "audit_emitter.py"


# --- audit sink destination: opt in to the state-file sink for THIS suite ----------------------
# The emitter no longer takes transport/target/auth from conductor-state.json (see
# tests/test-audit-sink-trust.py). The cases below are about what happens AFTER a destination is
# chosen (diffing, queueing, retries, the hook's handling), and they build that destination per
# case in the state file. So this suite points $CONDUCTOR_AUDIT_SUBSTRATE_CONFIG at a private
# operator config that sets "trust_state_sink": true. The operator's real config is never read.
def _trust_state_sink_for_tests():
    import atexit as _atexit
    import shutil as _shutil
    import tempfile as _tempfile

    def under_temp(path):
        real = os.path.realpath(path)
        for root in {os.path.realpath("/tmp"), os.path.realpath("/var/tmp"), "/tmp", "/var/tmp"}:
            if real == root or real.startswith(root.rstrip("/") + "/"):
                return True
        return False

    d = _tempfile.mkdtemp(prefix="sinkcfg-")
    if under_temp(d):               # the emitter refuses a trusted config under /tmp
        _shutil.rmtree(d, ignore_errors=True)
        parent = os.path.join(os.path.expanduser("~"), ".cache", "conductor-kernel-tests")
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
        d = _tempfile.mkdtemp(prefix="sinkcfg-", dir=parent)
    os.chmod(d, 0o700)
    _atexit.register(_shutil.rmtree, d, ignore_errors=True)
    cfg = os.path.join(d, "audit-substrate.json")
    with open(cfg, "w") as f:
        f.write('{"trust_state_sink": true}\n')
    os.chmod(cfg, 0o600)
    os.environ["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = cfg


_trust_state_sink_for_tests()


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    saved = sys.argv
    sys.argv = [str(path)]
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.argv = saved
    return mod


gc = _load("gate_contract", ROOT / "tests" / "test-gate-contract.py")
em = _load("audit_emitter", EMITTER)

PASS = 0
FAIL = 0


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name} {detail}")


def git(w, *args):
    subprocess.run(["git", "-C", str(w), *args], check=True, capture_output=True)


def ratchet(label, files, tracked, expect, workroot, commit=(), ops=(), statedir=""):
    """A MAJOR 3->4 transition with every gate satisfied, in a git repo whose only
    dirty paths are `files` (created untracked, or committed first and then
    modified when `tracked`) and what the git commands `ops` do to the files in
    `commit` (committed first). The state file lives in `statedir`."""
    w = Path(tempfile.mkdtemp(prefix="ratchet-", dir=workroot))
    git(w, "init", "-q")
    git(w, "config", "user.email", "t@example.invalid")
    git(w, "config", "user.name", "t")
    (w / "README").write_text("x\n")
    (w / ".gitignore").write_text("conductor-state.json\n.conductor-cache/\n")
    for rel in list(files if tracked else ()) + list(commit):
        p = w / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("v1\n")
    git(w, "add", "-A")
    git(w, "commit", "-qm", "init")
    for args in ops:
        for a in args:
            if "/" in a:
                (w / a).parent.mkdir(parents=True, exist_ok=True)
        git(w, *args)
    for rel, content in files.items():
        p = w / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
    sd = w / statedir
    sd.mkdir(parents=True, exist_ok=True)
    rc, out, _ = gc.run_hook(gc.base_state(4, "MAJOR"), 3, workdir=str(sd))
    blocked = rc == gc.BLOCK_RC and '"decision":"block"' in out.replace(" ", "")
    got = "block" if blocked else "allow"
    rec(f"ratchet: {label}: {expect}", got == expect, f"got {got} rc={rc} out={out.strip()[:160]}")


def ratchet_cases(workroot):
    fb, lock, spill = em.FALLBACK_FILE, em.FALLBACK_LOCK_FILE, em.FALLBACK_SPILL_PREFIX
    SPILL = f"{spill}{'0123456789abcdef' * 2}.json"      # the emitter names spills uuid4().hex
    own = [
        ("the fallback outbox", {fb: "{}"}),
        ("the fallback lock", {lock: ""}),
        ("a fallback spill file", {SPILL: "{}"}),
        ("a fallback outbox temp file", {f"{fb}.k3j_x9a2.tmp": "{}"}),
        ("a fallback spill temp file", {f"{SPILL}.q1w2e3r4.tmp": "{}"}),
        ("a torn fallback outbox moved aside", {f"{fb}.corrupt-1700000000-42": "{"}),
        ("a torn fallback spill moved aside", {f"{SPILL}.corrupt-1700000000-42": "{"}),
        ("all of the emitter's files at once", {fb: "{}", lock: "", SPILL: "{}"}),
        ("a modified tracked workflow-state.json", {"workflow-state.json": "{\"v\": 2}\n"}),
        ("a modified tracked .conductor/change-log.jsonl", {".conductor/change-log.jsonl": "v2\n"}),
    ]
    tracked_own = {"a modified tracked workflow-state.json", "a modified tracked .conductor/change-log.jsonl"}
    for label, files in own:
        ratchet(f"emitter's own file ignored: {label}", files, label in tracked_own, "allow", workroot)
    foreign = [
        ("control: README edited", {"README": "dirty\n"}, True),
        ("a source file named .conductor-audit-outbox-impl.py", {".conductor-audit-outbox-impl.py": "print(1)\n"}, False),
        ("a directory .conductor-audit-outbox/ holding source", {".conductor-audit-outbox/src/main.py": "print(1)\n"}, False),
        ("a directory .conductor-audit-outboxes/ holding source", {".conductor-audit-outboxes/app.py": "print(1)\n"}, False),
        ("a modified TRACKED .conductor-audit-outbox-notes.md", {".conductor-audit-outbox-notes.md": "v2\n"}, True),
        ("a file .conductor-audit-outbox.json.py (not a temp name)", {f"{fb}.py": "print(1)\n"}, False),
        ("a directory named like the fallback outbox", {f"{fb}/x.py": "print(1)\n"}, False),
        ("a fallback outbox name one directory down", {f"sub/{fb}": "{}"}, False),
        ("a spill-prefixed file that is not .json", {f"{spill}x.py": "print(1)\n"}, False),
        # `/` inside what a wildcard would cover: a directory, not the emitter's file
        ("a directory .conductor-audit-outbox.json.corrupt-x/ holding source",
         {f"{fb}.corrupt-x/main.py": "print(1)\n"}, False),
        ("a directory .conductor-audit-outbox.spill-x/ holding a .json", {f"{spill}x/y.json": "{}"}, False),
        ("a directory .conductor-audit-outbox.json.a/ holding a .tmp", {f"{fb}.a/b.tmp": "x"}, False),
        # names built to fit a loose pattern, not what the emitter writes
        ("a file .conductor-audit-outbox.json.corrupt-evil.py", {f"{fb}.corrupt-evil.py": "print(1)\n"}, False),
        ("a file .conductor-audit-outbox.spill-evil.json", {f"{spill}evil.json": "{}"}, False),
        ("a file literally named .conductor-audit-outbox.jso[n]", {".conductor-audit-outbox.jso[n]": "x"}, False),
        ("a file .conductor-audit-outbox.json.evil.py.tmp", {f"{fb}.evil.py.tmp": "x"}, False),
        # the state files and change log are excluded as files, not as directories
        ("a directory workflow-state.json/ holding source", {"workflow-state.json/evil.py": "print(1)\n"}, False),
        ("a directory .conductor/change-log.jsonl/ holding source",
         {".conductor/change-log.jsonl/evil.py": "print(1)\n"}, False),
    ]
    for label, files, tracked in foreign:
        ratchet(f"still blocks: {label}", files, tracked, "block", workroot)
    # exact lengths: 32 hex digits in a spill name, 8 characters in a temp name
    hexes = "0123456789abcdef" * 3
    for label, n in (("a spill name with 31 hex digits", f"{spill}{hexes[:31]}.json"),
                     ("a spill name with 33 hex digits", f"{spill}{hexes[:33]}.json"),
                     ("a temp name with 7 characters", f"{fb}.abcdefg.tmp"),
                     ("a temp name with 9 characters", f"{fb}.abcdefghi.tmp")):
        ratchet(f"still blocks: {label}", {n: "print(1)\n"}, False, "block", workroot)
    # a rename or copy is judged by its source too: moving tracked code onto an
    # excluded name is still the removal of that code
    for label, dest in (("the fallback lock", lock), ("the fallback outbox", fb), ("a spill file", SPILL),
                        ("workflow-state.json", "workflow-state.json"),
                        (".conductor-cache/main.py", ".conductor-cache/main.py")):
        ratchet(f"still blocks: tracked src/main.py renamed onto {label} (git mv)", {}, False, "block",
                workroot, commit=["src/main.py"], ops=[["mv", "-f", "src/main.py", dest]])
    ratchet("still blocks: state dir sub/, tracked sub/a.py renamed onto sub/ fallback lock", {}, False,
            "block", workroot, commit=["sub/a.py"], ops=[["mv", "sub/a.py", f"sub/{lock}"]], statedir="sub")
    ratchet("control: a tracked file renamed within src/ blocks", {}, False, "block", workroot,
            commit=["src/main.py"], ops=[["mv", "src/main.py", "src/other.py"]])
    # the state directory is a subdirectory (paths are compared relative to it)
    ratchet("emitter's own file ignored: state dir sub/, its fallback outbox and lock", {f"sub/{fb}": "{}",
            f"sub/{lock}": ""}, False, "allow", workroot, statedir="sub")
    ratchet("still blocks: state dir sub/, a source file beside its fallback", {f"sub/{fb}": "{}", "sub/x.py": "1"},
            False, "block", workroot, statedir="sub")


def _hook(sp, cwd):
    env = dict(os.environ)
    env.pop("SESSION_DIR", None)
    proc = subprocess.run(["bash", str(HOOK)], input=json.dumps({"tool_input": {"file_path": str(sp)}}),
                          capture_output=True, text=True, env=env, cwd=str(cwd), check=False)
    msg = ""
    for line in proc.stdout.splitlines():
        try:
            msg += json.loads(line).get("systemMessage") or ""
        except ValueError:
            pass
    return proc, msg


def control_char_case(workroot):
    """A queue file whose name carries terminal control characters, and that
    cannot be read: the alert reaches the systemMessage as printable ASCII."""
    if os.geteuid() == 0:
        print("SKIP: control-character case (root reads mode-000 files)")
        return
    d = Path(tempfile.mkdtemp(prefix="ctl-", dir=workroot))
    out = d / "out"
    out.mkdir()
    sp = d / "conductor-state.json"
    st = gc.base_state(3, "MAJOR")
    st["audit_sink"] = {"enabled": True, "transport": "file", "syslog_target": str(out / "a.jsonl"),
                        "events_to_emit": ["phase_transition"]}
    sp.write_text(json.dumps(st, indent=2))
    subprocess.run([sys.executable, str(EMITTER), str(sp)], capture_output=True, check=False)
    cache = d / ".conductor-cache"
    (cache / "conductor_last_phase").write_text("3 MAJOR dev\n")
    spill = cache / "audit-spill-\x1b]0;forged\x07\x1b[2K.json"
    spill.write_text("{}")
    os.chmod(spill, 0)
    try:
        direct = subprocess.run([sys.executable, str(EMITTER), str(sp)], capture_output=True, text=True, check=False)
        proc, msg = _hook(sp, d)
    finally:
        os.chmod(spill, 0o600)
    le = ((json.loads(sp.read_text()).get("audit_sink") or {}).get("last_error") or {}).get("message") or ""
    ok = lambda t: all(" " <= c <= "~" for c in t)
    rec("alert: a control character in a file name does not reach the systemMessage",
        "UNRECOVERED" in msg and ok(msg), f"msg={msg[:240]!r}")
    rec("alert: ... nor the emitter's ALERT line or last_error",
        "ALERT" in direct.stderr and ok(direct.stderr.replace(chr(10), " ")) and "UNRECOVERED" in le and ok(le),
        f"stderr={direct.stderr[:200]!r} last_error={le[:160]!r}")


def hook_filter_case(workroot):
    """The hook's own filter: an emitter whose ALERT line carries control and
    non-ASCII bytes (a copy of the hook beside a stub emitter) still yields a
    printable systemMessage."""
    import shutil
    d = Path(tempfile.mkdtemp(prefix="filter-", dir=workroot))
    lib = d / "plugin" / "hooks" / "scripts" / "lib"
    lib.mkdir(parents=True)
    shutil.copy2(HOOK, lib.parent / HOOK.name)
    shutil.copy2(HOOK.parent / "lib" / "state-utils.sh", lib / "state-utils.sh")
    if (ROOT / "schemas").is_dir():
        shutil.copytree(ROOT / "schemas", d / "plugin" / "schemas")
    stub = lib / "audit_emitter.py"
    stub.write_text("import sys\n"
                    "sys.stderr.write('audit_emitter: ALERT: a\\x1b]0;forged\\x07b\\x1b[2Kc\\x7f\\u00e9d\\n')\n"
                    "sys.stderr.write('audit_emitter: ALERT: ' + 'L' * 1000 + '\\n')\n")
    os.chmod(stub, 0o700)
    sp = d / "work" / "conductor-state.json"
    sp.parent.mkdir()
    sp.write_text(json.dumps(gc.base_state(3, "MAJOR"), indent=2))
    env = dict(os.environ)
    env.pop("SESSION_DIR", None)
    proc = subprocess.run(["bash", str(lib.parent / HOOK.name)],
                          input=json.dumps({"tool_input": {"file_path": str(sp)}}),
                          capture_output=True, text=True, env=env, cwd=str(sp.parent), check=False)
    msg = ""
    for line in proc.stdout.splitlines():
        try:
            msg += json.loads(line).get("systemMessage") or ""
        except ValueError:
            pass
    alert = msg[msg.find("AUDIT EVENTS AT RISK:"):] if "AUDIT EVENTS AT RISK:" in msg else ""
    rec("alert: the hook drops control and non-ASCII bytes from an emitter ALERT line",
        alert.startswith("AUDIT EVENTS AT RISK: a]0;forgedb[2Kcd") and all(" " <= c <= "~" for c in alert),
        f"rc={proc.returncode} msg={msg[-200:]!r}")
    import re
    runs = [len(m) for m in re.findall(r"L+", alert)]
    rec("alert: each ALERT line is cut to 300 characters in the systemMessage",
        bool(runs) and max(runs) == 300, f"runs={runs}")


def adhoc_alert_cases(workroot):
    """The ad-hoc emitter call (_emit_adhoc_audit: gate_cold_start,
    phase_unparseable, ...) surfaces ALERT lines too. Only the ad-hoc event is
    allowed, so the diff-mode run has nothing to report."""
    if os.geteuid() == 0:
        print("SKIP: ad-hoc alert cases (root ignores directory modes)")
        return
    for broken in (True, False):
        d = Path(tempfile.mkdtemp(prefix="adhoc-", dir=workroot))
        out = d / "out"
        out.mkdir()
        sp = d / "conductor-state.json"
        st = {"project_name": "a", "initiated_at": "x", "tier": "MAJOR",
              "audit_sink": {"enabled": True, "transport": "file",
                             "syslog_target": str(out if broken else out / "a.jsonl"),
                             "events_to_emit": ["phase_unparseable"]}}
        sp.write_text(json.dumps(st))
        cache = d / ".conductor-cache"
        cache.mkdir()
        (cache / "audit-outbox.lock").write_text("")
        if broken:
            os.chmod(cache, 0o500)
            os.chmod(d, 0o500)
        try:
            proc, msg = _hook(sp, d)
        finally:
            os.chmod(d, 0o700)
            os.chmod(cache, 0o700)
        if broken:
            rec("ad-hoc alert: phase_unparseable with nowhere to write and the sink down reaches the systemMessage",
                "GATES NOT ENFORCED" in msg and "AUDIT EVENTS AT RISK" in msg and "NOT SAVED" in msg,
                f"msg={msg[-240:]!r}")
        else:
            sent = [json.loads(l)["event_type"] for l in (out / "a.jsonl").read_text().splitlines()] \
                if (out / "a.jsonl").exists() else []
            rec("ad-hoc alert: control, healthy sink: phase_unparseable sent, no audit alert",
                "AUDIT EVENTS AT RISK" not in msg and sent == ["phase_unparseable"], f"sent={sent} msg={msg[-200:]!r}")


def alert_cases(workroot):
    """B: the emitter's ALERT lines become the hook's systemMessage."""
    if os.geteuid() == 0:
        print("SKIP: alert cases (root ignores directory modes)")
        return
    for broken in (True, False):
        d = Path(tempfile.mkdtemp(prefix="alert-", dir=workroot))
        out = d / "out"
        out.mkdir()
        sp = d / "conductor-state.json"
        st = gc.base_state(3, "MAJOR")
        st["audit_sink"] = {"enabled": True, "transport": "file", "syslog_target": str(out / "a.jsonl"),
                            "events_to_emit": ["gate_block", "gate_decision", "phase_transition"]}
        sp.write_text(json.dumps(st, indent=2))
        subprocess.run([sys.executable, str(EMITTER), str(sp)], capture_output=True, check=False)
        cache = d / ".conductor-cache"
        (cache / "conductor_last_phase").write_text("3 MAJOR dev\n")
        st = json.loads(sp.read_text())
        st.setdefault("verification_status", {})["extra_gate"] = "fail"
        if broken:
            st["audit_sink"]["syslog_target"] = str(out)          # a directory: the send fails
        sp.write_text(json.dumps(st, indent=2))
        if broken:
            os.chmod(cache, 0o500)
            os.chmod(d, 0o500)
        try:
            env = dict(os.environ)
            env.pop("SESSION_DIR", None)
            proc = subprocess.run(["bash", str(HOOK)], input=json.dumps({"tool_input": {"file_path": str(sp)}}),
                                  capture_output=True, text=True, env=env, cwd=str(d), check=False)
        finally:
            os.chmod(d, 0o700)
            os.chmod(cache, 0o700)
        msg = ""
        for line in proc.stdout.splitlines():
            try:
                msg += json.loads(line).get("systemMessage") or ""
            except ValueError:
                pass
        if broken:
            rec("alert: no writable location and the sink down: the systemMessage says AUDIT OUTBOX NOT SAVED",
                proc.returncode == 0 and "AUDIT EVENTS AT RISK" in msg and "AUDIT OUTBOX NOT SAVED" in msg,
                f"rc={proc.returncode} stdout={proc.stdout.strip()[:240]!r}")

        else:
            rec("alert: control, healthy sink and writable dirs: no audit alert",
                proc.returncode == 0 and "AUDIT EVENTS AT RISK" not in msg,
                f"rc={proc.returncode} stdout={proc.stdout.strip()[:240]!r}")


def main():
    with tempfile.TemporaryDirectory(prefix="audit-outbox-hook-") as workroot:
        ratchet_cases(workroot)
        alert_cases(workroot)
        adhoc_alert_cases(workroot)
        control_char_case(workroot)
        hook_filter_case(workroot)
    print(f"test-audit-outbox-hook: {PASS} passed, {FAIL} failed")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
