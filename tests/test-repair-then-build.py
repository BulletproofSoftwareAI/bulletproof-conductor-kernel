#!/usr/bin/env python3
"""test-repair-then-build.py - an unattended run repairs once, then builds on, and is not released.

An unattended run used to stop at the round cap of a gate before the code when a HIGH security
finding was open, so it ended without an app. Pinned here, for scripts/review-budget.py:

  1. A scripted unattended run gets one repair round for exactly those findings and then reaches
     Phase 3; the finding that stays open is a must-fix. A CRITICAL still stops it.
  2. The finding is in the state and in .conductor/runs/must-fix.json before the repair round
     starts. A state or a file that lost it, or says something else, is refused, never repaired.
  3. Only a later review of the same gate closes it; both places then say so.
  4. Attended runs, Phases 3 to 4 and operator stop severities are as before.
  5. A gate that reviews a stored finding again by its full name sets it aside; anything else counts.

Usage: python3 tests/test-repair-then-build.py      Exit 0 = all pass.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "review-budget.py")
PASS = FAIL = 0
TMP = []
QA1 = {"id": "QA-1", "severity": "HIGH", "category": "security", "title": "a refused upload stays queued"}
QA2 = {"id": "QA-2", "severity": "HIGH", "category": "consistency", "title": "two names for one field"}
QA9 = {"id": "QA-9", "severity": "HIGH", "category": "security", "title": "another one"}
CRIT = {"id": "C-1", "severity": "CRITICAL", "category": "security", "title": "no login"}
STORED = dict(QA1, id="2:qa_tests:QA-1")


def check(cond, msg, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"ok   {msg}")
    else:
        FAIL += 1
        print(f"FAIL {msg}\n     {detail}")


def env_of(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("CONDUCTOR_")}
    env["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = os.path.join(tempfile.gettempdir(), "no-such-audit-config.json")
    env.update(extra)
    return env


class Run:
    """One project folder whose reviews are recorded with the shipped script."""

    def __init__(self, mode="unattended", workflow="wf-1", folder=None, **env):
        self.dir = folder or tempfile.mkdtemp(prefix="repair-test.")
        TMP.append(self.dir)
        self.state = os.path.join(self.dir, "conductor-state.json")
        self.file = os.path.join(self.dir, ".conductor", "runs", "must-fix.json")
        self.env = env_of(**env)
        self.write({"project_name": "t", "tier": "STANDARD", "workflow_id": workflow, "run_mode": {"mode": mode},
                    "current_phase": {"number": 2, "name": "Architecture"}})

    def write(self, state):
        with open(self.state, "w", encoding="utf-8") as f:
            json.dump(state, f)

    def read(self, path=None):
        with open(path or self.state, encoding="utf-8") as f:
            return json.load(f)

    def edit(self, change, path=None):
        data = self.read(path)
        change(data)
        with open(path or self.state, "w", encoding="utf-8") as f:
            json.dump(data, f)

    def call(self, *args):
        r = subprocess.run([sys.executable, SCRIPT, args[0], "--state", self.state, *args[1:]], env=self.env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        self.rc, self.out, self.err = r.returncode, r.stdout.decode(), r.stderr.decode()
        self.said = f"rc={self.rc} out={self.out!r} err={self.err!r}"
        return self.rc

    def round(self, findings, resolved=(), phase="2", gate="qa_tests"):
        path = os.path.join(self.dir, "findings.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"findings": findings, "resolved": list(resolved)}, f)
        return self.call("round", "--phase", phase, "--gate", gate, "--reviewer", "conductor-kernel:critic",
                         "--findings", path)

    def phase(self, number):
        self.edit(lambda s: s.update(current_phase={"number": number, "name": "x"}))

    @property
    def budget(self):
        return self.read()["review_budget"]

    def item(self, name="QA-1"):
        return next((i for i in self.budget["open_items"] if i["id"] == name), {})

    def line(self, word):
        return next((x[len(word) + 2:] for x in self.out.splitlines() if x.startswith(word + ": ")), None)

    def stored(self):
        """A run whose repair round left QA-1 open."""
        for _ in range(3):
            self.round([QA1])
        return self


def scripted(reviews, mode="unattended"):
    """What an orchestrator does that follows only the exit codes: revise on 10, go on at 0 and 11, end at the rest.
    `reviews` holds what each review of the test plan reports. Returns the run, and whether it built an app."""
    run = Run(mode)
    for n, (findings, resolved) in enumerate(reviews):
        rc = run.round(findings, resolved)
        if rc == 10:
            continue
        if rc not in (0, 11):
            return run, False, n + 1
        run.phase(3)
        with open(os.path.join(run.dir, "app.py"), "w", encoding="utf-8") as f:
            f.write("print('app')\n")
        return run, True, n + 1
    return run, False, len(reviews)


# 1. The run that ended without an app.
run, built, used = scripted([([QA1], [])] * 6)
check(built and used == 3, "an unattended run with a HIGH security finding open gets one repair round, then builds",
      f"built={built} reviews={used} {run.said}")
check(run.line("MUST-FIX") == "2:qa_tests:QA-1", "the decision names the must-fix", run.said)
run, built, used = scripted([([QA1], []), ([QA1], []), ([], ["QA-1"])])
check(built and run.rc == 0, "a finding the repair round closes leaves nothing open", run.said)
check(run.item().get("status") == "resolved", "and its item is resolved", json.dumps(run.item()))
for reviews, what in (([([CRIT], [])] * 6, "a CRITICAL"), ([([QA1, CRIT], [])] * 6, "a CRITICAL beside the HIGH"),
                      ([([QA1], []), ([QA1], []), ([QA1, CRIT], [])], "a CRITICAL found in the repair round"),
                      ([([QA1], []), ([QA1], []), ([dict(QA1, severity="CRITICAL")], [])], "the finding raised to CRITICAL")):
    run, built, used = scripted(reviews)
    check(not built and run.rc == 20, f"{what} still stops the run", f"built={built} {run.said}")

# 2. One round, for exactly those findings; anything else that is reported is kept.
run = Run()
run.round([QA1, QA2])
rc = run.round([QA1, QA2])
check(rc == 10 and run.line("REPAIR-ROUND") == "2:qa_tests:QA-1", "the repair round is for the security finding only", run.said)
check(run.item("QA-2").get("status") == "open", "the other HIGH finding is an open item, as before", json.dumps(run.budget["open_items"]))
check(run.item().get("status") == "blocks_run" and run.item().get("must_fix") is True,
      "the finding is in the state before the repair round", json.dumps(run.item()))
stored = run.read(run.file) if os.path.exists(run.file) else {}
entry = (stored.get("findings") or [{}])[0]
check(stored.get("format") == "bulletproof.must-fix.v1" and entry.get("id") == "QA-1" and entry.get("severity") == "HIGH"
      and entry.get("gate") == "2:qa_tests" and entry.get("workflow") == "wf-1" and entry.get("closing_review", 0) is None,
      "and in must-fix.json", json.dumps(stored))
check(os.path.exists(os.path.join(run.dir, ".conductor", "runs", ".gitignore")), "the folder is ignored by git")
check(not run.budget["authorizations"] and "repair_round" in [h["action"] for h in run.budget["cap_hits"]],
      "the round is a cap hit, not an operator's authorization", json.dumps(run.budget["cap_hits"]))
rc = run.round([QA9], ["QA-1"])
check(rc == 11 and run.item("QA-9").get("must_fix") is True and run.item().get("status") == "resolved",
      "a new HIGH security finding of the repair round is a must-fix too, without a second round", run.said)
check(run.budget["gates"]["2:qa_tests"]["rounds_used"] == 3, "three rounds were counted", json.dumps(run.budget["gates"]))
run = Run()
for findings, resolved in (([QA1, QA2], []), ([QA1, QA2], []), ([], ["QA-1"])):
    run.round(findings, resolved)
check(run.rc == 11 and run.item("QA-2")["status"] == "open", "a plain finding still open keeps the gate from a PASS", run.said)

# 3. Neither place can lose it alone.


def drop_item(s):
    s["review_budget"]["open_items"] = []


def drop_all(s):
    s.pop("review_budget")


def lower(s):
    s["review_budget"]["open_items"][0]["severity"] = "MEDIUM"


def drop_gate(s):
    s["review_budget"]["gates"] = {}


def unmark(s):
    s["review_budget"]["open_items"][0].pop("must_fix")


def close_state(s):
    s["review_budget"]["open_items"][0].update(status="resolved", resolved_round=3)
    s["review_budget"]["gates"]["2:qa_tests"]["findings"][0].update(resolved=True, resolved_round=3)


for change, what in ((drop_item, "without the item"), (drop_all, "without the whole block"), (drop_gate, "without the gate's record"), (lower, "with a lower severity"),
                     (unmark, "without the mark"), (close_state, "that calls it resolved")):
    run = Run().stored()
    run.edit(change)
    before = run.read(), run.read(run.file)
    rc = run.round([], gate="post_architect")
    check(rc == 2 and ("must-fix.json" in run.err and "QA-1" in run.err or change is drop_gate) and (run.read(), run.read(run.file)) == before,
          f"a state {what} is refused and nothing is repaired", run.said)
    check(run.call("must-fix") == 2, f"must-fix refuses a state {what} too", run.said)


def empty(f):
    f["findings"] = []


def closed(f):
    f["findings"][0]["closing_review"] = {"round": 3}


def other_run(f):
    f["findings"][0]["workflow"] = "wf-0"


for change, what in ((empty, "without the finding"), (closed, "that calls it closed"), (other_run, "that names another run"),
                     (lambda f: f.update(format="x"), "of another format"), (lambda f: f.update(findings=[7]), "with a broken entry")):
    run = Run().stored()
    run.edit(change, run.file)
    check(run.round([], gate="post_architect") == 2 and "must-fix.json" in run.err, f"a file {what} is refused", run.said)
run = Run().stored()
os.unlink(run.file)
check(run.round([], gate="post_architect") == 2 and not os.path.exists(run.file), "a missing file is refused, not written again", run.said)
run = Run().stored()
with open(run.file, "w", encoding="utf-8") as f:
    f.write("{")
check(run.round([], gate="post_architect") == 2, "an unreadable file is refused", run.said)
run = Run()
os.makedirs(os.path.dirname(run.file))
os.mkdir(run.file)
run.round([QA1])
check(run.round([QA1]) != 10, "where the file cannot be written the run does not go on", run.said)
run = Run()
run.round([QA1])
os.makedirs(os.path.dirname(run.file))
os.chmod(run.dir, 0o500)
rc = run.round([QA1])
os.chmod(run.dir, 0o700)
if os.geteuid() != 0:
    check(rc == 2 and run.round([QA1]) == 10, "a state that could not be written leaves no finding in the file alone", run.said)
run = Run()
target = tempfile.mkdtemp(prefix="repair-test.")
TMP.append(target)
os.symlink(target, os.path.join(run.dir, ".conductor"))
run.round([QA1])
check(run.round([QA1]) == 20 and not os.listdir(target), "nothing is written through a symbolic link; the run stops", run.said)

# 4. A later run in the same folder goes on; the earlier finding stays in the file.
run = Run().stored()
later = Run(workflow="wf-2", folder=run.dir)
check(later.round([]) == 0 and "wf-1" in later.err, "a later run goes on and is told of the earlier run's finding", later.said)
check(later.call("must-fix") == 0 and "- wf-1:2:qa_tests:QA-1 (HIGH)" in later.out, "its list names that finding from the start", later.said)
later.call("report")
check(later.out.startswith("**NOT RELEASED: 1 HIGH") and "earlier run" in later.out, "and so does its report", later.said)
entry = lambda n=0: later.read(later.file)["findings"][n]["closing_review"]
for names, gate, what in ((["QA-1"], "qa_tests", "its short id"), (["2:qa_tests:QA-1"], "qa_tests", "its name without the run"),
                          (["wf-1:2:qa_tests:QA-1"], "post_architect", "a review of another gate")):
    later.round([], names, gate=gate)
    check(entry() is None, f"{what} does not close it", later.said)
later.round([], ["wf-1:2:qa_tests:QA-1"])
check((entry() or {}).get("workflow") == "wf-2", "a review of the same gate that names it in full does, and the file says which run", later.said)
check(later.round([], gate="post_architect") == 0 and "wf-1" not in later.err, "then nothing is left of it", later.said)
run = Run().stored()
run.edit(lambda s: (s.update(workflow_id="wf-9"), s.pop("review_budget")))
check(run.call("must-fix") == 0 and "wf-1:2:qa_tests:QA-1" in run.out, "a state given another run id does not lose the finding", run.said)
run = Run().stored()
later = Run(workflow="wf-2", folder=run.dir)
later.stored()
check([f["workflow"] for f in later.read(later.file)["findings"]] == ["wf-1", "wf-2"], "both runs' findings are kept", later.said)

# 5. Closing: a review of the same gate, after the fix.
run = Run().stored()
run.phase(3)
check(run.round([QA1]) == 11 and run.line("MUST-FIX-REVIEWS-LEFT") == "1", "the finding still open after a fix does not stop the run", run.said)
check(run.round([], ["QA-1"]) == 11 or run.rc == 0, "a review that confirms the fix is recorded", run.said)
closing = run.read(run.file)["findings"][0]["closing_review"]
check(run.item()["status"] == "resolved" and closing and closing["reviewer"] == "conductor-kernel:critic"
      and closing["round"] == run.item()["resolved_round"], "both places say which review closed it", json.dumps(closing))
check(run.round([], gate="post_architect") == 0, "and the run goes on", run.said)
run = Run().stored()
run.phase(3)
run.round([QA1])
run.round([QA1])
before = run.read()
check(run.line("MUST-FIX-REVIEWS-LEFT") == "0", "two closing reviews", run.said)
check(run.round([], ["QA-1"]) == 11 and run.read() == before, "a third one is not recorded in an unattended run", run.said)
check(run.round([CRIT], ["QA-1"]) == 20 and run.item()["status"] == "blocks_run", "but a CRITICAL it reports stops the run", run.said)
run = Run().stored()
run.phase(3)
run.round([QA1])
run.round([QA1])
run.edit(lambda s: s.update(run_mode={"mode": "attended"}))
run.round([], ["QA-1"])
check(run.item()["status"] == "resolved", "an operator who resumes the run can still have it closed", run.said)
run = Run().stored()
run.phase(3)
check(run.round([QA1, QA9]) == 20, "a new HIGH security finding once there is code stops the run, as before", run.said)

# 6. What stays as it was.
run, built, used = scripted([([QA1], [])] * 6, mode="attended")
check(not built and used == 2 and run.rc == 20 and not os.path.exists(run.file), "an attended run stops at the cap as before", run.said)
for phase in ("3", "3.5", "4"):
    run = Run()
    run.phase(float(phase))
    codes = [run.round([QA1], phase=phase, gate="g") for _ in range(3)]
    check(codes == [10, 10, 20], f"phase {phase}: three rounds, then STOP", f"{codes} {run.said}")
for number in (None, "x", 3):
    run = Run()
    run.edit(lambda s: s.update(current_phase={"number": number}))
    run.round([QA1])
    check(run.round([QA1]) == 20, f"no repair round when the current phase is {number!r}", run.said)

# 7. Another gate before the code that meets the stored finding again.
run = Run().stored()
rc = run.round([STORED], gate="spec_alignment")
check(rc == 0 and run.line("STORED") == "2:qa_tests:QA-1", "only the stored finding: the gate passes", run.said)
rc = run.round([STORED, dict(QA9, id="SA-1")], gate="spec_alignment")
check(rc in (10, 11) and "SA-1" in run.line("REASON") and "QA-1" not in run.line("REASON"), "a misalignment that is not stored counts", run.said)
run = Run().stored()
check(run.round([dict(STORED, severity="CRITICAL")], gate="spec_alignment") == 10, "a stored finding reported as CRITICAL counts", run.said)
run = Run().stored()
check(run.round([dict(STORED, id="2:qa_tests:QA-7")], gate="spec_alignment") == 10, "a name that is not stored counts", run.said)
run = Run().stored()
run.phase(3)
check(run.round([STORED], phase="3", gate="code_review") == 10, "once there is code the stored finding counts everywhere", run.said)

# 7b. A finding reported again is open, whatever "resolved" says; the names the list prints work everywhere.
OLD = "wf-1:2:qa_tests:QA-1"


def both_agree(run):
    return run.call("must-fix") == 0


# The table: what a round says x the name it uses x whose finding it is x before or with code. A round closes a finding only
# when it lists it as resolved and does not report it; an earlier run's finding has only its whole name.
for whose in ("this run", "an earlier run"):
    for form in ("short", "full"):
        for says in ("reported", "resolved", "both", "neither"):
            for number in (2, 3):
                run = Run().stored()
                if whose != "this run":
                    run = Run(workflow="wf-2", folder=run.dir)
                run.phase(number)
                name = "QA-1" if form == "short" else STORED["id"] if whose == "this run" else OLD
                means = whose == "this run" or form == "full"  # the name is the stored finding's
                run.round([dict(QA1, id=name)] if says in ("reported", "both") else [], [name] if says in ("resolved", "both") else [])
                rc, said = run.rc, run.said
                shut = means and says == "resolved"
                listed = STORED["id"] if whose == "this run" else OLD
                entry = run.read(run.file)["findings"][0]
                state = [i["status"] for i in run.budget["open_items"] if i.get("must_fix")]
                run.call("must-fix")
                check(run.rc == 0 and (f"- {listed} (HIGH)" in run.out) == (not shut) and (entry["closing_review"] is not None) == shut
                      and state == ([] if whose != "this run" else ["resolved" if shut else "blocks_run"])
                      and ("STAYS-OPEN: " + listed + " (reported again" in said) == (means and says == "both")
                      and rc == (10 if not means and says in ("reported", "both") else 0 if whose != "this run" else rc) and rc in (0, 10, 11),
                      f"table: {whose}, {form} name, {says}, phase {number}: {'closed' if shut else 'open'}", f"{said} | {run.said} {state} {entry}")

for name in ("QA-1", STORED["id"]):
    for number in (2, 3):
        run = Run().stored()
        run.phase(number)
        run.round([dict(QA1, id=name)], [name])
        check(run.rc == 11 and [i["status"] for i in run.budget["open_items"]] == ["blocks_run"] and both_agree(run)
              and run.read(run.file)["findings"][0]["closing_review"] is None,
              f"phase {number}: {name} reported and resolved in one round stays open, once", run.said)
    run = Run()
    run.round([QA1])
    run.round([QA1])
    run.round([dict(QA1, id=name)], [name])
    check(run.rc == 11 and len(run.budget["open_items"]) == 1 and both_agree(run), f"the same in the repair round, {name}", run.said)
    run = Run().stored()
    run.phase(3)
    check(run.round([dict(QA1, id=name)]) == 11 and len(run.budget["open_items"]) == 1, f"after the fix, {name} still open is no new finding", run.said)
    run.round([], [name])
    check(run.item()["status"] == "resolved" and both_agree(run), f"and {name} closes it", run.said)
run = Run().stored()
run.phase(3)
check(run.round([dict(QA1, severity="MEDIUM")], ["QA-1"]) in (0, 11) and run.item()["status"] == "blocks_run" and both_agree(run),
      "reported again at a lower severity it is not closed", run.said)
for mode in ("unattended", "attended"):
    for number, gate, phase in ((2, "spec_alignment", "2"), (2, "qa_tests", "2"), (3, "qa_tests", "2")):
        run = Run().stored()
        later = Run(mode, workflow="wf-2", folder=run.dir)
        later.phase(number)
        codes = [later.round([dict(QA1, id=OLD)], [OLD] if n else [], gate=gate, phase=phase) for n in range(3)]
        check(codes == [0, 0, 0] and later.line("STORED") == OLD and not later.budget["open_items"] and
              later.read(later.file)["findings"][0]["closing_review"] is None and len(later.read(later.file)["findings"]) == 1,
              f"{mode}, phase {number}, {gate}: an earlier run's finding that is reported by its name is set aside and stays open", f"{codes} {later.said}")
run = Run().stored()
later = Run(workflow="wf-2", folder=run.dir)
later.phase(3)
check(later.round([dict(QA1, id=OLD)], gate="code_review", phase="3") == 10, "once there is code it counts in another gate", later.said)
run = Run()
for findings, resolved in (([QA1, QA2], []), ([QA1, QA2], []), ([], ["QA-1", "QA-2"])):
    run.round(findings, resolved)
check(run.rc == 0 and run.item("QA-2")["status"] == "resolved", "a plain finding the repair round confirms fixed is closed too", run.said)

run = Run().stored()
run.round([], [STORED["id"]], gate="post_architect")
check("only a review of gate 2:qa_tests closes it" in (run.line("STAYS-OPEN") or "") and run.item()["status"] == "blocks_run" and both_agree(run),
      "a name listed as resolved at another gate closes nothing, and the round says so", run.said)
run = Run(CONDUCTOR_REVIEW_BACKLOG_SEVERITIES="none")
run.stored()
run.edit(lambda s: s["review_budget"]["open_items"].append(dict(s["review_budget"]["open_items"][0], severity="MEDIUM")))
run.edit(lambda f: f["findings"].append(dict(f["findings"][0], severity="MEDIUM")), run.file)
run.round([], ["QA-1"])
check(both_agree(run) and "none" in run.out and {i["status"] for i in run.budget["open_items"]} == {"resolved"},
      "one id open at two severities closes as one finding", run.said)
LONG = "Q" * 200
run = Run()
for findings, resolved in (([dict(QA1, id=LONG)], []),) * 3:
    run.round(findings, resolved)
listed = run.line("MUST-FIX")
run.phase(3)
run.round([], [listed])
check(both_agree(run) and "none" in run.out, "an id too long to show whole closes by the name the list shows", f"{listed} {run.said}")

# 7c. Damaged records say so.
run = Run().stored()
run.edit(lambda s: s["review_budget"]["open_items"][0].pop("id"))
check(run.round([]) == 2 and "Traceback" not in run.err, "a must-fix item without an id is refused cleanly", run.said)
run = Run().stored()
run.call("report", "--format", "json")
check(json.loads(run.out)["must_fix"] == {"open": [STORED["id"]], "problem": None}, "the JSON report lists the must-fix", run.said)
later = Run(workflow="wf-2", folder=run.dir)
later.call("report", "--format", "json")
check(json.loads(later.out)["must_fix"]["open"] == [OLD], "also an earlier run's", later.said)
run = Run().stored()
os.unlink(run.file)
run.call("report", "--format", "json")
check("must-fix.json" in (json.loads(run.out)["must_fix"]["problem"] or ""), "and says when the file is missing", run.said)

# 8. The list for reviewers and the builder, and the report.
run = Run().stored()
check(run.call("must-fix") == 0 and "2:qa_tests:QA-1" in run.out and QA1["title"] in run.out, "must-fix lists the finding", run.said)
run.phase(4)
run.call("report")
check(run.out.startswith("**NOT RELEASED: 1 HIGH security finding(s) open.**") and "phase 4" in run.out.splitlines()[0]
      and "2:qa_tests:QA-1" in run.out, "the report starts with it and says how far the run got", run.said)
run = Run()
check(run.call("must-fix") == 0 and "none" in run.out, "no must-fix: the list says none", run.said)
run.round([])
run.call("report")
check("NOT RELEASED" not in run.out, "and the report does not mention it", run.said)

# 9. A repair round cannot be written into the state by hand.
for change, what in ((lambda s: s["review_budget"]["gates"]["2:qa_tests"]["repair"].update(max_rounds=9), "more rounds"),
                     (lambda s: s["review_budget"]["gates"]["2:qa_tests"].pop("repair"), "a second repair round"),
                     (lambda s: s["review_budget"].update(cap_hits=[]), "a repair round without its cap hit")):
    run = Run()
    run.round([QA1])
    run.round([QA1])
    try:
        run.edit(change)
        rc = run.round([QA1])
    except KeyError as e:
        rc = f"no {e}"
    check(rc == 2, f"a state edited to give {what} is refused", run.said)

for d in TMP:
    shutil.rmtree(d, ignore_errors=True)
print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
