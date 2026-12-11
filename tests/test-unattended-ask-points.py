#!/usr/bin/env python3
"""Every point where a conductor prompt waits on a person has a classified unattended behaviour.

An unattended run (headless `claude -p`, `/conduct --unattended`, or CONDUCTOR_UNATTENDED=1)
has nobody to answer a question, so each ask point in the shipped prompts must say what
happens instead. The table is the registry file (data/unattended-ask-points.json in
conductor-dev, lib/unattended-ask-points.json in conductor-kernel); docs/UNATTENDED.md
explains it.

This test:
  1. scans the runtime prompt surfaces (agents/, commands/, lib/, skills/, workflows/)
     with DETECTOR, a list of the phrasings these prompts use to ask, confirm, escalate
     or wait on the user or operator;
  2. fails on any detected line that no registry entry covers (entry.file == the file
     and entry.anchor is a substring of the line), printing a stub to classify it.
     A new ask point therefore fails CI until someone classifies it;
  3. fails on a registry entry whose anchor no longer matches a detected line (stale);
  4. checks every entry is classified: unattended is "default" (the run continues with
     a documented default), "hard_stop" (the run stops with a reason; only for a risk
     in HARD_STOP_RISKS, per the settled intent that an unattended run stops only for
     risky actions and a final sign-off) or "not_an_ask" (the detector matched text
     that waits on nobody);
  5. checks every id appears in docs/UNATTENDED.md;
  6. proves the detector would catch a new ask point, using an injected line;
  7. prints the table: every ask point with its unattended behaviour.

The same file ships byte-identical in conductor-dev and conductor-kernel.
Exit 0 = all pass, 1 = any failure.
"""
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
REGISTRY_CANDIDATES = ("data/unattended-ask-points.json", "lib/unattended-ask-points.json")
SCAN_DIRS = ("agents", "commands", "lib", "skills", "workflows")
SCAN_SUFFIXES = {".md", ".yaml", ".yml", ".js", ".json"}
BEHAVIOURS = {"default", "hard_stop", "not_an_ask"}
HARD_STOP_RISKS = {
    "destructive",            # deletes or overwrites state or data
    "security",               # a security violation or a guard tripped
    "hard_limit",             # the task touches an intent hard limit
    "human_only",             # the intent reserves the task for a person
    "spend",                  # spending beyond the operator's budget
    "operator_only_command",  # a command whose whole purpose is an operator decision
    "no_input",               # nothing to build: no PRD, no description
}

DETECTOR = re.compile(r"""AskUserQuestion
|\bask(s|ing)?\s+(the\s+)?(user|operator|stakeholder|human)s?\b
|\bask\s+(once|for)\b
|\bconfirm(ation)?\s+(with|from)\s+(the\s+)?(user|operator)
|\bget\s+(user|operator)\s+confirmation
|\bescalat\w*\s+(\w+\s+)?to\s+(the\s+)?(user|operator|human)
|\bpause\s+and\s+(confirm|clarify)
|\bpause\s+for\s+the\s+(user|operator)
|\b(user|operator)\s+decides\b
|\b(explicit|require[sd]?)\s+(user|operator)\s+approval
|\bapprove\s+continuation
|\bnotify\s+(the\s+)?user\b
|\bstop\s+and\s+ask\b
|\bwaits?\s+for\s+(the\s+)?operator
|\boperator\s+must\s+type
|\bprompt\s+the\s+(user|operator)
|\bare\s+you\s+sure\?
|\breassign\s+or\s+unsuspend\?
|\buser\s+interaction\b
|\bmust\s+ask\b
|\b(request|seek|get)\s+clarification\b
|\buntil\s+clarified\b
|\bclarify\s+with\b
|\b(confirm|check|clarify|verify|agree|discuss|review|validate)\s+(\w+\s+){0,3}with\s+(the\s+)?(user|operator|stakeholder|human|client|customer)s?\b
|\bask\s+(\w+\s+)?questions\b
|\b(do|would)\s+you\s+(want|like|prefer)\b
|\b(user|operator|stakeholder)('s)?\s+(approval|sign-?off|go-?ahead|decision|answer|response|choice)\b
|\bwait(s|ing)?\s+(for|on)\s+(the\s+)?(user|human|stakeholder|answer|response|reply|approval)\b
|\bpresent\s+(\w+\s+){0,3}to\s+(the\s+)?(user|operator)\b
""", re.I | re.X)

failures = []


def fail(msg):
    failures.append(msg)
    print(f"FAIL: {msg}")


def registry_path():
    for rel in REGISTRY_CANDIDATES:
        if (ROOT / rel).is_file():
            return ROOT / rel
    return None


def scan(root, registry):
    """[(relpath, line_no, line)] for every detected line under the scanned dirs."""
    hits = []
    for d in SCAN_DIRS:
        base = root / d
        if not base.is_dir():
            continue
        for p in sorted(base.rglob("*")):
            if not p.is_file() or p.suffix not in SCAN_SUFFIXES or p == registry:
                continue
            rel = p.relative_to(root).as_posix()
            for n, line in enumerate(p.read_text(encoding="utf-8", errors="replace").splitlines(), 1):
                if DETECTOR.search(line):
                    hits.append((rel, n, line))
    return hits


def covering(points, rel, line):
    return [p for p in points if p.get("file") == rel and p.get("anchor") and p["anchor"] in line]


def main():
    reg_path = registry_path()
    if reg_path is None:
        fail(f"no registry: expected one of {REGISTRY_CANDIDATES}")
        return 1
    reg = json.loads(reg_path.read_text(encoding="utf-8"))
    points = reg.get("points", [])
    if not points:
        fail(f"{reg_path.name}: no points")

    # 4. every entry is classified
    ids = set()
    for p in points:
        pid = p.get("id", "")
        where = f"{reg_path.name} {pid or '<no id>'}"
        if not re.fullmatch(r"[a-z0-9]+(-[a-z0-9]+)*", pid):
            fail(f"{where}: id must be kebab-case")
        if pid in ids:
            fail(f"{where}: duplicate id")
        ids.add(pid)
        for key in ("file", "anchor", "asks", "unattended", "behaviour"):
            if not str(p.get(key, "")).strip():
                fail(f"{where}: missing {key}")
        if p.get("unattended") not in BEHAVIOURS:
            fail(f"{where}: unattended must be one of {sorted(BEHAVIOURS)}")
        if len(str(p.get("behaviour", ""))) < 20:
            fail(f"{where}: behaviour must say what happens (20+ chars)")
        if p.get("unattended") == "hard_stop":
            if p.get("risk") not in HARD_STOP_RISKS:
                fail(f"{where}: a hard_stop needs risk in {sorted(HARD_STOP_RISKS)}")
            if not str(p.get("reason", "")).strip():
                fail(f"{where}: a hard_stop needs the reason the run reports")
        elif "risk" in p:
            fail(f"{where}: only a hard_stop carries a risk")
        if p.get("file") and not (ROOT / p["file"]).is_file():
            fail(f"{where}: file {p['file']} does not exist")

    hits = scan(ROOT, reg_path)

    # 2. every detected line is covered
    uncovered = [(rel, n, line) for rel, n, line in hits if not covering(points, rel, line)]
    for rel, n, line in uncovered:
        stub = {"id": "<new-id>", "file": rel, "anchor": line.strip()[:60], "asks": "<what it waits for>",
                "unattended": "<default|hard_stop|not_an_ask>", "behaviour": "<what happens unattended>"}
        fail(f"unclassified ask point {rel}:{n}: {line.strip()[:120]}\n      add to {reg_path.name}: "
             + json.dumps(stub))

    # 3. no stale entries
    for p in points:
        if not any(rel == p.get("file") and p.get("anchor", "\0") in line for rel, _, line in hits):
            fail(f"stale entry {p.get('id')}: anchor {p.get('anchor')!r} matches no detected line in {p.get('file')}")

    # 5. the doc names every id
    doc = ROOT / "docs" / "UNATTENDED.md"
    if not doc.is_file():
        fail("docs/UNATTENDED.md is missing")
    else:
        text = doc.read_text(encoding="utf-8")
        for pid in sorted(ids):
            if f"`{pid}`" not in text:
                fail(f"docs/UNATTENDED.md does not list `{pid}`")
        if reg_path.relative_to(ROOT).as_posix() not in text:
            fail(f"docs/UNATTENDED.md does not name the registry {reg_path.relative_to(ROOT).as_posix()}")

    # 6. the detector catches a new ask point and the coverage check rejects it
    probes = ["If the schema is unclear, ask the user which version to use.",
              "Escalate to the operator before deleting the branch.",
              "Use AskUserQuestion to pick a database."]
    some_file = hits[0][0] if hits else "agents/x.md"
    for probe in probes:
        if not DETECTOR.search(probe):
            fail(f"detector misses a new ask point: {probe!r}")
        elif covering(points, some_file, probe) and probe not in (h[2] for h in hits):
            fail(f"an unrelated new ask point would pass as covered: {probe!r}")
    if DETECTOR.search("Run the unit tests and record the result."):
        fail("detector matches a line that asks nobody anything")

    # 7. the table
    width = max((len(p.get("id", "")) for p in points), default=10)
    print(f"\nUnattended behaviour of every ask point ({reg_path.relative_to(ROOT).as_posix()}):")
    for p in points:
        n_lines = sum(1 for rel, _, line in hits if covering([p], rel, line))
        tag = p.get("unattended", "?") + (f"[{p.get('risk')}]" if p.get("unattended") == "hard_stop" else "")
        print(f"  {p.get('id', ''):<{width}}  {tag:<32} {p.get('file')} ({n_lines} line(s))")
    counts = {b: sum(1 for p in points if p.get("unattended") == b) for b in sorted(BEHAVIOURS)}
    print(f"\n{len(hits)} detected lines, {len(points)} ask points: {counts}")

    if failures:
        print(f"\n{len(failures)} failure(s)")
        return 1
    print("PASS: every ask point is classified for unattended runs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
