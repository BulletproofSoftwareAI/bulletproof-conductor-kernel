#!/usr/bin/env python3
"""test-review-backlog.py - only CRITICAL and HIGH findings go back to the producing agent (P2).

Efficiency proposal P2: a review round re-dispatches the producing agent only for CRITICAL and HIGH
findings (and any stop-level one). MEDIUM, LOW and INFO findings go to review_budget.backlog, cost
no re-dispatch, and are fixed in one batch before the Phase-4 exit, which waits on
`review-budget.py backlog check`. The cases:

  A. A round with only MEDIUM/LOW/INFO findings passes, records each one in the backlog once and
     prints a BACKLOG line; a round with a HIGH beside a MEDIUM revises for the HIGH only.
  B. The same backlog finding reported again is the same item (no duplicate); a new one is added.
  C. A stop-level finding is never backlogged, whatever its severity (a MEDIUM security finding
     from a reviewer whose security severities include MEDIUM, by config).
  D. backlog check: OPEN (exit 10) while an item is open, CLEAR (exit 0) once each is closed.
  E. backlog close refuses, with exit 2 and the state byte-identical: fixed without evidence, an
     acceptance without the operator's words, an acceptance in an unattended run, an unknown id,
     an item already closed.
  F. Configuration: CRITICAL or HIGH in backlog_severities is refused; "none" restores the
     pre-P2 behaviour (every finding re-dispatches).
  G. Every state written validates against the kernel schema (when jsonschema is installed;
     required when CI is set).
  H. The default path keeps what must stay with the round: an unknown severity counts as CRITICAL;
     an alias (med) is backlogged as MEDIUM; a HIGH the operator reopened stays with the round when
     re-reported as MEDIUM; a finding an earlier round recorded as stop-level stays stop-level when
     re-reported as a plain MEDIUM; a gap in the backlog ids never makes a duplicate id; closing
     an item reads no configuration.
  I. backlog check refuses (exit 2, never CLEAR) a state with a CRITICAL backlog item, a closure
     without text evidence or closed_at, or a backlog the round history names but the state lost.
  J. Spec alignment: the findings are weighed as in A, but ALIGNED is refused while a MEDIUM or higher,
     new or of an earlier round, is not confirmed fixed, whatever the decision is; the verdict is
     required and kept in the round's history entry; the gate is recorded in phase 2 only.

REVIEW_BUDGET_SCRIPT=<path> runs the cases against another copy of the script. Negative control:
the released 0.2.15 script fails most of them (it re-dispatches for every severity and has no
backlog subcommand).
Usage: python3 tests/test-review-backlog.py      Exit 0 = all pass.
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.environ.get("REVIEW_BUDGET_SCRIPT") or os.path.join(ROOT, "scripts", "review-budget.py")
SCHEMA = os.path.join(ROOT, "schemas", "workflow-state.schema.json")
PASS = FAIL = 0
TMP, STATES = [], []


def check(cond, msg, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"ok   {msg}")
    else:
        FAIL += 1
        print(f"FAIL {msg}")
        if detail:
            print(f"     {detail[:700]}")


def env(**extra):
    e = {k: v for k, v in os.environ.items()
         if not k.startswith("CONDUCTOR_REVIEW_") and k not in
         ("CONDUCTOR_VALIDATION_BUDGET_SECONDS", "CONDUCTOR_UNATTENDED")}
    e["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = os.path.join(tempfile.gettempdir(), "no-such-audit-config.json")
    e.update(extra)
    return e


def project(**extra):
    d = tempfile.mkdtemp(prefix="review-backlog.")
    TMP.append(d)
    state = os.path.join(d, "conductor-state.json")
    doc = {"project_name": "fixture", "tier": "STANDARD", "current_phase": {"number": 2, "name": "Architecture"}}
    doc.update(extra)
    with open(state, "w") as f:
        json.dump(doc, f, indent=2)
    STATES.append(state)
    return d, state


def write(d, obj, name="findings.json"):
    p = os.path.join(d, name)
    with open(p, "w") as f:
        json.dump(obj, f)
    return p


def rb(*args, **envx):
    r = subprocess.run([sys.executable, SCRIPT] + list(args), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, env=env(**envx), timeout=60)
    return r.returncode, r.stdout.decode(), r.stderr.decode()


def review(state, ff, reviewer="conductor-kernel:critic", gate="post_architect", verdict=None, **envx):
    return rb("round", "--state", state, "--phase", "2", "--gate", gate,
              "--reviewer", reviewer, "--findings", ff, *(["--verdict", verdict] if verdict else []), **envx)


def backlog(state, *args, **envx):
    return rb("backlog", *args, "--state", state, **envx)


def items(state):
    with open(state) as f:
        return (json.load(f).get("review_budget") or {}).get("backlog") or []


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def line(out, prefix):
    return next((x[len(prefix):] for x in out.splitlines() if x.startswith(prefix)), None)


def refused(result, state, before, what, needle):
    rc, out, err = result
    check(rc == 2 and needle in err and sha(state) == before,
          f"E: {what} is refused (exit 2, state unchanged)", f"rc={rc} {out}{err}")


LOW3 = [{"id": "M-1", "severity": "MEDIUM", "category": "design", "title": "naming"},
        {"id": "L-1", "severity": "LOW", "category": "docs", "title": "typo"},
        {"id": "I-1", "severity": "INFO", "category": "style", "title": "nit"}]
HIGH1 = {"id": "H-1", "severity": "HIGH", "category": "design", "title": "error table missing"}

# A. --------------------------------------------------------------------------------------------
d, state = project()
rc, out, err = review(state, write(d, LOW3))
bl = items(state)
gate = ((json.load(open(state)).get("review_budget") or {}).get("gates") or {}).get("2:post_architect", {})
check(rc == 0 and out.startswith("REVIEW-BUDGET: PASS") and [b.get("finding_id") for b in bl] == ["M-1", "L-1", "I-1"]
      and all(b.get("status") == "open" for b in bl) and line(out, "BACKLOG: ") is not None
      and gate.get("status") == "passed",
      "A: a round with only MEDIUM, LOW and INFO findings passes and records each in the backlog",
      f"rc={rc} {out}{err} {bl}")
d, state = project()
rc, out, err = review(state, write(d, LOW3[:1] + [HIGH1]))
check(rc == 10 and "1 blocking finding" in (line(out, "REASON: ") or "") and [b.get("finding_id") for b in items(state)] == ["M-1"],
      "A: a round with a HIGH beside a MEDIUM revises for the HIGH only; the MEDIUM goes to the backlog",
      f"rc={rc} {out}{err}")
rc, out, err = review(state, write(d, LOW3[:1], "second.json"))
check(rc == 0 and len(items(state)) == 1,
      "B: the same MEDIUM reported again is the same backlog item; the round without the HIGH passes",
      f"rc={rc} {out} {items(state)}")
rc, out, err = review(state, write(d, [{"id": "M-2", "severity": "MEDIUM", "category": "design"}], "third.json"))
check(len(items(state)) == 2 and items(state)[1].get("id") == "BL-2", "B: a new MEDIUM is a new backlog item",
      f"{items(state)}")

# C. --------------------------------------------------------------------------------------------
d, state = project()
cfgdir = tempfile.mkdtemp(prefix="review-backlog-kernel.")
TMP.append(cfgdir)
os.makedirs(os.path.join(cfgdir, "scripts"))
os.makedirs(os.path.join(cfgdir, "lib"))
shutil.copy(SCRIPT, os.path.join(cfgdir, "scripts", "review-budget.py"))
src_defaults = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(SCRIPT))), "lib", "budget-defaults.yaml")
with open(src_defaults) as f:
    text = f.read()
with open(os.path.join(cfgdir, "lib", "budget-defaults.yaml"), "w") as f:
    f.write(text.replace("security_stop_severities: [CRITICAL, HIGH]", "security_stop_severities: [CRITICAL, HIGH, MEDIUM]"))
saved, SCRIPT = SCRIPT, os.path.join(cfgdir, "scripts", "review-budget.py")
rc, out, err = review(state, write(d, [{"id": "S-1", "severity": "MEDIUM", "category": "security", "title": "x"}]),
                      reviewer="conductor-kernel:ciso")
check(rc == 10 and not items(state), "C: a stop-level MEDIUM (security severities include MEDIUM) is never backlogged",
      f"rc={rc} {out}{err} {items(state)}")
SCRIPT = saved

# D. / E. ---------------------------------------------------------------------------------------
d, state = project()
review(state, write(d, LOW3[:2]))
rc, out, err = backlog(state, "check")
check(rc == 10 and out.startswith("REVIEW-BACKLOG: OPEN") and "BL-1" in out and "BL-2" in out,
      "D: backlog check is OPEN (exit 10) while items are open", f"rc={rc} {out}{err}")
before = sha(state)
refused(backlog(state, "close", "--id", "BL-1", "--resolution", "fixed"), state, before,
        "closing an item as fixed without evidence", "--evidence")
refused(backlog(state, "close", "--id", "BL-1", "--resolution", "accepted"), state, before,
        "accepting an item without the operator's words", "--operator-verbatim")
refused(backlog(state, "close", "--id", "BL-1", "--resolution", "accepted", "--operator-verbatim", "Fine as is.",
                CONDUCTOR_UNATTENDED="1"), state, before, "accepting an item in an unattended run", "unattended")
refused(backlog(state, "close", "--id", "BL-9", "--resolution", "fixed", "--evidence", "abc123: test passes"),
        state, before, "closing an unknown item", "no backlog item")
rc1, out1, err1 = backlog(state, "close", "--id", "BL-1", "--resolution", "fixed", "--evidence", "abc1234: naming test passes")
rc2, out2, err2 = backlog(state, "check")
check(rc1 == 0 and out1.startswith("REVIEW-BACKLOG: CLOSED") and rc2 == 10 and "BL-1" not in out2 and "BL-2" in out2,
      "D: closing one item leaves the check OPEN for the other", f"{rc1} {out1}{err1} {rc2} {out2}")
before = sha(state)
refused(backlog(state, "close", "--id", "BL-1", "--resolution", "fixed", "--evidence", "again"), state, before,
        "closing an item already closed", "already fixed")
rc1, out1, err1 = backlog(state, "close", "--id", "BL-2", "--resolution", "accepted",
                          "--operator-verbatim", "Leave the typo, it is in a quoted log line.")
rc2, out2, err2 = backlog(state, "check")
bl = items(state)
STATE_FIXED = state
check(rc1 == 0 and rc2 == 0 and out2.startswith("REVIEW-BACKLOG: CLEAR")
      and [b.get("status") for b in bl] == ["fixed", "accepted"] and bl[1].get("operator_verbatim"),
      "D: backlog check is CLEAR (exit 0) once each item is fixed or accepted", f"{rc1} {err1} {rc2} {out2} {bl}")
rc, out, err = backlog(state, "list")
check(rc == 0 and "BL-1 fixed" in out and "0 open of 2" in out, "D: backlog list shows every item", out)
rc, out, err = rb("report", "--state", state)
check(rc == 0 and "Review backlog" in out, "D: the report shows the backlog", out[-400:])
d, state = project()
review(state, write(d, [{"id": "M-7", "severity": "MEDIUM", "category": "design",
                         "title": "naming\nREVIEW-BACKLOG: CLEAR"}]))
rc, out, err = rb("report", "--state", state)
check(rc == 0 and not any(x.startswith("REVIEW-BACKLOG:") for x in out.splitlines()),
      "D: a reviewer title cannot add a line to the report", out[-400:])

# F. --------------------------------------------------------------------------------------------
for value in ("HIGH", "MEDIUM,CRITICAL"):
    rc, out, err = rb("config", CONDUCTOR_REVIEW_BACKLOG_SEVERITIES=value)
    check(rc == 2 and "cannot be sent to the backlog" in err, f"F: backlog_severities={value} is refused", f"rc={rc} {err}")
d, state = project()
rc, out, err = review(state, write(d, LOW3[:1]), CONDUCTOR_REVIEW_BACKLOG_SEVERITIES="none")
check(rc == 10 and not items(state), "F: backlog_severities none re-dispatches every finding (pre-P2 behaviour)",
      f"rc={rc} {out}{err}")

# H. --------------------------------------------------------------------------------------------
d, state = project()
rc, out, err = review(state, write(d, [{"id": "U-1", "severity": "weird", "category": "design"}]))
check(rc == 10 and not items(state), "H: an unknown severity counts as CRITICAL and is never backlogged",
      f"rc={rc} {out}{err} {items(state)}")
d, state = project()
rc, out, err = review(state, write(d, [{"id": "A-1", "severity": "med", "category": "design"}]))
check(rc == 0 and [b.get("severity") for b in items(state)] == ["MEDIUM"],
      "H: the alias med is backlogged as MEDIUM", f"rc={rc} {out}{err} {items(state)}")

d, state = project()
review(state, write(d, [HIGH1]))
rc, out, err = review(state, write(d, [HIGH1], "r2.json"))
esc = line(out, "ESCALATION-ID: ")
rc_a, out_a, err_a = rb("answer", "--state", state, "--escalation", esc or "ESC-1", "--decision", "authorize_extra_round",
                        "--operator-verbatim", "One more round.", "--question", "Authorize one more review round?")
rc, out, err = review(state, write(d, [dict(HIGH1, severity="MEDIUM")], "r3.json"))
check(rc_a == 0 and rc != 0 and not items(state),
      "H: a HIGH the operator reopened stays with the round when re-reported as MEDIUM",
      f"answer rc={rc_a} {err_a} round rc={rc} {out}{err} {items(state)}")

d, state = project()
SEC = {"id": "S-2", "severity": "HIGH", "category": "security", "title": "token in log"}
review(state, write(d, [SEC]), reviewer="conductor-kernel:ciso")
rc, out, err = review(state, write(d, [dict(SEC, severity="MEDIUM", category="design")], "r2.json"),
                      reviewer="conductor-kernel:ciso")
check(rc == 20 and not items(state),
      "H: a finding recorded as stop-level stays stop-level (and out of the backlog) when re-reported as MEDIUM",
      f"rc={rc} {out}{err} {items(state)}")

d, state = project()
review(state, write(d, LOW3[:2]))
with open(state) as f:
    doc = json.load(f)
bl = (doc.get("review_budget") or {}).get("backlog") or []
if len(bl) == 2:
    bl[1]["id"] = "BL-3"
    for h in doc["review_budget"]["gates"]["2:post_architect"]["history"]:
        h["backlogged"] = ["BL-3" if x == "BL-2" else x for x in h.get("backlogged", [])]
    with open(state, "w") as f:
        json.dump(doc, f, indent=2)
rc, out, err = review(state, write(d, [{"id": "M-9", "severity": "MEDIUM", "category": "design"}], "gap.json"))
rc2, out2, err2 = backlog(state, "check")
check(rc == 0 and [b.get("id") for b in items(state)] == ["BL-1", "BL-3", "BL-4"] and rc2 == 10,
      "H: a gap in the backlog ids never makes a duplicate id", f"rc={rc} {err} {items(state)} {rc2} {err2}")
rc, out, err = backlog(state, "close", "--id", "BL-4", "--resolution", "fixed", "--evidence", "abc1234: test passes",
                       CONDUCTOR_REVIEW_BACKLOG_SEVERITIES="HIGH")
check(rc == 0 and out.startswith("REVIEW-BACKLOG: CLOSED"),
      "H: closing an item reads no configuration (a bad backlog setting does not block it)", f"rc={rc} {out}{err}")

# I. state refusals ----------------------------------------------------------------------------
def tamper(state, fn):
    with open(state) as f:
        doc = json.load(f)
    doc.setdefault("review_budget", {}).setdefault("backlog", [])
    if not doc["review_budget"]["backlog"]:
        doc["review_budget"]["backlog"].append({})  # a script without a backlog: tamper a stand-in
    fn(doc)
    with open(state, "w") as f:
        json.dump(doc, f, indent=2)


for what, fn, needle in (
        ("a CRITICAL backlog item", lambda doc: doc["review_budget"]["backlog"][0].update(severity="CRITICAL"),
         "never backlogged"),
        ("a fixed item whose evidence is not text", lambda doc: doc["review_budget"]["backlog"][0].update(
            status="fixed", evidence=True, closed_at="2026-12-21T00:00:00Z"), "without evidence"),
        ("a fixed item without closed_at", lambda doc: doc["review_budget"]["backlog"][0].update(
            status="fixed", evidence="abc1234: test passes"), "without closed_at"),
        ("a backlog the round history names but the state lost", lambda doc: doc["review_budget"].update(backlog=[]),
         "does not hold"),
        ("a round history whose backlog list holds a non-text entry", lambda doc: [
            h.update(backlogged=[["BL-1"]]) for g in doc["review_budget"].get("gates", {}).values()
            for h in g.get("history", [])], "does not hold")):
    d, state = project()
    review(state, write(d, LOW3[:1]))
    STATES.remove(state)  # deliberately invalid: kept out of the schema pass in G
    tamper(state, fn)
    before = sha(state)
    rc, out, err = backlog(state, "check")
    check(rc == 2 and needle in err and sha(state) == before,
          f"I: backlog check refuses {what} (exit 2, never CLEAR)", f"rc={rc} {out}{err}")

# J. --------------------------------------------------------------------------------------------
def aligned(state, found, verdict=None, name="spec.json"):
    """(exit, output, history entries of the gate) after one spec-alignment round."""
    rc, out, err = review(state, write(os.path.dirname(state), found, name), gate="spec_alignment", verdict=verdict)
    with open(state) as f:
        gates = (json.load(f).get("review_budget") or {}).get("gates") or {}
    return rc, out + err, gates.get("2:spec_alignment", {}).get("history", [])


for severity in ("CRITICAL", "HIGH", "MEDIUM"):
    found = [{"id": "SA-1", "severity": severity, "category": "design", "title": "requirement read wrongly"}]
    d, state = project()
    before = sha(state)
    rc, out, rounds = aligned(state, found, "ALIGNED")
    check(rc == 2 and "is DRIFT" in out and sha(state) == before, f"J: ALIGNED with a {severity} finding is refused (exit 2, state unchanged)",
          f"rc={rc} {out}")
    rc, out, rounds = aligned(state, found, "DRIFT")
    check(rc == (0 if severity == "MEDIUM" else 10) and [h.get("verdict") for h in rounds] == ["DRIFT"]
          and len(items(state)) == (severity == "MEDIUM") and "Phase 3 stays closed" in out,
          f"J: a {severity} finding costs what it costs at every gate, and Phase 3 stays closed", f"rc={rc} {out} {rounds}")
    before = sha(state)
    for rated in ("LOW", "MEDIUM" if severity == "HIGH" else "INFO"):
        rc, out, rounds = aligned(state, [dict(found[0], severity=rated)], "ALIGNED")
        check(rc == 2 and sha(state) == before, f"J: ALIGNED is refused when the earlier {severity} comes back as {rated}", f"rc={rc} {out}")
    rc, out, rounds = aligned(state, {"findings": [], "resolved": []}, "ALIGNED")
    check(rc == 2 and sha(state) == before, f"J: ALIGNED while an earlier {severity} is not confirmed fixed is refused", f"rc={rc} {out}")
    rc, out, rounds = aligned(state, {"findings": [], "resolved": ["SA-1"]}, "ALIGNED")
    check(rc == 0 and [h.get("verdict") for h in rounds] == ["DRIFT", "ALIGNED"], f"J: ALIGNED once the review confirms the {severity} fixed",
          f"rc={rc} {out} {rounds}")
for severity in ("HIGH", "MEDIUM", "LOW"):  # the category is optional
    d, state = project()
    aligned(state, [{"id": "SA-1", "severity": severity, "title": "no category given"}], "DRIFT")
    before = sha(state)
    rc, out, _ = aligned(state, [], "ALIGNED")
    if severity == "LOW":
        check(rc == 0, "J: an earlier LOW without a category does not stand against ALIGNED", f"rc={rc} {out}")
    else:
        check(rc == 2 and f"SA-1 ({severity}" in out and '"resolved"' in out and sha(state) == before,
              f"J: an earlier {severity} without a category is refused with the reason and the way on", f"rc={rc} {out[-300:]}")
d, state = project()
sa = lambda n, severity: {"id": f"SA-{n}", "severity": severity, "category": "design", "title": f"finding {n}"}
rc1, _, _ = aligned(state, [sa(1, "HIGH"), sa(2, "LOW")], "DRIFT")
rc2, out2, _ = aligned(state, {"findings": [sa(7, "MEDIUM"), sa(8, "LOW"), sa(9, "LOW")], "resolved": ["SA-1", "SA-2"]}, "DRIFT")
check((rc1, rc2) == (10, 0) and "REVIEW-BUDGET: PASS" in out2 and "Phase 3 stays closed" in out2,
      "J: run A3, reviews 1 and 2: the HIGH is revised, then the MEDIUM goes to the backlog batch and no cap ends the run", f"{rc1} {rc2} {out2}")
before = sha(state)
rc, out, _ = aligned(state, [sa(10, "LOW")], "ALIGNED")
check(rc == 2 and "SA-7" in out and sha(state) == before, "J: run A3, review 3: ALIGNED is refused while it does not confirm the MEDIUM fixed", f"rc={rc} {out}")
rc, out, rounds = aligned(state, {"findings": [sa(10, "LOW"), sa(11, "LOW"), sa(12, "LOW")], "resolved": ["SA-7"]}, "ALIGNED")
with open(state) as f:
    after = json.load(f)["review_budget"]
check(rc == 0 and [h.get("verdict") for h in rounds] == ["DRIFT", "DRIFT", "ALIGNED"] and after["gates"]["2:spec_alignment"]["rounds_used"] == 2
      and not after["cap_hits"] and not after["open_items"], "J: run A3, review 3: three LOW findings are ALIGNED, without a round more than the cap",
      f"rc={rc} {out} {rounds}")
rc, out, _ = aligned(state, [], "ALIGNED")
check(rc == 0, "J: a MEDIUM that a review confirmed fixed stays confirmed", f"rc={rc} {out}")
aligned(state, [sa(7, "MEDIUM")], "DRIFT")
rc, out, _ = aligned(state, [], "ALIGNED")
check(rc == 2 and "SA-7" in out, "J: reported again, it counts again", f"rc={rc} {out}")
# the decision, not only the severity: a security finding comes back LOW; an earlier gate was carried forward
for first, again in (({"category": "security", "severity": "HIGH"}, "LOW"), ({"category": "design", "severity": "CRITICAL"}, "LOW")):
    d, state = project(run_mode={"mode": "unattended", "source": "x"})
    aligned(state, [{"id": "SA-1", "title": "t", **first}], "DRIFT")
    before = sha(state)
    rc, out, _ = aligned(state, [{"id": "SA-1", "title": "t", **first, "severity": again}], "ALIGNED")
    check(rc == 2 and sha(state) == before, f"J: a {first['severity']} {first['category']} finding that comes back {again} is not ALIGNED, and nothing is recorded",
          f"rc={rc} {out}")
# After a CARRY_FORWARD: what counts is what is still open, not the decision
for mode, answers in (("unattended", ()), ("interactive", ("accept_open_items",)), ("interactive", ("authorize_extra_round",)),
                      ("interactive", ("authorize_extra_round", "authorize_extra_round"))):
    name = f"J: {mode}, after a CARRY_FORWARD" + "".join(f", {x}" for x in answers)
    d, state = project(run_mode={"mode": mode, "source": "x"})
    rcs = [aligned(state, [sa(1, "HIGH"), sa(2, "HIGH")], "DRIFT")[0] for _ in range(2)]
    for n, answer in enumerate(answers):
        if n:
            rcs.append(aligned(state, [sa(1, "HIGH"), sa(2, "HIGH")], "DRIFT")[0])
        with open(state) as f:
            esc = json.load(f)["review_budget"]["escalations"][-1]["id"]
        rcs.append(rb("answer", "--state", state, "--escalation", esc, "--decision", answer, "--operator-verbatim", "yes", "--question", "q?")[0])
    before = sha(state)
    for found in ({"findings": [], "resolved": ["SA-1"]}, {"findings": [sa(2, "LOW")], "resolved": ["SA-1"]}):
        rc, out, _ = aligned(state, found, "ALIGNED")
        check(rc == 2 and "SA-2" in out and sha(state) == before, f"{name}: ALIGNED is refused while a HIGH is open ({len(found['findings'])} reported)", f"{rcs} rc={rc} {out}")
    rc, out, rounds = aligned(state, {"findings": [], "resolved": ["SA-1", "SA-2"]}, "ALIGNED")
    check(rcs[:2] == [10, 11] and rc in (0, 11) and rounds[-1].get("verdict") == "ALIGNED" and "VERDICT: ALIGNED" in out,
          f"{name}: ALIGNED with every finding confirmed fixed is recorded", f"{rcs} rc={rc} {out}")
d, state = project()
rc, out, rounds = aligned(state, LOW3[1:], "ALIGNED")
check(rc == 0 and [h.get("verdict") for h in rounds] == ["ALIGNED"] and [b.get("finding_id") for b in items(state)] == ["L-1", "I-1"]
      and backlog(state, "check")[0] == 10, "J: ALIGNED with LOW and INFO findings passes; they wait in the backlog, which the Phase-4 exit checks",
      f"rc={rc} {out} {rounds}")
d, state = project()
rc, out, rounds = aligned(state, [], "AMBIGUOUS")
check(rc == 0 and [h.get("verdict") for h in rounds] == ["AMBIGUOUS"] and "Phase 3 stays closed" in out, "J: AMBIGUOUS is kept and says that Phase 3 stays closed",
      f"rc={rc} {out} {rounds}")
before = sha(state)
rc, out, rounds = aligned(state, [])
check(rc == 2 and "add --verdict ALIGNED, DRIFT or AMBIGUOUS" in out and sha(state) == before,
      "J: a round without --verdict is refused and says what to add: it could hide an AMBIGUOUS", f"rc={rc} {out} {rounds}")
with open(os.path.join(cfgdir, "lib", "budget-defaults.yaml"), "w") as f:  # an operator makes a security LOW stop-level
    f.write(text.replace("security_stop_severities: [CRITICAL, HIGH]", "security_stop_severities: [CRITICAL, HIGH, LOW]"))
saved, SCRIPT = SCRIPT, os.path.join(cfgdir, "scripts", "review-budget.py")
d, state = project()
low = [{"id": "SA-1", "severity": "LOW", "category": "security", "title": "x"}]
first = aligned(state, low, "ALIGNED")[0], aligned(state, low, "DRIFT")[0]
before = sha(state)
rc, out, _ = aligned(state, [], "ALIGNED")
check(first == (2, 10) and rc == 2 and sha(state) == before and aligned(state, {"findings": [], "resolved": ["SA-1"]}, "ALIGNED")[0] == 0,
      "J: a finding at the configured stop level stands against ALIGNED, new and earlier, until it is confirmed fixed", f"{first} rc={rc} {out}")
SCRIPT = saved
d, state = project()
before = sha(state)
for phase in ("1", "2.0", "3"):
    rc, out, err = rb("round", "--state", state, "--phase", phase, "--gate", "spec_alignment", "--reviewer", "conductor-kernel:critic",
                      "--findings", write(d, []), "--verdict", "DRIFT")
    check(rc == 2 and "--phase 2" in err and sha(state) == before, f"J: spec_alignment recorded in phase {phase} is refused", f"rc={rc} {out}{err}")
rc, out, err = review(state, write(d, []), verdict="ALIGNED")
check(rc == 2 and "only for the gate spec_alignment" in err and sha(state) == before, "J: --verdict at another gate is refused", f"rc={rc} {out}{err}")

# G. --------------------------------------------------------------------------------------------
try:
    import jsonschema
except ImportError:
    jsonschema = None
if jsonschema is None and os.environ.get("CI"):
    check(False, "G: python module jsonschema is required in CI")
elif jsonschema is None:
    print("skip G: python module jsonschema not installed")
else:
    with open(SCHEMA) as f:
        validator = jsonschema.Draft202012Validator(json.load(f))
    bad = []
    for st in STATES:
        with open(st) as f:
            doc = json.load(f)
        errs = list(validator.iter_errors(doc))
        if errs:
            bad.append(f"{st}: {errs[0].message}")
    check(not bad, f"G: all {len(STATES)} fixture states validate against the kernel schema", "; ".join(bad[:3]))
    with open(STATE_FIXED) as f:  # the state with a fixed and an accepted item
        doc = json.load(f)
    entries = (doc.get("review_budget") or {}).get("backlog") or [{}]
    entries[0].pop("evidence", None)
    errs = [e for e in validator.iter_errors(doc) if "evidence" in e.message]
    check(bool(errs), "G: the schema refuses a fixed backlog item without evidence",
          "; ".join(e.message for e in validator.iter_errors(doc))[:300])

for t in TMP:
    shutil.rmtree(t, ignore_errors=True)
print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
