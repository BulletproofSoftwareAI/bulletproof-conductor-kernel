#!/usr/bin/env python3
"""Tests for process version 2 in record-run.py (docs/DESIGN-GATE.md): design --lint, phase1-check, record-plan,
the builder that plans and builds in one session, and the pin of process_version.

Every case builds a throwaway git project and runs the recorder or the shipped hook launcher as a process. Each
refusal has an allowed twin. test_every_check_is_needed takes each check out of a throwaway copy of the kernel and
expects the cases of that check to fail.

Run: python3 tests/test-design-lint-and-plan.py
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

KERNEL = [Path(__file__).resolve().parent.parent]  # the copy under test
BUILDER = "conductor-dev:conductor-builder"
FAILURES, COUNT, QUIET = [], [0], [False]

TESTS = '''import sys
sys.path.insert(0, "src")
sys.dont_write_bytecode = True

def test_adds():
    import app
    assert app.add(1, 2) == 3

def test_refuses():
    import app
    assert app.clean("") is None

globals()[sys.argv[1]]()
'''
CODE = "def add(a, b): return a + b\ndef clean(x): return x or None\n"
PLAN = """# Readback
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
RULES = [{"id": "AC-1", "kind": "acceptance", "rule": "two whole numbers are added", "requirements": ["REQ-001"],
          "file": "tests/check.py", "test": "test_adds"},
         {"id": "SEC-1", "kind": "security", "rule": "an empty value is refused", "requirements": ["REQ-002"],
          "file": "tests/check.py", "test": "test_refuses"}]
TRACKER = {"requirements": [
    {"id": "REQ-001", "description": "The product adds (FR-1)", "todo_file": "TODO/01-add.md"},
    {"id": "REQ-002", "description": "The product refuses nothing at all (FR-2)", "todo_file": "TODO/02-clean.md"}]}
INTENT = {"objectives": [{"id": "obj-1", "goal": "add correctly", "priority": 1}],
          "trade_offs": [{"dimension_a": "speed", "dimension_b": "quality", "resolution": "quality first"}],
          "delegation_boundaries": {"autonomous": ["naming"], "human_in_loop": [], "human_only": ["release"]},
          "hard_limits": ["no secrets in code"]}
DONE = [{"step": "1.3", "agent": "conductor-kernel:ciso", "outcome": "success"}]
SOURCE = "# Product\n\n- FR-1: numbers are added\n- FR-2: an empty value is refused\n"
GATES = {"post_architect": "pass", "post_qa": "pass", "post_ciso": "pass", "post_extraction": "pass"}
PINS = ".conductor/runs/gate-status.json"
PLANS = ".conductor/runs/design-plans.json"
READY = ".conductor/runs/design-phase1.json"
ROUNDS = ".conductor/runs/review-rounds.json"
REVIEWED = json.loads((KERNEL[0] / "tests/fixtures/design-review/review-rounds.json").read_text())  # FAIL, then PASS


def check(name, cond, detail=""):
    COUNT[0] += 1
    if not QUIET[0]:
        print(("PASS  " if cond else "FAIL  ") + name + ("" if cond else f"  {str(detail)[:600]}"))
    if not cond:
        FAILURES.append(name)


def sh(*args, stdin=None, **env):
    p = subprocess.run([str(a) for a in args], input=stdin, capture_output=True, text=True, timeout=120,
                       env={**os.environ, **env})
    return p.returncode, p.stdout, p.stderr


def git(p, *args, **env):
    subprocess.run(["git", "-C", str(p), "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args],
                   check=True, capture_output=True, env={**os.environ, **env})


def commit(p, rel, text, at=None):
    put(p, rel, text)
    git(p, "add", "--", rel)
    when = {} if at is None else {"GIT_AUTHOR_DATE": f"{int(at)} +0000", "GIT_COMMITTER_DATE": f"{int(at)} +0000"}
    git(p, "commit", "-q", "-m", "change", **when)


def put(p, rel, value):
    path = p / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value if isinstance(value, bytes) else
                     (value if isinstance(value, str) else json.dumps(value)).encode())


def get(p, rel):
    return json.loads((p / rel).read_text()) if (p / rel).is_file() else {}


def state(version=2, phase=3, tier="STANDARD", vs=None, **extra):
    st = {"workflow_id": "w1", "initiated_at": "2026-12-22T00:00:00Z", "tier": tier, "domain": "dev",
          "current_phase": {"number": phase}, "verification_status": GATES if vs is None else vs,
          "spec_alignment": {"verdict": "ALIGNED"}, "intent": INTENT, "completed_tasks": DONE, **extra}
    return st if version is None else {**st, "process_version": version}


def design_file(p, rules):
    put(p, ".conductor/design.json", {"format": "bulletproof.design.v1", "none": {"privacy": "holds no personal data"},
                                      "run": {"argv": [sys.executable, "{file}", "{test}"], "timeout_s": 20}, "rules": rules})


def project(tmp, st=None):
    p = Path(tmp) / "proj"
    put(p, "src/app.py", "")
    put(p, "tests/check.py", TESTS)
    put(p, "PRD.md", SOURCE)
    put(p, "BRD-tracker.json", TRACKER)
    put(p, ".conductor/checks.json", {"format": "bulletproof.checks.v1", "checks": {
        "test": {"argv": [sys.executable, "-c", "pass"]}}})
    design_file(p, RULES)
    put(p, "TODO/00-link-matrix.md", "# Link Matrix\n\n| Link ID | Source | Element | Destination | Type | Spec Status |\n"
        "|---|---|---|---|---|---|\n| L-1 | Cleaning | Add | /add | internal | 01-add.md |\n"
        "| L-2 | Adding | Help | https://example.invalid | external | none |\n| L-3 | /old | - | /add | Redirect | 01-add.md |\n")
    put(p, "TODO/00-page-inventory.md", "# Page Inventory\n\n| Page | Spec File | BRD Requirement |\n|---|---|---|\n"
        "| Adding | 01-add.md | REQ-001 |\n| Cleaning | 02-clean.md | REQ-002 |\n")
    put(p, "TODO/00-brd-mapping.md", "# Mapping\n\n| REQ ID | Spec File |\n|---|---|\n| REQ-001 | 01-add.md |\n| REQ-002 | 02-clean.md |\n")
    put(p, "TODO/01-add.md", "# Add\n\n**BRD-REQ**: REQ-001\n\nFR-001 AC-001: see [clean](02-clean.md#top), "
        "[the route](/add) and [a site](https://example.invalid/x.md).\n\n- [ ] No placeholder text (Lorem ipsum, TBD)\n")
    put(p, "TODO/02-clean.md", "# Clean\n\n**BRD-REQ**: REQ-002\n")
    put(p, "docs/architecture.md", "# Structure\n\nREQ-001 is in `01-add.md`, REQ-002 in `02-clean.md`.\n")
    put(p, "docs/security-review.md", "# Threats\n\n- An empty value reaches the store: SEC-1\n")
    put(p, "conductor-state.json", st or state())
    git(p, "init", "-q")
    git(p, "add", "-A")
    git(p, "commit", "-q", "-m", "base")
    return p


def rr(p, *args):
    return sh(sys.executable, KERNEL[0] / "scripts" / "record-run.py", *args, "--project", p)


def launch(payload, *args):
    """(decision, reason) of the shipped launcher."""
    code, out, err = sh("bash", KERNEL[0] / "hooks" / "scripts" / "code-gate-runs.sh", *args, stdin=json.dumps(payload))
    data = json.loads(out) if out.strip() else {}
    hso = data.get("hookSpecificOutput") or {}
    return hso.get("permissionDecision") or data.get("decision"), \
        hso.get("permissionDecisionReason") or data.get("reason") or str(data.get("systemMessage") or "") + err


def before_write(p, new):
    return launch({"tool_name": "Write", "tool_input": {"file_path": str(p / "conductor-state.json"),
                                                        "content": json.dumps(new)}}, "--pre")


def landed(p, new):
    put(p, "conductor-state.json", new)
    return launch({"tool_name": "Write", "tool_input": {"file_path": str(p / "conductor-state.json")}})


def dispatch(p, prompt="MODE: plan-and-implement\nPLAN-TO: docs/plans/add.md\nBuild it.", rounds=REVIEWED):
    """With a passed design review of this run on record, for this call only; `rounds` is another record or None."""
    st = get(p, "conductor-state.json")
    if rounds is not None:
        run = {k: st[k] for k in ("workflow_id", "initiated_at") if k in st}
        put(p, ROUNDS, {**rounds, "run": run} if rounds is REVIEWED else rounds)
    try:
        return launch({"tool_name": "Agent", "cwd": str(p), "tool_input": {"subagent_type": BUILDER, "prompt": prompt}},
                      "--dispatch")
    finally:
        (p / ROUNDS).unlink(missing_ok=True)


def record_plan(p, text=PLAN, plan="docs/plans/add.md"):
    if text is not None:
        put(p, plan, text)
    return rr(p, "record-plan", "--plan", plan)


# ---------- design --lint ----------

def edit(rel, old, new):
    def change(p):
        text = (p / rel).read_text()
        assert old in text, (rel, old)
        put(p, rel, text.replace(old, new, 1))
    return change


def rules(change):
    return lambda p: design_file(p, [{**r, **change.get(r["id"], {})} for r in RULES])


def tracker(**entry):
    return lambda p: put(p, "BRD-tracker.json", {"requirements": [{**TRACKER["requirements"][0], **entry},
                                                                  TRACKER["requirements"][1]]})


MATRIX, PAGES = "TODO/00-link-matrix.md", "TODO/00-page-inventory.md"


def more(*rows):
    return lambda p: put(p, MATRIX, (p / MATRIX).read_text() + "".join(f"| {r} |\n" for r in rows))


FAULTS = {
    "no requirement mapping": (lambda p: (p / "TODO/00-brd-mapping.md").unlink(), "TODO/00-brd-mapping.md is missing"),
    "no page inventory": (lambda p: (p / PAGES).unlink(), "TODO/00-page-inventory.md is missing"),
    "no link matrix": (lambda p: (p / MATRIX).unlink(), "TODO/00-link-matrix.md is missing"),
    "a link without a destination": (edit(MATRIX, "| /add | Redirect", "| | Redirect"), "the link L-3 has no destination"),
    "a page without a way out": (edit(MATRIX, "| Adding | Help", "| Footer | Help"), "the page Adding is a dead end"),
    "a page that only links to itself": (edit(MATRIX, "https://example.invalid | external | none", "/add | internal | 01-add.md"), "the page Adding is a dead end"),
    "a redirect to itself": (edit(MATRIX, "| /old |", "| /add |"), "redirect to each other for ever: adding"),
    "redirects in a circle": (more("L-4 | /add | - | /clean | Redirect | 02-clean.md", "L-5 | Cleaning | - | /add | Redirect | 01-add.md"), "for ever: adding, cleaning"),
    "a requirement without a rule": (rules({"AC-1": {"requirements": []}}), "REQ-001: no rule"),
    "a rule for an unknown requirement": (rules({"AC-1": {"requirements": ["REQ-001", "REQ-9"]}}), "AC-1: names the requirement REQ-9"),
    "a requirement without a file": (tracker(todo_file=None), "REQ-001: todo_file"),
    "a requirement whose file is not there": (tracker(todo_file="TODO/09-gone.md"), "REQ-001: todo_file 'TODO/09-gone.md'"),
    "a file that names another requirement": (edit("TODO/01-add.md", "REQ-001", "REQ-0012"), "TODO/01-add.md does not name it"),
    "an orphan file": (lambda p: put(p, "TODO/03-extra.md", "# Extra\n"), "TODO/03-extra.md: orphan"),
    "a dead link": (edit("TODO/01-add.md", "02-clean.md", "05-none.md"), "dead link to 05-none.md"),
    "a link out of the project": (edit("TODO/01-add.md", "02-clean.md#top", "../../"), "dead link to ../../"),
    "a map that names a missing file": (edit("TODO/00-link-matrix.md", "01-add.md", "07-none.md"), "dead link to 07-none.md"),
    "a link without a specification": (edit("TODO/00-link-matrix.md", "01-add.md", "missing"), "the link L-1 names no specification"),
    "a placeholder in a document": (edit("TODO/02-clean.md", "# Clean", "# Clean\n\nThe text is TBD."), "TODO/02-clean.md:3: placeholder"),
    "a placeholder in a rule": (rules({"SEC-1": {"rule": "the limit is TBD"}}), "SEC-1: placeholder"),
    "a placeholder in a requirement": (tracker(description="Lorem ipsum"), "REQ-001: placeholder"),
    "a rule's text in a second document": (edit("docs/security-review.md", "# Threats", "# Threats\n\nAn *empty* value\nis refused."), "repeats the text of rule SEC-1"),
    "no architecture": (lambda p: (p / "docs/architecture.md").unlink(), "docs/architecture.md is missing"),
    "no security review": (lambda p: (p / "docs/security-review.md").unlink(), "docs/security-review.md is missing"),
    "an unknown rule id": (edit("docs/security-review.md", "SEC-1", "SEC-7"), "unknown rule id SEC-7"),
}


def test_lint_clean():
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        code, out, err = rr(p, "design", "--lint")
        check("lint: a clean design passes", code == 0 and "0 fault(s)" in out, out + err)
        named = [x for x in out.splitlines() if x.startswith("CHECKED ")]
        check("lint: the output names each check it did", len(named) == 12 and "NOT VERIFIED" not in out and all(w in out for w in (
            "maps exist", "has a todo_file", "todo_file exists", "names its requirement", "placeholder", "has a destination",
            "has a specification", "orphan", "circular links", "dead-end pages", "has a rule", "second document")), out)
        check("lint: it records nothing", not (p / ".conductor/runs/design-red.json").exists())
        code, out, err = rr(p, "design", "--red")
        check("lint: --red on a clean design records the failing tests", code == 0 and "2 red" in out, out + err)


def test_lint_pages():
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        more("L-4 | Adding | Clean | /clean | internal | 02-clean.md")(p)
        code, out, err = rr(p, "design", "--lint")
        check("lint: pages that link to each other are no circle", code == 0 and "0 fault(s)" in out, out + err)
        put(p, PAGES, "# Page Inventory\n\nThe product has no pages.\n")
        code, out, err = rr(p, "design", "--lint")
        check("lint: an inventory without pages is said to be not verified", code == 0 and "not verified by script: dead-end pages" in out
              and "CHECKED dead-end" not in out and "CHECKED circular" in out, out + err)
        edit(MATRIX, "| /old |", "| /add |")(p)
        code, out, err = rr(p, "design", "--lint")
        check("lint: redirects are judged without pages too", code == 1 and "for ever: /add" in out, out + err)
        (p / PAGES).unlink()
        out = rr(p, "design", "--lint")[1]
        check("lint: what a missing map keeps from being checked is not named as checked", "CHECKED circular" not in out and
              "CHECKED dead-end" not in out, out)


def test_lint_faults():
    for name, (change, want) in FAULTS.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t)
            change(p)
            code, out, err = rr(p, "design", "--lint")
            check(f"lint: {name}", code == 1 and want in out and "1 fault(s)" in out, out + err)


def test_lint_in_red():
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        FAULTS["an orphan file"][0](p)
        code, out, err = rr(p, "design", "--red")
        check("lint: --red refuses a faulty design and runs no test", code == 1 and "orphan" in out and
              not (p / ".conductor/runs/design-red.json").exists(), out + err)
        put(p, "conductor-state.json", state(None))
        code, out, err = rr(p, "design", "--red")
        check("lint: version 1 --red does not look at it", code == 0 and "2 red" in out and "orphan" not in out, out + err)
        code, out, err = rr(p, "design", "--lint")
        check("lint: the command is for version 2 only", code == 2 and "process_version 2" in err, out + err)


def test_lint_damaged():
    for name, change in {
            "no requirements file": lambda p: (p / "BRD-tracker.json").unlink(),
            "a requirements file that is no JSON": lambda p: put(p, "BRD-tracker.json", "{"),
            "a requirements file without requirements": lambda p: put(p, "BRD-tracker.json", {"requirements": []}),
            "two requirements with one id": lambda p: put(p, "BRD-tracker.json", {"requirements": [TRACKER["requirements"][0]] * 2}),
            "a requirement that is no object": lambda p: put(p, "BRD-tracker.json", {"requirements": ["REQ-001"]}),
            "a document that is no text": lambda p: put(p, "TODO/02-clean.md", b"\xff\xfe\x00REQ-002"),
            "an architecture that is no text": lambda p: put(p, "docs/architecture.md", b"\xff\xfe\x00"),
            "a damaged design": lambda p: put(p, ".conductor/design.json", "{"),
            "no design": lambda p: (p / ".conductor/design.json").unlink()}.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t)
            change(p)
            codes = [rr(p, "design", which)[0] for which in ("--lint", "--red")]
            check(f"lint: {name} is refused, also by --red", codes == [2, 2], codes)


# ---------- phase1-check ----------

def phase1(p, source="PRD.md"):
    return rr(p, "phase1-check", "--source", source)


def ready(p):
    return get(p, READY).get("workflows", {}).get("w1")


def in_state(**over):
    return lambda p: put(p, "conductor-state.json", state(phase=1, **over))


GAPS = {
    "a requirement that was left out": (lambda p: put(p, "PRD.md", SOURCE + "- FR-3: more\n"), "FR-3 of PRD.md"),
    "a requirement with another prefix left out": (lambda p: put(p, "PRD.md", SOURCE + "- **SEC-03**: more\n"), "SEC-03 of PRD.md"),
    "a requirement without a description": (tracker(description=" ", source_id="FR-1"), "REQ-001 has no description"),
    "no intent": (in_state(intent=None), "intent.objectives"),
    "an objective without a goal": (in_state(intent={**INTENT, "objectives": [{"id": "obj-1"}]}), "intent.objectives"),
    "trade-offs not filled in": (in_state(intent={**INTENT, "trade_offs": [{"resolution": "TBD"}]}), "intent.trade_offs"),
    "empty boundaries": (in_state(intent={**INTENT, "delegation_boundaries": {"autonomous": [], "human_in_loop": [], "human_only": []}}), "intent.delegation_boundaries"),
    "no hard limits": (in_state(intent={**INTENT, "hard_limits": []}), "intent.hard_limits"),
    "no security rule": (lambda p: design_file(p, RULES[:1]), "no security rule"),
    "no design file": (lambda p: (p / ".conductor/design.json").unlink(), "no security rule"),
    "no security review": (lambda p: (p / "docs/security-review.md").unlink(), "docs/security-review.md is missing"),
    "no session of the security officer": (in_state(completed_tasks=[{"agent": "conductor-dev:conductor-qa", "outcome": "success"}]), "no finished session"),
    "a failed session of the security officer": (in_state(completed_tasks=[{**DONE[0], "outcome": "failed"}]), "no finished session"),
}


def test_phase1_ready():
    with tempfile.TemporaryDirectory() as t:
        p = project(t, state(phase=1))
        design_file(p, [{k: v for k, v in r.items() if k not in ("file", "test")} for r in RULES])
        code, out, err = phase1(p)
        rec = ready(p) or {}
        check("phase 1: ready, also while the rules have no tests yet", code == 0 and "PHASE 1 READY" in out and "NOT VERIFIED" not in out, out + err)
        check("phase 1: the record has the documented fields", get(p, READY).get("format") == "bulletproof.design-phase1.v1" and sorted(rec) == [
            "checked_at", "not_verified_by_script", "phase1_ready", "requirements", "security_plan", "security_review_sha256", "security_rules", "source",
            "tracker_sha256", "workflow"] and rec["phase1_ready"] is True and rec["not_verified_by_script"] == [], rec)
        first = {"format": "bulletproof.design.v1", "rules": [{"id": "SEC-1", "kind": "security", "rule": "an empty value is refused"}]}
        put(p, ".conductor/design.json", first)
        check("phase 1: a design without a run command and requirement ids is enough", phase1(p)[0] == 0 and ready(p)["security_rules"] == ["SEC-1"], phase1(p))
        for which in ("--lint", "--red", "--green"):
            code, out, err = rr(p, "design", which)
            check(f"phase 1: but not for design {which}", code == 2 and "run.argv" in err, out + err)
        got = before_write(p, state(phase=3))
        check("phase 1: nor for Phase 3", got[0] == "deny" and "run.argv" in got[1], got)
        put(p, "conductor-state.json", state(phase=1, completed_tasks=[], agent_instances=[{"agent": "ciso", "status": "completed"}]))
        check("phase 1: a completed agent instance is a session too", phase1(p)[0] == 0)
        put(p, "conductor-state.json", state(None, phase=1))
        code, out, err = phase1(p)
        check("phase 1: the command is for version 2 only", code == 2 and "process_version 2" in err, out + err)


def test_phase1_gaps():
    for name, (change, want) in GAPS.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t, state(phase=1))
            first = phase1(p)[0]
            change(p)
            code, out, err = phase1(p)
            check(f"phase 1: {name} is refused and the earlier record goes",
                  first == 0 and code == 1 and want in out and ready(p) is None, out + err)


def test_phase1_unnumbered():
    for name, text, want in (("without numbers", "# Product\n\nNumbers are added.\n", "they have no numbers"),
                             ("numbered in part", SOURCE + "\nIt must be quick.\n", "line(s) 6")):
        with tempfile.TemporaryDirectory() as t:
            p = project(t, state(phase=1))
            put(p, "PRD.md", text)
            code, out, err = phase1(p)
            said = (ready(p) or {}).get("not_verified_by_script") or [""]
            check(f"phase 1: a source {name} says so, on screen and in the record",
                  code == 0 and "not verified by script" in out and want in out and want in said[0], out + err)


def test_phase1_damaged():
    for name, change in {
            "no source": lambda p: (p / "PRD.md").unlink(),
            "an empty source": lambda p: put(p, "PRD.md", " \n"),
            "a source that is no text": lambda p: put(p, "PRD.md", b"\xff\xfe\x00"),
            "a damaged requirements file": lambda p: put(p, "BRD-tracker.json", "{"),
            "a damaged design": lambda p: put(p, ".conductor/design.json", "{"),
            "a damaged state": lambda p: put(p, "conductor-state.json", "{"),
            "a damaged record": lambda p: put(p, READY, "{")}.items():
        with tempfile.TemporaryDirectory() as t:
            p = project(t, state(phase=1))
            change(p)
            code, out, err = phase1(p)
            check(f"phase 1: {name} is refused", code == 2 and "READY" not in out, out + err)


# ---------- plan-and-implement ----------

def test_dispatch():
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        check("dispatch: refused without the failing tests", "no recorded run before the code" in dispatch(p)[1], dispatch(p))
        rr(p, "design", "--red")
        check("dispatch: STANDARD in version 2 plans and builds in one session", dispatch(p)[0] is None, dispatch(p))
        mine = {"workflow_id": "w1", "initiated_at": "2026-12-22T00:00:00Z"}
        failed = json.loads(json.dumps({**REVIEWED, "run": mine}))
        gate = failed["review_budget"]["gates"]["2:design_review"]
        gate["history"], gate["rounds_used"] = gate["history"][:1], 1
        gate.pop("source_round")
        gate["findings"][0]["resolved"] = False
        for name, rounds in {"without a recorded design review, its gates written by hand": None, "after a design review that failed": failed,
                             "on another run's design review": {**REVIEWED, "run": {**mine, "workflow_id": "w9"}},
                             "on a damaged record of reviews": "{"}.items():
            got = dispatch(p, rounds=rounds)
            check(f"dispatch: refused {name}", got[0] == "deny" and "no design review of this run is on record as passed" in got[1], got)
        for name, st, want in (
                ("version 1", state(None), "names no accepted plan"),
                ("MAJOR", state(tier="MAJOR"), "names no accepted plan"),
                ("CRITICAL", state(tier="CRITICAL"), "names no accepted plan"),
                ("an unknown tier", state(tier="standard"), "names no accepted plan"),
                ("Phase 2", state(phase=2), "does not say Phase 3"),
                ("a design gate that was skipped", state(vs={**GATES, "post_ciso": "skipped"}), "post_ciso not passed"),
                ("a design gate that is missing", state(vs={k: v for k, v in GATES.items() if k != "post_qa"}), "post_qa not passed"),
                ("no alignment", state(spec_alignment={"verdict": "GAPS"}), "spec_alignment not passed")):
            put(p, "conductor-state.json", st)
            got = dispatch(p)
            check(f"dispatch: refused for {name}", got[0] == "deny" and want in got[1], got)
        put(p, "conductor-state.json", state())
        for name, lines in {"no PLAN-TO": "", "two PLAN-TO": "PLAN-TO: a.md\nPLAN-TO: b.md", "a file outside": "PLAN-TO: ../a.md",
                            "an absolute file": "PLAN-TO: /a.md", "an option": "PLAN-TO: -a.md", "an empty PLAN-TO": "PLAN-TO:"}.items():
            got = dispatch(p, f"MODE: plan-and-implement\n{lines}\nBuild it.")
            check(f"dispatch: refused with {name}", got[0] == "deny" and "needs one line `PLAN-TO" in got[1], got)
        got = dispatch(p, "MODE: implement-only\nPLAN-TO: docs/plans/add.md")
        check("dispatch: another mode still needs an accepted plan", got[0] == "deny" and "names no accepted plan" in got[1], got)
        put(p, PINS, {"_tier:conductor-state.json": "MAJOR"})
        got = dispatch(p)
        check("dispatch: a tier pinned as MAJOR stays so", got[0] == "deny" and "names no accepted plan" in got[1], got)
        put(p, PINS, "{")
        got = dispatch(p)
        check("dispatch: refused when the pins cannot be read", got[0] == "deny" and "cannot be read" in got[1], got)


# ---------- record-plan and post_implementation ----------

def built(t, plan=True, st=None, at=None):
    """A project whose code is committed, tested and recorded, after the plan if there is one."""
    p = project(t, st)
    rr(p, "design", "--red")
    if plan:
        record_plan(p)
    commit(p, "src/app.py", CODE, at)
    rr(p, "design", "--green")
    rr(p, "record")
    return p


def closing(p):
    return rr(p, "gate", "--gate", "post_implementation")


def test_record_plan():
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        rr(p, "design", "--red")
        code, out, err = record_plan(p)
        rec = get(p, PLANS)
        check("plan: recorded, and said not to be approved", code == 0 and "PLAN_RECORDED" in out and "not approved" in out, out + err)
        check("plan: stored as self-recorded, never as accepted", rec.get("plans") == {} and
              sorted(rec["self_recorded"]["docs/plans/add.md"]) == ["recorded_at", "sha256", "workflow"], rec)
        got = dispatch(p, "MODE: implement-only\nPLAN: docs/plans/add.md")
        check("plan: a self-recorded plan does not pass for an accepted one", got[0] == "deny" and "is not accepted" in got[1], got)
        check("plan: the same plan again keeps its first time", record_plan(p)[0] == 0 and get(p, PLANS) == rec)
        check("plan: other text under its name is refused", record_plan(p, PLAN.replace("One function.", "Two functions."))[0] == 2 and get(p, PLANS) == rec)
        put(p, "docs/plans/add.md", PLAN)
        code = rr(p, "accept-plan", "--plan", "docs/plans/add.md")[0]
        check("plan: accepting one keeps the builder's record", code == 0 and get(p, PLANS).get("self_recorded") == rec["self_recorded"])
        for name, text in {"an open question": PLAN.replace("None.", "Which port?"), "a missing heading": PLAN.replace("## Files\nsrc/app.py\n", ""),
                           "an empty heading": PLAN.replace("One function.\n", "")}.items():
            check(f"plan: {name} is refused", record_plan(p, text, "docs/plans/b.md")[0] == 2)
        put(p, PLANS, {"format": "bulletproof.design-plans.v1", "plans": {}, "self_recorded": []})
        check("plan: a damaged record is refused", record_plan(p)[0] == 2)
        put(p, "conductor-state.json", state(None))
        code, out, err = record_plan(p, plan="docs/plans/c.md")
        check("plan: the command is for version 2 only", code == 2 and "process_version 2" in err, out + err)


def test_gate_plan():
    with tempfile.TemporaryDirectory() as t:
        p = built(t)
        code, out, err = closing(p)
        check("gate: a plan from before the code satisfies it", code == 0 and "recorded by its builder, not approved" in out, out + err)
        got = before_write(p, state(vs={**GATES, "post_implementation": "pass"}))
        check("gate: the hook lets the state be set", got[0] is None, got)
        put(p, "conductor-state.json", state(tier="MAJOR"))
        code, out, err = closing(p)
        check("gate: on MAJOR a builder's own record does not count", code == 1 and "no plan is on record" in out, out + err)
        put(p, "conductor-state.json", state())
        put(p, "docs/plans/add.md", PLAN + "\nchanged")
        code, out, err = closing(p)
        check("gate: a plan changed after it was recorded is refused", code == 1 and "not as it was recorded" in out, out + err)
        put(p, "docs/plans/add.md", PLAN)
        put(p, PLANS, "{")
        code, out, err = closing(p)
        check("gate: a damaged record of plans is refused", code == 1 and "design-plans.json" in out, out + err)


def test_gate_no_plan():
    with tempfile.TemporaryDirectory() as t:
        p = built(t, plan=False)
        code, out, err = closing(p)
        check("gate: refused without a plan", code == 1 and "no plan is on record" in out, out + err)
        got = before_write(p, state(vs={**GATES, "post_implementation": "pass"}))
        check("gate: the hook refuses it too", got[0] == "deny" and "no plan is on record" in got[1], got)
        put(p, "conductor-state.json", state(None))
        code, out, err = closing(p)
        check("gate: version 1 asks for no plan", code == 0 and "plan" not in out, out + err)


def test_gate_late_plan():
    with tempfile.TemporaryDirectory() as t:
        p = built(t, plan=False, at=time.time() - 60)
        record_plan(p)
        code, out, err = closing(p)
        check("gate: a plan recorded after the code is refused", code == 1 and "later than the first commit with code" in out, out + err)
        red = get(p, ".conductor/runs/design-red.json")
        for entry in red["rules"].values():
            entry["code"]["commit"] = "0" * 40
        put(p, ".conductor/runs/design-red.json", red)
        code, out, err = closing(p)
        check("gate: refused when the history cannot be read", code == 1 and "SATISFIED" not in out, out + err)
    with tempfile.TemporaryDirectory() as t:
        p = project(t)
        rr(p, "design", "--red")
        for rel in ("tests/test_more.py", "docs/notes.md", "TODO/01-add.md"):
            commit(p, rel, (p / rel).read_text() + "\n" if (p / rel).exists() else "x = 1\n", time.time() - 60)
        record_plan(p)
        commit(p, "src/app.py", CODE)
        rr(p, "design", "--green")
        rr(p, "record")
        code, out, err = closing(p)
        check("gate: commits of tests and documents before the plan are no code", code == 0, out + err)


# ---------- the pin of process_version ----------

def test_pin():
    with tempfile.TemporaryDirectory() as t:
        p = project(t, state(phase=1))
        (p / ".conductor/checks.json").unlink()
        (p / ".conductor/design.json").unlink()
        (p / "conductor-state.json").unlink()
        got = before_write(p, state(phase=1))
        check("pin: a new workflow may start with version 2", got[0] is None, got)
        landed(p, state(phase=1))
        check("pin: stored beside the tier, also before the project has a design", get(p, PINS) == {
            "_tier:conductor-state.json": "STANDARD",
            "_process_version:conductor-state.json": {"version": 2, "workflows": ["w1", "2026-12-22T00:00:00Z"]}}, get(p, PINS))
        check("pin: a write that keeps it passes", before_write(p, state(phase=1, note="x"))[0] is None)
        for name, new in {"changed to 1": state(1, phase=1), "removed": state(None, phase=1),
                          "removed by a run that gets another id": state(None, phase=1, workflow_id="w2")}.items():
            got = before_write(p, new)
            check(f"pin: {name} is refused before the write", got[0] == "deny" and "PROCESS VERSION REFUSED" in got[1], got)
            got = landed(p, new)
            check(f"pin: {name} is refused after the write, and the pin stays",
                  got[0] == "block" and get(p, PINS)["_process_version:conductor-state.json"]["version"] == 2, got)
        check("pin: a write may put it back", before_write(p, state(phase=1))[0] is None)
        code, out, err = closing(p)
        check("pin: the gate command refuses the changed state too", code == 1 and "began with process version 2" in out, out + err)
        other = state(None, phase=0, workflow_id="w9", initiated_at="2026-12-30T00:00:00Z")
        check("pin: a new workflow may have another version", before_write(p, other)[0] is None and landed(p, other)[0] is None)


def test_pin_renamed():
    """A run keeps its version under each name it had, also after the file named other runs."""
    later = {"workflow_id": "w2", "initiated_at": "2026-12-23T00:00:00Z"}
    for was, now in ((None, 2), (2, None)):
        for steps in ([{"workflow_id": "w2"}, later], [later], [later, {**later, "workflow_id": "w3"}]):
            with tempfile.TemporaryDirectory() as t:
                p = project(t, state(was, phase=1))
                ok = [landed(p, state(was, phase=1, **names))[0] for names in ({}, *steps)]
                check(f"pin: the control, a run of version {was or 1} is renamed in {len(steps)} step(s) and goes on", ok == [None] * len(ok), ok)
                got = before_write(p, state(was, phase=1))
                check("pin: back under its first name with its own version", got[0] is None, got)
                got = before_write(p, state(now, phase=1))
                check(f"pin: back under its first name as version {now or 1} is refused", got[0] == "deny" and "began with process version" in got[1], got)
                got = landed(p, state(now, phase=1))
                check("pin: and after the write", got[0] == "block" and "began with process version" in got[1], got)
                got = before_write(p, state(now, phase=1, workflow_id="w9", initiated_at="2026-12-30T00:00:00Z"))
                check("pin: a new workflow may still have another", got[0] is None, got)
    with tempfile.TemporaryDirectory() as t:
        p = project(t, state(phase=1))
        put(p, PINS, {"_process_version:conductor-state.json#1": {"version": 1}})
        got = before_write(p, state(phase=1, note="x"))
        check("pin: a damaged list of earlier names refuses version 2", got[0] == "deny" and "cannot be read" in got[1], got)


def test_pin_added():
    with tempfile.TemporaryDirectory() as t:
        p = project(t, state(None, phase=1))
        got = before_write(p, state(phase=1))
        check("pin: version 2 is not added to a run of version 1", got[0] == "deny" and "process version 1" in got[1], got)
        landed(p, state(None, phase=1))
        got = landed(p, state(phase=1))
        check("pin: nor behind the first hook's back", got[0] == "block" and "began with process version 1" in got[1], got)
        code, out, err = rr(p, "design", "--lint")
        check("pin: the commands of version 2 refuse it", code == 2 and "began with process version 1" in err, out + err)


def test_pin_damaged():
    with tempfile.TemporaryDirectory() as t:
        p = project(t, state(phase=1))
        for bad in ("2", 2.0, True, None, 3, [2]):
            (p / PINS).unlink(missing_ok=True)
            got = before_write(p, {**state(phase=1, workflow_id="w3", initiated_at="2026-12-31T00:00:00Z"), "process_version": bad})
            check(f"pin: {bad!r} is no version", got[0] == "deny" and "must be the number 1 or 2" in got[1], got)
        for bad in ("{", "[]", json.dumps({"_process_version:conductor-state.json": 2})):
            put(p, PINS, bad)
            got = before_write(p, state(phase=1, note="x"))
            check(f"pin: version 2 is refused on damaged bookkeeping ({bad[:12]})", got[0] == "deny" and "cannot be read" in got[1], got)
        put(p, "conductor-state.json", state(None, phase=1))
        put(p, PINS, "{")
        check("pin: version 1 goes on as before", before_write(p, state(None, phase=1, note="x"))[0] is None)


# ---------- each check is needed ----------

MUTANTS = [  # (what goes, the text in record-run.py, what takes its place, the cases that must fail then)
    ("lint: requirement without a rule", 'for x in requirements if x["id"] not in ruled]', "for x in []]", test_lint_faults),
    ("lint: unknown requirement", 'for q in r.get("requirements", []) if q not in items]', "for q in []]", test_lint_faults),
    ("lint: missing file", 'faults.append(f"{rid}: {exc}")\n            continue', "continue", test_lint_faults),
    ("lint: file without the id", "if not _names(read(rel), rid):", "if False:", test_lint_faults),
    ("lint: orphans", "for rel in specs if rel not in maps", "for rel in [] if rel not in maps", test_lint_faults),
    ("lint: dead links", "for t, folders in places.items() if not any(", "for t, folders in {}.items() if not any(", test_lint_faults),
    ("lint: links stay inside", "and root in ((f / t).resolve(), *(f / t).resolve().parents)", "", test_lint_faults),
    ("lint: link matrix", "elif matrix and", "elif False and", test_lint_faults),
    ("lint: placeholders", "for n in _placeholders(text)]", "for n in []]", test_lint_faults),
    ("lint: placeholders in rules", "for rid, text in worded if", "for rid, text in [] if", test_lint_faults),
    ("lint: same rule text", 'and _plain(r["rule"]) in plain]', "and False]", test_lint_faults),
    ("lint: unknown rule ids", "for x in dict.fromkeys(found) if", "for x in [] if", test_lint_faults),
    ("lint: maps exist", "for rel in DESIGN_MAPS if rel not in texts]", "for rel in []]", test_lint_faults),
    ("lint: destination", "        if not to:\n            faults.append(", "        if not to:\n            str(", test_lint_faults),
    ("lint: dead ends", "for name in pages if not out[name]]", "for name in []]", test_lint_faults),
    ("lint: a link to itself is no way out", "if to != page:", "if True:", test_lint_faults),
    ("lint: circular links", "for a in reach if a in reach[a]}", "for a in []}", test_lint_faults),
    ("lint: only redirects are circular", "            if redirect:\n", "            if True:\n", test_lint_pages),
    ("lint: no pages", "unverified = [] if pages else [", "unverified = [] if True else [", test_lint_pages),
    ("phase 1: no run command needed", '(_design_data(project) or {"rules": []})', '(load_design(project) or {"rules": []})', test_phase1_ready),
    ("lint: missing map is said", 'for what in ("dead-end pages", "circular links")]', "for what in ()]", test_lint_pages),
    ("lint: called by --red", 'if args.run != "green" and path', 'if args.run == "lint" and path', test_lint_in_red),
    ("lint: two requirements with one id", "or len(set(ids)) != len(ids)", "", test_lint_damaged),
    ("phase 1: numbers", "for x in ids if not _names(held, x)]", "for x in []]", test_phase1_gaps),
    ("phase 1: descriptions", 'if not (isinstance(x.get("description"), str) and x["description"].strip())]', "if False]", test_phase1_gaps),
    ("phase 1: intent", 'faults += _intent_gaps(state.get("intent"))', "pass", test_phase1_gaps),
    ("phase 1: security rule", "if not security:", "if False:", test_phase1_gaps),
    ("lint: design documents", "for rel in DESIGN_DOCS if rel not in texts]", "for rel in []]", test_lint_faults),
    ("phase 1: security session", "if not _security_session(state):", "if False:", test_phase1_gaps),
    ("phase 1: earlier record", "save(None)  #", "pass  #", test_phase1_gaps),
    ("phase 1: source without numbers", 'return [], [f"the requirements of {source}: they have no numbers"]', "return [], []", test_phase1_unnumbered),
    ("phase 1: source numbered in part", 'without a number"] if loose else []', 'without a number"] if False else []', test_phase1_unnumbered),
    ("dispatch: version", "_pinned_version(project, path.name, state) == 2 and \\\n            _tier_of", "True and \\\n            _tier_of", test_dispatch),
    ("dispatch: tier", '_tier_of(state) == "STANDARD" and _pinned_tier', "True and _pinned_tier", test_dispatch),
    ("dispatch: pinned tier", '_pinned_tier(project, path.name) in (None, "STANDARD")', "True", test_dispatch),
    ("dispatch: design gates", "for g in DESIGN_GATES if", "for g in () if", test_dispatch),
    ("dispatch: alignment", 'if aligned.get("verdict") == "ALIGNED"', "if True", test_dispatch),
    ("dispatch: recorded design review", '.design_review_passed(state, str(project)):', ".design_review_passed(state, str(project)) and False:", test_dispatch),
    ("dispatch: PLAN-TO", "return reasons if ok else", "return reasons if True else", test_dispatch),
    ("plan: whole plan", 'sections["questions"].strip(" .-*").casefold() != "none"', "False", test_record_plan),
    ("plan: other text", 'elif old.get("sha256") != _sha(full):', "elif False:", test_record_plan),
    ("gate: a plan is needed", "    if not found:\n", "    if not found:\n        return [], []\n    if not found:\n", test_gate_no_plan),
    ("gate: only STANDARD", 'if _tier_of(state) == "STANDARD":\n        found', "if True:\n        found", test_gate_plan),
    ("gate: plan unchanged", '"plan")) != entry.get("sha256"):\n        return [f"the plan', '"plan")) == "":\n        return [f"the plan', test_gate_plan),
    ("gate: plan before code", "if began is not None and int(at) > began:", "if False:", test_gate_late_plan),
    ("gate: tests are no code", "if any(_is_code(n, tests) for n in names):", "if names:", test_gate_late_plan),
    ("pin: compared", 'and pin["version"] != version:', "and False:", test_pin),
    ("pin: version on disk", "_known_version(before) not in (None, version):", "False:", test_pin_added),
    ("pin: stored", 'seen[f"_process_version:{state_name}"] = began', "pass", test_pin),
    ("pin: earlier names", '_keep_names(seen, f"_process_version:{state_name}", began["workflows"])', "pass", test_pin_renamed),
    ("pin: start time", 'set(_identities(state) or [""]))', 'set((_identities(state) or [""])[:1]))', test_pin),
    ("pin: number only", "if type(version) is not int or version not in (1, 2):", "if version not in (1, 2):", test_pin_damaged),
    ("pin: damaged", "if version == 2 and (pins is None or", "if False and (pins is None or", test_pin_damaged),
]


def test_every_check_is_needed():
    here, source = KERNEL[0], (KERNEL[0] / "scripts" / "record-run.py").read_text()
    with tempfile.TemporaryDirectory() as t:
        copy = Path(t) / "kernel"
        for part in ("scripts", "hooks", "schemas"):
            shutil.copytree(here / part, copy / part)
        shutil.copy(here / "gates.yaml", copy / "gates.yaml")
        for name, old, new, cases in MUTANTS:
            if source.count(old) != 1:
                check(f"without the check, a case fails ({name})", False, f"{source.count(old)} places hold {old!r}")
                continue
            (copy / "scripts" / "record-run.py").write_text(source.replace(old, new))
            kept, count = FAILURES[:], COUNT[0]
            KERNEL[0], QUIET[0] = copy, True
            try:
                cases()
                failed = FAILURES[len(kept):]
            except subprocess.TimeoutExpired as exc:  # a slow machine is no proof
                failed = []
                print(f"      {name}: {type(exc).__name__}: {exc}")
            except Exception as exc:  # a case that cannot go on has failed, and so have those before it
                failed = [*FAILURES[len(kept):], f"{type(exc).__name__}: {exc}"]
            finally:
                KERNEL[0], QUIET[0], COUNT[0] = here, False, count
                FAILURES[:] = kept
            check(f"without the check, a case fails ({name})", failed)


if __name__ == "__main__":
    for name in ("CONDUCTOR_UNATTENDED", "SESSION_DIR", "CLAUDE_PROJECT_DIR"):
        os.environ.pop(name, None)
    for fn in [v for k, v in list(globals().items()) if k.startswith("test_") and callable(v)]:
        try:
            fn()
        except Exception as exc:  # the rest of this group did not run: a failure, never a silent stop
            check(f"{fn.__name__} ran to its end", False, f"{type(exc).__name__}: {exc}")
    print(f"\n{COUNT[0] - len(FAILURES)}/{COUNT[0]} passed")
    sys.exit(1 if FAILURES else 0)
