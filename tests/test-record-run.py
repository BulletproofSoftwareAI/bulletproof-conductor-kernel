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
import re
import shutil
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
    # another domain, so that these cases test the recorded checks alone; tests/test-design-gate.py has the design gate
    state = {"project_name": "fixture", "domain": "soc", "tier": tier, "current_phase": 3, "verification_status": vs,
             "initiated_at": "2026-12-21T00:00:00Z", **extra}
    state = {k: v for k, v in state.items() if v is not None}  # initiated_at=None: a state with no identity
    (p / "conductor-state.json").write_text(json.dumps(state))


def hook(p, via_launcher=False, name="conductor-state.json"):
    payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(p / name)}})
    cmd = ["bash", str(LAUNCHER)] if via_launcher else [sys.executable, str(RECORDER), "hook"]
    return sh(*cmd, stdin=payload)


def record(p, *extra):
    return sh(sys.executable, str(RECORDER), "record", "--project", str(p), *extra)


def gate(p, g="post_implementation"):
    return sh(sys.executable, str(RECORDER), "gate", "--project", str(p), "--gate", g)


def test_release_gate_output():
    """What the release gate writes is not code (a run recorded after a gate round is of the released code); any
    other file placed beside it is."""
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        record(p)
        run = p / ".conductor/rc/v1.0.0-rc.1"
        names = ["gate-result.json", "tests-python.log", "scans/semgrep.sarif", "compliance-report.md",
                 "artifacts/app-1.0.0-py3-none-any.whl", "app-v1.0.0-rc.1.src.tar"]
        files = [run / n for n in names] + [p / "compliance-evidence/attestations/v1.0.0-rc.1.intoto.jsonl"]
        for f in files:
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")
        check("release gate: its evidence leaves a recorded run current", gate(p)[0] == 0, gate(p))
        for n in ("junit/python.xml", "conductor-state.json"):
            f = run / n
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x")
            check(f"release gate: its {n} leaves a recorded run current", gate(p)[0] == 0, gate(p))
            f.unlink()
        for rel in (".conductor/rc/v1.0.0-rc.1/app.py", ".conductor/rc/v1.0.0-rc.1/artifacts/app.py",
                    ".conductor/rc/helpers/gate-result.json", ".conductor/rc/v1.0.0-rc.1/scans/semgrep.py",
                    ".conductor/rc/unversioned/scans/team-settings.json", ".conductor/rc/v1.0.0-rc.1/coverage-rules.json",
                    ".conductor/rc/v1.0.0-rc.1/build-steps.log",
                    ".conductor/rc/v1.0.0-rc.1/junit/x.py", ".conductor/rc/v1.0.0-rc.1/junit/sub/python.xml",
                    ".conductor/rc/helpers/conductor-state.json", ".conductor/rc/v1.0.0-rc.1/gate-result.json/app.py", "compliance-evidence/attestations/app.py",
                    "src/.conductor/rc/v1.0.0-rc.1/gate-result.json"):
            f = p / rel
            if f.parent.is_file():
                f.parent.unlink()
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("x = 1\n")
            rc, out, _ = gate(p)
            check(f"release gate: {rel} is code, and the old run is not current", rc == 1 and "other code" in out, out)
            f.unlink()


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
        told = re.search(r"no recorded run of `test` \(run `(python3 [^`]*)`", gate(p)[1])
        rc, out, _ = sh("bash", "-c", told[1], cwd=p) if told else (None, gate(p)[1], "")
        check("the command that refusal names runs in the project", rc == 0 and "RECORDED test: passed" in out, out)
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
        check("a run of another command than the declared one is refused", rc == 1 and "not a run of the declared check" in out, out)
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
        check("a dev build switched to a non-dev domain is still judged", rc == 2, f"rc={rc} {out}")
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


def test_review_round_1():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        write_state(p, {"post_implementation": "pass"}, domain="soc")
        rc, out, _ = hook(p)
        check("an opted-in build in a non-dev domain is judged too (gate-contract: applicability always)", rc == 2,
              f"rc={rc} {out}")
    with tempfile.TemporaryDirectory() as tmp:  # A, B, A: a refused status does not fall back to an older one
        p = project(tmp)
        record(p)
        write_state(p, {"post_implementation": "pass"})
        rc1, _, _ = hook(p)
        (p / "src" / "app.py").write_text("def add(a, b):\n    return a - b\n")
        write_state(p, {"post_implementation": "advisory_pass_with_findings"})
        rc2, _, _ = hook(p)
        write_state(p, {"post_implementation": "pass"})
        rc3, out, _ = hook(p)
        check("pass, then a refused status, then pass again on stale code is refused", (rc1, rc2, rc3) == (0, 2, 2),
              f"{(rc1, rc2, rc3)} {out}")
        record(p)
        rc4, _, _ = hook(p)
        check("control: after a fresh passing run the same write is accepted", rc4 == 0, f"rc={rc4}")
    with tempfile.TemporaryDirectory() as tmp:  # a record forged with the Write tool
        p = project(tmp, test_exit=1)
        record(p)
        runs = p / ".conductor" / "runs"
        rec = json.loads((runs / "test.json").read_text())
        rec.update(exit_code=0, verdict="passed")
        (runs / "test.json").write_text(json.dumps(rec))
        payload = json.dumps({"tool_name": "Edit", "tool_input": {"file_path": str(runs / "test.json")}})
        rc, out, err = sh(sys.executable, str(RECORDER), "hook", stdin=payload)
        check("the refusal of an edited run record names a command that runs", f"`{rr.SELF} record`" in err, err)
        check("a run record edited with a tool is refused and set aside", rc == 2 and "BOOKKEEPING REFUSED" in err
              and not (runs / "test.json").exists() and any(runs.glob("test.json.tampered-*")), f"rc={rc} {err}")
        write_state(p, {"post_implementation": "pass"})
        rc, out, _ = hook(p)
        check("and the gate it was meant to back is refused", rc == 2 and "no recorded run" in out, out)
        (runs / "gate-status.json").write_text(json.dumps({"conductor-state.json": {"post_implementation": "pass"}}))
        payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(runs / "gate-status.json")}})
        rc, _, _ = sh(sys.executable, str(RECORDER), "hook", stdin=payload)
        rc2, _, _ = hook(p)
        check("forged gate bookkeeping is set aside and the gate is judged", rc == 2 and rc2 == 2, f"{rc} {rc2}")
    with tempfile.TemporaryDirectory() as tmp:  # runs leave git status clean (post-state-write.sh's ratchet)
        p = project(tmp)
        record(p)
        write_state(p, {"post_implementation": "pass"})
        hook(p)
        git(p, "add", "conductor-state.json")
        git(p, "commit", "-q", "-m", "state")
        st = subprocess.run(["git", "-C", str(p), "status", "--porcelain"], capture_output=True, text=True).stdout
        check("recorded runs and gate bookkeeping leave git status clean", st == "", repr(st))
    with tempfile.TemporaryDirectory() as tmp:  # a write cannot relax the tier
        p = project(tmp)
        write_state(p, {})
        hook(p)
        write_state(p, {"post_implementation": "pass"}, tier="MINOR")
        rc, out, _ = hook(p)
        check("a blocking build rewritten as MINOR is still blocked", rc == 2, f"rc={rc} {out}")
    with tempfile.TemporaryDirectory() as tmp:  # the same content committed keeps the fingerprint
        p = project(tmp)
        (p / "src" / "app.py").write_text("def add(a, b):\n    return b + a\n")
        (p / "src" / "new.py").write_text("X = 1\n")
        before = rr.code_fingerprint(p)["fingerprint"]
        git(p, "add", "-A")
        git(p, "commit", "-q", "-m", "same content")
        check("the same content committed has the same fingerprint", rr.code_fingerprint(p)["fingerprint"] == before)
        os.chmod(p / "src" / "new.py", 0o700)
        check("an executable bit changes the fingerprint", rr.code_fingerprint(p)["fingerprint"] != before)
    with tempfile.TemporaryDirectory() as tmp:  # a timeout ends with a grandchild holding the pipes
        p = project(tmp)
        slow = [sys.executable, "-c", "import subprocess, sys; subprocess.Popen([sys.executable, '-c', "
                "'import time; time.sleep(60)']); import time; time.sleep(60)"]
        import time as _t
        t0 = _t.monotonic()
        rec = rr.run_and_record(p, ".conductor/runs", "slow", slow, 2)
        check("a timed-out check returns although its child holds the pipes", rec["timed_out"] is True and
              _t.monotonic() - t0 < 30, f"{_t.monotonic() - t0:.1f}s")
        rc, out, err = sh(sys.executable, str(RECORDER), "exec", "--project", str(p), "--name", "gate-status", "--",
                          "true")
        check("the name gate-status is reserved", rc == 2 and "reserved" in err, err)
    with tempfile.TemporaryDirectory() as tmp:  # the token budget keeps its own file in the same folder
        p = project(tmp)
        found = importlib.util.spec_from_file_location("token_budget", ROOT / "scripts" / "token-budget.py")
        budget = importlib.util.module_from_spec(found)
        found.loader.exec_module(budget)
        runs = p / ".conductor" / "runs"
        for name in ("token-cap-paused", "token-cap"):
            rec = rr.run_and_record(p, ".conductor/runs", name, ["echo", "evidence"], 60)
            before = [(runs / f"{name}.{end}").read_bytes() for end in ("json", "out")]
            budget.publish({}, str(p), {"at": None})
            budget.publish({}, str(p))
            check(f"a check named {name} keeps its evidence beside the token budget's file",
                  [(runs / f"{name}.{end}").read_bytes() for end in ("json", "out")] == before
                  and before[1] == b"evidence\n" and rec["verdict"] == "passed"
                  and json.loads((runs / budget.COPY).read_text()) == {"paused": False}, sorted(x.name for x in runs.iterdir()))
        name = budget.COPY.rsplit(".", 1)[0]
        rc, out, err = sh(sys.executable, str(RECORDER), "exec", "--project", str(p), "--name", name, "--", "true")
        check("no recorded check can have the name of the token budget's file", rc == 2 and "reserved" in err
              and json.loads((runs / budget.COPY).read_text()) == {"paused": False}, err)
    with tempfile.TemporaryDirectory() as tmp:  # a crash in the hook says so
        p = project(tmp)
        write_state(p, {"post_implementation": "pass"})
        (p / ".conductor" / "runs").mkdir()
        (p / ".conductor" / "runs" / "gate-status.json").mkdir()  # unreadable as a file, unwritable as one
        rc, out, _ = hook(p)
        check("the hook never fails silently", rc in (0, 2) and out.strip() != "", f"rc={rc} {out!r}")


def pre_hook(p, tool_input, tool="Write"):
    payload = json.dumps({"tool_name": tool, "tool_input": tool_input})
    return sh("bash", str(LAUNCHER), "--pre", stdin=payload)


def test_review_round_2():
    with tempfile.TemporaryDirectory() as tmp:  # PreToolUse: the write does not happen
        p = project(tmp)
        state = p / "conductor-state.json"
        before = state.read_text()
        new = json.dumps({"project_name": "fixture", "domain": "soc", "tier": "STANDARD",
                          "current_phase": 3, "verification_status": {"post_implementation": "pass"}})
        rc, out, _ = pre_hook(p, {"file_path": str(state), "content": new})
        denied = rc == 0 and json.loads(out or "{}").get("hookSpecificOutput", {}).get("permissionDecision") == "deny"
        check("PreToolUse: a Write setting an unbacked code gate is denied before it happens", denied and
              state.read_text() == before, out)
        rc, out, _ = pre_hook(p, {"file_path": str(state), "old_string": '"verification_status": {}',
                                  "new_string": '"verification_status": {"post_implementation": "pass"}'}, tool="Edit")
        check("PreToolUse: an Edit setting it is denied too", '"deny"' in out, out)
        record(p)
        rc, out, _ = pre_hook(p, {"file_path": str(state), "content": new})
        check("control: with a passing recorded run the Write is allowed", rc == 0 and out.strip() == "", out)
        rc, out, _ = pre_hook(p, {"file_path": str(p / ".conductor" / "runs" / "test.json"), "content": "{}"})
        check("PreToolUse: a Write to a run record is denied", '"deny"' in out and "BOOKKEEPING" in out, out)
        check("PreToolUse: and the command it names runs", f"`{rr.SELF} record`" in json.loads(out)["hookSpecificOutput"][
            "permissionDecisionReason"], out)
    reg = json.loads((ROOT / "hooks" / "hooks.json").read_text())
    pre_cmds = [h["command"] for m in reg["hooks"].get("PreToolUse", []) for h in m["hooks"]]
    check("hooks.json registers the launcher on PreToolUse with --pre",
          any(c.startswith('f="${CLAUDE_PLUGIN_ROOT}/hooks/scripts/code-gate-runs.sh";') and 'exec bash "$f" --pre;' in c for c in pre_cmds), str(pre_cmds))
    with tempfile.TemporaryDirectory() as tmp:  # exec cannot stand in for the declared check
        p = project(tmp)
        argv = json.loads((p / ".conductor" / "checks.json").read_text())["checks"]["test"]["argv"]
        sh(sys.executable, str(RECORDER), "exec", "--project", str(p), "--name", "test", "--timeout", "86400", "--",
           *argv)
        rc, out, _ = gate(p)
        check("a run recorded by exec does not back a gate", rc == 1 and "not a run of the declared check" in out, out)
        check("and the message names a command that runs", f"`{rr.SELF} record`" in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # a change during the run refuses, even when reverted
        changer = {"test": {"argv": [sys.executable, "-c", "open('src/app.py', 'a').write('# fixed\\n')"]}}
        p = project(tmp, extra_checks=changer)
        record(p)
        git(p, "checkout", "--", "src/app.py")
        rc, out, _ = gate(p)
        check("a run that changed the code is refused even after the change is reverted", rc == 1 and
              "changed the project while it ran" in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # a tracked script under .conductor/ is code
        helper = {"test": {"argv": [sys.executable, ".conductor/helper.py"]}}
        p = project(tmp, extra_checks=helper)
        (p / ".conductor" / "helper.py").write_text("print('ok')\n")
        git(p, "add", "-A")
        git(p, "commit", "-q", "-m", "helper")
        record(p)
        (p / ".conductor" / "helper.py").write_text("print('changed')\n")
        rc, out, _ = gate(p)
        check("editing a check script under .conductor/ invalidates its run", rc == 1 and "other code" in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # governance.conductor_tier, as post-state-write.sh reads it
        p = project(tmp)
        state = {"project_name": "fixture", "governance": {"conductor_tier": "MINOR"},
                 "verification_status": {"post_implementation": "pass"}}
        (p / "conductor-state.json").write_text(json.dumps(state))
        rc, out, _ = hook(p)
        check("governance.conductor_tier MINOR is advisory", rc == 0 and "advisory tier" in out, f"rc={rc} {out}")
    with tempfile.TemporaryDirectory() as tmp:  # another workflow's bookkeeping does not vouch
        p = project(tmp)
        record(p)
        write_state(p, {"post_implementation": "pass"}, initiated_at="2026-01-01T00:00:00Z")
        rc1, _, _ = hook(p)
        (p / "src" / "app.py").write_text("def add(a, b):\n    return 0\n")
        write_state(p, {"post_implementation": "pass"}, initiated_at="2026-02-02T00:00:00Z")
        rc2, out, _ = hook(p)
        check("a new workflow's first passing gate is judged, not taken from the last one", (rc1, rc2) == (0, 2),
              f"{(rc1, rc2)} {out}")
    with tempfile.TemporaryDirectory() as tmp:  # no bookkeeping in a project that has not opted in
        p = project(tmp)
        (p / ".conductor" / "checks.json").unlink()
        write_state(p, {"post_implementation": "pass"})
        hook(p)
        check("a project that has not opted in gets no .conductor/runs/", not (p / ".conductor" / "runs").exists())
        for tier in ("MINOR", "STANDARD"):
            for phase in (2, 3):
                write_state(p, {}, tier=tier, domain="dev", current_phase={"number": phase}, initiated_at="x")
                name = p / "conductor-state.json"
                write = {"tool_name": "Write", "tool_input": {"file_path": str(name), "content": name.read_text()}}
                asked = {"tool_name": "AskUserQuestion", "tool_input": {"questions": [
                    {"question": "q", "options": [{"label": "Drop 3:g:F-1"}]}]}, "tool_response": {"answers": {
                        "q": "Drop 3:g:F-1"}}}
                build = {"tool_name": "Agent", "tool_input": {"subagent_type": "conductor-dev:conductor-builder"}}
                for flag, payload in (("--pre", write), ("", write), ("--dispatch", build), ("--answer", asked)):
                    subprocess.run(["bash", str(LAUNCHER), *([flag] if flag else [])], capture_output=True, text=True,
                                   input=json.dumps({"cwd": str(p), **payload}))
                    check(f"nor from {flag or 'the hook after a write'} on {tier} in Phase {phase}",
                          not (p / ".conductor" / "runs").exists())
    with tempfile.TemporaryDirectory() as tmp:  # exit_code false is not 0
        p = project(tmp)
        record(p)
        rec_path = p / ".conductor" / "runs" / "test.json"
        rec = json.loads(rec_path.read_text())
        rec["exit_code"] = False
        rec_path.write_text(json.dumps(rec))
        rc, out, _ = gate(p)
        check("a record whose exit_code is false is refused", rc == 1, out)


def test_review_round_3():
    with tempfile.TemporaryDirectory() as tmp:  # a new workflow identity does not reset the tier pin
        p = project(tmp)
        write_state(p, {}, initiated_at="A")
        hook(p)
        write_state(p, {"post_implementation": "pass"}, tier="MINOR", initiated_at="B")
        rc, out, _ = hook(p)
        check("renaming the workflow in the same write does not relax the tier", rc == 2, f"rc={rc} {out}")
    with tempfile.TemporaryDirectory() as tmp:  # the pre pass stores no acceptance
        p = project(tmp)
        record(p)
        state = p / "conductor-state.json"
        new = json.dumps({"project_name": "fixture", "tier": "STANDARD", "current_phase": 3,
                          "verification_status": {"post_implementation": "pass"}})
        rc, out, _ = pre_hook(p, {"file_path": str(state), "content": new})  # allowed, but the write never lands
        (p / "src" / "app.py").write_text("def add(a, b):\n    return 0\n")
        state.write_text(new)
        rc, out, _ = hook(p)
        check("an allowed write that never landed does not vouch for a later one", rc == 2, f"rc={rc} {out}")
    with tempfile.TemporaryDirectory() as tmp:  # case-insensitive runs folder
        p = project(tmp)
        rc, out, _ = pre_hook(p, {"file_path": str(p / ".Conductor" / "RUNS" / "test.json"), "content": "{}"})
        check("a write to the runs folder in other letter case is denied", '"deny"' in out, out)
    reg = json.loads((ROOT / "hooks" / "hooks.json").read_text())
    multi = [h["command"] for m in reg["hooks"]["PostToolUse"] if m["matcher"] == "MultiEdit" for h in m["hooks"]]
    check("MultiEdit gets the PostToolUse pass", any("code-gate-runs.sh" in c for c in multi), str(multi))


def test_review_round_4():
    with tempfile.TemporaryDirectory() as tmp:  # no workflow identity: judged on every write
        p = project(tmp)
        record(p)
        write_state(p, {"post_implementation": "pass"}, initiated_at=None)
        rc1, _, _ = hook(p)
        (p / "src" / "app.py").write_text("def add(a, b):\n    return 0\n")
        rc2, out, _ = hook(p)
        check("a state with no workflow identity is judged on every write", (rc1, rc2) == (0, 2), f"{(rc1, rc2)}")
    with tempfile.TemporaryDirectory() as tmp:  # assume-unchanged hides a change from git status
        p = project(tmp)
        record(p)
        git(p, "update-index", "--assume-unchanged", "src/app.py")
        (p / "src" / "app.py").write_text("def add(a, b):\n    return 0\n")
        rc, out, _ = gate(p)
        check("a file marked assume-unchanged makes the gate refuse", rc == 1 and "assume-unchanged" in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # a symlinked runs folder backs no gate
        p = project(tmp)
        record(p)
        real = Path(tmp) / "elsewhere"
        os.replace(p / ".conductor" / "runs", real)
        os.symlink(real, p / ".conductor" / "runs")
        rc, out, _ = gate(p)
        check("a runs folder that is a symbolic link backs no gate", rc == 1 and "symbolic link" in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # a state file reached through a link
        p = project(tmp)
        os.symlink(p / "conductor-state.json", p / "active.json")
        rc, out, _ = pre_hook(p, {"file_path": str(p / "active.json"), "content": json.dumps(
            {"project_name": "fixture", "tier": "STANDARD", "initiated_at": "x",
             "verification_status": {"post_implementation": "pass"}})})
        check("a Write through a link to the state file is judged", '"deny"' in out, out)
        rc, out, _ = pre_hook(p, {"file_path": str(p / "conductor-state.json"), "old_string": "no such text",
                                  "new_string": "x"}, tool="Edit")
        check("an Edit whose result cannot be worked out is denied in an opted-in project", '"deny"' in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # core.fsmonitor is never run
        p = project(tmp)
        marker = Path(tmp) / "ran"
        hookscript = Path(tmp) / "fsmon.sh"
        hookscript.write_text(f"#!/bin/sh\ntouch {marker}\n")
        os.chmod(hookscript, 0o700)
        git(p, "config", "core.fsmonitor", str(hookscript))
        rr.code_fingerprint(p)
        check("fingerprinting never runs a configured core.fsmonitor", not marker.exists())


def test_review_round_5():
    with tempfile.TemporaryDirectory() as tmp:  # a byte-order mark does not make the state unjudged
        p = project(tmp)
        state = p / "conductor-state.json"
        new = "\ufeff" + json.dumps({"project_name": "fixture", "tier": "STANDARD", "initiated_at": "x",
                                     "verification_status": {"post_implementation": "pass"}})
        rc, out, _ = pre_hook(p, {"file_path": str(state), "content": new})
        check("a state with a byte-order mark is judged before the write", '"deny"' in out and "no recorded run" in out,
              out)
        state.write_text(new, encoding="utf-8")
        rc, out, _ = hook(p)
        check("and after it", rc == 2, f"rc={rc} {out}")
        rc, out, _ = pre_hook(p, {"file_path": str(state), "content": "{not json"})
        check("an opted-in state that cannot be parsed is refused", '"deny"' in out and "CANNOT READ" in out, out)


def test_review_round_6():
    with tempfile.TemporaryDirectory() as tmp:  # an older workflow identity's acceptance does not come back
        p = project(tmp)
        record(p)
        write_state(p, {"post_implementation": "pass"}, initiated_at="A")
        hook(p)
        write_state(p, {}, initiated_at="B")
        hook(p)
        (p / "src" / "app.py").write_text("def add(a, b):\n    return 0\n")
        write_state(p, {"post_implementation": "pass"}, initiated_at="A")
        rc, out, _ = hook(p)
        check("restoring an older workflow's passing state on changed code is refused", rc == 2, f"rc={rc} {out}")
    with tempfile.TemporaryDirectory() as tmp:  # a denied proposal does not pin a tier
        p = project(tmp)
        state = p / "conductor-state.json"
        write_state(p, {}, tier="MINOR")
        hook(p)
        new = json.dumps({"project_name": "fixture", "tier": "STANDARD", "initiated_at": "2026-12-21T00:00:00Z",
                          "verification_status": {"post_implementation": "pass"}})
        pre_hook(p, {"file_path": str(state), "content": new})
        write_state(p, {"post_implementation": "pass"}, tier="MINOR")
        rc, out, _ = hook(p)
        check("a denied STANDARD proposal does not pin the tier", rc == 0 and "advisory tier" in out, f"rc={rc} {out}")
    with tempfile.TemporaryDirectory() as tmp:  # a symlinked runs folder is never written through
        p = project(tmp)
        shared = Path(tmp) / "shared"
        shared.mkdir()
        os.symlink(shared, p / ".conductor" / "runs")
        rc, out, err = record(p)
        check("record refuses to write through a symlinked runs folder", rc == 2 and not any(shared.iterdir()), err)
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        (p / ".conductor" / "checks.json").write_text('{"format": "bulletproof.checks.v1", "checks": ' +
                                                      "[" * 100000 + "]" * 100000 + "}")
        write_state(p, {"post_implementation": "pass"})
        rc, out, _ = hook(p)
        check("a checks file too deep to parse refuses the gate", rc == 2 and "checks.json" in out, f"rc={rc} {out}")
        (p / ".conductor" / "checks.json").write_text('{"format": "bulletproof.checks.v1", "checks": {}}')
        rc, out, err = record(p)
        check("record with no declared checks exits 2", rc == 2 and "declares no checks" in err, err)


def test_review_round_7():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        new = json.dumps({"project_name": "fixture", "tier": "STANDARD", "initiated_at": "x",
                          "verification_status": {"post_implementation": "pass"}})
        rc, out, _ = pre_hook(p, {"file_path": str(p / "Conductor-State.json"), "content": new})
        check("a state file named in other letter case is judged", '"deny"' in out, out)
        newline = json.dumps({"project_name": "fixture", "tier": "STANDARD", "initiated_at": "x",
                              "verification_status": {"post_implementation": "pass\n"}})
        rc, out, _ = pre_hook(p, {"file_path": str(p / "conductor-state.json"), "content": newline})
        check("a status of 'pass' with a trailing newline is judged as pass", '"deny"' in out, out)
        fixture = p / "tests" / "fixtures" / "example" / ".conductor" / "runs" / "sample.json"
        rc, out, _ = pre_hook(p, {"file_path": str(fixture), "content": "{}"})
        check("a runs-like path in a test fixture that declares no checks is not denied", out.strip() == "", out)
    with tempfile.TemporaryDirectory() as tmp:  # a change to no identity clears an older acceptance too
        p = project(tmp)
        record(p)
        write_state(p, {"post_implementation": "pass"}, initiated_at="A")
        hook(p)
        write_state(p, {}, initiated_at=None)
        hook(p)
        (p / "src" / "app.py").write_text("def add(a, b):\n    return 0\n")
        write_state(p, {"post_implementation": "pass"}, initiated_at="A")
        rc, out, _ = hook(p)
        check("an older workflow's acceptance is cleared by a write with no identity", rc == 2, f"rc={rc} {out}")


def test_review_round_8():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        bad = json.dumps({"project_name": "fixture", "tier": "STANDARD", "initiated_at": "x",
                          "verification_status": {"post_implementation": "pa\u0000ss"}})
        rc, out, _ = pre_hook(p, {"file_path": str(p / "conductor-state.json"), "content": bad})
        check("a status with a NUL byte that the shell reads as pass is judged", '"deny"' in out, out)
        minor = json.dumps({"project_name": "fixture", "tier": "MINOR\n", "initiated_at": "x",
                            "verification_status": {"post_implementation": "pass"}})
        rc, out, _ = pre_hook(p, {"file_path": str(p / "conductor-state.json"), "content": minor})
        check("a tier of 'MINOR' with a trailing newline is advisory, as the shell reads it", '"deny"' not in out, out)
        (p / ".conductor" / "runs").mkdir(parents=True, exist_ok=True)
        (p / ".conductor" / "runs" / "test.json").write_text("[" * 100000 + "]" * 100000)
        rc, out, _ = gate(p, "post_implementation")
        check("a deeply nested run record is a refusal, not a crash", rc == 1, f"rc={rc} {out}")
    with tempfile.TemporaryDirectory() as tmp:  # not opted in yet, but a conductor project: the runs folder is guarded
        p = Path(tmp)
        subprocess.run(["git", "init", "-q", str(p)], check=True)
        (p / "conductor-state.json").write_text("{}")
        rc, out, _ = pre_hook(p, {"file_path": str(p / ".conductor" / "runs" / "gate-status.json"), "content": "{}"})
        check("gate bookkeeping written before opt-in in a conductor project is denied", '"deny"' in out, out)


def test_review_round_9():
    with tempfile.TemporaryDirectory() as tmp:  # a restored state file: pending on disk, pass in the old bookkeeping
        p = project(tmp)
        record(p)
        write_state(p, {"post_implementation": "pass"}, initiated_at="A")
        hook(p)
        write_state(p, {"post_implementation": "pending"}, initiated_at="A")  # as a restore leaves it, no hook
        (p / ".conductor" / "runs" / "test.json").unlink()
        new = json.dumps({"project_name": "fixture", "tier": "STANDARD", "initiated_at": "A",
                          "verification_status": {"post_implementation": "pass"}})
        rc, out, _ = pre_hook(p, {"file_path": str(p / "conductor-state.json"), "content": new})
        check("a gate pending on disk and pass in old bookkeeping is judged again", '"deny"' in out, out)
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        fals = json.dumps({"project_name": "fixture", "tier": False, "governance": {"conductor_tier": "MINOR"},
                           "initiated_at": "B", "verification_status": {"post_implementation": "pass"}})
        rc, out, _ = pre_hook(p, {"file_path": str(p / "conductor-state.json"), "content": fals})
        check("tier false falls back to governance.conductor_tier, as jq's // does", '"deny"' not in out, out)
    for zero in (0, 0.0):  # jq's // keeps 0: a non-string tier is MAJOR, never the governance fallback
        with tempfile.TemporaryDirectory() as tmp:
            p = project(tmp)
            z = json.dumps({"project_name": "fixture", "tier": zero, "governance": {"conductor_tier": "MINOR"},
                            "initiated_at": "C", "verification_status": {"post_implementation": "pass"}})
            rc, out, _ = pre_hook(p, {"file_path": str(p / "conductor-state.json"), "content": z})
            check(f"tier {zero!r} stays blocking (no MINOR fallback)", '"deny"' in out, out)


def as_git_lists(p):
    """The fingerprint computed from the commit alone, as a release gate computes it."""
    out = subprocess.run(["git", "-C", str(p), "ls-tree", "-r", "-z", "HEAD"], check=True, capture_output=True).stdout
    tree = {}
    for item in [e for e in out.decode("utf-8", "surrogateescape").split("\0") if e]:
        meta, _, path = item.partition("\t")
        if not rr._excluded(path):
            tree[path] = " ".join(meta.split(" ")[::2])
    text = "tree\n" + "\n".join(f"{k}\0{v}" for k, v in sorted(tree.items()))
    return "sha256:" + rr.hashlib.sha256(text.encode("utf-8", "surrogateescape")).hexdigest()


def fp(p):
    return rr.code_fingerprint(p)["fingerprint"]


def test_fingerprint_is_of_the_files():
    """The working copy's own bytes count, and nothing the repository's configuration names is started."""
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        marker = Path(tmp) / "ran"
        (p / ".gitattributes").write_text("*.py filter=f\n")
        (p / "src" / "gen.py").write_text("x = 1\nsafe() # GEN\n")
        git(p, "config", "filter.f.clean", f"touch '{marker}'; grep -v GEN || true")
        git(p, "add", "-A")
        git(p, "commit", "-q", "-m", "filtered")
        marker.unlink(missing_ok=True)
        record(p)
        check("files: control, the recorded run is current", gate(p)[0] == 0, gate(p))
        (p / "src" / "gen.py").write_text("x = 1\nboom() # GEN\n")
        rc, out, _ = gate(p)
        check("files: a same-size edit that git's view hides makes the run stale", rc == 1 and "other code" in out, out)
        check("files: record and gate start no command the repository configures", not marker.exists())
    with tempfile.TemporaryDirectory() as tmp:  # a submodule's own configuration is not used either
        lib = Path(tmp) / "lib"
        lib.mkdir()
        (lib / "b.py").write_text("y = 1\n")
        git(lib, "init", "-q")
        git(lib, "add", "-A")
        git(lib, "commit", "-q", "-m", "lib")
        p = project(tmp)
        git(p, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(lib), "vendor")
        git(p, "commit", "-q", "-m", "submodule")
        sub, marker = p / "vendor", Path(tmp) / "ran"
        info = Path(subprocess.run(["git", "-C", str(sub), "rev-parse", "--absolute-git-dir"], check=True,
                                   capture_output=True, text=True).stdout.strip()) / "info"
        info.mkdir(exist_ok=True)
        (info / "attributes").write_text("*.py filter=f\n")
        git(sub, "config", "filter.f.clean", f"touch '{marker}'; cat")
        git(sub, "config", "core.fsmonitor", f"touch '{marker}'; false")
        os.utime(sub / "b.py", (1, 1))
        check("submodule: a clean one counts by its commit", fp(p) == as_git_lists(p))
        check("submodule: no command of its configuration is started", not marker.exists())
        (sub / "b.py").write_text("y = 2\n")
        git(sub, "config", "--unset", "core.fsmonitor")
        git(sub, "config", "--unset", "filter.f.clean")
        git(sub, "commit", "-q", "-am", "newer")
        git(p, "config", "submodule.vendor.ignore", "all")
        check("submodule: another commit in it is seen, whatever git is told to ignore", fp(p) != as_git_lists(p))
        clone = Path(tmp) / "clone"
        git(tmp, "clone", "-q", str(p), str(clone))
        check("submodule: one that is not checked out counts as the commit names it", fp(clone) == as_git_lists(clone))


def test_fingerprint_of_a_clean_checkout():
    """For a clean checkout it is the one computed from the commit: a release gate compares the two."""
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        (p / "run.sh").write_text("#!/bin/sh\n")
        os.chmod(p / "run.sh", 0o700)
        (p / "with space \u00e9.txt").write_text("x\n")
        (p / "empty").write_text("")
        (p / "bin.dat").write_bytes(b"a\r\n\0b\r\n")
        os.symlink("src/app.py", p / "app-link")
        git(p, "add", "-A")
        git(p, "commit", "-q", "-m", "kinds of files")
        check("clean checkout: mode, link, name, binary and empty file as in the commit", fp(p) == as_git_lists(p))
        (p / "new.py").write_text("n = 1\n")
        (p / "src" / "app.py").unlink()
        before = fp(p)
        check("clean checkout: control, an uncommitted change differs from the commit", before != as_git_lists(p))
        git(p, "add", "-A")
        check("staging changes nothing", fp(p) == before)
        git(p, "commit", "-q", "-m", "change")
        check("committing the same content changes nothing", fp(p) == before == as_git_lists(p))
        (p / "sub").mkdir()
        (p / "sub" / "x.py").write_text("x = 1\n")
        git(p, "add", "-A")
        git(p, "commit", "-q", "-m", "sub")
        inner = fp(p / "sub")
        (p / "new.py").write_text("n = 2\n")
        check("a project in a subfolder counts its own folder", fp(p / "sub") == inner)
        (p / "sub" / "x.py").write_text("x = 2\n")
        check("control: a change in that folder is seen", fp(p / "sub") != inner)
        (p / ".gitignore").write_text("*.log\n")
        before = fp(p)
        (p / "a.log").write_text("x")
        check("an ignored file does not count", fp(p) == before)
    with tempfile.TemporaryDirectory() as tmp:  # line endings git itself writes on checkout
        p = project(tmp)
        (p / ".gitattributes").write_text("*.bat text eol=crlf\n*.sh text\n")
        (p / "a.bat").write_bytes(b"echo a\r\necho b\r\n")
        (p / "t.sh").write_bytes(b"#!/bin/sh\necho\n")
        before = fp(p)
        git(p, "add", "-A")
        git(p, "commit", "-q", "-m", "endings")
        check("line endings: a file git checks out with CRLF counts as in the commit",
              fp(p) == before == as_git_lists(p))
        (p / "a.bat").write_bytes(b"echo a\r\necho c\r\n")
        check("line endings: control, a same-size edit in it is seen", fp(p) != before)
        (p / "a.bat").write_bytes(b"echo a\r\necho b\r\n")
        (p / "t.sh").write_bytes(b"#!/bin/sh\r\necho\r\n")
        git(p, "add", "-A")
        check("line endings: a CRLF git would not write is seen", fp(p) != before)
    with tempfile.TemporaryDirectory() as tmp:  # Git LFS: the commit holds a pointer, the working copy the file
        p = project(tmp)
        raw = b"large file\n"
        pointer = (f"version https://git-lfs.github.com/spec/v1\noid sha256:{rr.hashlib.sha256(raw).hexdigest()}\n"
                   f"size {len(raw)}\n").encode()
        (p / "a.big").write_bytes(pointer)
        for key, value in [("process", ""), ("clean", "cat"), ("required", "false")]:  # git-lfs may not be installed
            git(p, "config", f"filter.lfs.{key}", value)
        git(p, "add", "a.big")
        (p / ".gitattributes").write_text("*.big filter=lfs diff=lfs merge=lfs -text\n")
        git(p, "add", ".gitattributes")
        git(p, "commit", "-q", "-m", "lfs")
        check("LFS: a file still in pointer form counts as in the commit", fp(p) == as_git_lists(p))
        (p / "a.big").write_bytes(raw)
        check("LFS: the file its pointer names counts as in the commit", fp(p) == as_git_lists(p))
        (p / "a.big").write_bytes(b"large FILE\n")
        check("LFS: control, another content is seen", fp(p) != as_git_lists(p))
        (p / "a.big").write_bytes(pointer.replace(b"size 11", b"size 12"))
        before = fp(p)
        git(p, "commit", "-q", "-am", "another pointer")
        check("LFS: a changed pointer counts the same before and after its commit", before == fp(p) == as_git_lists(p))


def test_links_out_of_the_repository():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        shared = Path(tmp) / "shared.json"
        shared.write_text("1")
        record(p)
        check("outside link: control without one", gate(p)[0] == 0, gate(p))
        for name, target in [("a file", str(shared)), ("a relative path", "../shared.json"), ("a folder", ".."),
                             ("a target that does not exist", "../nothing"), ("a link on the way", "hop")]:
            if target == "hop":
                os.symlink("../shared.json", p / "hop")
            os.symlink(target, p / "fix")
            rc, out, _ = gate(p)
            check(f"outside link: to {name} refuses the gate", rc == 1 and "outside the repository" in out, out)
            rc, _, err = record(p)
            check(f"outside link: to {name} is not recorded", rc == 2 and "outside the repository" in err, err)
            (p / "fix").unlink()
            (p / "hop").unlink(missing_ok=True)
        os.symlink("src/app.py", p / "in")
        os.symlink("/dev/null", p / "null")
        os.symlink(str((p / "src").resolve()), p / "abs")
        record(p)
        check("outside link: links inside the repository and to /dev/null are fine", gate(p)[0] == 0, gate(p))
        for n in ("in", "null", "abs"):
            (p / n).unlink()
        (p / ".gitignore").write_text("venv\n")
        os.symlink("..", p / "venv")
        record(p)
        check("outside link: an ignored link is not code", gate(p)[0] == 0, gate(p))
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        (Path(tmp) / "libs").mkdir()
        os.symlink("../libs", p / "node_modules")
        git(p, "add", "node_modules")
        git(p, "commit", "-q", "-m", "link")
        rc, _, err = record(p)
        check("outside link: the refusal says how to write the ignore line", "without a slash at its end" in err, err)
        (p / ".gitignore").write_text("node_modules\n")
        git(p, "rm", "-q", "--cached", "node_modules")
        rc, _, err = record(p)
        check("outside link: ignored and out of the index, it is accepted before the commit", rc == 0, err)


def test_linked_state_file_is_judged_in_both_folders():
    ok = {"argv": [sys.executable, "-c", "print('ok')"]}

    def state(vs):
        return json.dumps({"project_name": "f", "domain": "soc", "tier": "STANDARD", "current_phase": {"number": 4},
                           "initiated_at": "2026-12-21T00:00:00Z", "verification_status": vs})
    for link_name in ("conductor-state.json", "active.json"):
        with tempfile.TemporaryDirectory() as tmp:
            app = project(tmp)
            shared = Path(tmp) / "shared"
            shared.mkdir()
            (shared / "workflow-state.json").write_text(state({"pre_release": "pending"}))
            (app / "conductor-state.json").unlink()
            os.symlink("../shared/workflow-state.json", app / link_name)
            ti = {"file_path": str(app / link_name), "content": state({"pre_release": "pass"})}
            rc, out, _ = pre_hook(app, ti)
            check(f"linked state ({link_name}): refused while the link's own project has no run",
                  '"deny"' in out and "no recorded run of `test`" in out, out)
            edit = {"file_path": str(app / link_name), "old_string": '"pending"', "new_string": '"pass"'}
            rc, out, _ = pre_hook(app, edit, tool="Edit")
            check(f"linked state ({link_name}): an Edit too", '"deny"' in out, out)
            (shared / "workflow-state.json").write_text(state({"pre_release": "pass"}))
            rc, out, _ = hook(app, name=link_name)
            check(f"linked state ({link_name}): the check after the write blocks", rc == 2 and '"block"' in out, out)
            (shared / "workflow-state.json").write_text(state({"pre_release": "pending"}))
            git(app, "rm", "-q", "--cached", "conductor-state.json")
            (app / ".gitignore").write_text(link_name + "\n")
            record(app)
            rc, out, _ = pre_hook(app, ti)
            check(f"linked state ({link_name}): allowed once that project's run backs it", '"deny"' not in out, out)
            (shared / ".conductor").mkdir()
            (shared / ".conductor" / "checks.json").write_text(json.dumps(
                {"format": "bulletproof.checks.v1", "checks": {"test": ok}}))
            rc, out, _ = pre_hook(app, ti)
            check(f"linked state ({link_name}): the folder it points to is still judged", '"deny"' in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # a folder that does not use the recorder adds nothing
        p = project(tmp)
        record(p)
        other = Path(tmp) / "other"
        other.mkdir()
        os.symlink(p / "conductor-state.json", other / "conductor-state.json")
        rc, out, _ = pre_hook(p, {"file_path": str(other / "conductor-state.json"),
                                  "content": state({"post_implementation": "pass"})})
        check("linked state: a link from a folder without declared checks is judged once", out == "", out)
        check("linked state: nothing is written there", not (other / ".conductor").exists())


SLOW = """
import importlib.util, signal, sys, time
spec = importlib.util.spec_from_file_location("rr", sys.argv[1])
rr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rr)
alarm = signal.alarm
signal.alarm = lambda seconds: alarm(1)
real = rr.code_fingerprint
rr.code_fingerprint = lambda project: time.sleep(20) if str(project).endswith(sys.argv[2]) else real(project)
sys.exit(rr.main(sys.argv[3:]))
"""


def slow_hook(slow, path, content=None, *flags):
    """The hook with a limit of 1 s, on a project whose files take longer than that to read."""
    ti = {"file_path": str(path), **({} if content is None else {"content": content})}
    return sh(sys.executable, "-c", SLOW, str(RECORDER), slow, "hook", *flags,
              stdin=json.dumps({"tool_name": "Write", "tool_input": ti}))


def test_a_project_too_large_for_the_time_limit():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        path = p / "conductor-state.json"
        pending = path.read_text()
        write_state(p, {"post_implementation": "pass"})
        passed = path.read_text()
        path.write_text(pending)
        record(p)
        rc, out, _ = slow_hook("proj", path, passed, "--pre")
        check("time limit: a gate is refused, and the message says why and what to do", '"deny"' in out
              and "25 s" in out and "too large" in out and "RECORDED-RUNS.md" in out, out)
        path.write_text(passed)
        rc, out, _ = slow_hook("proj", path)
        check("time limit: the check after the write blocks", rc == 2 and '"block"' in out, out)
        rc, out, _ = hook(p)
        check("time limit: control, in time the run backs the gate", rc == 0 and out == "", out)
        (p / "src" / "app.py").write_text("changed = 1\n")
        path.write_text(pending)  # set back without this hook, so the gate still counts as judged
        rc, out, _ = slow_hook("proj", path, passed, "--pre")
        check("time limit: a gate that was judged once and set back is refused too", '"deny"' in out, out)
        rc, out, _ = slow_hook("proj", path, pending, "--pre")
        check("time limit: a write that sets no gate reads no files", out == "", out)
    with tempfile.TemporaryDirectory() as tmp:  # a run the design gate is for as well, with the gate set back on disk
        p = project(tmp)
        path = p / "conductor-state.json"
        write_state(p, {"post_implementation": "pass"}, domain="software", current_phase={"number": 4})
        passed = path.read_text()
        record(p)
        hook(p)
        status = p / ".conductor" / "runs" / "gate-status.json"
        seen = json.loads(status.read_text())
        next(v for k, v in seen.items() if "#" in k)["post_implementation"] = "pass"
        status.write_text(json.dumps(seen))
        path.write_text(passed.replace('"pass"', '"pending"'))
        rc, out, _ = slow_hook("proj", path, passed, "--pre")
        check("time limit: a gate set back in a run the design gate is for is refused", '"deny"' in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # accepted before; then the run becomes one the design gate is for
        p = project(tmp)
        path = p / "conductor-state.json"
        write_state(p, {"post_implementation": "pass"}, current_phase={"number": 4})
        record(p)
        check("time limit: control, the gate is accepted at first", hook(p)[:2] == (0, ""), hook(p))
        path.write_text(path.read_text().replace('"soc"', '"software"'))
        rc, out, _ = slow_hook("proj", path)
        check("time limit: a gate judged again because the run changed its kind blocks", rc == 2 and '"block"' in out, out)
        rc, out, _ = hook(p)
        check("time limit: and it is still judged on the next write", rc == 2 and '"block"' in out, out)
    for slow in ("shared", "proj"):
        with tempfile.TemporaryDirectory() as tmp:  # a linked state: judged in two folders within one limit
            p = project(tmp)
            shared = Path(tmp) / "shared"
            (shared / ".conductor").mkdir(parents=True)
            (shared / ".conductor" / "checks.json").write_text((p / ".conductor" / "checks.json").read_text())
            state = p / "conductor-state.json"
            write_state(p, {"post_implementation": "pass"})
            passed = state.read_text()
            write_state(p, {})
            os.replace(state, shared / "conductor-state.json")
            os.symlink("../shared/conductor-state.json", state)
            git(p, "rm", "-q", "--cached", "conductor-state.json")
            (p / ".gitignore").write_text("conductor-state.json\n")
            git(shared, "init", "-q")
            git(shared, "add", ".conductor/checks.json")
            git(shared, "commit", "-q", "-m", "base")
            record(p)
            record(shared)
            rc, out, _ = pre_hook(p, {"file_path": str(state), "content": passed})
            check(f"time limit: control, both runs back the linked state ({slow})", '"deny"' not in out, out)
            rc, out, _ = slow_hook(slow, state, passed, "--pre")
            check(f"time limit: a linked state is refused when `{slow}` takes too long", '"deny"' in out, out)
            state.write_text(passed)  # STANDARD is pinned in the link's project only; the state then turns TRIVIAL
            hook(p)
            (shared / ".conductor" / "runs" / "gate-status.json").unlink()
            trivial = passed.replace("STANDARD", "TRIVIAL")
            state.write_text(trivial.replace('"pass"', '"pending"'))
            (p / "src" / "app.py").write_text("changed = 1\n")
            rc, out, _ = slow_hook(slow, state, trivial, "--pre")
            check(f"time limit: also when only the link's project is blocking ({slow})", '"deny"' in out, out)


def test_conversions_are_the_ones_git_makes():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        (p / "l.py").symlink_to("src/app.py")
        git(p, "add", "l.py")
        git(p, "commit", "-q", "-m", "link")
        record(p)
        (p / "l.py").unlink()
        (p / "l.py").write_text("src/app.py")
        check("a link replaced by a file with its target's name is another code", gate(p)[0] == 1, gate(p))
        git(p, "config", "core.symlinks", "false")
        check("core.symlinks=false: such a file is the link git wrote", gate(p)[0] == 0, gate(p))
    lf, crlf = b"a\nb\n", b"a\r\nb\r\n"
    # (name, .gitattributes, config, whether git writes the file with CRLF)
    for name, attr, conf, converts in [
            ("core.autocrlf=true", "", {"core.autocrlf": "true"}, True),
            ("core.autocrlf=input", "", {"core.autocrlf": "input", "core.eol": "crlf"}, False),
            ("core.eol=crlf without an attribute", "", {"core.eol": "crlf"}, False),
            ("core.eol=crlf with text", "*.txt text", {"core.eol": "crlf"}, True),
            ("core.eol=crlf with text=auto", "*.txt text=auto", {"core.eol": "crlf"}, True),
            ("core.eol=crlf with text=input", "*.txt text=input", {"core.eol": "crlf"}, False),
            ("core.autocrlf=true with -text", "*.txt -text", {"core.autocrlf": "true"}, False),
            ("core.autocrlf=true with -crlf", "*.txt -crlf", {"core.autocrlf": "true"}, False),
            ("core.eol=crlf with crlf", "*.txt crlf", {"core.eol": "crlf"}, True),
            ("core.autocrlf=true with crlf=input", "*.txt crlf=input", {"core.autocrlf": "true"}, False),
            ("eol=crlf", "*.txt eol=crlf", {}, True),
            ("text=input with eol=crlf", "*.txt text=input eol=crlf", {}, True),
            ("core.autocrlf=true with an unknown text value and -crlf", "*.txt text=foo -crlf",
             {"core.autocrlf": "true"}, False),
            ("core.autocrlf=true with eol=lf", "*.txt eol=lf", {"core.autocrlf": "true"}, False)]:
        with tempfile.TemporaryDirectory() as tmp:
            p = project(tmp)
            (p / "a.txt").write_bytes(lf)
            (p / ".gitattributes").write_text(attr + "\n")
            git(p, "add", "a.txt", ".gitattributes")
            git(p, "commit", "-q", "-m", "text")
            for key, value in conf.items():
                git(p, "config", key, value)
            (p / "a.txt").unlink()
            git(p, "checkout", "--", "a.txt")
            check(f"line endings, {name}: git writes {'CRLF' if converts else 'LF'} (the case is what it says)",
                  (p / "a.txt").read_bytes() == (crlf if converts else lf), (p / "a.txt").read_bytes())
            check(f"line endings, {name}: a clean checkout counts as in the commit", fp(p) == as_git_lists(p))
            if not converts:
                (p / "a.txt").write_bytes(crlf)
                check(f"line endings, {name}: a change to CRLF is seen", fp(p) != as_git_lists(p))


    for name, content in [("a lone CR", b"a\nb\rc\nd\n"), ("unprintable bytes", b"a\n\x01\x02\x03\nb\n"),
                          ("a NUL byte", b"a\n\0b\n")]:
        with tempfile.TemporaryDirectory() as tmp:
            p = project(tmp)
            git(p, "config", "core.autocrlf", "true")
            git(p, "config", "core.safecrlf", "false")
            (p / "a.x").write_bytes(content)
            git(p, "add", "a.x")
            git(p, "commit", "-q", "-m", "binary for git")
            (p / "a.x").unlink()
            git(p, "checkout", "--", "a.x")
            check(f"line endings, {name}: git does not convert the file (the case is what it says)",
                  (p / "a.x").read_bytes() == content, (p / "a.x").read_bytes())
            (p / "a.x").write_bytes(content.replace(b"\n", b"\r\n"))
            check(f"line endings, {name}: a change to CRLF is seen", fp(p) != as_git_lists(p))


def test_what_git_has_staged_and_fetches():
    with tempfile.TemporaryDirectory() as tmp:  # a submodule that is not checked out, moved on in the index
        p = project(tmp)
        git(p, "update-index", "--add", "--cacheinfo", f"160000,{'1' * 40},v")
        git(p, "commit", "-q", "-m", "submodule")
        (p / "v").mkdir(exist_ok=True)
        before = fp(p)
        git(p, "update-index", "--cacheinfo", f"160000,{'2' * 40},v")
        check("submodule: a new commit staged for one that is not checked out is seen", fp(p) != before)
        git(p, "commit", "-q", "-m", "moved")
        check("submodule: and counts as in the commit", fp(p) == as_git_lists(p))
        (p / "v" / ".DS_Store").write_bytes(b"\0")
        check("submodule: a .DS_Store in one that is not checked out changes nothing", fp(p) == as_git_lists(p))
        (p / "v" / ".DS_Store").unlink()
        (p / "v" / ".DS_Store").mkdir()
        (p / "v" / ".DS_Store" / "code.py").write_text("x = 1\n")
        try:
            said = fp(p)
        except rr.RunError as exc:
            said = str(exc)
        check("submodule: a folder named .DS_Store is no such file", "no commit" in said, said)
        for made in ("files without a .git", "a .git that is no repository"):
            if made.startswith("a "):
                (p / "v" / ".git").mkdir()
            (p / "v" / "code.py").write_text("x = 1\n")
            try:
                said = fp(p)
            except rr.RunError as exc:
                said = str(exc)
            check(f"submodule: {made}: refused by name, an edit there would not be seen",
                  "v " in said and "no commit" in said, said)
        shutil.rmtree(p / "v")
        (p / "v").mkdir()
        git(p, "rm", "-q", "--cached", "v")
        before = fp(p)
        git(p, "commit", "-q", "-m", "gone")
        check("submodule: a removal that is staged counts as in its commit", before == fp(p) == as_git_lists(p))
    with tempfile.TemporaryDirectory() as tmp:  # a partial clone in which git would fetch what is missing
        p = project(tmp)
        marker = Path(tmp) / "started"
        blob = subprocess.run(["git", "-C", str(p), "rev-parse", "HEAD:src/app.py"], capture_output=True,
                              text=True).stdout.strip()
        tree = subprocess.run(["git", "-C", str(p), "rev-parse", "HEAD:src"], capture_output=True,
                              text=True).stdout.strip()
        for key, value in [("core.repositoryformatversion", "1"), ("extensions.partialClone", "origin"),
                           ("remote.origin.url", "ssh://host.invalid/x"), ("remote.origin.promisor", "true"),
                           ("core.sshCommand", f"touch '{marker}'; false")]:
            git(p, "config", key, value)
        for oid in (blob, tree):
            (p / ".git" / "objects" / oid[:2] / oid[2:]).unlink()
        try:
            fp(p)
        except rr.RunError:
            pass
        check("partial clone: reading the code fetches nothing and starts no command", not marker.exists())


def test_a_state_reached_through_links():
    def linked(tmp, link="conductor-state.json"):
        """app (declares a check, has no run) and shared, which holds the state and declares nothing."""
        app, shared = project(tmp), Path(tmp) / "shared"
        shared.mkdir()
        write_state(app, {"pre_release": "pass"}, current_phase={"number": 4})
        passed = (app / "conductor-state.json").read_text()
        (shared / "conductor-state.json").write_text(passed.replace('"pass"', '"pending"'))
        return app, shared, passed
    with tempfile.TemporaryDirectory() as tmp:  # x/state -> app/state -> shared/state
        app, shared, passed = linked(tmp)
        (app / "conductor-state.json").unlink()
        os.symlink("../shared/conductor-state.json", app / "conductor-state.json")
        far = Path(tmp) / "x"
        far.mkdir()
        os.symlink("../proj/conductor-state.json", far / "conductor-state.json")
        rc, out, _ = pre_hook(app, {"file_path": str(far / "conductor-state.json"), "content": passed})
        check("linked state: a folder in the middle of a chain of links is judged too", '"deny"' in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # two links in the folder, STANDARD is pinned under the second name
        app, shared, passed = linked(tmp)
        os.replace(app / "conductor-state.json", app / "first.json")
        os.symlink("../shared/conductor-state.json", app / "conductor-state.json")
        os.symlink("conductor-state.json", app / "active.json")
        hook(app)
        minor = passed.replace("STANDARD", "MINOR")
        (shared / "conductor-state.json").write_text(minor.replace('"pass"', '"pending"'))
        for name in ("conductor-state.json", "active.json"):
            rc, out, _ = pre_hook(app, {"file_path": str(app / name), "content": minor})
            check(f"linked state: the pinned tier holds through {name}", '"deny"' in out, out)
    for first in ("conductor-state.json", "active.json"):  # x/first -> app/state -> shared/data.json
        with tempfile.TemporaryDirectory() as tmp:
            app, shared, passed = linked(tmp)
            os.replace(shared / "conductor-state.json", shared / "data.json")
            (app / "conductor-state.json").unlink()
            os.symlink("../shared/data.json", app / "conductor-state.json")
            far = Path(tmp) / "x"
            far.mkdir()
            os.symlink("../proj/conductor-state.json", far / first)
            rc, out, _ = pre_hook(app, {"file_path": str(far / first), "content": passed})
            check(f"linked state: {first} to a state to a file of another name is judged", '"deny"' in out, out)
    with tempfile.TemporaryDirectory() as tmp:  # beside the project's own state
        app, shared, passed = linked(tmp)
        record(app)
        (app / ".gitignore").write_text("active.json\nconductor-state.json\n")
        git(app, "rm", "-q", "--cached", "conductor-state.json")
        record(app)
        check("linked state: control, the project's own gate is accepted", hook(app)[:2] == (0, ""), hook(app))
        status = app / ".conductor" / "runs" / "gate-status.json"
        own = {k: v for k, v in json.loads(status.read_text()).items() if "conductor-state.json" in k}
        os.symlink("../shared/conductor-state.json", app / "active.json")
        (shared / "conductor-state.json").write_text(passed.replace('"pass"', '"pending"').replace("STANDARD", "MINOR"))
        hook(app, name="active.json")
        now = {k: v for k, v in json.loads(status.read_text()).items() if "conductor-state.json" in k}
        check("linked state: it leaves the record of the project's own state alone", own == now, (own, now))
    with tempfile.TemporaryDirectory() as tmp:  # a path that passes a folder link and turns back
        app, shared, passed = linked(tmp)
        (shared / "sub").mkdir()
        os.symlink("../shared/sub", app / "lnk")
        rc, out, _ = pre_hook(app, {"file_path": f"{app}/lnk/../conductor-state.json", "content": passed})
        check("linked state: `..` after a folder link names the folder the system finds", '"deny"' not in out, out)


def test_a_record_that_cannot_be_set_aside():
    with tempfile.TemporaryDirectory() as tmp:
        p = project(tmp)
        record(p)
        runs = p / ".conductor" / "runs"
        rc, out, _ = hook(p, name=".conductor/runs/test.json")
        check("tampered record: moved, and the message says so", rc == 2 and "was moved to" in out and
              not (runs / "test.json").exists(), out)
        record(p)
        os.chmod(runs, 0o500)
        try:
            rc, out, _ = hook(p, name=".conductor/runs/test.json")
        finally:
            os.chmod(runs, 0o700)
        if (runs / "test.json").exists():  # not when the tests run as root
            check("tampered record: when it cannot be moved, the message says so", rc == 2 and "was moved" not in out
                  and "could not be moved" in out, out)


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
    for fn in [test_gates_yaml, test_release_gate_output, test_done_check_and_controls, test_failing_run_and_tampering, test_declared_checks,
               test_check_that_writes_files, test_hook_scope, test_review_round_1, test_review_round_2, test_review_round_3, test_review_round_4, test_review_round_5, test_review_round_6, test_review_round_7, test_review_round_8, test_review_round_9,
               test_fingerprint_is_of_the_files, test_fingerprint_of_a_clean_checkout, test_links_out_of_the_repository,
               test_linked_state_file_is_judged_in_both_folders, test_a_project_too_large_for_the_time_limit,
               test_conversions_are_the_ones_git_makes, test_what_git_has_staged_and_fetches,
               test_a_state_reached_through_links, test_a_record_that_cannot_be_set_aside, test_exec_hook]:
        fn()
    print(f"\n{COUNT[0] - len(FAILURES)}/{COUNT[0]} passed")
    sys.exit(1 if FAILURES else 0)
