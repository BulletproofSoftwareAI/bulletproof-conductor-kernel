#!/usr/bin/env python3
"""test-review-budget-design.py - the design review of process version 2 (gate design_review) and its recheck.

Each refusal has a control beside it that is accepted, and leaves the state and its mark byte for byte as they were.
Every case works in a temporary folder.
Usage: python3 tests/test-review-budget-design.py      Exit 0 = all pass.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "review-budget.py")
FIXTURES = os.path.join(ROOT, "tests", "fixtures", "design-review")
SECTIONS = ["requirements", "security", "architecture", "alignment"]
GATES = ["post_extraction", "post_architect", "spec_alignment"]
WORDS = {0: "PASS", 2: "REFUSED", 10: "REVISE", 11: "CARRY_FORWARD", 20: "STOP"}
PASSED = FAILED = 0
TMP = []


def check(cond, msg, detail=""):
    global PASSED, FAILED
    PASSED, FAILED = PASSED + bool(cond), FAILED + (not cond)
    print(("ok   " if cond else "FAIL ") + msg + ("" if cond else f"\n     {detail}"))


def write(d, rel, text):
    p = os.path.join(d, rel)
    os.makedirs(os.path.dirname(p), exist_ok=True)
    with open(p, "w", encoding="utf-8") as f:
        f.write(text if isinstance(text, str) else json.dumps(text))
    return p


def rules(*texts):
    return {"format": "bulletproof.design.v1", "rules": [
        {"id": f"SEC-{n}", "kind": "security", "rule": t} for n, t in enumerate(texts, 1)]}


def project(unattended=False, **state):
    """The state file of a run of process version 2 in Phase 2, with its design."""
    d = tempfile.mkdtemp(prefix="review-design-test.")
    TMP.append(d)
    write(d, ".conductor/design.json", rules("each login is limited", "each export is logged"))
    write(d, "docs/architecture.md", "# Architecture\n")
    write(d, "docs/security-review.md", "# Threats\n")
    write(d, "BRD-tracker.json", {"requirements": []})
    write(d, "TODO/login.md", "# REQ-1\n")
    base = {"workflow_id": "WF-1", "initiated_at": "2027-01-01T09:00:00Z", "process_version": 2, "tier": "MAJOR",
            "current_phase": {"number": 2}, "run_mode": {"mode": "unattended" if unattended else "attended"}}
    return write(d, "conductor-state.json", {k: v for k, v in {**base, **state}.items() if v is not None})


def of(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def edit(path, change):
    st = of(path)
    change(st)
    write(os.path.dirname(path), os.path.basename(path), st)


def finding(i="DR-1", section="security", severity="HIGH", **more):
    return dict({"id": i, "section": section, "severity": severity, "category": "S-1", "title": "t", "source": "docs/x.md:1"}, **more)


def report(word="ALIGNED", findings=(), resolved=(), sections=SECTIONS, prose="", data=None):
    heads = "\n\n".join(f"#### Section {n}: {s}\nchecked" for n, s in enumerate(sections, 1))
    data = json.dumps({"findings": list(findings), "resolved": list(resolved)}) if data is None else data
    return f"# DESIGN-REVIEW\n\n{heads}\n\n{prose}\n\nALIGNMENT: {word}\n\n```json\n{data}\n```\n"


def call(args, cwd=None, script=SCRIPT, **env):
    base = {k: v for k, v in os.environ.items() if not k.startswith("CONDUCTOR_")}
    base["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = os.path.join(tempfile.gettempdir(), "no-such-audit-config.json")
    r = subprocess.run([sys.executable, script, *args], stdout=subprocess.PIPE, stderr=subprocess.PIPE, cwd=cwd,
                       env={**base, **env}, timeout=120)
    return r.returncode, r.stdout.decode(), r.stderr.decode()


def review(path, text=None, *extra, sections=",".join(SECTIONS), gate="design_review", phase="2", who="conductor-kernel:critic",
           env=None, **parts):
    f = write(os.path.dirname(path), "report.md", report(**parts) if text is None else text)
    return call(["round", "--state", path, "--phase", phase, "--gate", gate, "--reviewer", who, "--findings", f,
                 *(["--sections", sections] if sections is not None else []), *extra], **(env or {}))


def recheck(path, *extra):
    return call(["recheck", "--gate", "design_review", "--state", path, *extra])


def word(result):
    first = result[1].splitlines()[0] if result[1] else "REVIEW-BUDGET: REFUSED"
    return WORDS.get(result[0]) if first == f"REVIEW-BUDGET: {WORDS.get(result[0])}" else f"?{result[0]} {first}"


def decides(want, result, msg):
    check(word(result) == want, f"{msg}: {want}", result)
    return result


def raw(path):
    out = []
    for p in (path, os.path.join(os.path.dirname(path), ".conductor/runs/review-rounds.json")):
        with open(p, "rb") if os.path.exists(p) else open(os.devnull, "rb") as f:
            out.append(f.read())
    return out


def refused(path, needle, msg, *args, **kw):
    before = raw(path)
    r = review(path, *args, **kw)
    check(word(r) == "REFUSED" and needle in r[2] and raw(path) == before, f"{msg} is refused, nothing written",
          f"{r} same={raw(path) == before}")


def gate_of(path):
    return of(path)["review_budget"]["gates"]["2:design_review"]


def gates(path):
    st = of(path)
    vs = st.get("verification_status") or {}
    return [vs.get(g) for g in ("post_ciso", "post_extraction", "post_architect")] + [(st.get("spec_alignment") or {}).get("verdict")]


WRITTEN = [None, "pass", "pass", "ALIGNED"]  # post_ciso has its own review

# 1. The report: four sections, one for each finding ---------------------------------------
p = project()
for s in SECTIONS:
    refused(p, f"no section {s}", f"a report without the section {s}", sections=",".join(SECTIONS),
            text=report(sections=[x for x in SECTIONS if x != s]))
refused(p, "more than one section security", "a report with a section twice", report(sections=SECTIONS + ["security"]))
refused(p, "unknown section", "a report with an unknown section", report(sections=SECTIONS + ["cost"]))
refused(p, "no section security", "a section that stands only in a code block",
        report(sections=[x for x in SECTIONS if x != "security"], prose="```\n#### Section 2: security\n```"))
for bad, what in ((None, "no --sections"), ("requirements,security,architecture", "three --sections"),
                  (",".join(SECTIONS + ["alignment"]), "a double --sections"), (",".join(SECTIONS + ["cost"]), "an unknown --sections"),
                  ("requirements,security,architecture,cost", "an unknown --sections in place of one")):
    refused(p, "needs --sections", what, sections=bad)
refused(p, "names no section or an unknown one", "a finding without a section", findings=[{"id": "DR-1", "severity": "LOW"}])
refused(p, "names no section or an unknown one", "a finding of an unknown section", findings=[finding(section="cost")])
refused(p, "names no section or an unknown one", "a finding of two sections in one value", findings=[finding(section="security|alignment")])
refused(p, "stands in two sections", "a finding in two sections", findings=[finding(), finding(section="architecture", severity="LOW")])
refused(p, "repeats key", "a finding with two section keys",
        report(data='{"findings": [{"id": "DR-1", "severity": "LOW", "section": "security", "Section": "alignment"}]}'))
refused(p, "```json blocks", "a report without its findings block", report().split("```json")[0])
refused(p, "```json blocks", "a report with two findings blocks", report() + "\n```json\n[]\n```\n")
refused(p, "does not end", "a report with an open code block", report()[:-5])
refused(p, "exactly one line", "a report without the alignment line", report().replace("ALIGNMENT: ALIGNED", ""))
refused(p, "exactly one line", "a report with two alignment lines", report(prose="ALIGNMENT: MISALIGNED"))
for line in ("- ALIGNMENT: MISALIGNED", "* ALIGNMENT: MISALIGNED", "> ALIGNMENT: MISALIGNED", "> - ALIGNMENT: AMBIGUOUS", "1. ALIGNMENT: MISALIGNED",
             "2) ALIGNMENT: MISALIGNED", "- [x] ALIGNMENT: MISALIGNED", "Alignment: MISALIGNED", "alignment: misaligned", "**ALIGNMENT**: MISALIGNED",
             "**Alignment:** MISALIGNED", "- **ALIGNMENT**: **MISALIGNED**", "ALIGNMENT : MISALIGNED", "ALIGNMENT = MISALIGNED", "ALIGNMENT \u2013 MISALIGNED",
             "Alignment verdict: MISALIGNED", "- Alignment: misaligned because the export is missing", "Alignment: not aligned with L-1",
             "Alignment: ambiguous.", "- ALIGNMENT: ALIGNED"):
    refused(p, "exactly one line", f"a second answer, written {line!r},", report(prose=line))
for line in ("- ALIGNMENT: ALIGNED", "Alignment: ALIGNED"):
    refused(p, "exactly one line", f"{line!r} as the only answer", report().replace("ALIGNMENT: ALIGNED", line))
for line in ("Alignment: items checked L-1 to L-4, none failed.", "- Alignment: aligned with the request in each of L-1 to L-4",
             "Alignment: ambiguous wording in L-3 was checked", "The alignment of the design with the request was checked by hand.",
             "- Alignment was judged last", "Alignment: see section 4", "An answer of MISALIGNED would need a finding",
             "| L-1 | ALIGNMENT: MISALIGNED | no |\n|---|---|---|", "```\n- ALIGNMENT: MISALIGNED\n```", "~~~\nALIGNMENT: MISALIGNED\n~~~"):
    decides("PASS", review(project(), report(prose=line)), f"no second answer: {line!r}")
refused(p, "exactly one line", "a report with an unknown alignment word", report(word="FINE"))
for rel in ("docs/architecture.md", "docs/security-review.md"):
    q = project()
    os.unlink(os.path.join(os.path.dirname(q), rel))
    refused(q, f"cannot read {rel}", f"a review without {rel}")
q = project()
os.unlink(os.path.join(os.path.dirname(q), "BRD-tracker.json"))
decides("PASS", review(q), "a review without BRD-tracker.json, which `design --lint` judges, as before")
refused(p, "is not what the report says", "a --verdict that is not the report's word", None, "--verdict", "MISALIGNED")
refused(p, "by the critic", "another reviewer", who="conductor-kernel:ciso")
refused(p, "by the critic", "another phase", phase="2.5")
with open(os.path.join(FIXTURES, "report.md"), encoding="utf-8") as f:
    example = f.read()
decides("PASS", review(p, example, "--verdict", "ALIGNED"), "the example report, a LOW finding goes to the backlog")
check([b["finding_id"] for b in of(p)["review_budget"]["backlog"]] == ["DR-1"], "the LOW finding is in the backlog")
bold = report().replace("ALIGNMENT: ALIGNED", "**ALIGNMENT: ALIGNED**").replace("#### Section 2: security", "**Section 2: security**")
decides("PASS", review(project(), bold), "bold section and alignment lines")

# 2. Gates only on PASS with ALIGNED, with their round -------------------------------------
check(gates(p) == WRITTEN, "PASS and ALIGNED write their three gates as plain strings, and no post_ciso", gates(p))
check(gate_of(p)["source_round"] == {g: 1 for g in GATES}, "source_round names the round for each gate", gate_of(p))
with open(os.path.join(FIXTURES, "review-rounds.json"), encoding="utf-8") as f:
    fixture = json.load(f)
mark = of(os.path.join(os.path.dirname(p), ".conductor/runs/review-rounds.json"))
theirs, ours = fixture["review_budget"]["gates"]["2:design_review"], mark["review_budget"]["gates"]["2:design_review"]
check(set(theirs) == set(ours) | {"findings"} and theirs["source_round"].keys() == ours["source_round"].keys()
      and mark["run"] == {"workflow_id": "WF-1", "initiated_at": "2027-01-01T09:00:00Z"}
      and {k: type(v) for k, v in ours["history"][-1].items() if k != "backlogged"}
      == {k: type(v) for k, v in theirs["history"][-1].items() if k != "resolved"},
      "the mark has the shape of the example record", ours)
q = project()
decides("REVISE", review(q, None, "--verdict", "ALIGNED", findings=[finding(severity="CRITICAL")]),
        "ALIGNED, also as --verdict, with a CRITICAL security finding")
last = gate_of(q)["history"][-1]
check((last["verdict"], last["alignment"], last["sections"]) == ("FAIL", "ALIGNED", SECTIONS), "its entry is FAIL with ALIGNED", last)
check(gates(q) == [None] * 4 and "source_round" not in gate_of(q), "a round that does not pass writes no gate", gates(q))
decides("PASS", review(q, resolved=["DR-1"]), "the second round with the finding resolved")
check(gates(q) == WRITTEN and set(gate_of(q)["source_round"].values()) == {2}, "the gates come from round 2", gate_of(q))
refused(q, "has had its last round", "a third round after a PASS")
q = project()
decides("PASS", review(q), "a first round that passes")
decides("STOP", review(q, word="MISALIGNED", findings=[finding("DR-9", "alignment", "MEDIUM")]), "a second one with an alignment finding")
check(gates(q) == [None, "fail", "fail", "MISALIGNED"] and "source_round" not in gate_of(q), "takes the gates of the earlier PASS back", gates(q))

for was in ("pass", "fail", "pending"):
    q = project(verification_status={"post_ciso": was})
    review(q)
    first = gates(q)
    review(q, word="MISALIGNED", findings=[finding(section="alignment", severity="MEDIUM")])
    check((first, gates(q)) == ([was, "pass", "pass", "ALIGNED"], [was, "fail", "fail", "MISALIGNED"]),
          f"a design review that passes, then one that does not, leave post_ciso {was} as it is", (first, gates(q)))
said = []
for version in (None, 2):
    q = project(process_version=version, current_phase={"number": 1})
    f = write(os.path.dirname(q), "f.json", [finding(security=True)])
    args = ["round", "--state", q, "--phase", "1", "--gate", "post_ciso", "--reviewer", "conductor-kernel:critic", "--findings", f]
    runs = [call(args)]
    write(os.path.dirname(q), "f.json", {"findings": [], "resolved": ["DR-1"]})
    runs.append(call(args))
    g = of(q)["review_budget"]["gates"]["1:post_ciso"]
    said.append((runs, gates(q), [{k: v for k, v in h.items() if k != "at"} for h in g.pop("history")],
                 {k: v for k, v in g.items()}))
check(said[0] == said[1] and [word(r) for r in said[1][0]] == ["REVISE", "PASS"],
      "POST-CISO in Phase 1 is recorded in version 2 exactly as in version 1", said)

# 3. ALIGNED and MISALIGNED are opposites; AMBIGUOUS never passes ---------------------------
p = project()
for sev in ("CRITICAL", "HIGH", "MEDIUM"):
    refused(p, "ALIGNED does not fit", f"ALIGNED with a {sev} alignment finding", findings=[finding(section="alignment", severity=sev)])
refused(p, "ALIGNED does not fit", "one that is marked as not blocking",
        findings=[finding(section="alignment", severity="MEDIUM", blocking=False)])
refused(p, "MISALIGNED does not fit", "MISALIGNED without an alignment finding", word="MISALIGNED")
refused(p, "MISALIGNED does not fit", "MISALIGNED with a LOW one", word="MISALIGNED", findings=[finding(section="alignment", severity="LOW")])
refused(p, "MISALIGNED does not fit", "MISALIGNED with a HIGH one of another section", word="MISALIGNED", findings=[finding()])
decides("PASS", review(p, findings=[finding(section="alignment", severity="LOW")]), "ALIGNED with a LOW alignment finding")
p = project()
decides("REVISE", review(p, word="MISALIGNED", findings=[finding(section="alignment", severity="MEDIUM")]), "MISALIGNED with a MEDIUM one")
refused(p, "ALIGNED does not fit", "ALIGNED while an alignment finding is reported again",
        findings=[finding(section="alignment", severity="MEDIUM")])
refused(p, "moved from section", "an open alignment finding that comes back in another section",
        findings=[finding(section="architecture", severity="MEDIUM")])
decides("PASS", review(p, findings=[finding(section="alignment", severity="LOW", downgrade_reason="read again: it is there")]),
        "the same finding, now rated LOW with a reason")
for section in ("security", "architecture", "alignment"):
    p = project()
    word_was = "MISALIGNED" if section == "alignment" else "ALIGNED"
    decides("REVISE", review(p, word=word_was, findings=[finding(section=section, severity="CRITICAL")]), f"a CRITICAL {section} finding")
    for why in (None, " ", 1):
        refused(p, "a lower severity needs its reason", f"its downgrade with the reason {why!r}",
                findings=[finding(section=section, severity="LOW", downgrade_reason=why)])
    decides("PASS", review(p, findings=[finding(section=section, severity="LOW", downgrade_reason="no path leads there")]),
            "its downgrade with a reason")
    down = gate_of(p)["history"][-1]["downgraded"]
    check([(x["id"], x["from"], x["to"], x["reason"]) for x in down] == [("DR-1", "CRITICAL", "LOW", "no path leads there")]
          and gates(p) == WRITTEN and of(p)["review_budget"]["backlog"][0]["severity"] == "LOW", "is kept with the round", down)
p = project()
review(p, findings=[finding(severity="CRITICAL")])
decides("STOP", review(p, findings=[finding(severity="HIGH", downgrade_reason="needs an account")]),
        "a downgrade to a severity that still blocks")
check(gates(p) == [None] * 4 and gate_of(p)["history"][-1]["verdict"] == "FAIL", "writes no gate though the word is ALIGNED", gates(p))
p = project()
review(p, findings=[finding(severity="HIGH")])
decides("STOP", review(p, findings=[finding(severity="CRITICAL")]), "a higher severity needs no reason")
p = project()
decides("REVISE", review(p, word="AMBIGUOUS"), "AMBIGUOUS without a finding")
check([(e["id"], e["section"]) for e in gate_of(p)["findings"]] == [("DR-AMBIGUOUS", "alignment")]
      and gate_of(p)["history"][-1]["alignment"] == "AMBIGUOUS", "is kept as an open alignment finding", gate_of(p))
q = project()
decides("REVISE", review(q, word="AMBIGUOUS"), "the same in another run")
decides("PASS", review(q, resolved=["DR-AMBIGUOUS"]), "ALIGNED once the questions are resolved")
decides("STOP", review(p, word="AMBIGUOUS", resolved=["DR-AMBIGUOUS"]), "AMBIGUOUS again in the second round")

p = project()
decides("REVISE", review(p, findings=[finding(severity="CRITICAL")]), "an open finding of phase 2")
for phase in ("1", "2.5", "3"):
    refused(p, "reviewed in --phase 2", f"a clean round under phase {phase} beside it", phase=phase)

# 4. An open alignment finding stops the run; other sections keep the must-fix rule ----------
for unattended in (False, True):
    p = project(unattended)
    one = [finding(section="alignment", severity="MEDIUM")]
    review(p, word="MISALIGNED", findings=one)
    decides("STOP", review(p, word="MISALIGNED", findings=one), f"an alignment finding open after round 2 (unattended: {unattended})")
    rb = of(p)["review_budget"]
    check(rb["stopped"]["finding_ids"] == ["DR-1"] and "or alignment" in rb["stopped"]["reason"]
          and "repair_round" not in gate_of(p)
          and not any(i.get("was_must_fix") for i in rb["open_items"]), "with no repair round and no must-fix", rb)
LAST = "has had its last round"
q = project()
review(q, findings=[finding()])
refused(q, "no repair, extra or closing review", "a closing review after round 1", None, "--closing")
for unattended in (False, True):
    for section, severity, end in (("security", "HIGH", "STOP"), ("architecture", "CRITICAL", "STOP"),
                                   ("architecture", "HIGH", "CARRY_FORWARD")):
        p = project(unattended)
        what = f"{severity} {section} (unattended: {unattended})"
        decides("REVISE", review(p, findings=[finding(section=section, severity=severity)]), f"{what}, round 1")
        r = decides(end, review(p, findings=[finding(section=section, severity=severity)]), f"{what}, still open after round 2")
        rb = of(p)["review_budget"]
        check("repair_round" not in gate_of(p) and gates(p) == [None] * 4 and rb["open_items"][0]["section"] == section
              and not any(i.get("was_must_fix") for i in rb["open_items"]), "no repair round, no gate, an open item", rb)
        for extra in ((), ("--closing",)):
            if end == "STOP":  # a stopped run says so, whatever comes
                before = raw(p)
                decides("STOP", review(p, None, *extra, resolved=["DR-1"]), f"a third round {extra} for {what}")
                check(raw(p) == before, "and nothing is written")
            else:
                refused(p, LAST, f"a third round {extra} for {what}", None, *extra, resolved=["DR-1"])
        esc = rb["escalations"][-1]
        check("authorize_extra_round" not in esc["options"], "its escalation offers no extra round", esc)
        extra = lambda: call(["answer", "--state", p, "--escalation", esc["id"], "--decision", "authorize_extra_round",
                              "--operator-verbatim", "one more round", "--question", esc["question"]])
        before, r = raw(p), extra()
        check(r[0] == 2 and ("records no operator answers" if unattended else "does not offer") in r[2] and raw(p) == before,
              "and the answer authorize_extra_round is refused", r)
        if not unattended and end != "STOP":
            edit(p, lambda st: st["review_budget"]["escalations"][-1]["options"].append("authorize_extra_round"))
            before, r = raw(p), extra()
            check(r[0] == 2 and "no extra round can be authorized" in r[2] and raw(p) == before,
                  "also when the state was edited to offer it", r)
p = project(True)
ciso = lambda: call(["round", "--state", p, "--phase", "2", "--gate", "post_ciso", "--reviewer", "critic", "--findings",
                     write(os.path.dirname(p), "f.json", [finding(security=True)])])
check([word(ciso()) for _ in range(2)] == ["REVISE"] * 2 and "repair_round" in of(p)["review_budget"]["gates"]["2:post_ciso"],
      "an old gate of an unattended run still gets its repair round")
p = project()
many = {"CONDUCTOR_REVIEW_MAX_ROUNDS": "9"}
decides("REVISE", review(p, findings=[finding(section="architecture")], env=many), "round 1 with a configured cap of 9")
decides("CARRY_FORWARD", review(p, findings=[finding(section="architecture")], env=many), "round 2 is the last one all the same")
p = project()
plain = lambda: call(["round", "--state", p, "--phase", "2", "--gate", "post_qa", "--reviewer", "critic", "--findings",
                      write(os.path.dirname(p), "f.json", [finding()])], **many)
check([word(plain()) for _ in range(3)] == ["REVISE"] * 3, "another gate keeps the configured cap")

# The designed path: round 1 finds, the design is corrected, recheck says what to read, round 2 closes
p = project(True)
decides("REVISE", review(p, word="MISALIGNED", findings=[finding(section="alignment", severity="MEDIUM")]), "the designed path, round 1")
write(os.path.dirname(p), "docs/architecture.md", "# Architecture\nthe export\n")
r = recheck(p)
check(r[0] == 0 and "OPEN: DR-1 (MEDIUM, section alignment) t" in r[1] and "FILE: docs/architecture.md (changed)" in r[1], "recheck", r)
decides("PASS", review(p, resolved=["DR-1"], prose="docs/architecture.md: the export is there"), "round 2 closes it")
check(gates(p) == WRITTEN and not of(p)["review_budget"]["stopped"], "and the run goes on with its gates", gates(p))

# 5. recheck -------------------------------------------------------------------------------
p = project()
d = os.path.dirname(p)
write(d, ".conductor/runs/design-phase1.json", {"workflows": {"WF-1": {"workflow": "WF-1", "source": {"path": "request.md"}},
                                                              "WF-0": {"workflow": "WF-0", "source": {"path": "gone.md"}}}})
write(d, "request.md", "an export\n")
r = recheck(p)
check(r[0] == 2 and "no round yet" in r[2], "recheck before the first round is refused", r)
review(p, findings=[finding(), finding("DR-2", "architecture", "MEDIUM")])
r = recheck(p)
check(r[0] == 0 and r[1].splitlines()[0].startswith("RECHECK: 1 open finding(s), 0 changed") and "OPEN: DR-1 (HIGH, section security)" in r[1],
      "recheck with nothing changed prints the open finding only", r)
check(call(["recheck", "--gate", "design_review"], cwd=d) == r, "the command line in the critic's prompt works as it stands")
check(call(["recheck", "--gate", "post_qa", "--state", p])[0] == 2, "recheck of another gate is refused")
design = rules("each login is limited to 5 tries", "each export is logged")
design["rules"] = design["rules"][:1] + [{"id": "SEC-10", "kind": "security", "rule": "new"}]
write(d, ".conductor/design.json", design)
write(d, "docs/architecture.md", "# Architecture\nchanged\n")
write(d, "TODO/export.md", "# REQ-2\n")
write(d, "request.md", "an export as CSV\n")
os.unlink(os.path.join(d, "TODO/login.md"))
before = raw(p)
r = recheck(p)
CHANGED = {"SEC-1": "changed", "SEC-10": "added", "SEC-2": "removed", "TODO/export.md": "added", "TODO/login.md": "removed",
           "docs/architecture.md": "changed", "request.md": "changed"}
want = {f"{'RULE' if n.startswith('SEC') else 'FILE'}: {n} ({w})" for n, w in CHANGED.items()}
check(set(r[1].splitlines()[2:]) == want and raw(p) == before, "recheck prints each changed rule and file, and writes nothing", r)
named = [f"- {n}: read, holds" for n in CHANGED]
for n in ["SEC-1", "docs/architecture.md", "TODO/login.md", "request.md"]:
    refused(p, f"leaves out {n}:", f"a round that leaves out {n}", resolved=["DR-1"],
            prose="\n".join(x for x in named if not x.startswith(f"- {n}:")))
refused(p, "leaves out DR-1:", "a round that leaves out an open id", prose="\n".join(named) + "\nDR-1 is fixed")
refused(p, "outside code blocks", "a round that names the parts only in a code block", resolved=["DR-1"],
        prose="```\n" + "\n".join(named) + "\n```")
decides("PASS", review(p, resolved=["DR-1"], prose="\n".join(named)), "a round that names every one")
check(recheck(p)[1].startswith("RECHECK: 0 open finding(s), 0 changed"), "after it nothing is left to name", recheck(p))
write(d, ".conductor/design.json", dict(design, run={"argv": ["x"]}))
check("FILE: .conductor/design.json (changed)" in recheck(p)[1], "a change of the design file outside its rules is printed")
p = project()
write(os.path.dirname(p), ".conductor/design.json", "{")
refused(p, "cannot be read as a design", "a round with a damaged design file")

# 6. The checks of the hook, and version 1 -------------------------------------------------
for version in (None, 1):
    p = project(process_version=version)
    refused(p, "only for a run with process_version 2", f"design_review with process_version {version}")
    r = recheck(p)
    check(r[0] == 2 and "process_version 2" in r[2], "and so is recheck", r)
for version in ("2", True, 2.0, 3):
    refused(project(process_version=version), "only for a run with process_version 2", f"process_version {version!r}")
p = project()
write(os.path.dirname(p), ".conductor/runs/gate-status.json",
      {"_process_version:conductor-state.json": {"version": 1, "workflows": ["WF-1"]}})
refused(p, "began with process version 1", "a run that began with version 1 and was set to 2")
write(os.path.dirname(p), ".conductor/runs/gate-status.json",
      {"_process_version:conductor-state.json": {"version": 1, "workflows": ["WF-0"]}})
decides("PASS", review(p), "the same with another run's version")
p = project()
write(os.path.dirname(p), "workflow-state.json", dict(of(p), workflow_id="WF-2", initiated_at="2027-01-01T08:00:00Z"))
refused(p, "TWO RUNS IN ONE FOLDER", "a folder with two runs")
r = recheck(p)
check(r[0] == 2 and "TWO RUNS IN ONE FOLDER" in r[2], "and so is recheck: the state is checked before the review, too", r)
refused(project(workflow_id=None, initiated_at=None), "names no run", "a state without a name of its run")
refused(project(verification_status="pass"), "verification_status", "a state whose gates are no object")
kernel = tempfile.mkdtemp(prefix="review-design-kernel.")
TMP.append(kernel)
for part in ("scripts", "lib", "schemas", "hooks"):
    shutil.copytree(os.path.join(ROOT, part), os.path.join(kernel, part), ignore=shutil.ignore_patterns("__pycache__"))
p = project()
args = ["round", "--state", p, "--phase", "2", "--gate", "design_review", "--reviewer", "critic", "--sections", ",".join(SECTIONS),
        "--findings", write(os.path.dirname(p), "report.md", report())]
before = raw(p)
r = call(args, script=os.path.join(kernel, "scripts", "review-budget.py"))
check(word(r) == "REFUSED" and "NOT CHECKED" in r[2] and raw(p) == before, "a round whose state the hook's check could not judge "
      "(no gates.yaml) is refused", r)
shutil.copy(os.path.join(ROOT, "gates.yaml"), kernel)
decides("PASS", call(args, script=os.path.join(kernel, "scripts", "review-budget.py")), "the same with gates.yaml")
strict = os.path.join(kernel, "lib", "budget-defaults.yaml")  # an operator makes LOW stop-level
with open(strict) as f:
    text = f.read()
with open(strict, "w") as f:
    f.write(text.replace("  stop_severities: [CRITICAL]", "  stop_severities: [CRITICAL, LOW]"))
low = dict(findings=[finding(section="alignment", severity="LOW")])
for at, first in ((1, None), (2, "MISALIGNED")):
    p = project()
    args[2] = p
    if first:
        args[-1] = write(os.path.dirname(p), "report.md", report(word=first, **low))
        decides("REVISE", call(args, script=os.path.join(kernel, "scripts", "review-budget.py")), "MISALIGNED with a LOW one at stop level")
    args[-1] = write(os.path.dirname(p), "report.md", report(**low))
    before = raw(p)
    r = call(args, script=os.path.join(kernel, "scripts", "review-budget.py"))
    check(word(r) == "REFUSED" and "ALIGNED does not fit" in r[2] and raw(p) == before,
          f"ALIGNED with a LOW alignment finding at the configured stop level is refused in round {at}", r)
args[-1] = write(os.path.dirname(p), "report.md", report(resolved=["DR-1"]))
decides("PASS", call(args, script=os.path.join(kernel, "scripts", "review-budget.py")), "and ALIGNED once it is confirmed fixed")
with open(os.path.join(kernel, "scripts", "record-run.py"), "w") as f:  # a hook that takes the old state, not the new one
    f.write("""import json, sys
new = json.loads(json.load(sys.stdin)["tool_input"]["content"])
if "source_round" in new.get("review_budget", {}).get("gates", {}).get("2:design_review", {}):
    print(json.dumps({"hookSpecificOutput": {"permissionDecision": "deny", "permissionDecisionReason": "NOT THIS ONE"}}))
""")
p = project()
args[2], args[-1] = p, write(os.path.dirname(p), "report.md", report(findings=[finding()]))
decides("REVISE", call(args, script=os.path.join(kernel, "scripts", "review-budget.py")), "a round whose new state the hook takes")
write(os.path.dirname(p), "report.md", report(resolved=["DR-1"]))
before = raw(p)
r = call(args, script=os.path.join(kernel, "scripts", "review-budget.py"))
check("NOT THIS ONE" in r[1] + r[2] and word(r) != "PASS" and raw(p) == before, "a round whose new state the hook refuses "
      "is not written", r)
p = project()
other = os.path.join(os.path.dirname(p), "state.json")
shutil.copy(p, other)
refused(other, "the phase hook reads no other", "a state file with another name")
p = project()
review(p)
for change, what, needle in (
        (lambda g: g["history"][-1].update(alignment="MISALIGNED"), "PASS without ALIGNED", "PASS without ALIGNED"),
        (lambda g: g["history"][-1].pop("alignment"), "a round without its alignment", "alignment"),
        (lambda g: g["history"][-1].update(sections=SECTIONS[:3]), "a round without a section", "four sections"),
        (lambda g: g["source_round"].update(post_ciso=1), "a source_round with post_ciso", "source_round"),
        (lambda g: g["source_round"].update(post_architect=2), "a source_round of another round", "source_round"),
        (lambda g: g.pop("source_round"), "a PASS without source_round", "source_round"),
        (lambda g: g["history"][-1].update(verdict="FAIL"), "a source_round after a FAIL", "source_round"),
        (lambda g: g.update(rounds_used=3), "a third round", "more than 2 rounds"),
        (lambda g: g.update(extra_rounds=1), "an extra round", "extra_rounds"),
        (lambda g: g.pop("reviewed"), "a round that does not say what it read", "reviewed")):
    kept = of(p)
    edit(p, lambda st: change(st["review_budget"]["gates"]["2:design_review"]))
    refused(p, needle, f"a state with {what}")
    write(os.path.dirname(p), "conductor-state.json", kept)
p = project(process_version=None)
f = write(os.path.dirname(p), "f.json", [])
old = ["round", "--state", p, "--phase", "2", "--gate", "spec_alignment", "--reviewer", "critic", "--findings", f]
check(call(old + ["--verdict", "MISALIGNED"])[0] == 2 and call(old + ["--sections", ",".join(SECTIONS)])[0] == 2,
      "an old gate takes neither the new word nor --sections")
r = decides("PASS", call(old + ["--verdict", "ALIGNED"]), "an old gate in a run of version 1")
g = of(p)["review_budget"]["gates"]["2:spec_alignment"]
check(gates(p) == [None] * 4 and set(g) == {"phase", "gate", "rounds_used", "status", "history", "max_rounds", "findings"}
      and "sections" not in g["history"][0] and "GATES:" not in r[1], "writes no gate and no new field", g)

p = project(**fixture["run"], review_budget=fixture["review_budget"])
d = os.path.dirname(p)
write(d, ".conductor/runs/review-rounds.json", fixture)
r = recheck(p)
check(r[0] == 0 and r[1].startswith("RECHECK: 0 open finding(s)"), "the example record is a valid one", r)
fixture["review_budget"]["gates"]["2:design_review"]["history"][-1]["alignment"] = "MISALIGNED"
edit(p, lambda st: st.update(review_budget=fixture["review_budget"]))
r = recheck(p)
check(r[0] == 2 and "PASS without ALIGNED" in r[2], "and is none with PASS beside MISALIGNED", r)

for d in TMP:
    shutil.rmtree(d, ignore_errors=True)
print(f"{PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
