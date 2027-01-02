#!/usr/bin/env python3
"""Tests for the design gate (docs/DESIGN-GATE.md): the design's rules are tests that are recorded failing
before Phase 3 code starts and passing before it ends, a builder's plan is accepted before the builder
writes code, and a closed review finding names its test or the reason it was dropped.

Every case builds a throwaway git project and runs the shipped hook launchers or the recorder as a process.
Each refusal has an allowed twin (the negative control). test_end_to_end walks a small project from nothing
to pre_release through every kernel hook on a state write and counts the refusals: none.

Run: python3 tests/test-design-gate.py
"""

import fcntl
import hashlib
import importlib.util
import itertools
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RECORDER = ROOT / "scripts" / "record-run.py"
LAUNCHER = ROOT / "hooks" / "scripts" / "code-gate-runs.sh"
STATE_HOOK = ROOT / "hooks" / "scripts" / "post-state-write.sh"
BUILDER = "conductor-dev:conductor-builder"
OLDER = "design tests: not applied, run started before this version"
FAILURES, COUNT = [], [0]

TESTS = '''import sys
sys.path.insert(0, "src")
sys.dont_write_bytecode = True

def test_refuses_empty():
    import app
    assert app.clean("") is None

def test_no_email_in_log():
    import app
    assert "@" not in app.log_line("a@example.invalid")

def test_adds():
    import app
    assert app.add(1, 2) == 3

def test_old():
    pass

def test_finding():
    import app
    assert app.LIMIT == 5

if __name__ == "__main__":
    globals()[sys.argv[1]]()
'''
CODE = '''def clean(x): return x or None
def log_line(x): return "user"
def add(a, b): return a + b
'''
PLAN = """# Readback: add
## Understanding
Add two numbers.
## Files
src/app.py
## Approach
One function.
## Assumptions
none
## Questions
None.
"""
# Writes the JUnit report named by its first argument: every result comes from RESULTS in the environment.
JUNIT = '''import json, os, sys
open("starts", "a").write("x")
cases = json.loads(os.environ["RESULTS"])
body = "".join('<testcase classname="%s" name="%s">%s</testcase>' % (c, n, "" if r == "passed" else "<%s/>" % r)
               for c, n, r in cases)
open(sys.argv[1], "w").write(os.environ.get("HEAD_XML", "") + "<testsuites><testsuite>%s</testsuite></testsuites>" % body)
sys.exit(any(r != "passed" for _, _, r in cases))
'''


def check(name, cond, detail=""):
    COUNT[0] += 1
    print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  {str(detail)[:600]}"))
    if not cond:
        FAILURES.append(name)


def sh(*args, stdin=None, cwd=None, **env):
    p = subprocess.run([str(a) for a in args], input=stdin, capture_output=True, text=True, timeout=120, cwd=cwd,
                       env={**os.environ, **env})
    return p.returncode, p.stdout, p.stderr


def git(repo, *args):
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True)


def rule(rid, kind, test, **extra):
    return {"id": rid, "kind": kind, "rule": f"rule {rid}", "file": "tests/check.py", "test": test, **extra}


RULES = [rule("SEC-1", "security", "test_refuses_empty", requirements=["REQ-1"]),
         rule("PRIV-1", "privacy", "test_no_email_in_log", requirements=["REQ-1"], legal_refs=["law:Art.17.1"]),
         rule("AC-1", "acceptance", "test_adds")]


def state(phase=2, tier="STANDARD", vs=None, **extra):
    return {"tier": tier, "domain": "dev", "current_phase": {"number": phase}, "verification_status": vs or {},
            "initiated_at": "2026-12-22T00:00:00Z", **extra}


# The review round that found 3:security_impl:F-1, which a rule then names
F1_ROUND = {"gates": {"3:security_impl": {"rounds_used": 2, "status": "passed", "findings": [
    {"id": "F-1", "severity": "HIGH", "resolved": True}]}}}


def put(p, rel, value):
    path = p / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value))


def get(p, rel):
    path = p / rel
    return json.loads(path.read_text()) if path.is_file() else {"format": "", "run": "", "rules": {}, "requirements": []}


def project(tmp, st=None, design=True, checks=True, **over):
    p = Path(tmp) / "proj"
    put(p, "src/app.py", "")
    put(p, "tests/check.py", TESTS)
    if checks:
        put(p, ".conductor/checks.json", {"format": "bulletproof.checks.v1",
                                          "checks": {"test": {"argv": [sys.executable, "-c", "pass"]}}})
    if design:
        write_design(p, **over)
    if st is not False:
        put(p, "conductor-state.json", st or state())
    git(p, "init", "-q")
    git(p, "add", "-A")
    git(p, "commit", "-q", "-m", "base")
    return p


def write_design(p, rules=None, **over):
    put(p, ".conductor/design.json", {
        "format": "bulletproof.design.v1", "run": {"argv": [sys.executable, "{file}", "{test}"], "timeout_s": 20},
        "rules": RULES if rules is None else rules, **over})


def design(p, which, **env):
    return sh(sys.executable, RECORDER, "design", which, "--project", p, **env)


def accept(p, plan="docs/plans/add.md", text=PLAN):
    if text is not None:
        put(p, plan, text)
    return sh(sys.executable, RECORDER, "accept-plan", "--project", p, "--plan", plan)


def record(p):
    return sh(sys.executable, RECORDER, "record", "--project", p)


def gate(p, name="pre_release"):
    return sh(sys.executable, RECORDER, "gate", "--project", p, "--gate", name)


def launch(payload, *args):
    """(decision, reason, everything printed as JSON, stderr) of the shipped launcher."""
    code, out, err = sh("bash", LAUNCHER, *args, stdin=json.dumps(payload))
    data = json.loads(out) if out.strip() else {}
    if code not in (0, 2):
        raise RuntimeError(f"the hook ended with {code}: {err[:200]}")
    hso = data.get("hookSpecificOutput") or {}
    return hso.get("permissionDecision"), hso.get("permissionDecisionReason", "") or data.get("reason", ""), data, err


def write_hook(p, new):
    return launch({"tool_name": "Write", "tool_input": {"file_path": str(p / "conductor-state.json"),
                                                         "content": json.dumps(new)}}, "--pre")


def landed(p, new):
    """Write the state file and run the PostToolUse half of the hook on it."""
    put(p, "conductor-state.json", new)
    return launch({"tool_name": "Write", "tool_input": {"file_path": str(p / "conductor-state.json")}})


def dispatch(p, prompt="MODE: implement-only\nPLAN: docs/plans/add.md\nBuild it.", agent=BUILDER, tool="Agent",
             cwd=None):
    return launch({"tool_name": tool, "cwd": str(cwd or p),
                   "tool_input": {"subagent_type": agent, "prompt": prompt}}, "--dispatch")


def printed(text):
    """The commands of the kernel's scripts that a message prints, each between backticks."""
    return re.findall(r"`(python3 [^`]*)`", text)


def test_red():
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        put(p, "BRD-tracker.json", {"requirements": [{"id": "REQ-1", "legal_refs": ["law:Art.5"]}, {"id": "REQ-2"}]})
        code, out, err = design(p, "--red")
        check("red: every new rule fails and is recorded", code == 0 and "3 red, 0 already met" in out, out + err)
        check("red: a requirement no rule covers is listed", "REQ-2" in out and "REQ-1" not in out, out)
        check("red: a rule's legal_refs reach the requirement it names",
              get(p, "BRD-tracker.json")["requirements"] == [
                  {"id": "REQ-1", "legal_refs": ["law:Art.5", "law:Art.17.1"],
                   "legal_refs_proposed": ["law:Art.17.1"]}, {"id": "REQ-2"}])
        put(p, "BRD-tracker.json", {"requirements": [{"id": "REQ-1", "legal_refs": ["law:Art.17.1"]}, {"id": "REQ-2"}]})
        code, out, err = design(p, "--red")
        check("red: a reference a person confirmed is not marked as proposed again",
              code == 0 and "legal_refs_proposed" not in get(p, "BRD-tracker.json")["requirements"][0], out + err)
        write_design(p, [{**r, "legal_refs": ["law:Art.6", "law:Art.17.1"], "requirements": ["REQ-1", "REQ-2"]} if r["id"] == "SEC-1" else r for r in RULES])
        design(p, "--red")
        write_design(p, RULES)
        rec = get(p, ".conductor/runs/design-red.json")
        one = rec["rules"].get("PRIV-1", {})
        both = {"legal_refs": ["law:Art.5", "law:Art.6", "law:Art.17.1"],
                "legal_refs_proposed": ["law:Art.6", "law:Art.17.1"]}
        put(p, "BRD-tracker.json", {"requirements": [{"id": "REQ-1", **both}, {"id": "REQ-2", **both}]})
        code, out, err = design(p, "--red")
        check("red: an unconfirmed reference goes when no rule names it for that requirement; a confirmed one stays",
              code == 0 and get(p, "BRD-tracker.json")["requirements"] == [
                  {"id": "REQ-1", "legal_refs": ["law:Art.5", "law:Art.17.1"],
                   "legal_refs_proposed": ["law:Art.17.1"]},
                  {"id": "REQ-2", "legal_refs": ["law:Art.5"], "legal_refs_proposed": []}],
              get(p, "BRD-tracker.json"))
        check("red: says where it took a reference out", "no rule names any more: REQ-1, REQ-2" in out, out)
        for msg, run in (("an earlier run", {"initiated_at": "2026-12-23T00:00:00Z"}), ("a run without an identity", {"initiated_at": None})):
            put(p, "conductor-state.json", state(**run))
            old = [{"id": "REQ-1", **both}, {"id": "REQ-2", **both}]
            put(p, "BRD-tracker.json", {"requirements": old})
            code, out, err = design(p, "--red")
            check(f"red: a reference proposed before stays ({msg})", get(p, "BRD-tracker.json")["requirements"] == old, out + err)
        put(p, "conductor-state.json", state())
        put(p, "BRD-tracker.json", {"requirements": [{"id": "REQ-1", **both}, {"id": "REQ-2"}]})
        for damaged in ("not json", "{\"requirements\": 1}"):
            put(p, ".conductor/runs/design-refs.json", damaged)
            code, out, err = design(p, "--red")
            check(f"red: a damaged list of references says what to do ({damaged})",
                  code == 0 and "delete .conductor/runs/design-refs.json" in out and "BRD-tracker.json" in out, out + err)
        good = {"workflow": "2026-12-22T00:00:00Z", "legal_refs": ["law:Art.6"]}
        for damaged in ({**good, "legal_refs": "law:Art.6"}, {**good, "legal_refs": None}, {"workflow": good["workflow"]},
                        {**good, "legal_refs": [6]}, {"legal_refs": ["law:Art.6"]}, {**good, "workflow": ["a"]}):
            put(p, "BRD-tracker.json", {"requirements": [{"id": "REQ-1", **both}, {"id": "REQ-2"}]})
            put(p, ".conductor/runs/design-refs.json", {"requirements": {"REQ-1": damaged, "REQ-2": good}})
            code, out, err = design(p, "--red")
            check(f"red: a damaged entry in that list says so too, and the reference stays ({damaged})",
                  code == 0 and "delete .conductor/runs/design-refs.json" in out and "REQ-1" in out and "REQ-2 " not in out.split("NOTE req")[0]
                  and "law:Art.6" in get(p, "BRD-tracker.json")["requirements"][0]["legal_refs"], out + err)
        cmds = [c for c in printed(out) if " design --red --project " in c]
        (p / ".conductor/runs/design-refs.json").unlink()
        code, out, err = sh("bash", "-c", cmds[0], cwd="/") if cmds else (None, "", out)
        check("red: the command that message prints runs from another folder", code == 0 and "3 red" in out, out + err)
        (p / ".conductor/runs/design-refs.json").unlink(missing_ok=True)
        code, out, err = design(p, "--red")
        check("red: with that file deleted the next run is whole again",
              code == 0 and "no unconfirmed legal_refs" not in out and (p / ".conductor/runs/design-refs.json").is_file(), out + err)
        # a reference of an earlier run that a rule of this run names too, and then drops, is this run's to take out
        write_design(p, [{**r, "legal_refs": ["law:Art.6"]} if r["id"] == "SEC-1" else r for r in RULES])
        design(p, "--red")
        write_design(p, RULES)
        code, out, err = design(p, "--red")
        check("red: an earlier run's reference goes once a rule of this run named and dropped it",
              "law:Art.6" not in get(p, "BRD-tracker.json")["requirements"][0]["legal_refs"], out + err)
        odd = [{"id": "REQ-1", "legal_refs": ["law:Art.17.1", "law:Art.6"], "legal_refs_proposed": ["law:Art.6 "]},
               {"id": "REQ-2", "legal_refs": "law:Art.6", "legal_refs_proposed": None}]
        put(p, "BRD-tracker.json", {"requirements": odd})
        code, out, err = design(p, "--red")
        check("red: a mark that fits no reference stays, so that the reference does not look confirmed",
              code == 0 and get(p, "BRD-tracker.json")["requirements"] == odd, out + err)
        put(p, "BRD-tracker.json", {"requirements": [{"id": "REQ-1", "legal_refs": "law:Art.5"}]})
        code, out, err = design(p, "--red")
        check("red: a reference a person wrote as plain text is kept as one entry, and not as proposed",
              code == 0 and get(p, "BRD-tracker.json")["requirements"] == [
                  {"id": "REQ-1", "legal_refs": ["law:Art.5", "law:Art.17.1"], "legal_refs_proposed": ["law:Art.17.1"]}],
              get(p, "BRD-tracker.json"))
        check("red: the record has the documented format", rec["format"] == "bulletproof.design-run.v1"
              and rec["run"] == "red" and set(rec["rules"]) == {"SEC-1", "PRIV-1", "AC-1"}
              and one.get("result") == "failed" and one.get("exit_code") == 1 and one.get("requirements") == ["REQ-1"]
              and one.get("legal_refs") == ["law:Art.17.1"] and one.get("file") == "tests/check.py"
              and one.get("test") == "test_no_email_in_log" and len(one.get("test_sha256", "")) == 64
              and one["code"]["fingerprint"].startswith("sha256:") and one.get("started_at", "").endswith("Z")
              and (p / ".conductor/runs" / one["output_file"]).is_file(), rec)
        schema = json.loads((ROOT / "schemas" / "design-run.v1.schema.json").read_text())
        check("red: the schema's required fields are the record's fields",
              set(schema["required"]) == set(rec) and set(schema["$defs"]["rule"]["required"]) == set(one),
              (sorted(rec), sorted(one)))
    with tempfile.TemporaryDirectory() as t:
        p = project(t, rules=RULES + [rule("AC-2", "acceptance", "test_old")])
        code, out, _ = design(p, "--red")
        check("red: a test that already passes is refused and the message says what to do",
              code == 1 and "AC-2" in out and "already_met" in out, out)
        write_design(p, RULES + [rule("AC-2", "acceptance", "test_old", already_met="src/old.py does it")])
        code, out, _ = design(p, "--red")
        check("red: with an already_met reason it is accepted and counted", code == 0 and "3 red, 1 already met" in out, out)
        check("red: no warning while a security rule was red", "WARNING" not in out, out)
        write_design(p, RULES + [rule("AC-3", "acceptance", "test_finding", already_met="it is there")])
        check("red: an already_met test that fails is refused", design(p, "--red")[0] == 1)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, rules=[rule("SEC-1", "security", "test_old", already_met="old code")] + RULES[1:])
        code, out, _ = design(p, "--red")
        check("red: every security rule already met is a visible warning", code == 0 and "WARNING" in out, out)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, rules=[rule(r["id"], r["kind"], "test_old", already_met="old code") for r in RULES])
        check("red: a design with no failing test at all is refused", design(p, "--red")[0] == 1)
    (outside := Path(tempfile.mkdtemp()) / "check.py").write_text(TESTS)
    for label, bad in {
        "a test name that is not in its file": {"test": "test_missing"},
        "a test file that leaves the project": {"file": "../proj/tests/check.py"},
        "an absolute test file": {"file": str(outside)},
        "a link to a file outside the project": {"file": "tests/link.py"},
        "a test name that reads as an option": {"test": "-c"},
        "a file name that reads as an option": {"file": "-c"},
        "an unknown kind": {"kind": "speed"},
        "a requirement that is not text": {"requirements": [1]},
    }.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t, rules=RULES[:2] + [{**RULES[2], **bad}])
            put(p, "-c", TESTS)
            (p / "tests/link.py").symlink_to(outside)
            code, out, err = design(p, "--red")
            check(f"red: {label} is refused", code != 0 and "AC-1" in out + err, out + err)
    none = {"security": "no input", "privacy": "no data"}
    slow = [sys.executable, "-c", "import time; time.sleep(3); raise SystemExit(1)", "{file}", "{test}"]
    for label, run in {
        "cannot start": {"argv": ["/nonexistent/tool", "{file}", "{test}"]},
        "runs past its own limit": {"argv": slow, "timeout_s": 1},
        "runs past the limit for all": {"argv": slow, "total_timeout_s": 1},
    }.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t, rules=RULES[2:], none=none, run=run)
            code, out, err = design(p, "--red")
            check(f"red: a command that {label} is not a failing test", code == 1 and "AC-1" in out, out + err)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, run={"argv": [sys.executable, "{file}"]})
        code, out, err = design(p, "--red")
        check("red: a run command without {test} is refused", code != 0 and "{test}" in out + err, out + err)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, rules=[{**r, "test": r["test"] + "; touch pwned"} for r in RULES])
        put(p, "tests/check.py", TESTS + "".join(f"# {r['test']}; touch pwned\n" for r in RULES))
        design(p, "--red")
        check("red: a test name never reaches a shell", not (p / "pwned").exists())


def test_changed_while_it_ran():
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        put(p, "tests/moves.py", "import sys\nif sys.argv[1] == 'test_moves':\n    open(__file__, 'a').write('# more\\n')\nsys.exit(1)\n")
        write_design(p, [*RULES, {**rule("AC-8", "acceptance", "test_stays"), "file": "tests/stays.py"},
                         {**rule("AC-9", "acceptance", "test_moves"), "file": "tests/moves.py"}])
        put(p, "tests/stays.py", "import sys  # test_stays\nsys.exit(1)\n")
        code, out, err = design(p, "--red")
        kept = get(p, ".conductor/runs/design-red.json")["rules"]
        check("red: a test whose file changed while it ran is refused and not recorded",
              code == 1 and "REFUSED AC-9" in out and "changed while it ran" in out and "AC-9" not in kept, (code, out, err))
        check("red: the other rules of that run are recorded", {"SEC-1", "PRIV-1", "AC-1", "AC-8"} == set(kept), kept)


def test_junit():
    good = [["tests.check", "test_refuses_empty", "failure"], ["tests/check.py", "suite > test_no_email_in_log", "error"],
            ["tests.check", "test_adds[1-2]", "failure"], ["tests.check", "test_adds[2-3]", "passed"]]

    def run(results, which="--red", rules=None, **env):
        with tempfile.TemporaryDirectory() as t:
            p = project(t, rules=rules, run={"argv": [sys.executable, "junit.py", "{junit}", "{files}"]})
            put(p, "junit.py", JUNIT)
            code, out, err = design(p, which, RESULTS=json.dumps(results), **env)
            return code, out + err, (p / "starts").read_text() if (p / "starts").exists() else ""
    code, out, starts = run(good)
    check("junit: three rules are judged from one start", code == 0 and starts == "x", out)
    code, out, _ = run(good[:2])
    check("junit: a test that did not run is not a failing test", code == 1 and "AC-1" in out, out)
    code, out, _ = run(good[:2] + [["tests.check", "test_adds", "skipped"]])
    check("junit: a skipped test is not a failing test", code == 1 and "AC-1" in out, out)
    code, out, _ = run(good[:2] + [["tests.other", "test_adds", "failure"]])
    check("junit: the same test name in another file does not count", code == 1 and "AC-1" in out, out)
    code, out, _ = run(good[:2] + [["tests.check", "A > test_adds", "failure"], ["tests.check", "B > test_adds", "failure"]])
    check("junit: a test named twice is not a failing test", code == 1 and "AC-1" in out and "SEC-1:" not in out, out)
    for label, results in {"a collection error": [["", "tests.check", "error"]], "an empty report": []}.items():
        code, out, _ = run(results)
        check(f"junit: {label} is no red run, and every rule is named",
              code == 1 and all(r["id"] in out for r in RULES), out)
    with tempfile.TemporaryDirectory() as t:
        old = "<testsuite>" + "".join(f'<testcase classname="tests.check" name="{r["test"]}"><failure/></testcase>'
                                      for r in RULES) + "</testsuite>"
        p = project(t, run={"argv": [sys.executable, "junit.py", "{junit}", "{files}"]})
        put(p, "junit.py", f"import os, signal, sys\nwith open(sys.argv[1], 'w') as f:\n    f.write({old!r})\n"
            "os.kill(os.getpid(), signal.SIGKILL)\n")
        code, out, _ = design(p, "--red")
        check("junit: a framework that crashed is no red run", code == 1 and out.count("is crashed") == 3, out)
        put(p, "junit.py", f"open('seen', 'a').write(__import__('sys').argv[1] + chr(10))\nraise SystemExit(1)\n")
        design(p, "--red")
        code, out, _ = design(p, "--red")
        seen = (p / "seen").read_text().split()
        check("junit: each run gets a report path of its own, so an old report never counts",
              code == 1 and len(set(seen)) == 2 and not any(Path(x).exists() for x in seen), (seen, out))
    code, out, _ = run([["other.test_add", r["test"], "failure"] for r in RULES])
    check("junit: tests of another file never stand in for the design's", code == 1 and out.count("is missing") == 3, out)
    code, out, _ = run([["svc.tests.check", r["test"], "failure"] for r in RULES])
    check("junit: nor do those of a file whose path ends the same", code == 1 and out.count("is missing") == 3, out)
    code, out, _ = run([[w, r["test"], x] for r in RULES for w, x in (("svc/tests/check.py", "passed"),
                                                                     ("tests/check.py", "failure"))])
    check("junit: with both files the rule's own counts", code == 0, out)
    code, out, _ = run([["/work/proj/tests/check.py", r["test"], "failure"] for r in RULES])
    check("junit: an absolute path names the file", code == 0, out)
    many = [{**r, "test": f"TestAdd::{r['test']}"} for r in RULES]
    with tempfile.TemporaryDirectory() as t:
        p = project(t, rules=many, run={"argv": [sys.executable, "junit.py", "{junit}"]})
        put(p, "junit.py", JUNIT)
        put(p, "tests/check.py", TESTS + "class TestAdd: pass\nclass TestAddMany: pass\n")
        for cls, want in {"TestAddMany": 1, "TestAdd": 0}.items():
            code, out, _ = design(p, "--red", RESULTS=json.dumps([[f"tests.check.{cls}", r["test"], "failure"] for r in RULES]))
            check(f"junit: a rule of TestAdd {'takes' if not want else 'does not take'} a test of {cls}", code == want, out)
    code, out, _ = run([["test", r["test"], "failure"] for r in RULES])
    check("junit: a report that names no file is matched by test name", code == 0, out)
    nodes = [{**r, "test": f"tests/check.py::{r['test']}"} for r in RULES]
    code, out, _ = run([["tests.check", r["test"], "failure"] for r in RULES], rules=nodes)
    check("junit: a full pytest node id names the same test", code == 0, out)
    code, out, _ = run([["tests.check", r["test"], "failure"] for r in RULES],
                       rules=[{**r, "test": f"src/app.py::{r['test']}"} for r in RULES])
    check("junit: a node id of another file is refused", code != 0 and "SEC-1" in out, out)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        design(p, "--red")
        write_design(p, run={"argv": [sys.executable, "junit.py", "{junit}", "{files}"]})
        put(p, "junit.py", JUNIT.replace("sys.exit(any(r != \"passed\" for _, _, r in cases))", "sys.exit(3)"))
        code, out, _ = design(p, "--green", RESULTS=json.dumps([["tests.check", r["test"], "passed"] for r in RULES]))
        check("junit: passing tests in a run that ended with an error are no green run", code == 1, out)
    code, out, _ = run(good, HEAD_XML='<!DOCTYPE x [<!ENTITY a "b">]>')
    check("junit: a report with a document type is refused", code != 0, out)
    if importlib.util.find_spec("pytest"):
        with tempfile.TemporaryDirectory() as t:
            p = project(t, run={"argv": [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                                         "--junitxml={junit}", "{files}"]})
            code, out, err = design(p, "--red")
            check("junit: real pytest, red", code == 0 and "3 red" in out, out + err)
            put(p, "src/app.py", CODE)
            code, out, err = design(p, "--green")
            check("junit: real pytest, green", code == 0, out + err)
    else:
        print("SKIP  junit: real pytest (not installed)")


def test_kinds():
    with tempfile.TemporaryDirectory() as t:
        p = project(t, rules=[RULES[0], RULES[2]])
        code, out, err = design(p, "--red")
        check("kinds: no privacy rule and no reason is refused", code != 0 and "privacy" in out + err, out + err)
        write_design(p, [RULES[0], RULES[2]], none={"privacy": "holds no personal data"})
        check("kinds: no privacy rule with a reason is accepted", design(p, "--red")[0] == 0)
        write_design(p, RULES[:2], none={"acceptance": "none"})
        check("kinds: acceptance cannot be reasoned away", design(p, "--red")[0] != 0)


def test_phase_entry():
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        dec, why, _, _ = write_hook(p, state(3))
        check("entry: Phase 3 without a red run is denied and names the command",
              dec == "deny" and "design --red" in why, why)
        check("entry: a write that stays in Phase 2 is allowed", write_hook(p, state(2.5))[0] is None)
        check("entry: a jump over Phase 3 is denied too", write_hook(p, state(4))[0] == "deny")
        check("entry: a phase given as text is read as the kernel reads it", write_hook(p, state("3"))[0] == "deny")
        check("entry: a phase given as a bare number is read too",
              write_hook(p, {**state(), "current_phase": 3})[0] == "deny")
        for named in ("phase_3", {"name": "implementation"}):
            dec, why, _, _ = write_hook(p, {**state(), "current_phase": named})
            check(f"entry: the phase {named} is refused as unreadable", dec == "deny" and "as a number" in why, why)
        check("entry: a state without a phase is not", write_hook(p, {**state(), "current_phase": None})[0] is None)
        design(p, "--red")
        check("entry: with the red run Phase 3 is allowed", write_hook(p, state(3))[0] is None, write_hook(p, state(3)))
        put(p, "tests/check.py", TESTS + "\n# weakened\n")
        check("entry: a test changed after its red run must be recorded again", write_hook(p, state(3))[0] == "deny")
        design(p, "--red")
        check("entry: recorded again it is allowed", write_hook(p, state(3))[0] is None)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, design=False, checks=False)
        dec, why, _, _ = write_hook(p, state(3))
        check("entry: no design file at all is denied on STANDARD", dec == "deny" and "design.json" in why, why)
        for tier in ("MINOR", "TRIVIAL"):
            put(p, "conductor-state.json", state(2, tier, initiated_at=tier))
            check(f"entry: {tier} is not denied", write_hook(p, state(3, tier, initiated_at=tier))[0] is None)
        put(p, "conductor-state.json", state(2, domain="soc", initiated_at="soc"))
        check("entry: another domain is not denied",
              write_hook(p, state(3, domain=" SOC ", initiated_at="soc"))[0] is None)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=False, design=False)
        check("entry: a first state file that starts in Phase 3 is denied", write_hook(p, state(3))[0] == "deny")
        check("entry: a first state file in Phase 1 is allowed", write_hook(p, state(1))[0] is None)
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        landed(p, state(2))
        check("entry: a tier lowered in the same write stays blocking", write_hook(p, state(3, "MINOR"))[0] == "deny")


def must_fix_state(phase=2, status="blocks_run", stopped=None, **extra):
    return state(phase, run_mode={"mode": "unattended"}, review_budget={
        "gates": {"2:post_ciso": {"rounds_used": 3, "status": "repaired", "repair_round": 2, "findings": [
            {"id": "F-1", "severity": "HIGH", "stop_level": True, "resolved": status == "resolved"}]}},
        "cap_hits": [{"phase": "2", "gate": "post_ciso", "action": "repair_round", "used": 2, "finding_ids": ["F-1"]}],
        "open_items": [{"id": "F-1", "severity": "HIGH", "phase": "2", "gate": "post_ciso", "status": status,
                        "round": 3}], "stopped": stopped}, **extra)


def test_must_fix():
    named = "2:post_ciso:F-1"
    with tempfile.TemporaryDirectory() as t:
        p = project(t, must_fix_state())
        design(p, "--red")
        dec, why, _, _ = write_hook(p, must_fix_state(3))
        check("must-fix: Phase 3 is denied while no rule names it", dec == "deny" and named in why, why)
        check("must-fix: a write that stays in Phase 2 is allowed", write_hook(p, must_fix_state(2.5))[0] is None)
        check("must-fix: one a review closed needs no rule to start",
              write_hook(p, must_fix_state(3, "resolved"))[0] is None)
        write_design(p, RULES + [rule("OLD-1", "security", "test_old", already_met="there before", findings=[named])])
        design(p, "--red")
        dec, why, _, _ = write_hook(p, must_fix_state(3))
        check("must-fix: a rule that is already met does not count", dec == "deny" and named in why, why)
        write_design(p, [{**RULES[0], "findings": ["2:post_architect:F-1"]}, *RULES[1:]])
        design(p, "--red")
        check("must-fix: the same id at another gate does not count", write_hook(p, must_fix_state(3))[0] == "deny")
        write_design(p, [{**RULES[0], "findings": [named]}, *RULES[1:]])
        check("must-fix: named after the failing run does not count", write_hook(p, must_fix_state(3))[0] == "deny")
        design(p, "--red")
        check("must-fix: named in a rule whose test failed, Phase 3 starts",
              write_hook(p, must_fix_state(3))[0] is None, write_hook(p, must_fix_state(3)))
        landed(p, must_fix_state(3))
        write_design(p)
        design(p, "--red")
        accept(p)
        check("must-fix: one found after the code does not refuse the builder", dispatch(p)[0] is None, dispatch(p))
        check("must-fix: nor a later write in Phase 3", write_hook(p, must_fix_state(3.5))[0] is None)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, must_fix_state(2, tier="MINOR"))
        design(p, "--red")
        check("must-fix: a stopped run has none, as before",
              write_hook(p, must_fix_state(3, stopped={"reason": "cap"}, tier="STANDARD"))[0] is None)
        for phase in (2, 3):
            landed(p, must_fix_state(phase, tier="MINOR"))
        check("must-fix: a run raised to STANDARD in Phase 3 does not enter it again",
              write_hook(p, must_fix_state(3))[0] is None, write_hook(p, must_fix_state(3)))


def test_marked_rounds():
    """The mark beside the state shows what the state lost, also without a phase history or an audit copy."""
    budget = str(ROOT / "scripts" / "review-budget.py")

    def review(p, *found):
        put(p, "found.json", {"findings": [{"id": f, "severity": "CRITICAL", "title": "loses data"} for f in found]})
        return sh(sys.executable, budget, "round", "--state", p / "conductor-state.json", "--phase", "2", "--gate", "post_ciso",
                  "--reviewer", "ciso", "--findings", p / "found.json")[0]

    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        design(p, "--red")
        check("mark: control, the CRITICAL stops the run", [review(p, "C-1") for _ in range(2)][-1] == 20)
        held = get(p, "conductor-state.json")
        lost = {k: v for k, v in held.items() if k != "review_budget"}
        older = {**held, "review_budget": {**held["review_budget"], "stopped": None}}
        for msg, disk in (("still on disk", held), ("gone from the disk too", lost)):
            put(p, "conductor-state.json", disk)
            for what, new in (("without the block", lost), ("with the stop taken out", older)):
                dec, why, _, _ = write_hook(p, {**new, "current_phase": {"number": 3}})
                check(f"mark: Phase 3 is denied {what}, the rounds {msg}",
                      dec == "deny" and "review-rounds.json" in why and "Traceback" not in why, why)
        put(p, "conductor-state.json", {**lost, "current_phase": {"number": 3}})
        put(p, "src/app.py", CODE)
        design(p, "--green")
        record(p)
        code, out, err = gate(p)
        check("mark: the release gate is not backed without the block", code == 1 and "review-rounds.json" in out, out + err)
        cmds = [c for c in printed(out) if " restore " in c]
        ran = sh("bash", "-c", cmds[0], cwd="/") if cmds else (None, "", out)
        check("mark: the command of the refusal puts the block back",
              ran[0] == 0 and get(p, "conductor-state.json").get("review_budget") == held["review_budget"], ran)
        for name in ("review-rounds.json", "Review-Rounds.json"):
            dec, why, _, _ = launch({"tool_name": "Write", "tool_input": {
                "file_path": str(p / ".conductor/runs" / name), "content": "{}"}}, "--pre")
            check(f"mark: a tool cannot write {name}", dec == "deny", why)
        mine = sh(sys.executable, RECORDER, "exec", "--project", p, "--name", "review-rounds", "--", "true")
        check("mark: a recorded run cannot take its name", mine[0] == 2 and "review-rounds" in mine[2], mine)
        put(p, "conductor-state.json", state(2, initiated_at="2026-12-24T00:00:00Z"))
        design(p, "--red")
        why = write_hook(p, state(3, initiated_at="2026-12-24T00:00:00Z"))[1]
        check("mark: a new run in the folder is not held by it", "review-rounds.json" not in why, why)


def test_lost_rounds():
    """The review rounds are gone from the state, but other records of the run show that it had some."""
    named = "2:post_ciso:F-1"
    planned = [{"phase": 2, "name": "Design", "started_at": "2026-12-22T00:00:00Z", "completed_at": "2026-12-22T01:00:00Z"}]
    with tempfile.TemporaryDirectory() as t:
        p = project(t, must_fix_state())
        design(p, "--red")
        dec, why, _, _ = write_hook(p, state(3, phase_history=planned))
        check("lost rounds: Phase 3 is denied when the phase history shows them", dec == "deny" and "review_budget" in why, why)
        dec, why, _, _ = write_hook(p, state(3, phase_history=planned, review_budget={}))
        check("lost rounds: also with an empty block", dec == "deny" and "review_budget" in why, why)
        check("lost rounds: the message names the earlier copy, then the way out",
              0 < why.find("earlier copy of the state file") < why.find("--phase 2 --gate"), why)
        cmds = printed(why)
        put(p, "found.json", [])
        put(p, "conductor-state.json", state(2, phase_history=planned))
        ran = sh("bash", "-c", cmds[0].replace("<gate>", "post_ciso").replace("<agent>", "ciso").replace(
            "<file>", str(p / "found.json"))) if len(cmds) == 1 else (None, "", why)
        late = get(p, "conductor-state.json")
        check("lost rounds: the command of the refusal runs, then Phase 3 starts",
              ran[0] == 0 and write_hook(p, {**late, "current_phase": {"number": 3}})[0] is None, ran)
        for bad in ("x", {"2:g": 1}):
            dec, why, _, _ = write_hook(p, state(3, phase_history=planned, review_budget={"gates": bad}))
            check(f"lost rounds: damaged gates ({bad!r}) are no proof of rounds", dec == "deny" and "review_budget.gates" in why, why)
        (p / ".conductor/runs/review-rounds.json").unlink()  # as in a run from before the mark: the other records speak
        put(p, "conductor-state.json", state(2, phase_history=planned))
        put(p, "found.json", [])
        ran = subprocess.run([sys.executable, str(ROOT / "scripts" / "review-budget.py"), "round", "--state", str(p / "conductor-state.json"),
                              "--phase", "2", "--gate", "post_ciso", "--reviewer", "ciso", "--findings", str(p / "found.json")],
                             capture_output=True, text=True)
        late = get(p, "conductor-state.json")
        dec, why, _, _ = write_hook(p, {**late, "current_phase": {"number": 3}})
        check("lost rounds: once the missing review is recorded, Phase 3 starts", ran.returncode == 0 and dec is None, (ran.stderr, why))
        (p / ".conductor/runs/review-rounds.json").unlink()
        dec, why, _, _ = write_hook(p, state(3, phase_history=[{**planned[0], "phase": 10 ** 400}]))
        check("lost rounds: a phase that is too large is refused with a reason", dec == "deny" and "phase_history" in why, why)
        put(p, "conductor-state.json", must_fix_state())
        check("lost rounds: a run without such a record starts as before", write_hook(p, state(3))[0] is None, write_hook(p, state(3)))
        check("lost rounds: a run that holds its rounds starts as before",
              write_hook(p, must_fix_state(3, "resolved", phase_history=planned))[0] is None)
        budget = str(ROOT / "scripts" / "review-budget.py")
        for rules, lost in (([{**RULES[0], "findings": [named]}, *RULES[1:]], True), ([{**RULES[0], "id": "SEC-9"}, *RULES[1:]], False)):
            write_design(p, rules)
            design(p, "--red")
            put(p, "conductor-state.json", state(2))
            ran = subprocess.run([sys.executable, budget, "backlog", "check", "--state", str(p / "conductor-state.json")],
                                 capture_output=True, text=True)
            check(f"lost rounds: a finding named before the first review, {'refused' if lost else 'taken out again'}",
                  ran.returncode == (2 if lost else 0), ran.stderr)
        write_design(p, [{**RULES[0], "findings": [named]}, *RULES[1:]])
        design(p, "--red")
        dec, why, _, _ = write_hook(p, state(3))
        check("lost rounds: Phase 3 is denied when a recorded test names a finding", dec == "deny" and named in why, why)
        cmds = [c for c in printed(why) if c.endswith("--red")]
        kept = get(p, "conductor-state.json")
        (p / "conductor-state.json").unlink()
        dec, late, _, _ = write_hook(p, state(3))
        check("lost rounds: a first state file that says Phase 3 is not told the way out of Phase 2",
              dec == "deny" and "earlier copy" in late and "another id" not in late, late)
        put(p, "conductor-state.json", kept)
        write_design(p, [{**RULES[0], "id": "SEC-9"}, *RULES[1:]])
        ran = sh("bash", "-c", cmds[0]) if cmds else (None, "", why)
        check("lost rounds: while the run is in Phase 2 the refusal names the way out, and it works",
              "another id" in why and ran[0] == 0 and write_hook(p, state(3))[0] is None, ran)
        write_design(p, [{**RULES[0], "findings": [named]}, *RULES[1:]])
        design(p, "--red")
        put(p, "conductor-state.json", must_fix_state(3, "resolved"))
        put(p, "src/app.py", CODE)
        design(p, "--green")
        record(p)
        check("lost rounds: control, pre_release is backed", gate(p)[0] == 0, gate(p))
        put(p, "conductor-state.json", state(3))
        code, out, err = gate(p)
        check("lost rounds: they do not back pre_release", code == 1 and "review_budget" in out + err, (code, out, err))
        check("lost rounds: from Phase 3 on only the earlier copy or a new run is named",
              "earlier copy" in out and "another id" not in out, out)
        put(p, "conductor-state.json", {**state(3), "review_budget": None})
        out = gate(p)[1]
        check("lost rounds: null is told the same", "earlier copy" in out and "is null" in out, out)
        put(p, "conductor-state.json", must_fix_state(3, "resolved"))
        check("lost rounds: the block put back, pre_release is backed", gate(p)[0] == 0, gate(p))


def older_record(p, phase=3):
    """The phase record as a kernel before 0.3.0 wrote it: it names no run."""
    put(p, ".conductor-cache/conductor_last_phase", f"{phase} STANDARD dev - -\n")


def test_older_run():
    """A workflow the previous kernel already had in Phase 3 is not refused; its gates say so."""
    def old(t, phase=3, **extra):
        p = project(t, st=state(phase, **extra), design=False)
        older_record(p, phase)
        record(p)
        return p
    with tempfile.TemporaryDirectory() as t:
        p = old(t)
        dec, _, data, _ = dispatch(p, "Fix it.")
        check("older: its builder is not refused and one note says why", dec is None and OLDER in json.dumps(data), data)
        check("older: the note comes once", dispatch(p, "Fix it.")[2] == {})
        check("older: post_implementation is not refused", write_hook(p, state(3, vs=PASSED))[0] is None)
        code, out, _ = gate(p)
        check("older: the gate output says the design tests were not applied", code == 0 and OLDER in out, out)
        landed(p, state(3, vs=PASSED))
        check("older: it stays so after its next write", dispatch(p, "Fix it.")[0] is None)
        new = state(3, initiated_at="2026-12-23T00:00:00Z")
        check("older: the next workflow in the project is judged", write_hook(p, new)[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = old(t, 2)
        landed(p, state(2))
        put(p, "conductor-state.json", state(3))
        sh("bash", STATE_HOOK, stdin=json.dumps({"tool_input": {"file_path": str(p / "conductor-state.json")}}))
        check("older: a run this version saw before Phase 3 never becomes an older one",
              dispatch(p, "Build.")[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2, "MINOR"), design=False)
        landed(p, state(2, "MINOR"))
        put(p, "conductor-state.json", state(3, "MINOR"))
        sh("bash", STATE_HOOK, stdin=json.dumps({"tool_input": {"file_path": str(p / "conductor-state.json")}}))
        put(p, "conductor-state.json", state(3))
        check("older: a MINOR run this version saw, raised to STANDARD in Phase 3, is no older one",
              dispatch(p, "Build.")[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3), design=False)
        dec, why, _, _ = dispatch(p, "Build.")
        check("older: without the kernel's own phase record it is refused, and told the way out",
              dec == "deny" and "remaining work" in why and "design --red" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = old(t, initiated_at=None)
        check("older: a state without an identity is judged", dispatch(p, "Build.")[0] == "deny")


def test_dispatch():
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        dec, why, _, _ = dispatch(p)
        check("dispatch: an implementing builder without a red run is denied",
              dec == "deny" and "design --red" in why, why)
        for text in ("MODE: plan-only\nPlan it.", '{"mode": "plan-only",\n "tier": "STANDARD"}'):
            check(f"dispatch: {text[:16]!r} is allowed before the red run", dispatch(p, text)[0] is None)
        check("dispatch: a prompt that only mentions plan-only is not a plan",
              dispatch(p, "The plan-only step is done, now build.")[0] == "deny")
        check("dispatch: two modes in one prompt is not a plan",
              dispatch(p, "MODE: plan-only\nMODE: implement-only")[0] == "deny")
        design(p, "--red")
        dec, why, _, _ = dispatch(p)
        check("dispatch: a plan nobody accepted is denied", dec == "deny" and "accept-plan" in why, why)
        code, out, err = accept(p)
        check("accept-plan: a complete readback is recorded", code == 0, out + err)
        check("dispatch: with the red run and the accepted plan it is allowed", dispatch(p)[0] is None, dispatch(p))
        check("dispatch: a second plan that nobody accepted is denied",
              dispatch(p, "PLAN: docs/plans/add.md\nPLAN: docs/plans/other.md")[0] == "deny")
        check("dispatch: the Task tool name is judged the same", dispatch(p, "Build.", tool="Task")[0] == "deny")
        check("dispatch: from a subfolder the workflow is still found",
              dispatch(p, "Build.", cwd=p / "src")[0] == "deny")
        dec, why, _, _ = dispatch(p, "MODE: implement-only\nBuild it.")
        check("dispatch: a prompt that names no plan is denied", dec == "deny" and "PLAN:" in why, why)
        put(p, "docs/plans/add.md", PLAN + "\nAlso rewrite the login.\n")
        check("dispatch: a plan changed after it was accepted is denied", dispatch(p)[0] == "deny")
        check("dispatch: another agent is not judged", dispatch(p, "x", agent="conductor-dev:conductor-qa")[0] is None)
        put(p, "conductor-state.json", state(3, "MINOR", initiated_at="other"))
        check("dispatch: MINOR is not denied", dispatch(p, "Build.")[0] is None)
        put(p, "conductor-state.json", state(3, workflow_complete=True))
        dec, why, _, _ = dispatch(p, "Build.")
        check("dispatch: a workflow called finished with an unfinished design is judged like a running one",
              dec == "deny" and "never recorded passing" in why, why)
        put(p, "conductor-state.json", state(3, workflow_status="stopped"))
        check("dispatch: so is one called stopped", dispatch(p, "Build.")[0] == "deny")
        put(p, "src/app.py", CODE)
        design(p, "--green")
        check("dispatch: finished with every rule passed it is not judged", dispatch(p, "Build.")[0] is None)
        new = {"initiated_at": "2026-12-23T00:00:00Z", "workflow_complete": True}
        put(p, "conductor-state.json", state(3, **new))
        check("dispatch: another workflow's passing run does not finish it", dispatch(p, "Build.")[0] == "deny")
        put(p, "conductor-state.json", "{broken")
        check("dispatch: an unreadable state is denied, not guessed", dispatch(p)[0] == "deny")
        (p / "conductor-state.json").unlink()
        check("dispatch: outside a workflow nothing is judged", dispatch(p, "Build.")[0] is None)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2))
        design(p, "--red")
        accept(p)
        dec, why, _, _ = dispatch(p)
        check("dispatch: an implementing builder before Phase 3 is denied", dec == "deny" and "Phase 3" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        design(p, "--red")
        accept(p)
        write_design(p, RULES + [rule("FIX-1", "security", "test_finding")])
        check("dispatch: a rule added without its red run is denied", dispatch(p)[0] == "deny")
        design(p, "--red")
        check("dispatch: once its red run is recorded it is allowed", dispatch(p)[0] is None)


def test_other_run():
    """A second workflow in the same folder has its own failing runs and its own accepted plan."""
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        accept(p)
        check("other run: control, the first one may build", dispatch(p)[0] is None, dispatch(p))
        put(p, "conductor-state.json", state(3, workflow_id="W-1"))
        check("other run: a run that gets an id later is the same run", dispatch(p)[0] is None, dispatch(p))
        new = {"initiated_at": "2026-12-23T00:00:00Z"}
        put(p, "conductor-state.json", state(2, **new))
        dec, why, _, _ = write_hook(p, state(3, **new))
        check("other run: the old failing runs do not open its Phase 3", dec == "deny" and "design --red" in why, why)
        code, out, _ = design(p, "--red")
        check("other run: a test that passes on its starting code is refused", code == 1 and "already_met" in out, out)
        write_design(p, [{**r, "already_met": "src/app.py"} for r in RULES] + [rule("AC-2", "acceptance", "test_finding")])
        code, out, _ = design(p, "--red")
        check("other run: with its own rule it opens", code == 0 and write_hook(p, state(3, **new))[0] is None, out)
        put(p, "conductor-state.json", state(3, **new))
        dec, why, _, _ = dispatch(p)
        check("other run: the old plan is not accepted for it", dec == "deny" and "accept-plan" in why, why)


def test_unsure():
    """When the check itself fails, the design gate refuses."""
    def broken(p, text):
        """The kernel with one function that fails, run through its own launcher."""
        k = p.parent / "kernel"
        for d in ("scripts", "hooks", "schemas"):
            shutil.copytree(ROOT / d, k / d, dirs_exist_ok=True)
        shutil.copy(ROOT / "gates.yaml", k)
        s = (k / "scripts/record-run.py").read_text()
        assert s.count(text[0]) == 1, text[0]
        (k / "scripts/record-run.py").write_text(s.replace(*text))
        return k / "hooks/scripts/code-gate-runs.sh"
    global LAUNCHER
    shipped = LAUNCHER
    crash = ("def load_design(project: Path) -> dict[str, Any] | None:\n",
             "def load_design(project: Path) -> dict[str, Any] | None:\n    raise TypeError('x')\n")
    slow = (crash[0], crash[0] + "    time.sleep(9)\n")
    for label, text in {"crashes": crash, "takes too long": slow}.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t)
            LAUNCHER = broken(p, text)
            code = (LAUNCHER.parent.parent.parent / "scripts/record-run.py")
            code.write_text(code.read_text().replace("signal.alarm(25)", "signal.alarm(2)"))
            check(f"unsure: Phase 3 is refused when the check {label}", write_hook(p, state(3))[0] == "deny")
            put(p, "conductor-state.json", state(3))
            check(f"unsure: a gate is refused when the check {label}", write_hook(p, state(3, vs=PASSED))[0] == "deny")
            check(f"unsure: a builder is refused when the check {label}", dispatch(p)[0] == "deny")
            check(f"unsure: other state writes go on when the check {label}", write_hook(p, state(3))[0] is None)
            LAUNCHER = shipped
    for tier in ("MINOR", "TRIVIAL"):
        with tempfile.TemporaryDirectory() as t:
            p = project(t, st=state(3, tier))
            for when, (_, _, data, _) in {"before": write_hook(p, state(3, tier, vs=PASSED)),
                                          "after": landed(p, state(3, tier, vs=PASSED))}.items():
                check(f"unsure: a {tier} gate is judged {when} the write, not skipped by a crash",
                      "advisory tier" in json.dumps(data) and "NOT CHECKED" not in json.dumps(data), data)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(phase="phase_3"))
        design(p, "--red")
        accept(p)
        dec, why, _, _ = dispatch(p)
        check("unsure: a phase that is no number does not start a builder", dec == "deny" and "Phase 3" in why, why)


def test_scope_changes():
    """What decides whether a run is judged cannot be changed for the moment a gate is set."""
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2), design=False)
        landed(p, state(2))
        record(p)
        for label, less in {"domain": {"domain": "soc"}, "tier": {"tier": "MINOR"}}.items():
            dec, why, _, _ = write_hook(p, state(3, **less))
            check(f"scope: a judged run stays judged when its {label} changes, and is told so",
                  dec == "deny" and "new workflow" in why, why)
            put(p, "conductor-state.json", state(2, **less))
            landed(p, state(2, **less))
            check(f"scope: also in a second write after the {label} change", write_hook(p, state(3, **less))[0] == "deny")
            put(p, "conductor-state.json", state(2))
    for label, less in {"another domain": {"domain": "soc"}, "MINOR": {"tier": "MINOR"}}.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t, st=state(3, **less), design=False)
            landed(p, state(3, **less))
            sh("bash", STATE_HOOK, stdin=json.dumps({"tool_input": {"file_path": str(p / "conductor-state.json")}}))
            record(p)
            gates = state(3, vs=PASSED, **less)
            check(f"scope: control, a run of {label} is not judged", write_hook(p, gates)[0] is None)
            landed(p, gates)
            dec, why, data, _ = write_hook(p, state(3, vs=PASSED))
            check(f"scope: gates set as {label} are judged when the run becomes a STANDARD dev one",
                  dec == "deny" and OLDER not in json.dumps(data), data)
            put(p, "conductor-state.json", state(3))
            check(f"scope: a run first seen as {label} never becomes an older one", dispatch(p, "Build.")[0] == "deny")
    for less in ({"tier": "MINOR"}, {"domain": "soc"}):
        with tempfile.TemporaryDirectory() as t:  # no checks and no design: nothing is remembered here
            p = project(t, st=state(3, **less), design=False, checks=False)
            landed(p, state(3, **less))
            sh("bash", STATE_HOOK, stdin=json.dumps({"tool_input": {"file_path": str(p / "conductor-state.json")}}))
            check(f"scope: without a memory a run of {less} raised in Phase 3 is judged too",
                  write_hook(p, state(3))[0] == "deny" and not (p / ".conductor/runs").exists())
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2))
        landed(p, state(2))
        new = {"initiated_at": "2026-12-23T00:00:00Z"}
        put(p, "conductor-state.json", state(1, "MINOR", **new))
        landed(p, state(1, "MINOR", **new))
        (p / ".conductor/design.json").unlink()
        check("scope: a MINOR run after a STANDARD one is not judged", write_hook(p, state(3, "MINOR", **new))[0] is None,
              write_hook(p, state(3, "MINOR", **new)))
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=False, design=False, checks=False)
        for tool, ti in {"Edit": {"old_string": "", "new_string": json.dumps(state(3))},
                         "MultiEdit": {"edits": [{"old_string": "", "new_string": json.dumps(state(3))}]}}.items():
            dec, why, _, _ = launch({"tool_name": tool, "tool_input": {
                "file_path": str(p / "conductor-state.json"), **ti}}, "--pre")
            check(f"scope: {tool} that creates the state in Phase 3 is judged", dec == "deny" and "PHASE 3" in why, why)


def answer(p, question, options, words, multi=False):
    return sh("bash", LAUNCHER, "--answer", stdin=json.dumps({"tool_name": "AskUserQuestion", "cwd": str(p),
              "tool_input": {"questions": [{"question": question, "multiSelect": multi,
                                            "options": [{"label": o} for o in options]}]},
              "tool_response": {"answers": {question: words}}}))


def test_deadline():
    """A check that runs out of time refuses, also when valid records are there and the time ends inside git."""
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        design(p, "--green")
        record(p)
        k = p.parent / "kernel"
        for d in ("scripts", "hooks", "schemas"):
            shutil.copytree(ROOT / d, k / d)
        shutil.copy(ROOT / "gates.yaml", k)
        code = k / "scripts/record-run.py"
        text = code.read_text()
        starts = {"in git": "def code_fingerprint(project: Path) -> dict[str, Any]:\n",
                  "reading the checks":
                      "def load_checks(project: Path, checks_file: str) -> dict[str, dict[str, Any]] | None:\n"}
        assert all(text.count(s) == 1 for s in starts.values()) and text.count("signal.alarm(25)") == 1
        for (where, start), flag in itertools.product(starts.items(), ("--pre", "")):
            code.write_text(text.replace("signal.alarm(25)", "signal.alarm(2)").replace(
                start, start + "    time.sleep(5)\n"))
            st = state(3, vs=PASSED)
            if flag:
                put(p, "conductor-state.json", state(3))
            else:
                put(p, "conductor-state.json", st)
            began = time.monotonic()
            _, out, _ = sh("bash", k / "hooks/scripts/code-gate-runs.sh", *([flag] if flag else []), stdin=json.dumps({
                "tool_name": "Write", "tool_input": {"file_path": str(p / "conductor-state.json"),
                                                     "content": json.dumps(st)}}))
            took = time.monotonic() - began
            check(f"deadline: {where}, {flag or 'after the write'} refuses at the limit, not after it",
                  ('"deny"' in out or '"block"' in out) and "longer than" in out and took < 4.5, f"{took:.1f} s {out}")


def test_unread_edit():
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2), design=False, checks=False)
        for old, new in {"\u201cnumber\u201d: 2": '"number": 3', "not there": "x"}.items():
            dec, why, _, _ = launch({"tool_name": "Edit", "tool_input": {
                "file_path": str(p / "conductor-state.json"), "old_string": old, "new_string": new}}, "--pre")
            check(f"edit: one whose result is not known is refused on a judged run ({old!r})",
                  dec == "deny" and "Write" in why, why)
        put(p, "conductor-state.json", state(2, "MINOR"))
        dec, _, _, _ = launch({"tool_name": "Edit", "tool_input": {
            "file_path": str(p / "conductor-state.json"), "old_string": "not there", "new_string": "x"}}, "--pre")
        check("edit: also on a MINOR run, which the edit could raise", dec == "deny")
        put(p, "conductor-state.json", {"other": "tool"})
        dec, _, _, _ = launch({"tool_name": "Edit", "tool_input": {
            "file_path": str(p / "conductor-state.json"), "old_string": "not there", "new_string": "x"}}, "--pre")
        check("edit: in any file of that name, since the edit could complete a key", dec == "deny")
        dec, _, _, _ = launch({"tool_name": "Edit", "tool_input": {
            "file_path": str(p / "conductor-state.json"), "old_string": "tool", "new_string": "x"}}, "--pre")
        check("edit: control, one whose result is known is left alone there", dec is None)


def test_unseen_changes():
    """What was changed on the way to a passing gate is named there."""
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        write_design(p, [{**RULES[0], "test": "test_finding"}] + RULES[1:])
        design(p, "--red")
        put(p, "src/app.py", CODE.replace("x or None", "x") + "LIMIT = 5\n")
        design(p, "--green")
        record(p)
        code, out, _ = gate(p)
        check("unseen: a rule given another test inside Phase 3 is named", code == 0 and "SEC-1 (" in out, out)
    with tempfile.TemporaryDirectory() as t:
        p = built(t, state(3, review_budget=F1_ROUND))
        write_design(p, [{**RULES[0], "findings": ["3:security_impl:F-1"]}] + RULES[1:])
        put(p, "src/app.py", "")
        design(p, "--red")
        put(p, "src/app.py", CODE)
        design(p, "--green")
        record(p)
        code, out, _ = gate(p)
        check("unseen: a finding added to a rule, with its new failing run, is no changed rule",
              code == 0 and "rules changed" not in out, out)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        put(p, ".gitignore", ".conductor/\nconductor-state.json\n")
        git(p, "rm", "-r", "-q", "--cached", ".conductor", "conductor-state.json")
        git(p, "add", ".gitignore")
        git(p, "commit", "-q", "-m", "ignore")
        put(p, "src/app.py", CODE.replace("x or None", "x"))
        write_design(p, [{**RULES[0], "test": "test_old"}] + RULES[1:])
        design(p, "--green")
        write_design(p)
        record(p)
        code, out, _ = gate(p)
        check("unseen: the passing run of another test does not count for the rule", code == 1 and "SEC-1" in out, out)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        landed(p, state(3))
        landed(p, state(2, initiated_at="2026-12-23T00:00:00Z"))
        write_design(p, RULES[2:], none={"security": "x", "privacy": "x"})
        design(p, "--red")
        landed(p, state(2))
        design(p, "--red")
        landed(p, state(3))
        design(p, "--green")
        record(p)
        code, out, _ = gate(p)
        check("unseen: another workflow id in between does not erase the note",
              code == 0 and "PRIV-1 (removed)" in out and "SEC-1 (removed)" in out, out)


def test_unreadable_state():
    """What Python cannot parse but jq can read is refused before it lands, also without checks.json."""
    big = '{"n": ' + "9" * 5000 + ", "
    ways = {"a number too long for Python": lambda s: big + json.dumps(s)[1:], "a second document": lambda s: json.dumps(s) + "\n{}"}
    for tier in ("STANDARD", "MINOR"):
        for design_file in (True, False):
            with tempfile.TemporaryDirectory() as t:
                p = project(t, st=state(2, tier), design=design_file, checks=False)
                for name, form in ways.items():
                    dec, why, _, _ = launch({"tool_name": "Write", "tool_input": {
                        "file_path": str(p / "conductor-state.json"), "content": form(state(3, vs=PASSED))}}, "--pre")
                    check(f"unreadable: {name} is refused (on disk {tier}, design {design_file})",
                          dec == "deny" and "CANNOT READ" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=False, design=False, checks=False)
        for text, want in ((ways["a second document"](state(3)), "deny"), ("[1, 2]", None)):
            dec, _, _, _ = launch({"tool_name": "Write", "tool_input": {
                "file_path": str(p / "workflow-state.json"), "content": text}}, "--pre")
            check(f"unreadable: a first write of {text[:12]!r} is {want or 'left alone'}", dec == want, dec)
        text = ways["a number too long for Python"](state(3)).replace("current_phase", "current\\u005fphase")
        dec, _, _, _ = launch({"tool_name": "Write", "tool_input": {
            "file_path": str(p / "workflow-state.json"), "content": text}}, "--pre")
        check("unreadable: a phase whose name is written with an escape is seen too", dec == "deny", dec)


def test_old_state_beside():
    """A finished workflow's state does not stop the builder of a run that is in order; alone it is judged."""
    done = state(5, workflow_status="completed", initiated_at="2026-01-01T00:00:00Z")
    for where, old in {"above it": "../conductor-state.json"}.items():
        with tempfile.TemporaryDirectory() as t:
            p = built(t)
            accept(p)
            if old.startswith(".."):
                shutil.rmtree(p / ".git")
                (p.parent / ".git").mkdir()
            check(f"old state {where}: control, without it the builder starts", dispatch(p)[0] is None)
            put(p, old, done)
            dec, why, _, _ = dispatch(p)
            check(f"old state {where}: a finished one does not stop the builder", dec is None, why)
            check(f"old state {where}: the running one is still judged", dispatch(p, "Build.")[0] == "deny")
            put(p, old, state(2, initiated_at="2026-01-01T00:00:00Z"))
            dec, why, _, _ = dispatch(p)
            check(f"old state {where}: an abandoned one refuses and says what to do",
                  dec == "deny" and "move its state file" in why, why)
            put(p, old, done)
            put(p, "conductor-state.json", state(3, "MINOR", initiated_at="other"))
            check(f"old state {where}: a MINOR run does not hide the finished one", dispatch(p)[0] == "deny")


def test_older_run_beside():
    """A run from before this version still starts its builder when a finished state lies above it."""
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3), design=False, checks=False)
        shutil.rmtree(p / ".git")
        (p.parent / ".git").mkdir()
        put(p, ".conductor-cache/conductor_last_phase", "3 STANDARD dev 2 -\n")
        check("older run: control, alone it starts", dispatch(p, "Build.")[0] is None)
        put(p.parent, "conductor-state.json", state(5, workflow_status="completed", initiated_at="old"))
        dec, why, _, _ = dispatch(p, "Build.")
        check("older run: also below a finished one", dec is None, why)
        put(p.parent, "conductor-state.json", "[1]")
        dec, why, _, _ = dispatch(p, "Build.")
        check("older run: a state that cannot be read refuses and is named with its folder",
              dec == "deny" and str(p.parent / "conductor-state.json") in why, why)


def test_round_trip_changes():
    """Changes on the way back to Phase 2, or behind an added finding, are named."""
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2))
        landed(p, state(2))
        late = {"workflow_id": "W-1"}
        landed(p, state(2, **late))
        design(p, "--red")
        landed(p, state(3, **late))
        put(p, "src/app.py", CODE)
        landed(p, state(2, **late))
        write_design(p, RULES[2:], none={"security": "x", "privacy": "x"})
        design(p, "--red")
        landed(p, state(3, **late))
        design(p, "--green")
        record(p)
        code, out, _ = gate(p)
        check("changes: rules removed in a run that got its id later are named",
              code == 0 and "SEC-1 (removed)" in out and "PRIV-1 (removed)" in out, out)
    with tempfile.TemporaryDirectory() as t:
        p = built(t, state(3, review_budget=F1_ROUND))
        put(p, "tests/check.py", TESTS.replace("def test_refuses_empty():", "def test_refuses_empty():\n    assert 'LIMIT' in open('src/app.py').read()\n    return"))
        write_design(p, [{**RULES[0], "findings": ["3:security_impl:F-1"]}] + RULES[1:])
        design(p, "--red")
        put(p, "src/app.py", CODE + "LIMIT = 5\n")
        design(p, "--green")
        record(p)
        code, out, _ = gate(p)
        check("changes: a test replaced together with an added finding is named", code == 0 and "SEC-1 (" in out, out)


def test_raised_at_the_limit():
    """A MINOR run raised to STANDARD in Phase 3 is refused when the time runs out."""
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3, "MINOR"))
        k = p.parent / "kernel"
        for d in ("scripts", "hooks", "schemas"):
            shutil.copytree(ROOT / d, k / d)
        shutil.copy(ROOT / "gates.yaml", k)
        code = k / "scripts/record-run.py"
        text = code.read_text()
        start = "def load_design("
        assert text.count(start) == 1 and text.count("signal.alarm(25)") == 1
        head = text.index("\n", text.index(start)) + 1
        code.write_text((text[:head] + "    time.sleep(5)\n" + text[head:]).replace("signal.alarm(25)", "signal.alarm(2)"))
        _, out, _ = sh("bash", k / "hooks/scripts/code-gate-runs.sh", "--pre", stdin=json.dumps({
            "tool_name": "Write", "tool_input": {"file_path": str(p / "conductor-state.json"),
                                                 "content": json.dumps(state(3))}}))
        check("limit: a run raised to STANDARD in Phase 3 is refused", '"deny"' in out and "longer than" in out, out)


def test_answer_forms():
    """Only offered labels count, and every judged state above the session gets the answer."""
    drop = "Drop 3:g:F-1"
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        kept = lambda: get(p, ".conductor/runs/design-answers.json").get("answers") or {}
        for words, want in ((f"Keep, never do this, {drop}", False), (f"Keep, it is fine, {drop}", True), (drop, True)):
            answer(p, "Which?", [drop, "Keep, it is fine"], words, multi=True)
            check(f"answer: {words!r} {'counts' if want else 'is typed text, no drop'}",
                  bool(kept()) is want and (not want or kept()["3:g:F-1"]["words"] == words), kept())
        answer(p, "Which?", [drop, "Keep"], "Keep")
        put(p, "src/conductor-state.json", state(3, "MINOR", initiated_at="other"))
        sh("bash", LAUNCHER, "--answer", stdin=json.dumps({"tool_name": "AskUserQuestion", "cwd": str(p / "src"),
           "tool_input": {"questions": [{"question": "Which?", "options": [{"label": drop}, {"label": "Keep"}]}]},
           "tool_response": {"answers": {"Which?": drop}}}))
        check("answer: a nearer state file does not swallow it", "3:g:F-1" in kept(), kept())
        check("answer: nothing is written beside a state that did not opt in", not (p / "src/.conductor").exists())
    drop, fid = "Drop 3:security_impl:F-1", "3:security_impl:F-1"
    with tempfile.TemporaryDirectory() as t:
        p = built(t, st=findings_state(status="open"))
        write_design(p, dropped=[{"findings": [fid], "reason": "wrong"}])
        design(p, "--green")
        record(p)
        put(p, "inner/conductor-state.json", findings_state(status="open") | {"initiated_at": "inner"})
        put(p, "inner/.conductor/checks.json", {})
        said = {"tool_name": "AskUserQuestion", "tool_input": {"questions": [
            {"question": "Which?", "options": [{"label": drop}, {"label": "Keep"}]}]}, "tool_response": {"answers": {"Which?": drop}}}
        sh("bash", LAUNCHER, "--answer", stdin=json.dumps({**said, "cwd": str(p / "inner")}))
        check("answer: one about the inner run's finding does not drop the outer run's of the same name",
              not (p / ".conductor/runs/design-answers.json").exists()
              and fid in get(p, "inner/.conductor/runs/design-answers.json").get("answers", {}))
        sh("bash", LAUNCHER, "--answer", stdin=json.dumps({**said, "cwd": str(p)}))
        check("answer: control, asked in the outer project it does",
              fid in get(p, ".conductor/runs/design-answers.json").get("answers", {}))


def test_which_state():
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        dec, _, data, _ = dispatch(p, "Build.", cwd=p.parent)
        check("which state: from above the project a note says that nothing was judged",
              dec is None and "no workflow state" in json.dumps(data), data)
        os.environ["CLAUDE_PROJECT_DIR"] = str(p)
        try:
            check("which state: the session's project folder is judged too",
                  dispatch(p, "Build.", cwd=p.parent)[0] == "deny")
        finally:
            del os.environ["CLAUDE_PROJECT_DIR"]
        put(p, "src/conductor-state.json", state(3, "MINOR", initiated_at="other"))
        dec, why, _, _ = dispatch(p, "Build.", cwd=p / "src")
        check("which state: a MINOR state in a subfolder does not hide the project's", dec == "deny" and "proj" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=False)
        put(p, "workflow-state.json", state(3))
        put(p, "conductor-state.json", state(3, "MINOR", initiated_at="other"))
        dec, why, _, _ = dispatch(p, "Build.")
        check("which state: nor does a second state file beside it", dec == "deny" and "workflow-state.json" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        for name in ("Conductor-Dev:Conductor_Builder", "conductor-builder", "conductor-dev:conductor builder"):
            check(f"which agent: {name!r} is the builder", dispatch(p, "Build.", agent=name)[0] == "deny")
        check("which agent: control, another one is not", dispatch(p, "x", agent="conductor-dev:conductor-qa")[0] is None)


def test_honest_runs():
    """Runs that did nothing wrong are not stopped, or are told a way out that works."""
    def seen_by_kernel(p):
        sh("bash", STATE_HOOK, stdin=json.dumps({"tool_input": {"file_path": str(p / "conductor-state.json")}}))
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3), design=False, checks=False)
        older_record(p)
        done = state(3, vs=PASSED)
        dec, _, before, _ = write_hook(p, done)
        put(p, "conductor-state.json", done)
        seen_by_kernel(p)
        _, _, after, _ = landed(p, done)
        check("honest: an older run without opt-in passes before and after the write",
              dec is None and OLDER in json.dumps(before) and "block" not in json.dumps(after), after)
        check("honest: and nothing is written there", not (p / ".conductor").exists())
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3, "MINOR"))
        landed(p, state(3, "MINOR"))
        check("honest: a MINOR run raised in Phase 3 is refused first", write_hook(p, state(3))[0] == "deny")
        design(p, "--red")
        put(p, "tests/check.py", TESTS + "\ndef test_more(): pass\n")
        design(p, "--red")
        dec, why, _, _ = write_hook(p, state(3))
        check("honest: with its failing run it is raised, also when a test was added to the file", dec is None, why)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(4), design=False)
        seen_by_kernel(p)
        landed_old = write_hook(p, state(4))
        dec, why, _, _ = write_hook(p, state(4, workflow_id="W-1"))
        check("honest: an older run that gets an id stays one", landed_old[0] is None and dec is None, why)
        dec, _, _, _ = write_hook(p, state(4, workflow_id="W-1", initiated_at="2026-12-23T00:00:00Z"))
        check("honest: control, a new id with a new start time is a new run", dec == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        put(p, "conductor-state.json", findings_state())
        _, out, _ = design(p, "--red")
        check("honest: --red names the closed findings that no rule has", "3:security_impl:F-1" in out, out)
        write_design(p, [{**RULES[0], "findings": ["3:security_impl:F-1"]}] + RULES[1:],
                     dropped=[{"findings": ["3:qa_tests:M-1"], "reason": "wording"}])
        put(p, "src/app.py", "")
        _, out, _ = design(p, "--red")
        check("honest: control, with a rule and a drop it names none", "F-1" not in out and "M-1" not in out, out)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2, domain="legal"), design=False)
        _, why, _, _ = write_hook(p, state(3, domain="legal"))
        check("honest: a domain that is judged is not told that it was another one before",
              "design.json" in why and "before and stays so" not in why, why)


def test_junit_paths():
    def run(where, files=()):
        with tempfile.TemporaryDirectory() as t:
            p = project(t, run={"argv": [sys.executable, "junit.py", "{junit}"]})
            put(p, "junit.py", JUNIT)
            for f in files:
                put(p, f, TESTS)
            return design(p, "--red", RESULTS=json.dumps([[where.replace("PROJ", str(p.resolve())), r["test"], "failure"]
                                                          for r in RULES]))
    code, out, _ = run("PROJ/tests/check.py")
    check("paths: an absolute path in the project names the file", code == 0, out)
    code, out, _ = run("/w/My Proj/tests/check.py")
    check("paths: so does one of another machine, with a space in it", code == 0, out)
    code, out, _ = run("/w/proj/svc/tests/check.py", files=["svc/tests/check.py"])
    check("paths: one of a file deeper in the project does not", code == 1 and "is missing" in out, out)
    check("paths: and the refusal says what the report names", "svc/tests/check.py" in out, out)


def test_junit_root_files():
    """pytest names a file in the project's root without a dot or slash (`test_a`): still a file, not "no file"."""
    def run(files, rules, results=None):
        with tempfile.TemporaryDirectory() as t:
            argv = [sys.executable, "junit.py", "{junit}"] if results else \
                [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "--rootdir=.", "--junitxml={junit}", "{files}"]
            p = project(t, rules=rules, run={"argv": argv}, none={"security": "x", "privacy": "x"})
            put(p, "junit.py", JUNIT)
            for name, text in files.items():
                put(p, name, text)
            code, out, err = design(p, "--red", **({"RESULTS": json.dumps(results)} if results else {}))
            return code, out + err
    fails = "def test_same():\n    assert False\n"
    skips = "import pytest\npytest.skip('not here', allow_module_level=True)\n" + fails
    one = {**rule("AC-1", "acceptance", "test_same"), "file": "test_a.py"}
    two = {**rule("AC-2", "acceptance", "test_same"), "file": "test_b.py"}
    deep = {**two, "file": "tests/test_b.py"}
    root = [["test_a", "test_same", "failure"]]
    code, out = run({"test_a.py": fails, "tests/test_b.py": fails}, [one, deep], root)
    check("root files: a test of one never stands in for a missing test of another file",
          code == 1 and "AC-2" in out and out.count("is missing") == 1, out)
    code, out = run({"test_a.py": fails, "test_b.py": fails}, [one, two], root + [["test_b", "test_same", "failure"]])
    check("root files: two with a test of the same name are told apart", code == 0, out)
    code, out = run({"tests/test_b.py": fails}, [deep], [["Adding numbers", "test_same", "failure"]])
    check("root files: a name that is no file still counts as a report without files", code == 0, out)
    code, out = run({"tests/test_b.py": fails}, [deep], [["x" * 5000, "test_same", "failure"]])
    check("root files: also one too long for a file name", code == 0, out)
    code, out = run({"app.js": "", "app.py": "", "tests/app.test.js": "test_same"}, [{**deep, "file": "tests/app.test.js"}],
                    [["app", "test_same", "failure"]])
    check("root files: a describe block named like a script in the root is no file", code == 0, out)
    code, out = run({"test_a.py": fails, "test_a+more.py": fails}, [one], [["test_a+more", "test_same", "failure"]])
    check("root files: a test of `test_a+more.py` does not count for `test_a.py`", code == 1 and "is missing" in out, out)
    code, out = run({"test_a.py": fails}, [{**one, "file": "./test_a.py"}], root)
    check("root files: a rule may write its file as `./test_a.py`", code == 0, out)
    if importlib.util.find_spec("pytest"):
        code, out = run({"test_a.py": fails, "tests/test_b.py": skips}, [one, deep])
        check("root files: real pytest, a file skipped as a whole is not recorded by another's test",
              code == 1 and "AC-2" in out, out)
        code, out = run({"test_a.py": fails, "test_b.py": fails}, [one, two])
        check("root files: real pytest, two files with a test of the same name", code == 0, out)
    else:
        print("SKIP  root files: real pytest (not installed)")


def test_junit_root_names():
    """The class name of a result is compared as it is, and the files themselves, not how they are written."""
    def judge(files, rules, attrs):
        with tempfile.TemporaryDirectory() as t:
            root = Path(t)
            for f in files:
                put(root, f, "x = 1\n")
            put(root, "r.xml", f'<testsuite><testcase {attrs} name="test_same"><failure/></testcase></testsuite>')
            same = (root / rules[0]).exists()
            code = runpy.run_path(str(ROOT / "scripts/record-run.py"))
            return same, code["junit_results"](root, root / "r.xml", {
                f: {"file": f, "test": f"{f}::test_same"} for f in rules})[0]
    two = ["test_a.py", " test_a.py"]
    out = judge(two, two, 'classname=" test_a"')[1]
    check("root names: a space in front belongs to the name", out == {two[0]: "missing", two[1]: "failed"}, out)
    there, out = judge(["test_a.py"], ["TEST_A.py"], 'classname="test_a"')
    check("root names: another spelling of the same file counts, where the disk takes it for the same",
          out == {"TEST_A.py": "failed" if there else "missing"}, (there, out))
    out = judge(["test_a.py", "test_b.py"], ["TEST_B.PY"], 'classname="test_a"')[1]
    check("root names: an ending in capitals is a Python file too", out == {"TEST_B.PY": "missing"}, out)
    for label, attrs in (("missing", ""), ("empty", 'classname=""')):
        out = judge([".py", "tests/test_b.py"], ["tests/test_b.py"], attrs)[1]
        check(f"root names: {label} class name names no file", out == {"tests/test_b.py": "failed"}, out)


def test_kept_alive():
    """Behaviour no other case would miss."""
    hooks = json.loads((ROOT / "hooks/hooks.json").read_text())["hooks"]
    for event, tool, flag in (("PreToolUse", "Agent|Task", " --dispatch"), ("PreToolUse", "Write|Edit|MultiEdit", " --pre"),
                              ("PostToolUse", "Write|Edit", ""), ("PostToolUse", "MultiEdit", "")):
        check(f"alive: {event} on {tool} runs the launcher{flag}", any(
            e["matcher"] == tool and '/hooks/scripts/code-gate-runs.sh"; if [ -f "$f" ]; then exec bash "$f"' + flag + '; fi;' in h["command"]
            for e in hooks[event] for h in e["hooks"]))
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        record(p)
        _, _, data, _ = landed(p, state(3, vs=PASSED))
        check("alive: a gate that landed without the passing run is blocked after the write",
              data.get("decision") == "block" and "design --green" in data["reason"], data)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3), design=False)
        sh("bash", STATE_HOOK, stdin=json.dumps({"tool_input": {"file_path": str(p / "conductor-state.json")}}))
        landed(p, state(3))
        check("alive: a run first seen by its landed write is no older one", dispatch(p, "Build.")[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        twice = findings_state(severity="CRITICAL")
        twice["review_budget"]["gates"]["3:security_impl"]["findings"].append(
            {"id": "F-1", "severity": "LOW", "resolved": True})
        write_design(p, dropped=[{"findings": ["3:security_impl:F-1", "3:qa_tests:M-1"], "reason": "x"}])
        design(p, "--green")
        record(p)
        put(p, "conductor-state.json", twice)
        check("alive: a finding listed twice counts with its strictest severity", gate(p)[0] == 1)
        put(p, "conductor-state.json", findings_state())
        answer(p, "Drop?", ["Drop 3:security_impl:F-1", "Keep it"], "Drop 3:security_impl:F-1")
        check("alive: control, the HIGH one is dropped by the answer", gate(p)[0] == 0, gate(p))
        os.environ["CONDUCTOR_UNATTENDED"] = "1"
        try:
            check("alive: CONDUCTOR_UNATTENDED=1 is an unattended run", gate(p)[0] == 1)
        finally:
            del os.environ["CONDUCTOR_UNATTENDED"]
        spaced = findings_state()
        spaced["review_budget"]["gates"]["3:security_impl"]["findings"][0]["id"] = "F 1"
        put(p, "conductor-state.json", spaced)
        write_design(p, dropped=[{"findings": ["3:security_impl:F 1", "3:qa_tests:M-1"], "reason": "x"}])
        design(p, "--green")
        record(p)
        answer(p, "Drop?", ["Drop 3:security_impl:F 1", "Keep it"], "Drop 3:security_impl:F 1")
        check("alive: a finding id may hold a space", gate(p)[0] == 0, gate(p))
        answer(p, "Go on?", ["Drop it", "Keep it"], "Drop it")
        check("alive: another question that says Drop is not kept",
              list(get(p, ".conductor/runs/design-answers.json")["answers"]).count("it") == 0)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        (p / ".conductor/runs").rename(p.parent / "runs")
        (p / ".conductor/runs").symlink_to(p.parent / "runs")
        dec, why, _, _ = dispatch(p)
        check("alive: records behind a link do not count", dec == "deny" and "symbolic link" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, run={"argv": [sys.executable, "-c", "import sys; sys.exit(126)", "{test}"]})
        code, out, _ = design(p, "--red")
        check("alive: a command that could not start is no failing test", code == 1 and "not_started" in out, out)
        for status in ("notrun", "disabled"):
            write_design(p, run={"argv": [sys.executable, "junit.py", "{junit}"]})
            put(p, "junit.py", "import sys\nopen(sys.argv[1], 'w').write('<testsuite>" + "".join(
                f'<testcase classname="tests.check" name="{r["test"]}" status="{status}"/>' for r in RULES)
                + "</testsuite>')\n")
            code, out, _ = design(p, "--green")
            check(f"alive: a test reported as {status} did not pass", code == 1 and "is skipped" in out, out)


def test_files_kept():
    """The recorder loses nothing it did not write."""
    refs = [{**r, "legal_refs": ["law:1"]} for r in RULES]
    with tempfile.TemporaryDirectory() as t:
        p = project(t, rules=refs)
        put(p, "BRD-tracker.json", '{"requirements": [{"id": "REQ-1", "text": "bad \\ud83d end \u00e9"}]}')
        os.chmod(p / "BRD-tracker.json", 0o600)
        code, out, err = design(p, "--red")
        kept = json.loads((p / "BRD-tracker.json").read_text() or "{}").get("requirements", [{}])[0]
        check("tracker: text that has no UTF-8 form is kept", code == 0 and kept.get("text") == "bad \ud83d end \u00e9"
              and kept.get("legal_refs") == ["law:1"], err)
        check("tracker: its mode stays", (p / "BRD-tracker.json").stat().st_mode & 0o777 == 0o600)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, rules=refs)
        text = '{"requirements": [{"id": "REQ-1"}]}'
        (p.parent / "other.json").write_text(text)
        (p / "BRD-tracker.json").symlink_to(p.parent / "other.json")
        code, out, _ = design(p, "--red")
        check("tracker: a link is not written through", code == 0 and (p.parent / "other.json").read_text() == text
              and "link" in out, out)
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        accept(p, "docs/plans/first.md")
        put(p, "docs/plans/second.md", PLAN)
        store = p / ".conductor/runs/design-plans.json"
        with open(p / ".conductor/runs/design.lock", "a") as lock:  # another writer has loaded and not yet saved
            fcntl.flock(lock, fcntl.LOCK_EX)
            loaded = json.loads(store.read_text())
            run = subprocess.Popen([sys.executable, str(RECORDER), "accept-plan", "--project", str(p), "--plan",
                                    "docs/plans/second.md"], stdout=subprocess.DEVNULL)
            try:
                run.wait(timeout=3)
            except subprocess.TimeoutExpired:
                pass
            loaded["plans"]["docs/plans/other.md"] = loaded["plans"]["docs/plans/first.md"]
            store.write_text(json.dumps(loaded))
        code, have = run.wait(timeout=60), sorted(json.loads(store.read_text())["plans"])
        check("records: a plan accepted while another process writes is kept, and so is the other",
              code == 0 and have == [f"docs/plans/{n}.md" for n in ("first", "other", "second")], have)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        a, b = "3:g:F-1", "3:g:F-2"
        answer(p, "Which?", [f"Drop {a}", f"Drop {b}", "None"], f"Drop {a}, Drop {b}", multi=True)
        have = get(p, ".conductor/runs/design-answers.json").get("answers", {})
        check("records: an answer that chooses two findings drops both", sorted(have) == [a, b], have)
        answer(p, "Which?", [f"Drop {a}", f"Drop {b}", "None"], f"Drop {b}", multi=True)
        have = get(p, ".conductor/runs/design-answers.json").get("answers", {})
        check("records: chosen again without one, that one is taken back", sorted(have) == [b], have)


def test_accept_plan():
    for label, text in {"a missing section": PLAN.replace("## Approach\nOne function.\n", ""),
                        "an empty section": PLAN.replace("One function.\n", ""),
                        "an open question": PLAN.replace("None.", "Which rounding?")}.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t, st=state(3))
            check(f"accept-plan: {label} is refused", accept(p, text=text)[0] != 0)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        check("accept-plan: a file that is not there is refused", accept(p, text=None)[0] != 0)
        dec, why, _, _ = launch({"tool_name": "Write", "tool_input": {
            "file_path": str(p / ".conductor/runs/design-plans.json"), "content": "{}"}}, "--pre")
        check("accept-plan: its record cannot be written with a tool", dec == "deny", why)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2))
        code, _, err = accept(p, text=PLAN.replace("## Files\nsrc/app.py", "## Files\n### New\nsrc/app.py\n```sh\n# x\n```"))
        check("accept-plan: a section may have subheadings and code", code == 0, err)
        code, _, err = accept(p, text=PLAN.replace("## Files\nsrc/app.py", "## Files\n### New\n"))
        check("accept-plan: control, an empty one under a subheading is not", code == 2 and "Files" in err, err)
        code, _, err = accept(p, text=PLAN.replace("None.\n", "### Open\nWhich port?\n"))
        check("accept-plan: a question under a subheading is one", code == 2 and "open questions" in err, err)
    with tempfile.TemporaryDirectory() as t:
        for name in ("design-red.json", "design-green.json", "design-plans.json", "design-status.json"):
            dec, _, _, _ = launch({"tool_name": "Write", "tool_input": {
                "file_path": f"{t}/fresh/.conductor/runs/{name}", "content": "{}"}}, "--pre")
            check(f"records: {name} cannot be written before the project has a state either", dec == "deny")
        dec, _, _, _ = launch({"tool_name": "Write", "tool_input": {
            "file_path": f"{t}/fresh/.conductor/runs/notes.txt", "content": "x"}}, "--pre")
        check("records: control, another file in such a folder is not ours", dec is None)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        design(p, "--red")
        accept(p)
        (p.parent / "secret.md").write_text(PLAN)
        (p / "docs/plans/add.md").unlink()
        (p / "docs/plans/add.md").symlink_to(p.parent / "secret.md")
        check("accept-plan: a plan that became a link out of the project is not read", dispatch(p)[0] == "deny")


def built(t, st=None, rules=None):
    """A project in Phase 3 whose design was red, whose code is written and whose declared test ran."""
    p = project(t, st=st or state(3), rules=rules)
    design(p, "--red")
    put(p, "src/app.py", CODE)
    record(p)
    return p


PASSED = {"post_implementation": "pass"}


def test_green():
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        dec, why, _, _ = write_hook(p, state(3, vs=PASSED))
        check("green: post_implementation without a green run is denied", dec == "deny" and "design --green" in why, why)
        code, out, err = design(p, "--green")
        check("green: every rule passes and is recorded", code == 0, out + err)
        check("green: it is recorded with the fingerprint of the other recorded runs",
              get(p, ".conductor/runs/design-green.json")["rules"]["AC-1"]["code"]
              == get(p, ".conductor/runs/test.json")["code"])
        check("green: post_implementation is allowed", write_hook(p, state(3, vs=PASSED))[0] is None,
              write_hook(p, state(3, vs=PASSED)))
        check("green: the gate command agrees", gate(p)[0] == 0, gate(p))
        out_file = p / ".conductor/runs" / get(p, ".conductor/runs/design-green.json")["rules"]["AC-1"]["output_file"]
        kept = out_file.read_bytes()
        out_file.write_bytes(kept + b"x")
        check("green: a changed output is denied", write_hook(p, state(3, vs=PASSED))[0] == "deny")
        out_file.write_bytes(kept)
        put(p, "src/app.py", CODE + "# later\n")
        record(p)
        check("green: a run of older code is denied", write_hook(p, state(3, vs=PASSED))[0] == "deny")
        put(p, "src/app.py", CODE.replace("x or None", "x"))
        code, out, _ = design(p, "--green")
        check("green: one failing rule fails the run and is named", code == 1 and "SEC-1" in out, out)
        record(p)
        check("green: the failing run backs no gate", write_hook(p, state(3, vs=PASSED))[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        put(p, "tests/check.py", TESTS.replace('app.clean("") is None', "True"))
        code, out, _ = design(p, "--green")
        check("green: a test changed after its failing run still counts, and is named",
              code == 0 and "test changed after the failing run" in out and "SEC-1" in out, out)
        check("green: the record says so",
              get(p, ".conductor/runs/design-green.json")["rules"]["SEC-1"]["test_changed_after_red"] is True)
        record(p)
        code, out, _ = gate(p)
        check("green: the gate output says so", code == 0 and "test changed after the failing run" in out, out)
        design(p, "--red")
        design(p, "--green")
        check("green: a second red run in Phase 3 does not hide the change",
              get(p, ".conductor/runs/design-green.json")["rules"]["SEC-1"]["test_changed_after_red"] is True)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        write_design(p, RULES[1:], none={"security": "not needed after all"})
        design(p, "--green")
        record(p)
        dec, why, _, _ = write_hook(p, state(3, vs=PASSED))
        check("green: a rule dropped from the design after its red run is denied", dec == "deny" and "SEC-1" in why, why)
        (p / ".conductor/design.json").unlink()
        record(p)
        check("green: deleting the design file is denied", write_hook(p, state(3, vs=PASSED))[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        put(p, "tests/check.py", TESTS.replace("    assert app.add(1, 2) == 3", "    pass"))
        write_design(p, RULES[:2] + [{**RULES[2], "already_met": "src/app.py"}])
        code, out, _ = design(p, "--red")
        check("green: already_met does not replace a run that failed", code == 1 and "AC-1" in out, out)
        design(p, "--green")
        record(p)
        check("green: so the gate stays closed for it", write_hook(p, state(3, vs=PASSED))[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        landed(p, state(3))
        put(p, "conductor-state.json", state(2))
        write_design(p, [RULES[0], RULES[2], rule("PRIV-2", "privacy", "test_finding")])
        design(p, "--red")
        design(p, "--red")
        put(p, "conductor-state.json", state(3))
        put(p, "src/app.py", CODE + "LIMIT = 5\n")
        design(p, "--green")
        record(p)
        code, out, _ = gate(p)
        check("green: a rule removed after going back to Phase 2 is named for review",
              code == 0 and "PRIV-1 (removed)" in out, out)
        was = next((r for r in get(p, ".conductor/runs/design-red.json").get("revised", {}).values()
                    if r.get("id") == "PRIV-1"), {})
        check("green: and the record keeps what it was", was.get("rule") == "rule PRIV-1" and was.get("test_sha256"), was)
        check("green: the summary says it too",
              "PRIV-1 (removed)" in json.dumps(get(p, ".conductor/runs/design-summary.json")))
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2))
        design(p, "--red")
        landed(p, state(2))
        write_design(p, RULES[:1] + RULES[2:], none={"privacy": "no personal data"})
        design(p, "--red")
        check("green: before Phase 3 a rule may go without a note",
              get(p, ".conductor/runs/design-red.json").get("revised") == {})
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        design(p, "--green")
        record(p)
        gate(p)
        one = get(p, ".conductor/runs/design-summary.json")
        files = {f["path"]: f for f in one.get("files", [])}
        check("summary: it names the judged code and every file with its hash and size",
              one.get("format") == "bulletproof.design-summary.v1" and one.get("rules") == 3
              and one["code"]["fingerprint"].startswith("sha256:") and ".conductor/runs/design-green.json" in files
              and all(hashlib.sha256((p / n).read_bytes()).hexdigest() == f["sha256"]
                      and (p / n).stat().st_size == f["bytes"] for n, f in files.items()), one)
        put(p, "src/app.py", CODE + "x = 1\n")
        gate(p)
        check("summary: a refused gate removes it", not (p / ".conductor/runs/design-summary.json").exists())
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        write_design(p, run={"argv": [sys.executable, "-B", "{file}", "{test}"]})
        _, out, _ = design(p, "--green")
        record(p)
        code, told, _ = gate(p)
        check("green: a command changed after the failing run is named for review",
              code == 0 and "command changed" in out and "command changed" in told, out + told)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        for label, change in {"text": {"rule": "something easier"}, "kind": {"kind": "privacy"}}.items():
            write_design(p, [{**RULES[0], **change}] + RULES[1:], none={"security": "x"})
            design(p, "--green")
            record(p)
            dec, why, _, _ = write_hook(p, state(3, vs=PASSED))
            check(f"green: a rule whose {label} changed after its failing run is denied", dec == "deny" and "SEC-1" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        write_design(p, RULES + [rule("AC-9", "acceptance", "test_adds")])
        design(p, "--green")
        record(p)
        dec, why, _, _ = write_hook(p, state(3, vs=PASSED))
        check("green: a rule that was never red is denied", dec == "deny" and "AC-9" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        write_design(p, run={"argv": [sys.executable, "-c",
                                      "open('new.txt','a').write('x')", "{file}", "{test}"]})
        design(p, "--green")
        record(p)
        check("green: a run that changes the project is denied", write_hook(p, state(3, vs=PASSED))[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3, "MINOR"), design=False)
        record(p)
        dec, _, data, _ = write_hook(p, state(3, "MINOR", vs=PASSED))
        check("green: a MINOR run without a design keeps its old gate", dec is None and data == {}, data)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, design=False, checks=False)
        dec, _, data, _ = write_hook(p, state(2, vs=PASSED))
        check("green: a gate set to pass without any design is denied on STANDARD", dec == "deny", data)


def test_both_checks():
    """The recorded checks (W4-9) and the design gate judge the same gate; each refuses for its own reason."""
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        design(p, "--green")
        put(p, ".conductor/checks.json", {"format": "bulletproof.checks.v1", "checks": {
            "test": {"argv": [sys.executable, "-c", "raise SystemExit(1)"]}}})
        record(p)
        design(p, "--green")
        dec, why, _, _ = write_hook(p, state(3, vs=PASSED))
        check("both: a red check with a green design is denied for the check",
              dec == "deny" and "`test` exited 1" in why and "design --green" not in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        design(p, "--red")
        design(p, "--green")
        record(p)
        dec, why, _, _ = write_hook(p, state(3, vs=PASSED))
        check("both: a green check with a red design is denied for the design",
              dec == "deny" and "design --green" in why and "`test` exited" not in why, why)


def test_design_without_checks():
    """A project with a design.json and no checks.json: the hook remembers the tier and the gates it judged."""
    def start(t, st):
        p = project(t, st=state(3), checks=False)
        design(p, "--red")
        landed(p, state(3))
        put(p, "src/app.py", CODE)
        landed(p, st)
        return p
    for name in ("post_implementation", "pre_release"):
        with tempfile.TemporaryDirectory() as t:
            p = start(t, state(3, "MINOR"))
            dec, why, data, _ = write_hook(p, state(3, "MINOR", vs={name: "pass"}))
            check(f"no checks: a tier lowered first does not open {name}", dec == "deny" and "design --green" in why, data)
    with tempfile.TemporaryDirectory() as t:
        p = start(t, state(3))
        design(p, "--green")
        done, later = state(3, vs=PASSED), state(3, vs=PASSED, note="later")
        check("no checks: post_implementation is allowed on a green design", write_hook(p, done)[0] is None)
        data = landed(p, done)[2]
        check("no checks: and noted, as no recorded run backs it", "declares no checks" in json.dumps(data), data)
        kept = get(p, ".conductor/runs/gate-status.json")
        check("no checks: only the tier is stored", {k: v for k, v in kept.items() if not k.startswith("_process_version:")}
              == {"_tier:conductor-state.json": "STANDARD"}, kept)
        put(p, "README.md", "more words\n")
        dec, why, data, _ = write_hook(p, later)
        check("no checks: a gate that is set is judged again at every write", dec == "deny" and "design --green" in why, data)
        design(p, "--green")
        check("no checks: and allowed once the design is green again", write_hook(p, later)[0] is None)


def test_tier_on_disk():
    """A run that was open before the hook kept its tier: the first write it sees cannot lower the tier."""
    pin = ".conductor/runs/gate-status.json"
    for label, given in {"a design": {"checks": False}, "checks": {"design": False}}.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t, st=state(3), **given)
            write_hook(p, state(3, "MINOR", note="x"))
            kept = get(p, pin)
            check(f"tier on disk: with {label} the pass before the write keeps it, and nothing else",
                  kept == {"_tier:conductor-state.json": "STANDARD"}, kept)
            landed(p, state(3, "MINOR", note="x"))
            dec, _, data, _ = write_hook(p, state(3, "MINOR", vs=PASSED))
            check(f"tier on disk: with {label} a gate without a run is denied after it", dec == "deny", data)
    with tempfile.TemporaryDirectory() as t:  # the time ends while the hook waits for another process
        p = project(t, st=state(2), design=False)
        k = p.parent / "kernel"
        for d in ("scripts", "hooks", "schemas"):
            shutil.copytree(ROOT / d, k / d)
        shutil.copy(ROOT / "gates.yaml", k)
        code = k / "scripts/record-run.py"
        text = code.read_text()
        assert text.count("signal.alarm(25)") == 1
        code.write_text(text.replace("signal.alarm(25)", "signal.alarm(2)"))
        lower = state(2, "MINOR")
        (p / ".conductor/runs").mkdir(parents=True, exist_ok=True)
        with open(p / ".conductor/runs/design.lock", "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            _, out, _ = sh("bash", k / "hooks/scripts/code-gate-runs.sh", "--pre", stdin=json.dumps({
                "tool_name": "Write", "tool_input": {"file_path": str(p / "conductor-state.json"),
                                                     "content": json.dumps(lower)}}))
        check("tier on disk: the hook ran out of time waiting for the lock", "longer than" in out, out)
        landed(p, lower)
        dec, _, data, _ = write_hook(p, state(2, "MINOR", vs=PASSED))
        check("tier on disk: it is kept although the time ran out", dec == "deny", data)
    old = "2026-12-29T10:00:00Z"
    for label, first, then, kept in (
            ("the same workflow_id", {"workflow_id": "A"}, {"workflow_id": "A"}, True),
            ("another workflow_id", {"workflow_id": old}, {"workflow_id": "B", "initiated_at": old}, False),
            ("a workflow_id only after the write", {"initiated_at": old}, {"workflow_id": "B", "initiated_at": old}, False),
            ("a workflow_id only before the write", {"workflow_id": old}, {"initiated_at": old}, False)):
        with tempfile.TemporaryDirectory() as t:
            p = project(t, st={**state(1), **first})
            write_hook(p, {**state(1, "MINOR"), **then})
            check(f"tier on disk: {label}: {'kept' if kept else 'nothing is stored'}", (p / pin).exists() == kept)
    with tempfile.TemporaryDirectory() as t:  # another id, but its start is the old id: the tier on disk still counts
        p = project(t, st={**state(3), "workflow_id": old}, design=False)
        dec, _, data, _ = write_hook(p, {**state(3, "MINOR", vs=PASSED), "workflow_id": "B", "initiated_at": old})
        check("tier on disk: a new id with the old one as its start cannot set a gate without a run", dec == "deny", data)
    with tempfile.TemporaryDirectory() as t:  # and the phase and domain on disk count as well
        p = project(t, st={**state(2), "workflow_id": old}, checks=False, design=False)
        dec, _, data, _ = write_hook(p, {**state(3), "workflow_id": "B", "initiated_at": old, "domain": "soc"})
        check("tier on disk: nor enter Phase 3 as another domain without the design's tests", dec == "deny", data)
    with tempfile.TemporaryDirectory() as t:  # gates.yaml names another checks file
        p = project(t, st=state(2), checks=False, design=False)
        put(p, "config/checks.json", {"format": "bulletproof.checks.v1", "checks": {
            "test": {"argv": [sys.executable, "-c", "pass"]}}})
        k = p.parent / "kernel"
        for d in ("scripts", "hooks", "schemas"):
            shutil.copytree(ROOT / d, k / d)
        text = (ROOT / "gates.yaml").read_text()
        assert text.count("checks_file: .conductor/checks.json") == 1
        (k / "gates.yaml").write_text(text.replace("checks_file: .conductor/checks.json", "checks_file: config/checks.json"))

        def hook(new, *flag):
            if not flag:
                put(p, "conductor-state.json", new)
            return sh("bash", k / "hooks/scripts/code-gate-runs.sh", *flag, stdin=json.dumps({
                "tool_name": "Write", "tool_input": {"file_path": str(p / "conductor-state.json"),
                                                     "content": json.dumps(new)}}))[1]
        hook(state(2, "MINOR"), "--pre")
        check("tier on disk: another checks file: kept before the write", (p / pin).exists())
        if (p / pin).exists():
            (p / pin).unlink()
        hook(state(2))
        hook(state(2, "MINOR"))
        out = hook(state(2, "MINOR", vs=PASSED), "--pre")
        check("tier on disk: another checks file: a tier that was seen stays", '"deny"' in out, out)
    for label, st, new, given in (("no recorder in use", state(3), state(3, "MINOR"), {"checks": False, "design": False}),
                                  ("an advisory tier", state(3, "MINOR"), state(3, "MINOR", note="x"), {}),
                                  ("another workflow", state(3), state(1, "MINOR", initiated_at="2026-12-23T00:00:00Z"), {})):
        with tempfile.TemporaryDirectory() as t:
            p = project(t, st=st, **given)
            write_hook(p, new)
            check(f"tier on disk: {label}: nothing is stored before the write", not (p / pin).exists(), get(p, pin))


def findings_state(status="fixed", resolved=True, severity="HIGH", **more):
    return state(3, vs=PASSED, review_budget={
        "gates": {"3:security_impl": {"rounds_used": 2, "status": "passed", "findings": [
            {"id": "F-1", "severity": severity, "resolved": resolved, **more}]}},
        "backlog": [{"id": "BL-1", "finding_id": "M-1", "phase": "3", "gate": "qa_tests", "severity": "LOW",
                     "id_digest": "0" * 64, "status": status, "closed_at": "2026-12-22T02:00:00Z",
                     "evidence": "the fixing commit", "operator_verbatim": "accepted"}]})


def test_findings():
    both = ["3:qa_tests:M-1", "3:security_impl:F-1"]
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        design(p, "--green")
        dec, why, _, _ = write_hook(p, findings_state())
        check("findings: closed findings without a test are denied, all named at once",
              dec == "deny" and all(b in why for b in both), why)
        check("findings: open findings are not this check's business",
              write_hook(p, findings_state("open", False))[0] is None)
        check("findings: one the operator accepted needs no test",
              write_hook(p, findings_state("accepted", False))[0] is None)
        write_design(p, RULES + [rule("FIX-1", "security", "test_finding", findings=both[1:])],
                     dropped=[{"findings": both[:1], "reason": "wording only"}])
        design(p, "--red")
        put(p, "src/app.py", CODE + "LIMIT = 5\n")
        design(p, "--green")
        record(p)
        check("findings: a red-then-green test and a drop with a reason close them",
              write_hook(p, findings_state())[0] is None, write_hook(p, findings_state()))

        def dropped(reason, **st):
            write_design(p, RULES + [rule("FIX-1", "security", "test_finding")],
                         dropped=[{"findings": both, "reason": reason}])
            design(p, "--green")
            record(p)
            return write_hook(p, findings_state(**st))
        dec, why, _, _ = dropped("not worth it")
        check("findings: a HIGH finding cannot be dropped by a reason",
              dec == "deny" and both[1] in why and both[0] not in why, why)
        check("findings: a MEDIUM one can", dropped("wording", severity="MEDIUM")[0] is None)
        check("findings: a security-critical MEDIUM one cannot",
              dropped("wording", severity="MEDIUM", stop_level=True)[0] == "deny")
        check("findings: a finding without a severity cannot", dropped("wording", severity=None)[0] == "deny")
        def asked(answer, f="3:security_impl:F-1", **extra):
            q = f"F-1 says the path is not checked. It was a mistake: line 7 checks it. Drop {f}?"
            return sh("bash", LAUNCHER, "--answer", stdin=json.dumps({
                "tool_name": "AskUserQuestion", "cwd": str(p), "tool_input": {"questions": [
                    {"question": q, "header": "Finding", "multiSelect": False,
                     "options": [{"label": f"Drop {f}", "description": ""}, {"label": "Keep it", "description": ""}]}]},
                "tool_response": {"questions": [], "answers": {q: answer}}, **extra}))

        def judged(**st):
            put(p, "conductor-state.json", {**findings_state(), **st})
            return gate(p, "post_implementation")
        records = p / ".conductor/runs/design-answers.json"
        dropped("line 7 checks it", severity="MEDIUM")
        code, out, _ = judged()
        check("findings: a HIGH one is told how the operator can drop it", code == 1 and "AskUserQuestion" in out, out)
        write_design(p, RULES + [rule("FIX-1", "security", "test_finding")], dropped=[
            {"findings": both, "reason": "wrong", "operator_verbatim": "drop it", "operator": "drop it"}])
        design(p, "--green")
        record(p)
        check("findings: words an agent writes into the design do not count", judged()[0] == 1)
        asked("Keep it")
        asked("Do not Drop 3:security_impl:F-1")
        asked("Drop 3:security_impl:F-10")
        check("findings: another answer is no drop, and is not kept",
              judged()[0] == 1 and (not records.is_file() or json.loads(records.read_text())["answers"] == {}))
        asked("Drop 3:security_impl:F-1", tool_name="Other")
        check("findings: another tool's result is not an answer", judged()[0] == 1)
        put(p, "conductor-state.json", findings_state() | {"run_mode": {"mode": "unattended"}})
        asked("Drop 3:security_impl:F-1")
        check("findings: an unattended run records no answer", judged()[0] == 1)
        for text in ("Drop 3:security_impl:F-1 - no, never, it is real", "Drop 3:security_impl:F-1, Keep it"):
            asked(text)
            check(f"findings: typed text that is not the option alone is no drop: {text[25:]!r}", judged()[0] == 1)
        asked("Drop 3:security_impl:F-1")
        code, out, _ = judged()
        check("findings: the operator's answer drops a HIGH one; the gate shows finding, words and date",
              code == 0 and 'dropped, by a recorded answer: 3:security_impl:F-1 "Drop 3:security_impl:F-1" 20' in out
              and json.loads(records.read_text())["answers"][both[1]]["at"] in out, out)
        one = get(p, ".conductor/runs/design-summary.json").get("dropped_by_operator") or []
        check("findings: the summary has the same entry", len(one) == 1 and one[0]["finding"] == both[1]
              and one[0]["severity"] == "HIGH" and "line 7" in one[0]["question"], one)
        check("findings: it does not count in an unattended run", judged(run_mode={"mode": "unattended"})[0] == 1)
        check("findings: nor in another workflow", judged(initiated_at="2026-12-23T00:00:00Z")[0] == 1)
        put(p, "conductor-state.json", findings_state(severity="CRITICAL"))
        code, out, _ = gate(p, "post_implementation")
        check("findings: a CRITICAL one cannot be dropped by anyone", code == 1 and "AskUserQuestion" not in out, out)
        dec, _, _, _ = launch({"tool_name": "Write", "tool_input": {"file_path": str(records), "content": "{}"}}, "--pre")
        check("findings: the answer cannot be written with a tool", dec == "deny")
        judged()
        asked("Keep it")
        check("findings: a later answer takes it back", judged()[0] == 1)
        reg = json.loads((ROOT / "hooks/hooks.json").read_text())["hooks"]["PostToolUse"]
        check("findings: the hook is registered on the question tool", any(
            e["matcher"] == "AskUserQuestion" and '/hooks/scripts/code-gate-runs.sh"; if [ -f "$f" ]; then exec bash "$f" --answer; fi;' in h["command"]
            for e in reg for h in e["hooks"]))
        check("findings: a drop without a reason is denied", dropped(" ", severity="LOW")[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        write_design(p, [{**RULES[0], "findings": both}] + RULES[1:])
        design(p, "--green")
        record(p)
        dec, why, _, _ = write_hook(p, findings_state())
        check("findings: one hung on a rule after the fix is denied", dec == "deny" and both[1] in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = built(t, rules=RULES + [rule("FIX-1", "security", "test_old", already_met="fixed before",
                                         findings=["3:security_impl:F-1"])])
        design(p, "--green")
        dec, why, _, _ = write_hook(p, findings_state())
        check("findings: a test that never failed does not close one", dec == "deny" and "FIX-1" in why, why)


def test_single_reasons():
    """Cases where one rule alone refuses: without it nothing else in the kernel would."""
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        write_design(p, RULES[:2] + [{**RULES[2], "file": str(p / "tests/check.py")}])
        code, out, err = design(p, "--red")
        check("single: an absolute path is refused inside the project too", code != 0 and "AC-1" in out + err, out + err)
        put(p, "tests/check.py", TESTS + "\n# -c\n")
        write_design(p, RULES[:2] + [{**RULES[2], "test": "-c"}])
        code, out, err = design(p, "--red")
        check("single: a test name that reads as an option is refused although its file has it",
              code != 0 and "does not start with" in out + err, out + err)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, rules=RULES + [rule("AC-2", "acceptance", "test_old", already_met="src/old.py does it")])
        design(p, "--red")
        check("single: control, with a rule that failed Phase 3 may start", write_hook(p, state(3))[0] is None)
        write_design(p, [rule("AC-2", "acceptance", "test_old", already_met="src/old.py does it")],
                     none={"security": "no input", "privacy": "no data"})
        dec, why, _, _ = write_hook(p, state(3))
        check("single: Phase 3 does not start on rules that are all met already",
              dec == "deny" and "nothing is left to build" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        write_design(p, run={"timeout_s": 20, "argv": [
            sys.executable, "-c", "import pathlib, subprocess, sys; pathlib.Path('made.txt').write_text('x'); "
            "sys.exit(subprocess.call([sys.executable, *sys.argv[1:]]))", "{file}", "{test}"]})
        design(p, "--green")
        made = (p / "made.txt").is_file()
        (p / "made.txt").unlink(missing_ok=True)
        record(p)
        dec, why, _, _ = write_hook(p, state(3, vs=PASSED))
        check("single: tests that changed the project back no gate, also when the change is taken back",
              made and dec == "deny" and "changed the project" in why, (made, why))
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3, initiated_at="2026-12-01T00:00:00Z"), design=False)
        sh("bash", STATE_HOOK, stdin=json.dumps({"tool_input": {"file_path": str(p / "conductor-state.json")}}))
        put(p, "conductor-state.json", state(2))
        check("single: the Phase 3 of the workflow before does not make a new one in Phase 2 an older run",
              write_hook(p, state(3))[0] == "deny")
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(3))
        design(p, "--red")
        put(p, "tests/check.py", TESTS.replace('app.clean("") is None', 'hasattr(app, "clean")'))
        code, out, err = design(p, "--red")
        put(p, "src/app.py", CODE)
        design(p, "--green")
        check("single: in Phase 3 a changed test that still fails keeps its first record",
              get(p, ".conductor/runs/design-green.json")["rules"].get("SEC-1", {}).get("test_changed_after_red") is True,
              out + err)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, st=state(2))
        without = PLAN.replace("## Approach\nOne function.\n", "")
        code, _, err = accept(p, text=without.replace(
            "## Files\nsrc/app.py\n", "## Files\nsrc/app.py\n```md\n## Approach\nOne function.\n```\n"))
        check("single: a heading inside a code block is no section of the plan", code != 0 and "Approach" in err, err)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        design(p, "--green")
        check("single: control, with every record the gate may be set", write_hook(p, state(3, vs=PASSED))[0] is None)
        (p / ".conductor/runs/test.json").unlink()
        for path in (p / ".conductor/runs").glob("*seen*"):
            path.unlink()
        dec, why, _, _ = write_hook(p, state(3, "MINOR", vs=PASSED))
        check("single: a tier lowered in the write that sets the gate does not relax the checks",
              dec == "deny" and "`test`" in why, why)
    with tempfile.TemporaryDirectory() as t:
        p = built(t, st=state(3, domain="soc"))
        landed(p, state(3, domain="soc"))
        gates = state(3, vs=PASSED, domain="soc")
        check("single: control, the gate of a run the design gate is not for may be set", write_hook(p, gates)[0] is None)
        landed(p, gates)
        dec, why, _, _ = write_hook(p, state(3, vs=PASSED))
        check("single: a gate accepted earlier is judged again before the run becomes one the design gate is for",
              dec == "deny" and "design --green" in why, why)
    drop, fid = "Drop 3:security_impl:F-1", "3:security_impl:F-1"
    low = {"id": "BL-1", "finding_id": "M-1", "phase": "3", "gate": "qa_tests", "severity": "LOW", "status": "open",
           "id_digest": "0" * 64}

    def one_finding(**more):
        st = findings_state(status="open")
        st["review_budget"]["backlog"] = [low]
        return st | more
    with tempfile.TemporaryDirectory() as t:
        p = built(t, st=one_finding())
        write_design(p, dropped=[{"findings": [fid], "reason": "line 7 checks it"}])
        design(p, "--green")
        record(p)
        answer(p, "Which?", [drop, "Keep"], drop)
        check("single: control, the operator's answer drops the finding", gate(p, "post_implementation")[0] == 0,
              gate(p, "post_implementation"))
        new = {"initiated_at": "2026-12-23T00:00:00Z"}
        put(p, "conductor-state.json", state(2, **new))
        put(p, "src/app.py", "")
        design(p, "--red")
        put(p, "conductor-state.json", one_finding(**new))
        put(p, "src/app.py", CODE)
        design(p, "--green")
        record(p)
        code, out, _ = gate(p, "post_implementation")
        check("single: an answer given in the workflow before drops nothing in this one", code == 1 and fid in out, out)
        answer(p, "Which?", [drop, "Keep"], drop)
        check("single: control, asked again it does", gate(p, "post_implementation")[0] == 0, gate(p, "post_implementation"))
    with tempfile.TemporaryDirectory() as t:
        p = built(t, st=one_finding())
        kept = lambda where: get(p, where + ".conductor/runs/design-answers.json").get("answers") or {}
        answer(p, "Which?", [drop, "Keep"], f"{drop}, but never do this", multi=True)
        check("single: an option followed by typed text is no drop", kept("") == {}, kept(""))
        put(p, "inner/conductor-state.json", state(3, initiated_at="inner"))
        put(p, "inner/.conductor/checks.json", {})
        sh("bash", LAUNCHER, "--answer", stdin=json.dumps({
            "tool_name": "AskUserQuestion", "cwd": str(p / "inner"), "tool_input": {"questions": [
                {"question": "Which?", "options": [{"label": drop}, {"label": "Keep"}]}]},
            "tool_response": {"answers": {"Which?": drop}}}))
        check("single: the answer goes to the run that has the finding, not to the nearest",
              fid in kept("") and kept("inner/") == {}, (kept(""), kept("inner/")))


def test_ways_out():
    """A refusal names a way out that works."""
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        landed(p, state(2))
        new = {"initiated_at": "2026-12-23T00:00:00Z"}
        dec, why, _, _ = write_hook(p, state(3, "MINOR", **new))
        check("ways out: a new MINOR run that begins in Phase 3 is told to write its first phase first",
              dec == "deny" and "first phase" in why, why)
        dec, _, _, _ = write_hook(p, state(1, "MINOR", **new))
        landed(p, state(1, "MINOR", **new))
        check("ways out: and that works", dec is None and write_hook(p, state(3, "MINOR", **new))[0] is None)
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        design(p, "--green")
        for old in (p / ".conductor/runs").glob("*"):
            old.unlink()
        record(p)
        said = [gate(p)[1], design(p, "--red")[1]]
        write_design(p, [{**r, "already_met": "src/app.py"} for r in RULES])
        said += [design(p, "--red")[1], gate(p)[1]]
        check("ways out: lost records: every message says to take the code out first",
              all("take the code out" in s for s in (said[0], said[1], said[3])), said)
        write_design(p)
        put(p, "src/app.py", "")
        first = design(p, "--red")[0]
        put(p, "src/app.py", CODE)
        second = design(p, "--green")[0]
        record(p)
        check("ways out: and that works", (first, second, gate(p)[0]) == (0, 0, 0), gate(p))
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        put(p, "tests/check.py", TESTS.replace("test_adds", "test_sums"))
        write_design(p, RULES[:2] + [{**RULES[2], "test": "test_sums"}])
        code, out, _ = design(p, "--red")
        check("ways out: a renamed test is told to go back to its old name, not to use already_met",
              code == 1 and "as they were" in out and "already_met" not in out, out)
        write_design(p, RULES[:2] + [{**RULES[2], "test": "test_sums", "already_met": "src/app.py"}])
        code, out, _ = design(p, "--red")
        check("ways out: also when already_met was tried", code == 1 and "as they were" in out, out)
        put(p, "tests/check.py", TESTS)
        write_design(p)
        done = design(p, "--green")[0]
        record(p)
        check("ways out: and that works for it", (done, gate(p)[0]) == (0, 0), gate(p))
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        design(p, "--green")
        record(p)
        first, had = gate(p)[0], (p / ".conductor/runs/design-summary.json").is_file()
        put(p, "src/app.py", CODE + "# later\n")
        check("ways out: a refused gate leaves no summary of the code before",
              first == 0 and had and gate(p)[0] == 1 and not (p / ".conductor/runs/design-summary.json").exists())


def test_end_to_end():
    """From an empty folder to pre_release at STANDARD, following docs/DESIGN-GATE.md, through every kernel hook."""
    refusals = []

    def tool_write(rel, value):
        text = value if isinstance(value, str) else json.dumps(value)
        payload = json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(p / rel), "content": text}})
        outs = [sh("bash", LAUNCHER, "--pre", stdin=payload)]
        put(p, rel, text)
        outs += [sh("bash", h, stdin=payload) for h in (STATE_HOOK, LAUNCHER)]
        refusals.extend((rel, o) for o in outs if o[0] or '"deny"' in o[1] or '"block"' in o[1])

    def commit():
        git(p, "add", "-A")
        git(p, "commit", "-q", "--allow-empty", "-m", "step")

    def run(*args):
        out = sh(sys.executable, RECORDER, *args, "--project", p)
        if out[0]:
            refusals.append((args, out))

    def agent(prompt):
        if dispatch(p, prompt)[0]:
            refusals.append((prompt, dispatch(p, prompt)))

    def move(phase, **done):
        vs.update({k: v for k, v in done.items() if v == "pass"})
        extra.update({k: v for k, v in done.items() if v != "pass"})
        commit()
        tool_write("conductor-state.json", state(phase, vs=vs, **extra))

    vs, extra = {}, {}
    with tempfile.TemporaryDirectory() as t:
        p = Path(t) / "small"
        p.mkdir()
        git(p, "init", "-q")
        tool_write(".gitignore", "__pycache__/\n")
        move(1)
        move(2, post_extraction="pass", post_ciso="pass")
        unit = [sys.executable, "-m", "unittest"]
        tool_write(".conductor/checks.json", {"format": "bulletproof.checks.v1", "checks": {
            "test": {"argv": unit + ["discover", "-s", "tests"]}}})
        tool_write("tests/test_app.py", "import unittest\n\nclass T(unittest.TestCase):\n"
                   "    def test_adds(self):\n        import app\n        self.assertEqual(app.add(1, 2), 3)\n\n"
                   "    def test_refuses_text(self):\n        import app\n"
                   "        with self.assertRaises(TypeError):\n            app.add('1', 2)\n")
        base = {"file": "tests/test_app.py"}
        tool_write(".conductor/design.json", {
            "format": "bulletproof.design.v1", "run": {"argv": unit + ["{test}"]},
            "none": {"privacy": "holds no personal data"},
            "rules": [{**base, "id": "AC-1", "kind": "acceptance", "rule": "adds", "test": "tests.test_app.T.test_adds"},
                      {**base, "id": "SEC-1", "kind": "security", "rule": "text is refused",
                       "test": "tests.test_app.T.test_refuses_text"}]})
        run("design", "--red")
        tool_write(".conductor-cache/round-findings.json", [])
        sh(sys.executable, ROOT / "scripts" / "review-budget.py", "round", "--state", p / "conductor-state.json", "--phase", "2", "--gate",
           "spec_alignment", "--reviewer", "conductor-kernel:critic", "--verdict", "ALIGNED", "--findings", p / ".conductor-cache/round-findings.json")
        (p / ".conductor-cache/round-findings.json").unlink()
        move(3, post_architect="pass", post_qa="pass", spec_alignment={"verdict": "ALIGNED"},
             review_budget=json.loads((p / "conductor-state.json").read_text())["review_budget"])
        agent("MODE: plan-only\nPlan the adder.")
        tool_write("docs/plans/add.md", PLAN)
        run("accept-plan", "--plan", "docs/plans/add.md")
        agent("MODE: implement-only\nPLAN: docs/plans/add.md\nBuild the adder.")
        tool_write("app.py", "def add(a, b):\n    if not isinstance(a, int):\n        raise TypeError(a)\n    return a + b\n")
        run("design", "--green")
        run("record")
        move(3, post_implementation="pass", builder_readback={"verdict": "PROCEED"},
             hardening={"status": "completed"}, adversarialReview={"status": "completed"})
        move(4)
        run("design", "--green")
        run("record")
        move(4, pre_release="pass", post_pentest="pass")
        check(f"end to end: {len(refusals)} refusals from an empty folder to pre_release", not refusals, refusals[:2])
        run("gate", "--gate", "pre_release")
        check("end to end: pre_release is satisfied and Phase 5 can start",
              not refusals and (move(5), not refusals)[1], refusals[:2])


if __name__ == "__main__":
    for name in ("CONDUCTOR_UNATTENDED", "SESSION_DIR"):
        os.environ.pop(name, None)
    for fn in [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]:
        try:
            fn()
        except Exception as exc:  # the rest of this group did not run: a failure, never a silent stop
            check(f"{fn.__name__} ran to its end", False, f"{type(exc).__name__}: {exc}")
    print(f"\n{COUNT[0] - len(FAILURES)}/{COUNT[0]} passed")
    sys.exit(1 if FAILURES else 0)
