#!/usr/bin/env python3
"""test-orchestration-rules.py - the efficiency rules P1-P8 are in the canonical prose and schema.

The conductor efficiency proposals change how the orchestrator runs a workflow. Their rules live
in lib/dispatcher-core.md (the canonical block every domain command file copies verbatim) and
their state records in schemas/workflow-state.schema.json. This suite pins both:

  1. Prose contract: each rule has its section and its load-bearing sentence (review budget and
     escalation P1, CRITICAL/HIGH-only re-dispatch P2, scope freeze P3, spike P4, review wave
     P5, the Gemini reviewer allowlist P6, interface-level architecture and tests-as-plan P7,
     the phase timeline P8), and the superseded wording is gone ("After EVERY agent dispatch",
     "MAX 2 RETRIES", an unbounded "If DRIFT -> re-dispatch").
  2. Process version 2 (§2.11): each rule is pinned, and a control removes each pinned text in turn
     and expects its rule to fail. The section stands on its own, the version 1 sections are
     marked, and every record-run.py command it names exists.
  3. Schema: a state carrying spike, scope_freeze, review_waves and phase_history validates; a
     completed spike without its evidence, a freeze without its time, a wave with a bad
     revision and a timeline entry with a bad time do not.

DISPATCHER_CORE=<file> and WORKFLOW_SCHEMA=<file> run the suite against other copies; the
negative control is the 0.2.15 files, which fail both groups.
Usage: python3 tests/test-orchestration-rules.py      Exit 0 = all pass.
"""

import json
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CORE = os.environ.get("DISPATCHER_CORE") or os.path.join(ROOT, "lib", "dispatcher-core.md")
SCHEMA = os.environ.get("WORKFLOW_SCHEMA") or os.path.join(ROOT, "schemas", "workflow-state.schema.json")
PASS = FAIL = 0


def check(cond, msg, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"ok   {msg}")
    else:
        FAIL += 1
        print(f"FAIL {msg}")
        if detail:
            print(f"     {detail[:400]}")


with open(CORE, encoding="utf-8") as f:
    core = f.read()
flat = re.sub(r"\s+", " ", core)


def section(title, text=None):
    m = re.search(r"^### " + re.escape(title) + r".*?$(.*?)(?=^### |^## |\Z)", core if text is None else text, re.M | re.S)
    return re.sub(r"\s+", " ", m.group(1)) if m else ""


# 1. Prose contract --------------------------------------------------------------------------
rules = [
    ("2.5 Review Budget and Escalation", ["review-budget.py round", "ESCALATE:", "review-budget.py answer",
                                          "authorize_extra_round", "never after a STOP",
                                          "In an unattended run, ask nobody", "answer --state <state file>",
                                          "A budget decision is not a gate verdict", "the exit stays blocked",
                                          "**Text never becomes shell source:**", '"$(cat <file>)"', "| (error) | 2 |"], "P1 review budget and escalation"),
    ("2.5 Review Budget and Escalation", ["MEDIUM, LOW and INFO findings never cause a re-dispatch",
                                          "review-budget.py backlog check", "Before the Phase-4 exit", "the exit proceeds",
                                          "severity is never lowered", "A finding backlogged after that exit is batched the same way",
                                          "There is one batch per exit", "never write that block", "has its backlog items fixed before that exit",
                                          "For a state error never edit `review_budget`",
                                          "left out of the round's findings file, so it never enters the backlog"],
     "P2 CRITICAL/HIGH-only re-dispatch, backlog batch"),
    ("2.8 Scope Freeze", ["Phase-1 exit, after the spike", "follow-up", "CRITICAL or HIGH **security** finding is admitted",
                          "Only the operator classifies", "unattended: admit it"], "P3 scope freeze"),
    ("2.7 Spike Before Architecture", ["STANDARD and MAJOR workflows run a spike before architecture",
                                       "read-only and non-destructive", "secret-scanned", "a file that still fails is deleted, not committed",
                                       "never sends credentials to a third party", "untrusted content",
                                       "In an unattended run a probe that needs an approval is not run"],
     "P4 spike before architecture"),
    ("2.6 Review Wave", ["in parallel", "on that one commit", "`review_waves[]`", "`revision_sha`",
                         "`security_impl`", "`spec_alignment_impl`", "`qa_tests`", "These are not the Phase 1-2 contract gates",
                         "a `STOP` from any gate ends the run",
                         "Merge the counted findings", "Apply any escalation answers first",
                         "highest severity", "own review-budget round"], "P5 parallel review wave"),
    ("2.4 Gemini Validation Protocol", ["Reviewer dispatches, an enumerated allowlist", "conductor-kernel:critic",
                                        "conductor-kernel:ciso", "Every agent not on this list that produces file artifacts is validated",
                                        "validation is not skipped"], "P6 Gemini only after producing agents"),
    ("2.9 Interface-Level Architecture and Tests as Plan", ["interface level", "Security and failure modes",
                                                            "tests-as-plan", "fail-closed test for every security rule",
                                                            "fails when its rule is removed", "only in a disposable checkout of the reviewed commit"], "P7 interface-level architecture, tests as plan"),
]
for title, needles, what in rules:
    body = section(title)
    missing = [n for n in needles if n not in body]
    check(body and not missing, f"prose: {what} (§{title.split()[0]})", f"missing: {missing}" if body else "no section")
check("phase_history[]" in flat and "started_at" in flat and "completed_at" in flat and "Phase timeline (P8)" in flat,
      "prose: P8 phase timeline in State Persistence")
check("SPIKE before architecture" in flat and "REVIEW-WAVE" in flat and "SCOPE-FREEZE" in flat
      and "BUILDER-READBACK before implementer" in flat and "REVIEW-WAVE on the implementer's commit" in flat
      and flat.index("BUILDER-READBACK before implementer") < flat.index("REVIEW-WAVE on the implementer's commit"),
      "prose: the STANDARD template names the spike, the scope freeze and the review wave, readback before the wave")
check("The Gemini remediation loop (§2.4) is not a review round: it keeps its own bound (at most 2 loops, then escalate)." in flat
      and "a Gemini remediation loop): at most 2, then escalate" in flat and "Max 2 full remediation loops per agent per step." in flat,
      "prose: the Gemini remediation loop has one bound (2 loops), not also the review budget")
for gone, what in (("After EVERY agent dispatch returns", "Gemini after every agent dispatch"),
                   ("**MAX 2 RETRIES**", "the unqualified MAX 2 RETRIES rule"),
                   ("If `DRIFT` → re-dispatch architect with specific corrections.", "the unbounded DRIFT re-dispatch")):
    check(gone not in core, f"prose: superseded wording is gone ({what})")

# 2. Process version 2 ----------------------------------------------------------------------
V2 = "2.11 Process Version 2"
v2_rules = [
    ("Phase 1 has the security officer's session before any architecture, and ends by script",
     ["The security officer's session then writes the threats and the security and privacy rules, before any architecture",
      "`record-run.py phase1-check --source <requirements file>`", "only its record `phase1_ready` ends the phase, never a value you write"]),
    ("what the script cannot check goes to the design review by name",
     ['Give each item it reports as "not verified by script" to the design review by name']),
    ("architect and test planner, then the lint", ["The architect writes the design. The test planner (QA) writes one test per rule.",
                                                    "`record-run.py design --lint` until it exits 0"]),
    ("one design review with four sections", ["ONE design review", "CHECKPOINT: DESIGN-REVIEW", "the full original request",
     "`review-budget.py round --gate design_review --sections requirements,security,architecture,alignment`",
     "`--findings` is the critic's report itself, saved unchanged"]),
    ("the review's pass sets the four gates, nobody else",
     ["A pass with the answer ALIGNED sets `post_extraction`, `post_ciso`, `post_architect` and `spec_alignment`; never set them yourself"]),
    ("two rounds at most, the second through recheck", ["Two rounds at most", "`review-budget.py recheck --gate design_review`",
                                                         "the open findings and every changed part",
                                                         "An alignment finding still open after it stops the run"]),
    ("the test-plan review stays, on failing tests", ["`record-run.py design --red`, then hold the second review, POST-QA, on the failing tests",
                                                       "Phase 3 needs all five gates"]),
    ("a STANDARD builder plans and builds in one session", ["**Phase 3, tier STANDARD.**", "MODE: plan-and-implement", "PLAN-TO: docs/plans/<name>.md"]),
    ("the plan is recorded before the first edit, never as approved",
     ["Its first step, before any edit, is `record-run.py record-plan --plan <file>`", "`PLAN_RECORDED`: recorded, never approved"]),
    ("the builder stops before editing", ["It stops before editing when its confidence is below 0.70 or the design lacks a security decision"]),
    ("a fix session does not record the plan again", ["does not record the plan again"]),
    ("every other tier keeps the accepted plan", ["**Phase 3, tier MAJOR, CRITICAL, MINOR or unknown.** The plan is accepted separately",
                                                   "`record-run.py accept-plan --plan <file>`"]),
    ("a run becomes stricter, never looser", ["When the tier rises, the accepted plan is needed from the next dispatch on",
     "A run that was ever MAJOR or CRITICAL never gets the one-session build"]),
    ("the law list is named", ["When a rule has `legal_refs`, the dispatches of the design review and the builder name the path of the law list"]),
    ("unattended questions are answered from the specifications or stop the run",
     ["answer it from the specifications and list answer and source as an assumption", "if they do not answer it, the run stops"]),
    ("what version 2 must not reduce", ["**Not reduced by version 2:**", "security and threat review before code", "no builder approves its own work",
     "an independent security review of the code on the strongest model", "tests first", "scans and SBOM",
     "the release gate with a person's approval", "the audit record"]),
]


def v2_missing(text, needles):
    body = section(V2, text)
    return [n for n in needles if n not in body]


for what, needles in v2_rules:
    missing = v2_missing(core, needles)
    check(not missing, f"version 2: {what}", f"missing: {missing}")
    kept = [n for n in needles if not v2_missing(f"### {V2}\n" + section(V2).replace(n, "", 1), [n])]
    check(not kept, f"control: without its text the rule fails ({what})", f"still found: {kept}")

def between(text, start, end):
    return text.split(start, 1)[-1].split(end, 1)[0] if start in text else ""


around = [
    ("version 1 is the default, and each version names what it skips",
     lambda t: all(n in between(t, "## 2. Agent Dispatch", "### 2.1") for n in (
         "absent means 1", "never changed", "Version 1 follows §2.2 and §2.3 and skips §2.11",
         "Version 2 follows §2.11 and skips §2.2 and §2.3")), "absent means 1"),
    ("the spec alignment check is marked version 1 only",
     lambda t: re.search(r"^### 2\.2 .*Process Version 1 Only", t, re.M), "### 2.2 Spec Alignment Check (Process Version 1 Only"),
    ("the builder readback is marked version 1 only",
     lambda t: re.search(r"^### 2\.3 .*Process Version 1 Only", t, re.M), "### 2.3 Builder Readback (Process Version 1 Only"),
    ("the alignment section inherits the spec_alignment rules of the review budget",
     lambda t: "holds for the findings of section `alignment` at the gate `design_review`" in section("2.5 Review Budget", t), "section `alignment` at the gate"),
    ("an open alignment finding gets no repair round",
     lambda t: "except that such a finding gets no repair round" in section("2.5 Review Budget", t), "gets no repair round"),
    ("gate enforcement points to what ends Phases 1 to 3",
     lambda t: "§2.11 says what sets them and what ends Phases 1 to 3" in between(t, "## 3. Gate Enforcement", "## 4."), "what ends Phases 1 to 3"),
]
for what, holds, text in around:
    check(holds(core), f"version 2: {what}")
    check(text in core and not holds(core.replace(text, "")), f"control: without its text the rule fails ({what})")


def sends_to_v1(text):
    return re.findall(r"§2\.[23](?!\d)", section(V2, text))


check(section(V2) and not sends_to_v1(core), "version 2: the section does not send its reader to a version 1 section")
check(sends_to_v1(core.replace("**Phase 2.**", "**Phase 2.** See §2.3.")), "control: a reference to a version 1 section is found")


def unknown_commands(text):
    with open(os.path.join(ROOT, "scripts", "record-run.py"), encoding="utf-8") as fh:
        source = fh.read()
    named = re.findall(r"record-run\.py ([a-z0-9-]+)(?: (--[a-z]+))?", section(V2, text))
    return [" ".join(n) for n in named if f'"{n[0]}"' not in source or (n[1] and f'"{n[1]}"' not in source)]


check(not unknown_commands(core), "version 2: every record-run.py command it names exists", str(unknown_commands(core)))
check(unknown_commands(core.replace("record-plan --plan", "save-plan --plan")), "control: an unknown command is found")
for name, needles in (("SKILL.md", ["absent means 1", "phase1-check(script)", "CRITIC(design-review, BLOCKING)", "design --red(script) → CRITIC(post-qa, BLOCKING)", "accepted separately first"]),
                      ("references/phase-workflows.md", ["does not bring the one-session build back", "§2.11 has the steps"]),
                      ("references/verification-gates.md", ["### PHASE1-READY", "### DESIGN-REVIEW", "At most two rounds"])):
    with open(os.path.join(ROOT, "skills", "workflow-reference", name), encoding="utf-8") as fh:
        text = fh.read()
    missing = [n for n in needles if n not in text]
    check(not missing, f"version 2: the workflow-reference skill describes it ({name})", f"missing: {missing}")
    check(all(n not in text.replace(n, "", 1) for n in needles), f"control: each pinned text stands once ({name})")

# 3. Schema ----------------------------------------------------------------------------------
try:
    import jsonschema
except ImportError:
    jsonschema = None
if jsonschema is None and os.environ.get("CI"):
    check(False, "schema cases: python module jsonschema is required in CI")
elif jsonschema is None:
    print("skip schema cases: python module jsonschema not installed")
else:
    with open(SCHEMA) as f:
        v = jsonschema.Draft202012Validator(json.load(f), format_checker=jsonschema.FormatChecker())
    good = {
        "project_name": "fixture", "tier": "STANDARD",
        "spike": {"status": "completed", "evidence_path": "docs/spike/evidence.md",
                  "completed_at": "2026-12-20T10:00:00Z"},
        "scope_freeze": {"status": "frozen", "frozen_at": "2026-12-20T10:30:00Z", "frozen_requirement_count": 12,
                         "admitted_after_freeze": [{"id": "CISO-H1", "severity": "HIGH", "category": "security"}],
                         "follow_ups": [{"id": "FU-1", "origin_finding_id": "CRITIC-M2", "origin_severity": "MEDIUM"}]},
        "review_waves": [{"wave_id": "W1", "revision_sha": "a1b2c3d", "gates": ["security_impl", "spec_alignment_impl", "qa_tests"]}],
        "phase_history": [{"phase": 1, "name": "Requirements", "started_at": "2026-12-20T09:00:00Z",
                           "completed_at": "2026-12-20T10:30:00Z"},
                          {"phase": 2, "name": "Architecture", "started_at": "2026-12-20T10:30:00Z", "completed_at": None}],
        "phases_planned": {"1": "Requirements", "2": "Architecture"},
        "task_queue": [{"step": 2, "name": "Data model", "agent": "a", "status": "in_progress", "area": "Accounts", "estimate_hours": 3, "started_at": "2026-12-20T10:31:00Z"}],
        "blocked_tasks": [{"step": 4, "name": "Pay", "blocked_reason": "no provider", "blocked_since": "2026-12-20T10:31:00Z", "waiting_for": "D-7", "area": "Payments"}],
        "completed_tasks": ["old text form", {"step": 1, "name": "Sign in", "area": "Accounts", "estimate_hours": 2.5, "completed_at": "2026-12-20T10:20:00Z"}],
        "open_decisions": ["old text form", {"id": "D-7", "question": "Which provider?"}],
        "decisions": {"D-5": {"question": "Text messages?", "date": "2026-12-20", "choice": "no", "decided_by": "owner"}, "D-1": "old text form"},
        "releases": [{"version": "0.1", "released_at": "2026-12-20T16:00:00Z", "summary": "Sign in"}, {"version": "1.0"}],
        "skipped_gates": [{"gate": "hardening", "status": "skipped_unavailable", "reason": "codehardener_unreachable", "phase": 3}],
    }
    errs = [e.message for e in v.iter_errors(good)]
    check(not errs, "schema: a state with spike, scope_freeze, review_waves, phase_history, and what a status page reads validates", "; ".join(errs[:3]))
    bad_cases = [
        ("spike", {"status": "completed"}, "a completed spike without evidence_path and completed_at"),
        ("spike", {"status": "done"}, "an unknown spike status"),
        ("scope_freeze", {"status": "frozen"}, "a scope freeze without frozen_at"),
        ("scope_freeze", {"status": "open", "frozen_at": "2026-12-20T10:30:00Z"}, "a scope freeze that is not frozen"),
        ("review_waves", [{"wave_id": "W1", "revision_sha": "HEAD", "gates": ["security_impl"]}], "a review wave whose revision is not a commit"),
        ("review_waves", [{"wave_id": "W1", "revision_sha": "a1b2c3d", "gates": []}], "a review wave with no gate"),
        ("phase_history", [{"phase": 1, "started_at": 1734688800}], "a timeline entry whose started_at is not a string"),
        ("task_queue", [{"step": 2, "name": "x", "agent": "a", "status": "pending", "estimate_hours": "3h"}], "a task whose estimate is not a number"),
        ("completed_tasks", [{"name": "x", "area": 4}], "a finished task whose area is not text"),
        ("blocked_tasks", [{"name": "x", "waiting_for": ["D-7"]}], "a blocked task that waits for a list"),
        ("decisions", {"D-5": {"choice": 3}}, "a decision whose choice is not text"),
        ("releases", [{"summary": "Sign in"}], "a release without a version"),
        ("skipped_gates", [{"gate": "hardening"}], "a skipped gate without a reason"),
        ("open_decisions", [{}], "an open decision without id and question"),
        ("open_decisions", [{"id": "D-7"}], "an open decision without a question"),
        ("open_decisions", [{"question": "Which provider?"}], "an open decision without an id"),
        ("open_decisions", [{"id": "", "question": ""}], "an open decision with empty ones"),
    ]
    for key, value, what in bad_cases:
        doc = dict(good, **{key: value})
        check(any(True for _ in v.iter_errors(doc)), f"schema: refuses {what}")

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
