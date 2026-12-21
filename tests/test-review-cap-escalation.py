#!/usr/bin/env python3
"""test-review-cap-escalation.py - a review loop over its cap stops and escalates (P1).

Proposal P1 of the conductor efficiency work: every review gate has a round cap; a loop that
reaches it, or is run again past it, stops looping and is escalated to the operator with the
residual findings, and only an operator authorization buys exactly one more round. These are
fixture tests of scripts/review-budget.py:

  A. A reviewer that never approves: REVISE under the cap, then the loop stops at the cap
     (never REVISE again) with an ESCALATE line, the operator's options and a pending
     review_budget.escalations entry naming the residual finding. A review run past the cap
     is not a new round: it stops again and records a second escalation (over_cap_review).
  B. A CRITICAL finding at the cap stops the run; its escalation offers only stop_run.
  C. review-budget.py authorize buys exactly one more round: the next review is round 3 of 3,
     a clean re-review then passes, a still-failing one stops at the new cap, and a review
     after that is past the cap again.
  D. authorize refuses, with exit 2 and the state file unchanged: a stopped run (rule D1), a
     gate still under its cap, a gate never reviewed, and empty operator text.
  E. Control: a round under the cap records no escalation.
  F. The resulting state validates against schemas/workflow-state.schema.json (when the
     jsonschema module is installed).

REVIEW_BUDGET_SCRIPT=<path> runs the cases against another copy of the script; the negative
control is the released 0.2.15 script, which fails A, B, C, D and F.

Every case works on a temp copy of a state file; nothing outside temp dirs is written.
Usage: python3 tests/test-review-cap-escalation.py      Exit 0 = all pass.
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
TMP = []


def check(cond, msg, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"ok   {msg}")
    else:
        FAIL += 1
        print(f"FAIL {msg}")
        if detail:
            print(f"     {detail[:600]}")


def env():
    e = {k: v for k, v in os.environ.items()
         if not k.startswith("CONDUCTOR_REVIEW_MAX_ROUNDS") and k != "CONDUCTOR_VALIDATION_BUDGET_SECONDS"}
    # The audit emitter must never read the operator's real audit config.
    e["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = os.path.join(tempfile.gettempdir(), "no-such-audit-config.json")
    return e


def project(tier="STANDARD"):
    d = tempfile.mkdtemp(prefix="review-cap-escalation.")
    TMP.append(d)
    state = os.path.join(d, "conductor-state.json")
    with open(state, "w") as f:
        json.dump({"project_name": "fixture", "tier": tier,
                   "current_phase": {"number": 2, "name": "Architecture"}}, f, indent=2)
    return d, state


def write(d, obj, name="findings.json"):
    p = os.path.join(d, name)
    with open(p, "w") as f:
        json.dump(obj, f)
    return p


def rb(*args):
    r = subprocess.run([sys.executable, SCRIPT] + list(args), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, env=env(), timeout=60)
    return r.returncode, r.stdout.decode(), r.stderr.decode()


def review(state, findings_path, gate="post_architect"):
    return rb("round", "--state", state, "--phase", "2", "--gate", gate,
              "--reviewer", "conductor-kernel:critic", "--findings", findings_path)


def authorize(state, gate="post_architect", verbatim="Yes, one more round.", question="Authorize one more review round?"):
    return rb("authorize", "--state", state, "--phase", "2", "--gate", gate,
              "--operator-verbatim", verbatim, "--question", question)


def budget(state):
    with open(state) as f:
        return json.load(f).get("review_budget") or {}


def sha(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def line(out, prefix):
    return next((x for x in out.splitlines() if x.startswith(prefix)), None)


HIGH = [{"id": "HIGH-1", "severity": "HIGH", "category": "design", "title": "error table missing"}]

# A. A reviewer that never approves ---------------------------------------------------------
d, state = project()
ff = write(d, HIGH)
seen = []
for _ in range(10):  # far more than any cap: the loop must end by itself
    rc, out, err = review(state, ff)
    seen.append((rc, out))
    if rc != 10:
        break
decisions = [(rc, out.splitlines()[0] if out else "") for rc, out in seen]
check(decisions == [(10, "REVIEW-BUDGET: REVISE"), (11, "REVIEW-BUDGET: CARRY_FORWARD")],
      "A: REVISE under the cap, then the loop stops at the phase-2 cap of 2", repr(decisions))
last = seen[-1][1]
check(line(last, "ESCALATE: ") is not None and "HIGH-1" in (line(last, "ESCALATE: ") or ""),
      "A: the capped round prints an ESCALATE line naming the residual finding", last)
check(line(last, "OPTIONS: ") == "OPTIONS: accept_open_items, authorize_extra_round, stop_run",
      "A: the escalation offers accept_open_items, authorize_extra_round, stop_run", last)
esc = budget(state).get("escalations") or []
check(len(esc) == 1 and esc[0].get("trigger") == "cap_reached" and esc[0].get("decision") == "CARRY_FORWARD"
      and esc[0].get("status") == "pending" and esc[0].get("finding_ids") == ["HIGH-1"]
      and esc[0].get("max_rounds") == 2 and esc[0].get("rounds_used") == 2,
      "A: review_budget.escalations records one pending cap_reached escalation", json.dumps(esc))

rc, out, err = review(state, ff)  # the caller ignores the cap and reviews again
check(rc == 11 and out.startswith("REVIEW-BUDGET: CARRY_FORWARD"),
      "A: a review run past the cap is not a new round (no REVISE)", f"rc={rc} {out}{err}")
esc = budget(state).get("escalations") or []
gate = budget(state).get("gates", {}).get("2:post_architect", {})
check(len(esc) == 2 and esc[1].get("trigger") == "over_cap_review" and line(out, "ESCALATE: ") is not None,
      "A: the review past the cap is escalated again (over_cap_review)", json.dumps(esc))
check(gate.get("rounds_used") == 2 and gate.get("over_cap_attempts") == 1,
      "A: the round count stays at the cap; the attempt past it is counted separately", json.dumps(gate))

# B. A CRITICAL finding at the cap stops the run --------------------------------------------
d, state = project()
ff = write(d, [{"id": "CRIT-1", "severity": "CRITICAL", "category": "correctness", "title": "data loss"}])
codes = [review(state, ff) for _ in range(3)]
check([c[0] for c in codes[:2]] == [10, 20] and codes[1][1].startswith("REVIEW-BUDGET: STOP"),
      "B: a CRITICAL finding at the cap stops the run", repr([(c[0], c[1][:40]) for c in codes]))
check(line(codes[1][1], "OPTIONS: ") == "OPTIONS: stop_run",
      "B: the escalation of a STOP offers only stop_run", codes[1][1])
esc = budget(state).get("escalations") or []
check(len(esc) == 1 and esc[0].get("decision") == "STOP" and esc[0].get("finding_ids") == ["CRIT-1"],
      "B: the STOP escalation is recorded with the critical finding", json.dumps(esc))
check(codes[2][0] == 20, "B: every later round of a stopped run is STOP", repr(codes[2]))

# C. authorize buys exactly one more round ---------------------------------------------------
d, state = project()
ff = write(d, HIGH)
review(state, ff)
review(state, ff)  # carried forward at the cap of 2
rc, out, err = authorize(state)
check(rc == 0 and out.startswith("REVIEW-BUDGET: AUTHORIZED") and "round 3 of 3" in out,
      "C: authorize records one extra round (round 3 of 3)", f"rc={rc} {out}{err}")
b = budget(state)
gate = b.get("gates", {}).get("2:post_architect", {})
check(gate.get("status") == "open" and gate.get("extra_rounds") == 1 and gate.get("max_rounds") == 3,
      "C: the gate is open again with extra_rounds 1 and a cap of 3", json.dumps(gate))
check([e.get("status") for e in b.get("escalations", [])] == ["answered"]
      and b["escalations"][0].get("answer") == "authorize_extra_round",
      "C: the pending escalation is answered", json.dumps(b.get("escalations")))
auth = b.get("authorizations") or []
check(len(auth) == 1 and auth[0].get("operator_verbatim") == "Yes, one more round."
      and auth[0].get("question") == "Authorize one more review round?" and auth[0].get("recorded_by") == "orchestrator",
      "C: the authorization keeps the operator's words and the question", json.dumps(auth))
check([i.get("status") for i in b.get("open_items", [])] == ["reopened"],
      "C: the carried-forward item is reopened for the extra round", json.dumps(b.get("open_items")))
check(any(h.get("action") == "authorize_extra_round" for h in b.get("cap_hits", [])),
      "C: the authorization is a cap hit, so the audit emitter reports it", json.dumps(b.get("cap_hits")))
rc, out, err = review(state, ff)
check(rc == 11 and line(out, "ESCALATE: ") is not None,
      "C: a still-failing extra round stops at the new cap and escalates again (no REVISE)", f"rc={rc} {out}")
rc, out, err = review(state, ff)
check(rc == 11 and (budget(state).get("escalations") or [{}])[-1].get("trigger") == "over_cap_review",
      "C: one authorization does not unlock a second extra round", f"rc={rc} {out}")

d, state = project()
ff = write(d, HIGH)
review(state, ff)
review(state, ff)
authorize(state)
rc, out, err = review(state, write(d, {"findings": [], "resolved": ["HIGH-1"]}, "resolved.json"))
check(rc == 0 and out.startswith("REVIEW-BUDGET: PASS") and line(out, "ESCALATE: ") is None,
      "C: a clean extra round passes the gate", f"rc={rc} {out}{err}")

# D. authorize refusals ---------------------------------------------------------------------
d, state = project()
ff = write(d, [{"id": "CRIT-1", "severity": "CRITICAL", "category": "correctness", "title": "x"}])
review(state, ff)
review(state, ff)  # STOP
before = sha(state)
rc, out, err = authorize(state)
check(rc == 2 and "rule D1" in err and sha(state) == before,
      "D: a stopped run is never reopened by an authorization (exit 2, state unchanged)", f"rc={rc} {out}{err}")

d, state = project()
review(state, write(d, HIGH))  # round 1 of 2: still under the cap
before = sha(state)
rc, out, err = authorize(state)
check(rc == 2 and "carried forward" in err and sha(state) == before,
      "D: a gate under its cap cannot be authorized (exit 2, state unchanged)", f"rc={rc} {out}{err}")
rc, out, err = authorize(state, gate="post_ciso")
check(rc == 2 and "never reviewed" in err and sha(state) == before,
      "D: a gate never reviewed cannot be authorized", f"rc={rc} {err}")

d, state = project()
ff = write(d, HIGH)
review(state, ff)
review(state, ff)
before = sha(state)
for verbatim, question, what in (("   ", "Q?", "empty operator words"), ("yes", "", "empty question")):
    rc, out, err = authorize(state, verbatim=verbatim, question=question)
    check(rc == 2 and sha(state) == before, f"D: {what} is refused (exit 2, state unchanged)", f"rc={rc} {err}")

# E. Control: under the cap there is nothing to escalate -------------------------------------
d, state = project()
rc, out, err = review(state, write(d, HIGH))
check(rc == 10 and line(out, "ESCALATE: ") is None and not budget(state).get("escalations"),
      "E: a round under the cap records no escalation", f"rc={rc} {out} {budget(state).get('escalations')}")

# F. Schema ---------------------------------------------------------------------------------
try:
    import jsonschema
except ImportError:
    jsonschema = None
if jsonschema is None:
    print("skip F: python module jsonschema not installed")
else:
    d, state = project()
    ff = write(d, HIGH)
    review(state, ff)
    review(state, ff)
    authorize(state)
    review(state, ff)
    with open(SCHEMA) as f:
        schema = json.load(f)
    with open(state) as f:
        doc = json.load(f)
    errors = sorted(jsonschema.Draft202012Validator(schema).iter_errors(doc), key=str)
    check(not errors and "escalations" in doc["review_budget"] and "authorizations" in doc["review_budget"],
          "F: a state with escalations and an authorization validates against the kernel schema",
          "; ".join(e.message for e in errors[:3]))

for t in TMP:
    shutil.rmtree(t, ignore_errors=True)
print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
