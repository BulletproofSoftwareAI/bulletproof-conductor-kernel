#!/usr/bin/env python3
"""Tests for process version 2 in the phase hook (schemas/gate-contract.json, process_versions): its own table, the way out
of phase 1, the design gates that count only with a recorded design review, the version a run keeps, and the rule that a run
once recorded as MAJOR or CRITICAL never gets the one-session build back.

Every case runs the shipped hooks as processes in a throwaway project. Each refusal has an allowed twin.
test_every_check_is_needed takes each check out of a throwaway copy of the kernel and expects its cases to fail.

Run: python3 tests/test-process-version.py
"""

import base64
import hashlib
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

_spec = importlib.util.spec_from_file_location("lint_and_plan", Path(__file__).resolve().parent / "test-design-lint-and-plan.py")
L = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(L)  # its project, its recorder and its way to start the shipped launcher
KERNEL, FAILURES, COUNT, QUIET, check, put, get = L.KERNEL, L.FAILURES, L.COUNT, L.QUIET, L.check, L.put, L.get

CONTRACT = json.loads((KERNEL[0] / "schemas" / "gate-contract.json").read_text())
TWO = CONTRACT["process_versions"]["2"]
REVIEWED, SECTIONS = TWO["design_review"]["gates"], TWO["design_review"]["sections"]
READY, ROUNDS, PINS = L.READY, ".conductor/runs/review-rounds.json", L.PINS
RUN = {"workflow_id": "w1", "initiated_at": "2026-12-22T00:00:00Z"}
REVIEW, DESIGN = "docs/security-review.md", ".conductor/design.json"
PLAN = [{"id": "SEC-1", "kind": "security", "rule": "an empty value is refused"}, {"id": "PRIV-1", "kind": "privacy", "rule": "no name is logged"}]
TEXTS = {"PRD.md": L.SOURCE, "BRD-tracker.json": json.dumps(L.TRACKER), REVIEW: "# Threats\n", DESIGN: json.dumps({"rules": PLAN})}


def state(version=2, phase=2, tier="MAJOR", vs=None, **extra):
    """Every gate of both tables is satisfied; a case takes one away."""
    gates = {g["id"]: "pass" for g in CONTRACT["gates"] if g["kind"] == "verification_status"}
    st = {**RUN, "tier": tier, "domain": "dev", "current_phase": {"number": phase},
          "verification_status": {**gates, **(vs or {})}, "spec_alignment": {"verdict": "ALIGNED"},
          "builder_readback": {"verdict": "PROCEED"}, "hardening": {"status": "completed"},
          "adversarialReview": {"status": "completed"},
          "review_budget": {"gates": {"2:spec_alignment": {"phase": "2", "gate": "spec_alignment", "history": [
              {"round": 1, "at": "2026-12-22T01:00:00Z", "reviewer": "conductor-kernel:critic", "verdict": "ALIGNED"}]}}}, **extra}
    return st if version is None else {**st, "process_version": version}


def sha(text):
    return hashlib.sha256(text.encode()).hexdigest()


def ready(**change):
    entry = {"workflow": "w1", "phase1_ready": True, "checked_at": "2026-12-22T00:30:00Z", "tracker_sha256": sha(TEXTS["BRD-tracker.json"]),
             "source": {"path": "PRD.md", "sha256": sha(TEXTS["PRD.md"])}, "security_review_sha256": sha(TEXTS[REVIEW]),
             "security_plan": PLAN, **change}
    return {"format": "bulletproof.design-phase1.v1", "workflows": {entry["workflow"]: entry}}


def entry(**change):
    return {k: v for k, v in {"round": 1, "at": "2026-12-22T02:00:00Z", "reviewer": "conductor-kernel:critic", "blocking": 0, "ids": [],
                              "verdict": "PASS", "alignment": "ALIGNED", "sections": SECTIONS, **change}.items() if v != "gone"}


def budget(*history, source=1, gate="design_review", phase="2"):
    return {"gates": {f"{phase}:{gate}": {"phase": phase, "gate": gate, "rounds_used": len(history), "status": "passed", "history": list(history),
                                    "source_round": source if isinstance(source, dict) else {g: source for g in REVIEWED}}}}


def rounds(*history, run=RUN, **how):
    return {"format": "bulletproof.review-rounds.v1", "written_at": "2026-12-22T02:00:00Z", "run": run, "review_budget": budget(*history, **how)}


def pins(version, *names, **more):
    return {"_process_version:conductor-state.json": {"version": version, "workflows": list(names or ["w1"])}, **more}


def hook(new, before=None, files=None, setup=None, real=None):
    """(exit code, what the hook says) for one write; `before` is the phase on record for this run."""
    with tempfile.TemporaryDirectory() as t:
        p = real or Path(t) / "proj"
        given = {**TEXTS, READY: ready(), ROUNDS: rounds(entry()), **(files or {})} if real is None else files or {}
        for rel, value in {**given, "conductor-state.json": new}.items():
            if value is not None:
                put(p, rel, value)
        if before is not None:
            names = [new.get("initiated_at"), new.get("workflow_id")]
            token = base64.b64encode("\n".join(n for n in names if n).encode()).decode()
            put(p, ".conductor-cache/conductor_run_phase", f"{before} {new.get('tier')} dev - - {token}\n")
        if setup:
            setup(p)
        code, out, err = L.sh("bash", KERNEL[0] / "hooks/scripts/post-state-write.sh", stdin=json.dumps(
            {"tool_name": "Write", "tool_input": {"file_path": str(p / "conductor-state.json")}}))
        return code, out + err


def passes(name, *args, **how):
    code, said = hook(*args, **how)
    check(name, code == 0 and "ADVISORY" not in said, said)


def blocks(name, want, *args, **how):
    code, said = hook(*args, **how)
    check(name, code == 2 and want in said, (code, said))


# ---------- the tables ----------

def test_tables():
    """Each gate of each version, one at a time, as the contract says."""
    one = {str(n): [g["id"] for g in CONTRACT["gates"] if g["phase_exit"] == n] for n in range(1, 8)}
    for version, table in ((None, one), (1, one), (2, TWO["phase_exits"])):
        for n in range(1, 8):
            passes(f"version {version}: leaving phase {n} with every gate satisfied", state(version, n + 1), n)
    for version in (None, 1, 2):
        for value in (None, "fail", "skipped"):
            blocks(f"version {version}: post_ciso {value} is refused on the way out of phase 1", f"gate post_ciso is {'null' if value is None else value}",
                   state(version, 2, vs={"post_ciso": value}), 1)
        passes(f"version {version}: post_ciso is not asked on the way out of phase 2", state(version, 3, vs={"post_ciso": None}), 2)
    for gate in ("post_extraction",):
        for version in (None, 1):
            blocks(f"version {version}: {gate} is asked on the way out of phase 1", f"gate {gate} is null", state(version, 2, vs={gate: None}), 1)
        passes(f"version 2: {gate} is not asked there", state(2, 2, vs={gate: None}), 1)
        blocks(f"version 2: {gate} is asked on the way out of phase 2", f"gate {gate} is null", state(2, 3, vs={gate: None}), 2)
        passes(f"version 1: {gate} is not asked there", state(1, 3, vs={gate: None}), 2)
    for version in (1, 2):
        for gate, n in (("post_architect", 2), ("post_qa", 2), ("post_implementation", 3), ("pre_release", 4), ("post_pentest", 4),
                        ("post_documentation", 5), ("post_supply_chain", 5), ("post_deployment", 6), ("completeness_validation", 7)):
            blocks(f"version {version}: {gate} is asked on the way out of phase {n}", f"gate {gate} is null", state(version, n + 1, vs={gate: None}), n)
        for gate, gone in (("hardening", "hardening"), ("adversarial_review", "adversarialReview"), ("builder_readback", "builder_readback")):
            blocks(f"version {version}: {gate} is asked on the way out of phase 3", f"gate {gate} is null", state(version, 4, **{gone: None}), 3)
    blocks("version 2: a jump over several phases asks the gates of each", "gate phase1_ready is not on record", state(2, 4), 1, {READY: None})
    passes("version 2: without a phase on record the way from phase 1 on passes too", state(2, 4))
    blocks("version 2: without a phase on record phase 1 is asked as well", "gate phase1_ready is not on record", state(2, 4), None, {READY: None})


def test_other_domains():
    for domain in ("soc", "clue", "clue-soc"):
        passes(f"domain {domain}: version 2 has no say, the table is that of version 1", state(2, 2, domain=domain), 1, {READY: None},
               setup=lambda p, d=domain: put(p, ".conductor-cache/conductor_run_phase", (p / ".conductor-cache/conductor_run_phase").read_text().replace(" dev ", f" {d} ")))
        blocks(f"domain {domain}: and its gates are asked", "gate post_ciso is null", state(2, 2, domain=domain, vs={"post_ciso": None}), 1,
               setup=lambda p, d=domain: put(p, ".conductor-cache/conductor_run_phase", (p / ".conductor-cache/conductor_run_phase").read_text().replace(" dev ", f" {d} ")))


def test_advisory():
    code, said = hook(state(2, 2, "MINOR"), 1, {READY: None})
    check("tier MINOR: a missing phase1_ready is only reported", code == 0 and "phase1_ready" in said and "ADVISORY" in said, said)
    code, said = hook(state(2, 3, "MINOR"), 2, {ROUNDS: None})
    check("tier MINOR: a missing design review is only reported", code == 0 and "without a recorded design review" in said, said)


# ---------- phase1_ready ----------

def test_phase1():
    blocks("phase 1: not without the record, and the message says what to run", "record-run.py phase1-check", state(), 1, {READY: None})
    blocks("phase 1: what the state says about it is not asked", "gate phase1_ready is not on record",
           state(phase1_ready=True, vs={"phase1_ready": "pass"}), 1, {READY: None})
    passes("phase 1: with the record of this run", state(), 1)
    passes("phase 1: a run that got another name keeps its record", state(workflow_id="w2"), 1, {READY: ready(workflow=RUN["initiated_at"])})
    for name, value, want in (
            ("another run's", ready(workflow="w9"), "not on record"), ("a false", ready(phase1_ready=False), "false"),
            ("a text instead of true", ready(phase1_ready="true"), "false"), ("a damaged", "{", "not readable"),
            ("a record without hashes", ready(tracker_sha256=None), "not readable"), ("an empty", "", "not on record"),
            ("a record that names a file outside", ready(source={"path": "../PRD.md", "sha256": sha(L.SOURCE)}), "not readable"),
            ("a record for an older source", ready(source={"path": "PRD.md", "sha256": "0" * 64}), "the source changed"),
            ("a record for an older tracker", ready(tracker_sha256="0" * 64), "BRD-tracker.json changed")):
        blocks(f"phase 1: {name} record opens nothing", f"phase1_ready is {want}" if "changed" not in want else want, state(), 1, {READY: value})
    blocks("phase 1: nor does one whose source is gone", "the source changed", state(), 1, {"PRD.md": None})

    for name, files, want in (
            ("whose security review changed", {REVIEW: "# Threats\n\nnone\n"}, "docs/security-review.md changed"),
            ("whose security review is gone", {REVIEW: None}, "docs/security-review.md changed"),
            ("with a security rule that changed", {DESIGN: {"rules": [{**PLAN[0], "rule": "any value is taken"}, PLAN[1]]}}, "a security or privacy rule changed"),
            ("with a privacy rule that went", {DESIGN: {"rules": PLAN[:1]}}, "a security or privacy rule changed"),
            ("with a security rule more", {DESIGN: {"rules": [*PLAN, {**PLAN[0], "id": "SEC-2"}]}}, "a security or privacy rule changed"),
            ("with a security rule of another kind", {DESIGN: {"rules": [{**PLAN[0], "kind": "acceptance"}, PLAN[1]]}}, "a security or privacy rule changed"),
            ("whose design is gone", {DESIGN: None}, "a security or privacy rule changed"),
            ("whose design is damaged", {DESIGN: "{"}, "phase1_ready is not readable"),
            ("without the hash of the security review", {READY: ready(security_review_sha256=None)}, "phase1_ready is not readable"),
            ("without the security plan", {READY: ready(security_plan=None)}, "phase1_ready is not readable")):
        blocks(f"phase 1: a record {name} opens nothing", want, state(), 1, files)
    filled = [{**PLAN[1], "requirements": ["REQ-002"]}, {"id": "AC-1", "kind": "acceptance", "rule": "two numbers are added"},
              {"test": "test_refuses", "file": "tests/check.py", "requirements": ["REQ-001"], **PLAN[0]}]
    later = {DESIGN: {"format": "bulletproof.design.v1", "run": {"argv": ["x"]}, "rules": filled}}
    passes("phase 1: what the architect and QA add to the design does not touch the record", state(), 1, later)
    passes("phase 1: nor does it lock a run whose phase record was lost", state(2, 3), None, later)
    passes("phase 1: a security plan corrected in phase 2 does not hold the way out of phase 2", state(2, 3), 2, {
        REVIEW: "# Threats\n\nmore\n", DESIGN: {"rules": [{**PLAN[0], "rule": "an empty or blank value is refused"}, PLAN[1]]}})

    def link(p):
        (p / READY).rename(p / "elsewhere.json")
        (p / READY).symlink_to(p / "elsewhere.json")
    blocks("phase 1: a record that is a link counts as none", "not on record", state(), 1, setup=link)


def test_phase1_for_real():
    with tempfile.TemporaryDirectory() as t:
        p = L.project(t, L.state(phase=1))
        (p / "conductor-state.json").unlink()
        new = state(2, 2, intent=L.INTENT, completed_tasks=L.DONE)
        put(p, "conductor-state.json", {**new, "current_phase": {"number": 1}})
        put(p, ".gitignore", ".conductor-cache/\nconductor-state.json\n.conductor/\n")
        L.git(p, "rm", "-rq", "--cached", "conductor-state.json", ".conductor")
        L.git(p, "add", "-A")
        L.git(p, "commit", "-qm", "x")
        blocks("phase 1, with the real script: not before its check", "phase1_ready is not on record", new, 1, real=p)
        code, out, err = L.phase1(p)
        check("phase 1, with the real script: the check passes", code == 0, out + err)
        was, plan = (p / REVIEW).read_text(), get(p, DESIGN)
        put(p, REVIEW, was + "\nmore\n")
        blocks("phase 1, with the real script: not after a change of the security review", "docs/security-review.md changed", new, 1, real=p)
        put(p, REVIEW, was)
        put(p, DESIGN, {**plan, "rules": [{**r, "rule": r["rule"] + " at once"} for r in plan["rules"]]})
        blocks("phase 1, with the real script: nor of a security rule", "a security or privacy rule changed", new, 1, real=p)
        put(p, DESIGN, {**plan, "rules": [{**r, "requirements": []} for r in plan["rules"]]})
        L.git(p, "checkout", "--", REVIEW)
        passes("phase 1, with the real script: then the phase ends", new, 1, real=p)


# ---------- the design review ----------

def test_design_review():
    passes("design review: a PASS opens phase 3", state(2, 3), 2)
    passes("design review: a critic without the plugin's name is the critic", state(2, 3), 2, {ROUNDS: rounds(entry(reviewer="critic"))})
    passes("design review: a PASS after a FAIL", state(2, 3), 2, {ROUNDS: rounds(entry(verdict="FAIL"), entry(round=2, at="2026-12-22T03:00:00Z"), source=2)})
    passes("design review: a record that shares the start time only", state(2, 3), 2, {ROUNDS: rounds(entry(), run={"initiated_at": RUN["initiated_at"]})})
    earlier = "2026-12-22T01:00:00Z"
    passes("design review: a PASS after a FAIL, recorded with an earlier time", state(2, 3), 2,
           {ROUNDS: rounds(entry(verdict="FAIL"), entry(round=2, at=earlier), source=2)})
    unnamed = rounds(entry())
    del unnamed["review_budget"]["gates"]["2:design_review"]["source_round"]
    none, last = "without a recorded design review", "against the last recorded design review"
    for name, value, want in (
            ("no record", None, none), ("a damaged record", "{", "could not be read"), ("no round", rounds(), none),
            ("another run's record", rounds(entry(), run={**RUN, "workflow_id": "w9"}), none),
            ("a record of no run", rounds(entry(), run={}), none),
            ("a round of another gate", rounds(entry(), gate="test_plan"), none),
            ("a round by the architect", rounds(entry(reviewer="conductor-dev:architect")), "without a design review by the critic"),
            ("FAIL", rounds(entry(verdict="FAIL")), last), ("no verdict", rounds(entry(verdict="gone")), last),
            ("MISALIGNED", rounds(entry(alignment="MISALIGNED")), last), ("no alignment", rounds(entry(alignment="gone")), last),
            ("a FAIL after a PASS", rounds(entry(), entry(round=2, at="2026-12-22T03:00:00Z", verdict="FAIL")), last),
            ("a FAIL after a PASS, recorded with an earlier time,", rounds(entry(), entry(round=2, at=earlier, verdict="FAIL")), last),
            ("no list of sections", rounds(entry(sections="gone")), "lacks a section"),
            ("a PASS that is not named at all", unnamed, "without being named"),
            ("no source_round", rounds(entry(), source={}), "without being named"),
            ("an older source_round", rounds(entry(), entry(round=2, at="2026-12-22T03:00:00Z")), "without being named"),
            *((f"no section {s}", rounds(entry(sections=[x for x in SECTIONS if x != s])), f"lacks a section ({s})") for s in SECTIONS)):
        blocks(f"design review: {name} opens nothing", want, state(2, 3), 2, {ROUNDS: value})
    later = {"round": 2, "at": "2026-12-22T09:00:00Z"}
    for phase in ("1", "3"):
        def both(first, second, at=phase):
            value = rounds(first)
            value["review_budget"]["gates"].update(budget(second, source=2, phase=at)["gates"])
            return {ROUNDS: value}
        blocks(f"design review: a later PASS under phase {phase} opens nothing after a FAIL", last, state(2, 3), 2, both(entry(verdict="FAIL"), entry(**later)))
        blocks(f"design review: nor does one under phase {phase} alone", none, state(2, 3), 2, {ROUNDS: rounds(entry(), phase=phase)})
        passes(f"design review: the control, a PASS of phase 2 beside a round under phase {phase}", state(2, 3), 2, both(entry(), entry(**later, verdict="FAIL")))
    named = {g: 1 for g in [*REVIEWED, "post_ciso"]}
    code, said = hook(state(2, 2, vs={"post_ciso": None}), 1, {ROUNDS: rounds(entry(), source=named)})
    check("design review: a PASS does not open post_ciso, even when its round names it", code == 2 and "gate post_ciso is null" in said, said)
    check("design review: and the message names the POST-CISO checkpoint, not the design review", "checkpoint POST-CISO" in said and "--gate design_review" not in said, said)
    passes("design review: the control, post_ciso passed by its own check needs no design review", state(2, 2), 1, {ROUNDS: None})
    by_hand = state(2, 3, review_budget=budget(entry()))
    code, said = hook(by_hand, 2, {ROUNDS: None})
    check("design review: a round written by hand into the state only opens no gate",
          code == 2 and all(f"gate {g} is {'ALIGNED' if g == 'spec_alignment' else 'pass'} {none}" in said for g in REVIEWED), said)
    check("design review: and the message says how to record one", "--gate design_review" in said, said)
    passes("design review: the same state with the recorded round", by_hand, 2)
    for gate in REVIEWED:
        named = {g: 1 for g in REVIEWED if g != gate}
        blocks(f"design review: {gate} needs to be named itself", f"gate {gate} is", state(2, 3), 2, {ROUNDS: rounds(entry(), source=named)})
    for gate, how in (("post_extraction", {"vs": {"post_extraction": "fail"}}), ("spec_alignment", {"spec_alignment": {"verdict": "MISALIGNED"}}),
                      ("spec_alignment", {"spec_alignment": {"verdict": "DRIFT"}})):
        blocks(f"design review: a PASS does not stand in for the value of {gate} {list(how.values())}", f"gate {gate} is", state(2, 3, **how), 2)
    passes("version 1: no design review is asked", state(1, 3), 2, {ROUNDS: None})
    blocks("version 1: a design review does not stand in for the spec alignment review", "ALIGNED without a recorded review", state(1, 3, review_budget=None), 2)
    aligned = state(1, 3)
    drift = json.loads(json.dumps(aligned))
    history = drift["review_budget"]["gates"]["2:spec_alignment"]["history"]
    history.append({**history[0], "round": 2, "at": "2026-12-22T00:30:00Z", "verdict": "DRIFT"})
    blocks("version 1: a DRIFT after ALIGNED, recorded with an earlier time, is the last review", "ALIGNED against the last recorded review", drift, 2)
    passes("version 1: the control, ALIGNED alone", aligned, 2)


def test_design_review_for_real():
    """What review-budget.py leaves after a passed design review opens the gates, also when the clock went back in between."""
    report = ("# DESIGN-REVIEW\n\n" + "".join(f"#### Section {n}: {s}\nchecked\n\n" for n, s in enumerate(SECTIONS, 1))
              + "ALIGNMENT: %s\n\n```json\n%s\n```\n")
    finding = {"id": "DR-1", "section": "security", "severity": "HIGH", "category": "S-1", "title": "t", "source": "docs/x.md:1"}
    revise = report % ("ALIGNED", json.dumps({"findings": [finding], "resolved": []}))
    good, resolved = (report % ("ALIGNED", json.dumps({"findings": [], "resolved": ids})) for ids in ([], ["DR-1"]))
    for name, reports in (("a first round that passes", [good]), ("a second round that passes", [revise, resolved])):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t).resolve() / "proj"
            new = {**state(2, 2), "verification_status": {"post_ciso": "pass", "post_qa": "pass"}}
            del new["review_budget"], new["spec_alignment"], new["hardening"], new["adversarialReview"]
            for rel, value in {**TEXTS, DESIGN: {"format": "bulletproof.design.v1", "rules": PLAN}, "docs/architecture.md": "# A\n",
                               "TODO/one.md": "# REQ-001\n", "conductor-state.json": new}.items():
                put(p, rel, value)
            for n, text in enumerate(reports, 1):
                put(p, "report.md", text)
                code, out, err = L.sh(sys.executable, KERNEL[0] / "scripts/review-budget.py", "round", "--state", p / "conductor-state.json", "--phase", "2", "--gate", "design_review",
                                      "--reviewer", "conductor-kernel:critic", "--findings", p / "report.md", "--sections", ",".join(SECTIONS))
                check(f"design review, with the real script: {name}: round {n} is recorded", code == (0 if n == len(reports) else 10), out + err)
            record = json.loads((p / ROUNDS).read_text())
            gate = record["review_budget"]["gates"]["2:design_review"]
            check(f"design review, with the real script: {name} is named as the source of its gates", gate.get("source_round") == {g: len(reports) for g in REVIEWED}, gate)
            done = {**json.loads((p / "conductor-state.json").read_text()), "current_phase": {"number": 3}}
            passes(f"design review, with the real script: {name} ends the phase", done, 2, real=p)
            if len(reports) == 2:
                gate["history"][0]["at"] = "2999-01-01T00:00:00Z"
                put(p, ROUNDS, record)
                passes(f"design review, with the real script: {name} ends it too when the first one has a later time", done, 2, real=p)


# ---------- the plan that its own builder recorded ----------

def test_plan_recorded():
    def built(tier, version=2, **more):
        return state(version, 4, tier, builder_readback={"verdict": "PLAN_RECORDED"}, **more)
    want = "gate builder_readback is PLAN_RECORDED"
    passes("PLAN_RECORDED: enough at STANDARD", built("STANDARD"), 3)
    for tier in ("MAJOR", "CRITICAL", "odd", None):
        blocks(f"PLAN_RECORDED: not enough at tier {tier}", want, built(tier), 3)
        passes(f"PLAN_RECORDED: PROCEED is, at tier {tier}", state(2, 4, tier), None)
    blocks("PLAN_RECORDED: not enough in version 1", want, built("STANDARD", 1), 3)
    blocks("PLAN_RECORDED: not for a run that was MAJOR", want, built("STANDARD"), 3, {PINS: pins(2, _major_runs=["w1"])})
    blocks("PLAN_RECORDED: nor when that list is damaged", want, built("STANDARD"), 3, {PINS: pins(2, _major_runs="w1")})
    blocks("PLAN_RECORDED: nor under a new name", want, built("STANDARD", workflow_id="w2"), 3, {PINS: pins(2, _major_runs=["w1", RUN["initiated_at"]])})
    passes("PLAN_RECORDED: another run's tier has no say", built("STANDARD"), 3, {PINS: pins(2, _major_runs=["w9"])})
    blocks("PLAN_RECORDED: nor when the write before was MAJOR", want, built("STANDARD"), 3, setup=lambda p: put(
        p, ".conductor-cache/conductor_run_phase", (p / ".conductor-cache/conductor_run_phase").read_text().replace("STANDARD", "MAJOR")))


# ---------- the version a run keeps ----------

def test_version_kept():
    for phase, before in ((2, 2), (3, 2)):
        for was, now in ((1, 2), (2, 1), (2, None)):
            for tier in ("MAJOR", "MINOR"):
                blocks(f"version: {was} -> {now} at {tier} is refused ({before} -> {phase})", f"began with process version {was}", state(now, phase, tier), before, {PINS: pins(was)})
    passes("version: the same one goes on", state(2, 3), 2, {PINS: pins(2)})
    passes("version: absent is 1", state(None, 3), 2, {PINS: pins(1)})
    passes("version: another run may have another", state(2, 3), 2, {PINS: pins(1, "w9")})
    blocks("version: nor does a name from before the last one", "began with process version 1", state(2, 3), 2, {PINS: {
        **pins(1, "w2"), "_process_version:conductor-state.json#1": {"version": 1, "workflows": ["w1"]}}})
    blocks("version: a new name does not make another run", "began with process version 1", state(2, 3, workflow_id="w2"), 2, {PINS: pins(1, "w1", RUN["initiated_at"])})
    for value in (3, 0, 1.5, "2", True, None, [2]):
        blocks(f"version: {value!r} is none", "must be the number 1 or 2", {**state(None, 2), "process_version": value}, 2)
    def link(p):
        (p / ".conductor/runs").rename(p / "elsewhere")
        (p / ".conductor/runs").symlink_to(p / "elsewhere")
    blocks("version: 2 is refused when the folder of the records is a link", "cannot be read", state(2, 2), 2, setup=link)
    passes("version: 1 goes on when it is one", state(1, 2), 2, setup=link)
    for name, value in (("broken", "{"), ("a list", "[]"), ("empty", ""), ("an odd pin", pins("2")), ("a pin without runs", {"_process_version:conductor-state.json": {"version": 2}})):
        blocks(f"version: 2 is refused when the record is {name}", "cannot be read", state(2, 2), 2, {PINS: value})
        passes(f"version: 1 goes on when the record is {name}", state(1, 2), 2, {PINS: value})


# ---------- once MAJOR, never again the one-session build ----------

def test_once_major():
    def start(t, **how):
        p = L.project(t, L.state(phase=2, **how))
        L.rr(p, "design", "--red")
        return p

    def lowered(p, **how):
        got = L.before_write(p, L.state(**how))
        L.landed(p, L.state(**how))
        return got

    def one_session(p):
        return L.dispatch(p)[0] is None
    with tempfile.TemporaryDirectory() as t:
        p = start(t)
        lowered(p)
        check("once MAJOR: the control, a STANDARD run builds in one session", one_session(p), L.dispatch(p))
    for tier in ("MAJOR", "CRITICAL"):
        with tempfile.TemporaryDirectory() as t:
            p = start(t, tier=tier)
            L.landed(p, L.state(phase=2, tier=tier))
            lowered(p)
            check(f"once {tier}: lowered to STANDARD, no one-session build", not one_session(p), get(p, PINS))
            L.landed(p, L.state(note="again"))
            check(f"once {tier}: nor after another write", not one_session(p), get(p, PINS))
            code, said = hook({**state(2, 4, "STANDARD"), "builder_readback": {"verdict": "PLAN_RECORDED"}}, 3, real=p, files={
                READY: ready(source={"path": "PRD.md", "sha256": sha(L.SOURCE)}), ROUNDS: rounds(entry())})
            check(f"once {tier}: and the phase hook asks for PROCEED", code == 2 and "builder_readback is PLAN_RECORDED" in said, said)
            L.landed(p, L.state(workflow_id="w2"))
            L.landed(p, L.state(workflow_id="w2", initiated_at="2026-12-23T00:00:00Z"))
            check(f"once {tier}: nor under a name that changed in two steps", not one_session(p), get(p, PINS))
            L.landed(p, L.state(workflow_id="n1", initiated_at="2026-12-25T00:00:00Z"))
            check(f"once {tier}: a new run in the same folder is not touched by it", get(p, PINS).get("_major_runs") == [
                "2026-12-22T00:00:00Z", "2026-12-23T00:00:00Z", "w1", "w2"], get(p, PINS))
    with tempfile.TemporaryDirectory() as t:  # MAJOR only on disk: no hook saw that write
        p = start(t, tier="MAJOR")
        check("once MAJOR: on disk before the first write the hook sees", "_major_runs" not in get(p, PINS))
        lowered(p)
        check("once MAJOR: kept although only the file said so", not one_session(p), get(p, PINS))
    with tempfile.TemporaryDirectory() as t:
        p = start(t)
        L.landed(p, L.state(phase=2))
        L.landed(p, L.state(tier="MAJOR"))
        check("once MAJOR: raising the tier is allowed", get(p, PINS).get("_tier:conductor-state.json") == "MAJOR", get(p, PINS))
        check("once MAJOR: and ends the one-session build", not one_session(p))
    with tempfile.TemporaryDirectory() as t:
        p = start(t)
        L.landed(p, {k: v for k, v in L.state(phase=2).items() if k != "tier"})
        L.landed(p, L.state())
        check("once MAJOR: a run that had no tier yet was not MAJOR", one_session(p), (L.dispatch(p), get(p, PINS)))


def test_once_major_gate():
    """A plan that only its builder recorded does not back post_implementation then."""
    done = {**L.GATES, "post_implementation": "pass"}
    for tier, want in (("STANDARD", True), ("MAJOR", False)):
        with tempfile.TemporaryDirectory() as t:
            p = L.project(t, L.state(phase=2, tier=tier))
            L.rr(p, "design", "--red")
            L.landed(p, L.state(phase=2, tier=tier))
            L.landed(p, L.state())
            L.record_plan(p)
            L.commit(p, "src/app.py", L.CODE)
            L.rr(p, "design", "--green")
            L.rr(p, "record")
            said = L.before_write(p, L.state(vs=done))
            check(f"once {tier}: a plan nobody accepted backs the gate: {want}", ("no plan is on record" not in said[1]) == want and (said[0] is None) == want, said)


# ---------- each check is needed ----------

HOOK, RECORD = "hooks/scripts/post-state-write.sh", "scripts/record-run.py"
MUTANTS = [  # (what goes, the file, its text, what takes its place, the cases that must fail then)
    ("the version 2 table", HOOK, 'PROCESS=2 ACTIVE_GATES="$PHASE_GATES_V2"', "PROCESS=2", test_tables),
    ("version 2 asks post_ciso", HOOK, "1:phase1_ready,post_ciso", "1:phase1_ready", test_tables),
    ("post_ciso by its own check", HOOK, 'DESIGN_REVIEW_GATES=" post_extraction', 'DESIGN_REVIEW_GATES=" post_ciso post_extraction', test_design_review),
    ("the hint for post_ciso", HOOK, "$PHASE1_HINT$CISO_HINT", "$PHASE1_HINT", test_design_review),
    ("dev only", HOOK, '[ "$said" = 2 ] && [ "$DOMAIN" = "dev" ]', '[ "$said" = 2 ]', test_other_domains),
    ("phase 1: on record", HOOK, 'if $mine == [] then "not on record"', 'if $mine == [] then "true"', test_phase1),
    ("phase 1: no record", HOOK, "_runs_file design-phase1.json || { printf 'not on record'; return 0; }", "_runs_file design-phase1.json || { printf true; return 0; }", test_phase1),
    ("phase 1: this run", HOOK, "select(.workflow? as $w | $ids | index([$w]) != null)", "select(true)", test_phase1),
    ("phase 1: true", HOOK, "any($mine[]; .phase1_ready? != true)", "false", test_phase1),
    ("phase 1: the tracker", HOOK, '[ "$(_sha_of "$REAL_DIR/BRD-tracker.json")" != "$tracker" ]', "false", test_phase1),
    ("phase 1: the source", HOOK, '[ "$(_sha_of "$REAL_DIR/$said")" != "$source" ]', "false", test_phase1),
    ("phase 1: the security review", HOOK, '[ "$(_sha_of "$REAL_DIR/docs/security-review.md")" != "$review" ]', "false", test_phase1),
    ("phase 1: the security plan", HOOK, "($mine[0].security_plan | plan) != ($d[0].rules? | plan)", "false", test_phase1),
    ("phase 1: only what POST-CISO reads", HOOK, "| {id, kind, rule}]", "]", test_phase1),
    ("phase 1: inside the project", HOOK, 'case "/$said/" in //*|*/../*)', 'case "/$said/" in //*)', test_phase1),
    ("phase 1: no link", HOOK, '&& [ ! -L "$RUNS_FILE" ] && [ -f', "&& [ -f", test_phase1),
    ("review: asked", HOOK, 'said="$said${round:+ $round}"', ":", test_design_review),
    ("review: recorded", HOOK, "_runs_file review-rounds.json || { printf 'without a recorded design review'; return 0; }", "_runs_file review-rounds.json || return 0", test_design_review),
    ("review: this run", HOOK, "($same | all | not) or", "", test_design_review),
    ("review: of some run", HOOK, "$same == [] or", "", test_design_review),
    ("review: of phase 2", HOOK, '.gates?["2:design_review"]? | objects', '.gates?[]? | objects', test_design_review),
    ("review: the last one", HOOK, "$of.source_round?}] | last) as $last", "$of.source_round?}] | first) as $last", test_design_review),
    ("review: by position", HOOK, "$of.source_round?}] | last) as $last", "$of.source_round?}] | sort_by(.at? | tostring) | last) as $last", test_design_review),
    ("version 1: by position", HOOK, "               | last) as $last\n            | if $said", "               | sort_by(.at? | tostring) | last) as $last\n            | if $said", test_design_review),
    ("review: the critic", HOOK, 'elif ($last.reviewer? | tostring | ascii_downcase | split(":") | last) != "critic" then "without a design', 'elif false then "without a design', test_design_review),
    ("review: PASS", HOOK, '$last.verdict? != "PASS" or', "", test_design_review),
    ("review: ALIGNED", HOOK, ' or $last.alignment? != "ALIGNED"', "", test_design_review),
    ("review: sections", HOOK, "or ($need - $last.sections) != []", "", test_design_review),
    ("review: source_round", HOOK, "or [$last._of? | objects | .[$g]?] != [$last.round]", "", test_design_review),
    ("review: no source_round at all", HOOK, "[$last._of? | objects | .[$g]?] != [$last.round]", "($last._of? | objects | .[$g]?) != $last.round", test_design_review),
    ("plan: STANDARD", HOOK, '[ "$TIER" != "STANDARD" ] || [ "$pin"', '[ "$pin"', test_plan_recorded),
    ("plan: once MAJOR", HOOK, '|| [ "$pin" = "major" ] || PLAN', "|| PLAN", test_plan_recorded),
    ("plan: MAJOR a write ago", HOOK, 'case "$PREV_TIER" in MAJOR|CRITICAL) PLAN_COUNTS="" ;; esac', ":", test_plan_recorded),
    ("plan: version 2", HOOK, '&& [ -n "$PLAN_COUNTS" ]', "", test_plan_recorded),
    ("version: compared", HOOK, "select(.version != $v and", "select(false and", test_version_kept),
    ("version: this run", HOOK, 'else . end); $ids))] | first) as $other', 'else . end); .workflows))] | first) as $other', test_version_kept),
    ("version: 1 or 2", HOOK, '[ "$said" != "other" ] ||', "true ||", test_version_kept),
    ("version: no linked folder", HOOK, ' || [ -L "$REAL_DIR/.conductor/runs" ]; then', "; then", test_version_kept),
    ("version: a sound record", HOOK, 'unreadable) [ "$said" = 1 ] ||', "unreadable) true ||", test_version_kept),
    ("once MAJOR: the dispatch", RECORD, " and \\\n            not _was_major(project, state):", ":", test_once_major),
    ("once MAJOR: kept", RECORD, 'seen["_major_runs"] = known', "pass", test_once_major),
    ("once MAJOR: every name", RECORD, "or major and _one_run(major, state)):", "):", test_once_major),
    ("once MAJOR: on disk", RECORD, 'if on_disk in ("MAJOR", "CRITICAL") or not pre and', "if not pre and", test_once_major),
    ("once MAJOR: said, not guessed", RECORD, '_tier_of(state, "") in ("MAJOR", "CRITICAL") or major', '_tier_of(state) in ("MAJOR", "CRITICAL") or major', test_once_major),
    ("once MAJOR: the gate", RECORD, "if _same_run(e, state) and not _was_major(project, state)]", "if _same_run(e, state)]", test_once_major_gate),
]


def test_contract_check():
    """check-gate-contract.sh compares the version 2 table of the hook with the contract."""
    with tempfile.TemporaryDirectory() as t:
        k = copy_kernel(t)
        sound = (k / HOOK).read_text()
        for name, old, new, want in (
                ("as shipped", "", "", None),
                ("a gate left out", "phase1_ready,post_ciso", "phase1_ready", "FAIL: B3: hook PHASE_GATES_V2"),
                ("no table", 'PHASE_GATES_V2="\n', 'PHASE_GATES_TWO="\n', "FAIL: B3: the process version 2 table"),
                ("a gate without review", "post_architect spec_alignment \"", "post_architect \"", "FAIL: B3: design review"),
                ("a section less", '"security",', "", "FAIL: B3: design review")):
            assert not old or sound.count(old) == 1, old
            (k / HOOK).write_text(sound.replace(old, new) if old else sound)
            code, out, err = L.sh("bash", k / "scripts/check-gate-contract.sh")
            check(f"contract check: {name}", code == 0 if want is None else code == 1 and want in err, out[-300:] + err)
        (k / HOOK).write_text(sound)
        lost = json.loads((k / "schemas/gate-contract.json").read_text())
        lost["process_versions"]["2"]["phase_exits"]["5"].remove("post_supply_chain")
        put(k, "schemas/gate-contract.json", lost)
        code, out, err = L.sh("bash", k / "scripts/check-gate-contract.sh")
        check("contract check: version 2 loses no gate", code == 1 and "process version 2 loses" in err and "post_supply_chain" in err, err)


def copy_kernel(t):
    copy = Path(t) / "kernel"
    for part in ("scripts", "hooks", "schemas"):
        shutil.copytree(KERNEL[0] / part, copy / part)
    shutil.copy(KERNEL[0] / "gates.yaml", copy / "gates.yaml")
    return copy


def test_every_check_is_needed():
    here = KERNEL[0]
    with tempfile.TemporaryDirectory() as t:
        copy = copy_kernel(t)
        for name, rel, old, new, cases in MUTANTS:
            source = (here / rel).read_text()
            if source.count(old) != 1:
                check(f"without the check, a case fails ({name})", False, f"{source.count(old)} places hold {old!r}")
                continue
            (copy / rel).write_text(source.replace(old, new))
            kept, count, failed = FAILURES[:], COUNT[0], []
            KERNEL[0], QUIET[0] = copy, True
            try:
                sound = L.sh("bash", "-n", copy / HOOK)[0] == 0 and L.sh(sys.executable, "-c", "import ast, sys; ast.parse(open(sys.argv[1]).read())", copy / RECORD)[0] == 0
                if sound:  # a copy that does not start proves nothing
                    cases()
                failed = FAILURES[len(kept):]
            except subprocess.TimeoutExpired as exc:  # a slow machine is no proof
                print(f"      {name}: {type(exc).__name__}: {exc}")
            except Exception as exc:  # a case that cannot go on has failed, and so have those before it
                failed = [*FAILURES[len(kept):], f"{type(exc).__name__}: {exc}"]
            finally:
                KERNEL[0], QUIET[0], COUNT[0] = here, False, count
                FAILURES[:] = kept
            (copy / rel).write_text(source)
            check(f"without the check, a case fails ({name})", failed)
            if failed:
                print(f"      red: {len(failed)}, first: {failed[0]}")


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
