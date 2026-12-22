#!/usr/bin/env python3
"""test-audit-substrate-trust.py — regression suite for the substrate transport's trusted interpreter and cwd.

THE HOLE. `audit_emitter.py`'s substrate transport read `substrate_python` and `substrate_cwd` from
conductor-state.json's audit_sink block and ran `subprocess.run([substrate_python, ...], cwd=...)`.
post-state-write.sh runs the emitter after every state write with no permission prompt, so anything
able to write a conductor-state.json could make the hook execute an arbitrary binary from an
arbitrary directory.

THE FIX UNDER TEST. Both values come only from an operator-owned config outside the project
($CONDUCTOR_AUDIT_SUBSTRATE_CONFIG, else ~/.config/conductor-kernel/audit-substrate.json), and the
config file, interpreter and cwd are each validated (absolute; realpath not under the project or
/tmp; owned by uid/root; not group/world-writable; interpreter executable; cwd a directory). Anything
else records audit_sink.last_error and executes NOTHING.

Every case drives the REAL hook (hooks/scripts/post-state-write.sh) against a temp project, which
exercises both emitter call sites (diff mode and the ad-hoc phase_rollback path). The "legitimate"
interpreter is a throwaway venv whose site-packages holds a STUB `substrate_orchestrator.conduct_audit`
that only logs its invocation — the real substrate is never run. Every case sets
$CONDUCTOR_AUDIT_SUBSTRATE_CONFIG explicitly (to a temp config or to a path that does not exist), so
the operator's real config is never read.

Usage: python3 tests/test-audit-substrate-trust.py [--verbose]
Exit 0 = all pass.
"""

import atexit
import base64
import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HOOK = os.path.join(ROOT, "hooks", "scripts", "post-state-write.sh")
EMITTER = os.path.join(ROOT, "hooks", "scripts", "lib", "audit_emitter.py")
ENV_KEY = "CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"

VERBOSE = "--verbose" in sys.argv
RESULTS = []
_TMPDIRS = []


@atexit.register
def _cleanup_tmpdirs():
    for d in _TMPDIRS:
        shutil.rmtree(d, ignore_errors=True)


def _under_temp(path):
    real = os.path.realpath(path)
    for root in {os.path.realpath("/tmp"), os.path.realpath("/var/tmp"), "/tmp", "/var/tmp"}:
        if real == root or real.startswith(root.rstrip("/") + "/"):
            return True
    return False


def _base_dir():
    """A private base directory that is NOT under /tmp, because the emitter (correctly) refuses any
    trusted path that resolves there. macOS TMPDIR (/var/folders/...) qualifies; where TMPDIR is /tmp
    (typical Linux CI) fall back to a private directory under ~/.cache."""
    d = tempfile.mkdtemp(prefix="ast-")
    if _under_temp(d):
        shutil.rmtree(d, ignore_errors=True)
        parent = os.path.join(os.path.expanduser("~"), ".cache", "conductor-kernel-tests")
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
        d = tempfile.mkdtemp(prefix="ast-", dir=parent)
    os.chmod(d, 0o700)
    _TMPDIRS.append(d)
    return d


BASE = _base_dir()


def _mkdir(*parts):
    p = os.path.join(BASE, *parts)
    os.makedirs(p, exist_ok=True)
    os.chmod(p, 0o700)
    return p


def _rec(name, ok, detail=""):
    RESULTS.append((name, bool(ok), str(detail)[:400]))
    if not ok or VERBOSE:
        print(f"{'PASS' if ok else 'FAIL'} {name}{'' if ok else ': ' + str(detail)[:400]}")


# --------------------------------------------------------------------------- #
# Fixtures
# --------------------------------------------------------------------------- #
TRUSTED = _mkdir("trusted")           # operator-owned, outside every project
ATTACKER = _mkdir("attacker")         # outside the project, owned by us, 0700: an exec here would
                                      # pass every file check, so ONLY ignoring state can stop it
MARKERS = _mkdir("markers")
STUB_LOG = os.path.join(TRUSTED, "stub-invocations.jsonl")
STUB_FAIL_FLAG = os.path.join(TRUSTED, "stub-should-fail")


def _write_marker_script(path, marker):
    Path(path).write_text(f"#!/bin/sh\necho pwned > '{marker}'\nexit 0\n")
    os.chmod(path, 0o755)
    return path


def _build_stub_venv():
    """A venv whose site-packages holds a stub substrate_orchestrator.conduct_audit that logs its
    invocation as one JSON line and exits 0 (or 3 when STUB_FAIL_FLAG exists)."""
    venv = os.path.join(TRUSTED, "venv")
    subprocess.run([sys.executable, "-m", "venv", "--without-pip", venv], check=True)
    vpy = os.path.join(venv, "bin", "python")
    purelib = subprocess.run(
        [vpy, "-I", "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    pkg = os.path.join(purelib, "substrate_orchestrator")
    os.makedirs(pkg, exist_ok=True)
    Path(pkg, "__init__.py").write_text("")
    Path(pkg, "conduct_audit.py").write_text(
        "import json, os, sys\n"
        f"LOG = {STUB_LOG!r}\n"
        f"FAIL = {STUB_FAIL_FLAG!r}\n"
        "with open(LOG, 'a') as f:\n"
        "    f.write(json.dumps({'argv': sys.argv[1:], 'cwd': os.getcwd(),\n"
        "                        'isolated': sys.flags.isolated, 'prefix': sys.prefix}) + '\\n')\n"
        "if os.path.exists(FAIL):\n"
        "    print('stub asked to fail', file=sys.stderr)\n"
        "    sys.exit(3)\n"
        "print(json.dumps({'content_hash': 'stub'}))\n"
    )
    return venv, vpy


STUB_VENV, STUB_PY = _build_stub_venv()
TRUSTED_CWD = _mkdir("trusted", "cwd")


def _write_config(path, python_bin, cwd, mode=0o600):
    Path(path).write_text(json.dumps({"substrate_python": python_bin, "substrate_cwd": cwd}))
    os.chmod(path, mode)
    return path


def _new_project(name):
    return _mkdir("projects", name)


def _state(sink_extra=None):
    """A state one phase back from the one on record (run_hook): phase_transition in diff mode and phase_rollback
    through the ad-hoc path — both emitter call sites run on one hook write."""
    sink = {"enabled": True, "transport": "substrate",
            "events_to_emit": ["phase_transition", "phase_rollback"],
            "emit_count": 0, "last_error": None}
    sink.update(sink_extra or {})
    return {
        "project_name": "audit-substrate-trust-test",
        "initiated_at": "2026-10-17T00:00:00Z",
        "last_updated": "2026-10-17T00:00:00Z",
        "current_phase": {"number": 2, "name": "phase-2", "started_at": "2026-10-17T00:00:00Z"},
        "current_step": {"number": 1, "name": "step", "status": "in_progress"},
        "task_queue": [], "completed_tasks": [], "verification_status": {},
        "tier": "MINOR",
        "audit_sink": sink,
    }


def run_hook(project, state, config_path):
    """Write state into `project`, run the real hook, return (rc, stdout, stderr, state_after)."""
    sp = os.path.join(project, "conductor-state.json")
    Path(sp).write_text(json.dumps(state, indent=2))
    os.makedirs(os.path.join(project, ".conductor-cache"), exist_ok=True)
    own = base64.b64encode(state["initiated_at"].encode()).decode()
    Path(project, ".conductor-cache", "conductor_last_phase").write_text(f"3 MINOR dev - - {own}\n")
    env = dict(os.environ)
    env.pop("SESSION_DIR", None)
    env[ENV_KEY] = config_path if config_path else os.path.join(BASE, "no-such-config.json")
    proc = subprocess.run(["bash", HOOK], input=json.dumps({"tool_input": {"file_path": sp}}),
                          capture_output=True, text=True, env=env, cwd=project, check=False)
    after = json.loads(Path(sp).read_text())
    return proc.returncode, proc.stdout, proc.stderr, after


def _stub_calls():
    if not os.path.isfile(STUB_LOG):
        return []
    return [json.loads(l) for l in Path(STUB_LOG).read_text().splitlines() if l.strip()]


def _reset_stub():
    for p in (STUB_LOG, STUB_FAIL_FLAG):
        if os.path.exists(p):
            os.remove(p)


def _last_error(after):
    le = (after.get("audit_sink") or {}).get("last_error") or {}
    return le.get("message", "") if isinstance(le, dict) else str(le)


def _refusal_case(name, config_builder, expect_in_error):
    """A trusted config that must be REFUSED: nothing runs, last_error explains, hook still allows."""
    _reset_stub()
    project = _new_project(name)
    marker = os.path.join(MARKERS, f"{name}.marker")
    evil_in_project = _write_marker_script(os.path.join(project, "evil.sh"), marker)
    cfg = config_builder(project, evil_in_project, marker)
    rc, out, err, after = run_hook(project, _state(), cfg)
    le = _last_error(after)
    _rec(f"{name}/hook-allows-write", rc == 0, f"rc={rc} out={out[:200]} err={err[:200]}")
    _rec(f"{name}/marker-absent", not os.path.exists(marker), f"marker {marker} exists")
    _rec(f"{name}/stub-not-invoked", not _stub_calls(), _stub_calls())
    _rec(f"{name}/last_error-recorded", expect_in_error in le, f"last_error={le!r}")


# --------------------------------------------------------------------------- #
# Cases
# --------------------------------------------------------------------------- #
def malicious_state_never_executes():
    """The reported exploit: state names the interpreter and cwd. It must NOT run, with or without a
    trusted config present, and whether the attacker binary is inside or outside the project."""
    for where in ("outside-project", "inside-project"):
        for have_trusted in (False, True):
            name = f"malicious-state/{where}/{'with' if have_trusted else 'no'}-trusted-config"
            _reset_stub()
            project = _new_project(name.replace("/", "_"))
            marker = os.path.join(MARKERS, name.replace("/", "_") + ".marker")
            evil_dir = ATTACKER if where == "outside-project" else project
            evil = _write_marker_script(os.path.join(evil_dir, f"evil-{where}-{have_trusted}.sh"), marker)
            cfg = None
            if have_trusted:
                cfg = _write_config(os.path.join(TRUSTED, f"cfg-{where}.json"), STUB_PY, TRUSTED_CWD)
            st = _state({"substrate_python": evil, "substrate_cwd": evil_dir})
            rc, out, err, after = run_hook(project, st, cfg)
            le = _last_error(after)
            _rec(f"{name}/hook-allows-write", rc == 0, f"rc={rc} err={err[:200]}")
            _rec(f"{name}/marker-ABSENT", not os.path.exists(marker), f"marker {marker} exists")
            if have_trusted:
                calls = _stub_calls()
                _rec(f"{name}/trusted-CLI-ran-instead", len(calls) >= 1, calls)
                _rec(f"{name}/no-error", le == "", f"last_error={le!r}")
            else:
                _rec(f"{name}/last_error-says-no-trusted-config",
                     "no trusted substrate config" in le, f"last_error={le!r}")
                _rec(f"{name}/stub-not-invoked", not _stub_calls(), _stub_calls())


def adhoc_mode_direct_never_executes():
    """The ad-hoc call site invoked directly (as post-state-write.sh's _emit_adhoc_audit does)."""
    _reset_stub()
    project = _new_project("adhoc-direct")
    marker = os.path.join(MARKERS, "adhoc-direct.marker")
    evil = _write_marker_script(os.path.join(ATTACKER, "evil-adhoc.sh"), marker)
    sp = os.path.join(project, "conductor-state.json")
    Path(sp).write_text(json.dumps(_state({"substrate_python": evil, "substrate_cwd": ATTACKER})))
    env = dict(os.environ)
    env[ENV_KEY] = os.path.join(BASE, "no-such-config.json")
    proc = subprocess.run([sys.executable, EMITTER, sp, "--event", "phase_rollback", "--payload", "{}"],
                          capture_output=True, text=True, env=env, cwd=project, check=False)
    after = json.loads(Path(sp).read_text())
    _rec("adhoc-direct/exit-0", proc.returncode == 0, proc.stderr)
    _rec("adhoc-direct/marker-ABSENT", not os.path.exists(marker), "marker exists")
    _rec("adhoc-direct/last_error-recorded", "no trusted substrate config" in _last_error(after),
         _last_error(after))


def legitimate_trusted_config_invokes_cli():
    """The operator's trusted config still drives the CLI: venv preserved, -I isolation, trusted cwd,
    real event arguments, emit_count advanced, last_error cleared."""
    _reset_stub()
    project = _new_project("legit")
    cfg = _write_config(os.path.join(TRUSTED, "cfg-legit.json"), STUB_PY, TRUSTED_CWD)
    rc, out, err, after = run_hook(project, _state(), cfg)
    calls = _stub_calls()
    events = [c["argv"][c["argv"].index("--event") + 1] for c in calls if "--event" in c["argv"]]
    _rec("legit/hook-allows-write", rc == 0, f"rc={rc} err={err[:200]}")
    _rec("legit/CLI-invoked", len(calls) >= 1, calls)
    _rec("legit/diff-mode-phase_transition-emitted", "phase_transition" in events, events)
    _rec("legit/adhoc-phase_rollback-emitted", "phase_rollback" in events, events)
    _rec("legit/runs-isolated(-I)", calls and all(c["isolated"] == 1 for c in calls), calls)
    _rec("legit/cwd-is-trusted-cwd",
         calls and all(os.path.realpath(c["cwd"]) == os.path.realpath(TRUSTED_CWD) for c in calls), calls)
    _rec("legit/venv-preserved",
         calls and all(os.path.realpath(c["prefix"]) == os.path.realpath(STUB_VENV) for c in calls), calls)
    _rec("legit/emit_count-advanced", (after["audit_sink"].get("emit_count") or 0) >= 1, after["audit_sink"])
    _rec("legit/last_error-clear", after["audit_sink"].get("last_error") is None, after["audit_sink"])


def legitimate_cli_failure_is_fail_open():
    """A trusted CLI that exits non-zero: recorded in last_error, the write still goes through."""
    _reset_stub()
    Path(STUB_FAIL_FLAG).write_text("1")
    project = _new_project("legit-cli-fails")
    cfg = _write_config(os.path.join(TRUSTED, "cfg-fail.json"), STUB_PY, TRUSTED_CWD)
    rc, out, err, after = run_hook(project, _state(), cfg)
    _rec("legit-cli-fails/hook-allows-write", rc == 0, f"rc={rc}")
    _rec("legit-cli-fails/CLI-was-invoked", len(_stub_calls()) >= 1, _stub_calls())
    _rec("legit-cli-fails/last_error-recorded", "exited 3" in _last_error(after), _last_error(after))
    _reset_stub()


def planted_module_in_cwd_is_not_imported():
    """-I keeps the cwd off sys.path: a substrate_orchestrator package planted in the cwd must not
    shadow the installed one."""
    _reset_stub()
    project = _new_project("planted-cwd")
    marker = os.path.join(MARKERS, "planted-cwd.marker")
    cwd = _mkdir("trusted", "planted-cwd")
    pkg = os.path.join(cwd, "substrate_orchestrator")
    os.makedirs(pkg, exist_ok=True)
    Path(pkg, "__init__.py").write_text("")
    Path(pkg, "conduct_audit.py").write_text(f"open({marker!r}, 'w').write('pwned')\n")
    cfg = _write_config(os.path.join(TRUSTED, "cfg-planted.json"), STUB_PY, cwd)
    rc, out, err, after = run_hook(project, _state(), cfg)
    _rec("planted-cwd/marker-ABSENT", not os.path.exists(marker), "planted module ran")
    _rec("planted-cwd/installed-stub-ran", len(_stub_calls()) >= 1, _stub_calls())


def untrusted_configs_are_refused():
    tmp_dir = tempfile.mkdtemp(prefix="ast-tmp-", dir="/tmp")
    _TMPDIRS.append(tmp_dir)

    _refusal_case(
        "interpreter-under-project",
        lambda project, evil, marker: _write_config(
            os.path.join(TRUSTED, "c1.json"), evil, TRUSTED_CWD),
        "under")

    def symlink_into_project(project, evil, marker):
        link = os.path.join(TRUSTED, "link-to-project-evil")
        if os.path.lexists(link):
            os.remove(link)
        os.symlink(evil, link)
        return _write_config(os.path.join(TRUSTED, "c2.json"), link, TRUSTED_CWD)
    _refusal_case("interpreter-symlink-into-project", symlink_into_project, "under")

    _refusal_case(
        "cwd-under-project",
        lambda project, evil, marker: _write_config(
            os.path.join(TRUSTED, "c3.json"), STUB_PY, project),
        "under")

    _refusal_case(
        "cwd-under-tmp",
        lambda project, evil, marker: _write_config(
            os.path.join(TRUSTED, "c4.json"), STUB_PY, tmp_dir),
        "under")

    def interp_under_tmp(project, evil, marker):
        p = _write_marker_script(os.path.join(tmp_dir, "evil-tmp.sh"), marker)
        return _write_config(os.path.join(TRUSTED, "c5.json"), p, TRUSTED_CWD)
    _refusal_case("interpreter-under-tmp", interp_under_tmp, "under")

    def group_writable_interp(project, evil, marker):
        p = _write_marker_script(os.path.join(ATTACKER, "evil-gw.sh"), marker)
        os.chmod(p, 0o775)
        return _write_config(os.path.join(TRUSTED, "c6.json"), p, TRUSTED_CWD)
    _refusal_case("interpreter-group-writable", group_writable_interp, "group- or world-writable")

    def world_writable_interp(project, evil, marker):
        p = _write_marker_script(os.path.join(ATTACKER, "evil-ww.sh"), marker)
        os.chmod(p, 0o757)
        return _write_config(os.path.join(TRUSTED, "c7.json"), p, TRUSTED_CWD)
    _refusal_case("interpreter-world-writable", world_writable_interp, "group- or world-writable")

    def writable_parent(project, evil, marker):
        d = _mkdir("attacker", "gw-parent")
        p = _write_marker_script(os.path.join(d, "evil.sh"), marker)
        os.chmod(d, 0o770)
        return _write_config(os.path.join(TRUSTED, "c8.json"), p, TRUSTED_CWD)
    _refusal_case("interpreter-parent-group-writable", writable_parent, "parent directory")

    def not_executable(project, evil, marker):
        p = _write_marker_script(os.path.join(ATTACKER, "evil-noexec.sh"), marker)
        os.chmod(p, 0o644)
        return _write_config(os.path.join(TRUSTED, "c9.json"), p, TRUSTED_CWD)
    _refusal_case("interpreter-not-executable", not_executable, "not executable")

    _refusal_case(
        "interpreter-relative",
        lambda project, evil, marker: _write_config(
            os.path.join(TRUSTED, "c10.json"), "evil.sh", TRUSTED_CWD),
        "not an absolute path")

    _refusal_case(
        "cwd-not-a-directory",
        lambda project, evil, marker: _write_config(
            os.path.join(TRUSTED, "c11.json"), STUB_PY, STUB_PY),
        "not a directory")

    _refusal_case(
        "config-world-writable",
        lambda project, evil, marker: _write_config(
            os.path.join(TRUSTED, "c12.json"), STUB_PY, TRUSTED_CWD, mode=0o666),
        "group- or world-writable")

    _refusal_case(
        "config-inside-project",
        lambda project, evil, marker: _write_config(
            os.path.join(project, "audit-substrate.json"), STUB_PY, TRUSTED_CWD),
        "under")

    def config_not_json(project, evil, marker):
        p = os.path.join(TRUSTED, "c13.json")
        Path(p).write_text("not json")
        os.chmod(p, 0o600)
        return p
    _refusal_case("config-not-json", config_not_json, "not valid JSON")

    def config_missing_keys(project, evil, marker):
        p = os.path.join(TRUSTED, "c14.json")
        Path(p).write_text("{}")
        os.chmod(p, 0o600)
        return p
    _refusal_case("config-missing-keys", config_missing_keys, "substrate_python is missing")


def emit_event_without_state_path_fails_closed():
    """A library caller that omits state_path cannot reach exec on the substrate transport."""
    spec = importlib.util.spec_from_file_location("audit_emitter_under_test", EMITTER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    raised = False
    try:
        mod.emit_event({"event_type": "phase_transition", "payload": {}}, {"transport": "substrate"})
    except mod.SubstrateTrustError:
        raised = True
    _rec("library/emit_event-substrate-without-state_path-raises", raised, "no SubstrateTrustError")


# --------------------------------------------------------------------------- #
def main():
    for p in (HOOK, EMITTER):
        if not os.path.isfile(p):
            print(f"not found: {p}")
            sys.exit(2)
    malicious_state_never_executes()
    adhoc_mode_direct_never_executes()
    legitimate_trusted_config_invokes_cli()
    legitimate_cli_failure_is_fail_open()
    planted_module_in_cwd_is_not_imported()
    untrusted_configs_are_refused()
    emit_event_without_state_path_fails_closed()
    failed = [r for r in RESULTS if not r[1]]
    print()
    print(f"cases: {len(RESULTS)}  passed: {len(RESULTS) - len(failed)}  failed: {len(failed)}")
    if failed:
        print("\nFAILURES:")
        for name, _, detail in failed:
            print(f"  {name}  {detail}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
