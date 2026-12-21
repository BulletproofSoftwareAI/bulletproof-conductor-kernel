#!/usr/bin/env python3
"""Tests for scripts/record-run.py and hooks/scripts/code-gate-runs.sh (W4-9: a code gate
is satisfied only by a recorded run of the project's declared checks).

Every case builds a throwaway git project, so nothing outside a temp directory is read or
written. Each refusal has a satisfied twin (the negative control).

Run: python3 tests/test-record-run.py
"""

import importlib.util
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORDER = ROOT / "scripts" / "record-run.py"
LAUNCHER = ROOT / "hooks" / "scripts" / "code-gate-runs.sh"
FAILURES, COUNT = [], [0]

spec = importlib.util.spec_from_file_location("record_run", RECORDER)
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)


def check(name, cond, detail=""):
    COUNT[0] += 1
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  {detail}"))
    if not cond:
        FAILURES.append(name)


def sh(*args, cwd=None, stdin=None):
    p = subprocess.run(list(args), cwd=cwd, input=stdin, capture_output=True, text=True, timeout=120)
    return p.returncode, p.stdout, p.stderr


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def project(tmp, test_exit=0, extra_checks=None):
    p = Path(tmp) / "proj"
    (p / "src").mkdir(parents=True)
    (p / "src" / "app.py").write_text("def add(a, b):\n    return a + b\n")
    checks = {"test": {"argv": [sys.executable, "-c", f"print('3 passed'); raise SystemExit({test_exit})"]}}
    checks.update(extra_checks or {})
    (p / ".conductor").mkdir()
    (p / ".conductor" / "checks.json").write_text(json.dumps({"format": "bulletproof.checks.v1", "checks": checks}))
    write_state(p, {})
    git(p, "init", "-q")
    git(p, "add", "-A")
    git(p, "commit", "-q", "-m", "base")
    return p


def write_state(p, vs, tier="STANDARD", **extra):
    state = {"project_name": "fixture", "tier": tier, "current_phase": 3, "verification_status": vs, **extra}
    (p / "conductor-state.json").write_text(json.dumps(state))


def hook(p, via_launcher=False, name="conductor-state.json"):
    payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(p / name)}})
    cmd = ["bash", str(LAUNCHER)] if via_launcher else [sys.executable, str(RECORDER), "hook"]
    return sh(*cmd, stdin=payload)


def record(p, *extra):
    return sh(sys.executable, str(RECORDER), "record", "--project", str(p), *extra)


def gate(p, g="post_implementation"):
    return sh(sys.executable, str(RECORDER), "gate", "--project", str(p), "--gate", g)


def test_gates_yaml():
    data = rr.load_gates()
    check("gates.yaml: both code gates need test, lint and type when declared",
          data["code_gates"] == {"post_implementation": {"required": ["test"], "if_declared": ["lint", "type"]},
                                 "pre_release": {"required": ["test"], "if_declared": ["lint", "type"]}}
          and data["checks_file"] == ".conductor/checks.json" and data["runs_dir"] == ".conductor/runs", str(data))
    for bad in ["a:\n\tb: 1\n", "a: {x: 1}\n", "a: 1\na: 2\n", "- x\n"]:
        try:
            rr.parse_gates_yaml(bad)
            check(f"gates.yaml parser refuses {bad!r}", False)
        except rr.RunError:
            check(f"gates.yaml parser refuses {bad!r}", True)


def test_done_check_and_controls():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        # W4-9 done check: a code gate set to pass by hand, with no recorded run, is refused.
        write_state(p, {"post_implementation": "pass"})
        rc, out, err = hook(p)
        check("hand-set pass with no recorded run is refused (exit 2)", rc == 2 and '"decision": "block"' in out
              and "no recorded run of `test`" in out and "CODE GATE REFUSED" in err, f"rc={rc} out={out}")
        rc, out, _ = hook(p)
        check("the refused status is not remembered: the next write is refused too", rc == 2, f"rc={rc}")
        rc, out, _ = record(p)
        check("record: a passing check is recorded", rc == 0 and "RECORDED test: passed (exit 0)" in out, out)
        rec = json.loads((p / ".conductor" / "runs" / "test.json").read_text())
        try:
            import jsonschema
            schema = json.loads((ROOT / "schemas" / "recorded-run.v1.schema.json").read_text())
            jsonschema.validate(rec, schema)
            check("record: valid against schemas/recorded-run.v1.schema.json", True)
        except ImportError:
            print("SKIP  schema validation (jsonschema not installed)")
        except Exception as exc:  # jsonschema.ValidationError
            check("record: valid against schemas/recorded-run.v1.schema.json", False, str(exc)[:300])
        check("record: the record carries the command, exit code, output hash and code fingerprint",
              rec["format"] == "bulletproof.recorded-run.v1" and rec["exit_code"] == 0 and rec["verdict"] == "passed"
              and len(rec["output_sha256"]) == 64 and rec["code"]["fingerprint"].startswith("sha256:")
              and rec["code"]["commit"], json.dumps(rec))
        rc, out, _ = gate(p)
        check("gate: satisfied with a passing recorded run", rc == 0 and out.startswith("SATISFIED post_implementation"),
              out)
        rc, out, _ = hook(p)
        check("hook: the same pass, now backed by a run, is allowed", rc == 0 and "block" not in out, f"rc={rc} {out}")
        # A later state write after a code change does not re-judge a gate already judged.
        (p / "src" / "app.py").write_text("def add(a, b):\n    return a + b + 0\n")
        write_state(p, {"post_implementation": "pass", "post_documentation": "pass"})
        rc, out, _ = hook(p)
        check("a gate judged when it was set is not re-judged on later writes", rc == 0, f"rc={rc} {out}")
        # pre_release set now: the run is of older code.
        write_state(p, {"post_implementation": "pass", "pre_release": "pass"})
        rc, out, _ = hook(p)
        check("a run of other code than is here now is refused", rc == 2 and "pre_release" in out and
              "other code" in out, f"rc={rc} {out}")
        record(p)
        rc, out, _ = hook(p)
        check("recording again on the current code satisfies it", rc == 0, f"rc={rc} {out}")


def test_failing_run_and_tampering():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp, test_exit=1)
        rc, out, _ = record(p)
        check("record: a failing check exits 1 and is recorded as refused", rc == 1 and
              "RECORDED test: refused (exit 1)" in out, out)
        write_state(p, {"post_implementation": "pass"})
        rc, out, _ = hook(p)
        check("a failing recorded run refuses the gate", rc == 2 and "the recorded run of `test` exited 1" in out, out)
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        record(p)
        out_file = p / ".conductor" / "runs" / "test.out"
        out_file.write_text(out_file.read_text() + "edited\n")
        rc, out, _ = gate(p)
        check("an output that no longer matches its hash is refused", rc == 1 and "no longer matches" in out, out)
        record(p)
        checks = json.loads((p / ".conductor" / "checks.json").read_text())
        checks["checks"]["test"]["argv"] = [sys.executable, "-c", "pass"]
        (p / ".conductor" / "checks.json").write_text(json.dumps(checks))
        rc, out, _ = gate(p)
        check("a run of another command than the declared one is refused", rc == 1 and "another command" in out, out)
        record(p)
        rc, out, _ = gate(p)
        check("control: re-recorded after the command change, satisfied", rc == 0, out)
        # The build's own state files are not code: changing them keeps the run valid.
        write_state(p, {"post_qa": "pass"}, tier="MAJOR")
        (p / "BRD-tracker.json").write_text("{}")
        rc, out, _ = gate(p)
        check("state and tracker changes do not invalidate a run", rc == 0, out)


def test_declared_checks():
    with tempfile.TemporaryDirectory() as tmp:
        lint = {"lint": {"argv": [sys.executable, "-c", "raise SystemExit(3)"]}}
        p = project(tmp, extra_checks=lint)
        rc, out, _ = record(p)
        check("record: runs every declared check", rc == 1 and "RECORDED test: passed" in out and
              "RECORDED lint: refused (exit 3)" in out, out)
        rc, out, _ = gate(p)
        check("a declared lint check must pass too", rc == 1 and "`lint` exited 3" in out, out)
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        checks = {"format": "bulletproof.checks.v1", "checks": {"lint": {"argv": ["true"]}}}
        (p / ".conductor" / "checks.json").write_text(json.dumps(checks))
        rc, out, _ = gate(p)
        check("a project that declares no test command cannot pass", rc == 1 and "no `test` command" in out, out)
        (p / ".conductor" / "checks.json").write_text('{"format": "bulletproof.checks.v1", "checks": {"test": '
                                                      '{"argv": "pytest -q"}}}')
        rc, out, _ = gate(p)
        check("a shell-string command is refused (argv must be a list)", rc == 1 and "argv" in out, out)
        write_state(p, {"post_qa": "pass"})
        rc, out, _ = hook(p)
        check("a malformed checks file does not block writes that set no code gate", rc == 0, f"rc={rc} {out}")
        write_state(p, {"post_implementation": "pass"})
        rc, out, _ = hook(p)
        check("a malformed checks file refuses a code gate", rc == 2 and "argv" in out, f"rc={rc} {out}")


def test_check_that_writes_files():
    with tempfile.TemporaryDirectory() as tmp:
        writer = {"test": {"argv": [sys.executable, "-c", "open('junit.xml', 'w').write('<x/>')"]}}
        p = project(tmp, extra_checks=writer)
        record(p)
        rec = json.loads((p / ".conductor" / "runs" / "test.json").read_text())
        rc, out, _ = gate(p)
        check("a check that writes an untracked file is named as the reason", rc == 1 and
              rec["code_changed_during_run"] is True and "changed the project while it ran" in out, out)
        (p / ".gitignore").write_text("junit.xml\n")
        git(p, "add", ".gitignore")
        git(p, "commit", "-q", "-m", "ignore")
        record(p)
        rc, out, _ = gate(p)
        check("control: with its output gitignored the run satisfies the gate", rc == 0, out)


def test_hook_scope():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        (p / ".conductor" / "checks.json").unlink()
        git(p, "add", "-A")
        write_state(p, {"post_implementation": "pass"})
        rc, out, _ = hook(p)
        check("no declared checks: a system message, not a block", rc == 0 and "systemMessage" in out and
              "declares no checks" in out, f"rc={rc} {out}")
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        write_state(p, {"post_implementation": "pass"}, tier="MINOR")
        rc, out, _ = hook(p)
        check("advisory tier: refusal is a system message", rc == 0 and "NOT BACKED (advisory tier)" in out, out)
        write_state(p, {"post_implementation": "pass"}, tier="STANDARD", domain="soc")
        rc, out, _ = hook(p)
        check("known non-dev domain: not judged", rc == 0 and out == "", f"rc={rc} {out}")
        write_state(p, {"post_implementation": "pass"}, tier="SOMETHING")
        rc, out, _ = hook(p)
        check("unknown tier is treated as blocking", rc == 2, f"rc={rc}")
        (p / "notes.json").write_text("{}")
        rc, out, _ = hook(p, name="notes.json")
        check("a write to another file is ignored", rc == 0 and out == "", out)
        write_state(p, {"post_implementation": "fail"})
        rc, out, _ = hook(p)
        check("a gate that is not set to a passing status is not judged", rc == 0, out)
        write_state(p, {"post_implementation": "pass"})
        rc, out, err = hook(p, via_launcher=True)
        check("launcher: the registered hook command refuses the same write", rc == 2 and "CODE GATE REFUSED" in err,
              f"rc={rc} {err}")
    reg = json.loads((ROOT / "hooks" / "hooks.json").read_text())
    cmds = [h["command"] for m in reg["hooks"]["PostToolUse"] if m["matcher"] == "Write|Edit" for h in m["hooks"]]
    check("hooks.json registers the launcher on Write|Edit", any("code-gate-runs.sh" in c for c in cmds), str(cmds))


def test_exec_hook():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        payload = Path(tmp) / "payload.json"
        payload.write_text('{"tool_name": "Write"}')
        deny = 'import json; print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", ' \
               '"permissionDecision": "deny", "permissionDecisionReason": "no"}}))'
        rc, out, _ = sh(sys.executable, str(RECORDER), "exec", "--project", str(p), "--name", "guard", "--hook",
                        "--stdin", str(payload), "--", sys.executable, "-c", deny)
        rec = json.loads((p / ".conductor" / "runs" / "guard.json").read_text())
        check("exec --hook: a deny is recorded as refused", rc == 1 and rec["verdict"] == "refused" and
              rec["hook_decision"] == "deny" and rec["exit_code"] == 0 and rec["kind"] == "hook", json.dumps(rec))
        rc, out, _ = sh(sys.executable, str(RECORDER), "exec", "--project", str(p), "--name", "guard", "--hook",
                        "--stdin", str(payload), "--", sys.executable, "-c", "pass")
        rec = json.loads((p / ".conductor" / "runs" / "guard.json").read_text())
        check("exec --hook: silence is recorded as passed", rc == 0 and rec["verdict"] == "passed", json.dumps(rec))
        rc, out, _ = sh(sys.executable, str(RECORDER), "exec", "--project", str(p), "--name", "diffcheck", "--",
                        sys.executable, "-c", "raise SystemExit(1)")
        check("exec: a command that exits 1 is recorded as refused", rc == 1 and "refused (exit 1)" in out, out)
    with tempfile.TemporaryDirectory() as tmp:
        p = Path(tmp)
        rc, out, err = sh(sys.executable, str(RECORDER), "exec", "--project", str(p), "--name", "x", "--", "true")
        check("outside a git repository a run is not recorded (exit 2)", rc == 2 and "git repository" in err, err)


if __name__ == "__main__":
    for fn in [test_gates_yaml, test_done_check_and_controls, test_failing_run_and_tampering, test_declared_checks,
               test_check_that_writes_files, test_hook_scope, test_exec_hook]:
        fn()
    print(f"\n{COUNT[0] - len(FAILURES)}/{COUNT[0]} passed")
    sys.exit(1 if FAILURES else 0)
