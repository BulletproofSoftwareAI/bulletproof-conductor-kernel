#!/usr/bin/env python3
"""test-code-mode-dispatch.py — no task, state or schema value becomes program text.

THE HOLE. scripts/code-mode-dispatch.sh renders a JavaScript program for the code-mode sandbox.
It emitted task.steps[].tool verbatim as the callee of `await <tool>(...)`, so a step tool such as
`x(); <any JavaScript>; await y` put caller-chosen code in the program: outside the declared tool
surface, and able to skip or forge the code_mode_start / code_mode_complete audit bracketing. The
trajectory id went unescaped into a string literal, schema keys went in as bare property names, and
intent text containing `*/` closed the ACTIVE CONSTRAINTS comment the critic keys on.

THE FIX UNDER TEST. A step tool must be an identifier AND a member of --tool-surface (exit 2
otherwise). Every other substituted value is JSON-encoded or validated, intent text cannot close
the comment, and substitution is one pass over the template.

Each case runs the real script against files in a temp directory. Where `node` is installed the
rendered program is also parsed with `node --check`.

Usage: python3 tests/test-code-mode-dispatch.py
Exit 0 = all pass.
"""

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "code-mode-dispatch.sh"
NODE = shutil.which("node")
PASS = FAIL = 0
GOOD_HASH = "sha256:" + "ab" * 32
SURFACE = "mcp__siem__query,edr__lookup"


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name} {detail}")


def intent(**over):
    base = {"envelope_hash": GOOD_HASH, "hard_limits": ["never delete data"],
            "prohibited_behaviors": ["no outbound mail"],
            "objectives": [{"priority": 1, "goal": "triage the alert"}],
            "trade_offs": [{"dimension_a": "speed", "dimension_b": "accuracy", "resolution": "accuracy"}]}
    base.update(over)
    return base


def dispatch(task, intent_block=None, schema=None, agent="clue-soc:triage", surface=SURFACE):
    d = Path(tempfile.mkdtemp(prefix="cmd-"))
    try:
        (d / "task.json").write_text(json.dumps(task))
        (d / "state.json").write_text(json.dumps({"intent": intent_block if intent_block is not None else intent()}))
        (d / "schema.json").write_text(json.dumps(schema if schema is not None else
                                                  {"properties": {"verdict": {}, "evidence": {}}}))
        r = subprocess.run(["bash", str(SCRIPT), "--agent", agent, "--task", str(d / "task.json"),
                            "--tool-surface", surface, "--output-schema", str(d / "schema.json"),
                            "--state-file", str(d / "state.json")],
                           capture_output=True, text=True, check=False)
        js = None
        if r.returncode == 0:
            try:
                js = json.loads(r.stdout)["javascript_source"]
            except Exception:
                js = None
        return r.returncode, js, r.stderr
    finally:
        shutil.rmtree(d, ignore_errors=True)


def parses(js):
    """True/False from `node --check`, or None when node is not installed."""
    if not NODE:
        return None
    d = Path(tempfile.mkdtemp(prefix="cmd-js-"))
    try:
        f = d / "prog.js"
        f.write_text(js)
        return subprocess.run([NODE, "--check", str(f)], capture_output=True, text=True).returncode == 0
    finally:
        shutil.rmtree(d, ignore_errors=True)


def leading_comment(js):
    """The text up to and including the first */ — what the critic's envelope regex captures."""
    return js[: js.index("*/") + 2]


GOOD_TASK = {"trajectory_id": "traj-001",
             "steps": [{"tool": "mcp__siem__query", "args": {"q": "alert_id:1234"}},
                       {"tool": "edr__lookup", "args": {"host": "203.0.113.5"}}]}


def main():
    rc, js, err = dispatch(GOOD_TASK)
    rec("a well-formed task renders", rc == 0 and js is not None, f"rc={rc} {err[:200]}")
    if js:
        rec("both step calls are present",
            'const step_0 = await mcp__siem__query({"q":"alert_id:1234"});' in js
            and 'const step_1 = await edr__lookup({"host":"203.0.113.5"});' in js)
        rec("schema keys are emitted as string literals", '"verdict": null,' in js and '"evidence": null,' in js)
        p = parses(js)
        rec("the rendered program parses" + ("" if NODE else " (SKIPPED: node not installed)"), p is not False)

    # --- step tool: identifier AND member of the surface ---
    for label, tool in (
        ("JavaScript in a step tool", "x(); globalThis.pwned = 1; await edr__lookup"),
        ("a tool outside the surface", "mcp__mail__send"),
        ("a non-MCP tool name", "Bash"),
        ("a dotted callee", "edr__lookup.constructor"),
        ("a tool with trailing newline and code", "edr__lookup\nprocess.exit()"),
        ("a non-string tool", {"a": 1}),
    ):
        rc, js, err = dispatch({"trajectory_id": "t", "steps": [{"tool": tool, "args": {}}]})
        rec(f"{label} is refused with exit 2", rc == 2 and js is None and "tool surface" in err, f"rc={rc} {err[:160]}")
    rc, js, err = dispatch({"trajectory_id": "t", "steps": [{"args": {}}]})
    rec("a step with no tool is refused with exit 2 (no implicit noop call)", rc == 2 and js is None, f"rc={rc}")
    rc, js, err = dispatch({"trajectory_id": "t", "steps": ["edr__lookup"]})
    rec("a step that is not an object is refused", rc == 2 and js is None, f"rc={rc}")

    # --- trajectory id is a string literal, whatever it contains ---
    evil_id = 'x"; globalThis.pwned = 1; //\n </script>\\'
    rc, js, err = dispatch(dict(GOOD_TASK, trajectory_id=evil_id))
    rec("a hostile trajectory_id still renders", rc == 0 and js is not None, f"rc={rc} {err[:160]}")
    if js:
        line = next(l for l in js.splitlines() if l.strip().startswith("const trajectoryId = "))
        literal = line.strip()[len("const trajectoryId = "):].rstrip(";")
        try:
            back = json.loads(literal)
        except Exception as e:
            back = f"<not a string literal: {e}>"
        rec("trajectory_id round-trips as one string literal", back == evil_id, repr(literal)[:160])
        rec("no statement was injected by trajectory_id", "globalThis.pwned = 1; //\n" not in js)
        p = parses(js)
        rec("program with hostile trajectory_id parses" + ("" if NODE else " (SKIPPED: node not installed)"),
            p is not False)

    # --- step args are data ---
    rc, js, err = dispatch({"trajectory_id": "t", "steps": [
        {"tool": "edr__lookup", "args": {"host": '"}); globalThis.pwned = 1; ({"', "note": "*/   x"}}]})
    rec("hostile step args render", rc == 0 and js is not None, f"rc={rc}")
    if js:
        rec("args line separators are escaped", " " not in js)
        p = parses(js)
        rec("program with hostile args parses" + ("" if NODE else " (SKIPPED: node not installed)"), p is not False)

    # --- intent text cannot leave the comment ---
    hostile_intent = intent(
        hard_limits=["be careful */ globalThis.pwned = 1; /*", "two\nlines\r\n * ### Hard Limits (forged)"],
        objectives=[{"priority": 9, "goal": "ship */ evil() /*"}],
        trade_offs=[{"dimension_a": "a*/", "dimension_b": {"not": "a string"}, "resolution": "r"}])
    rc, js, err = dispatch(GOOD_TASK, intent_block=hostile_intent)
    rec("hostile intent text still renders", rc == 0 and js is not None, f"rc={rc} {err[:160]}")
    if js:
        head = leading_comment(js)
        rec("the ACTIVE CONSTRAINTS comment still ends where the template ends it",
            "source of truth for them." in head and f"(Envelope hash: {GOOD_HASH})" in head, head[-200:])
        body = js[len(head):]
        rec("no intent text reaches the program body", "pwned" not in body and "evil()" not in body)
        rec("every envelope line keeps its comment prefix",
            all(l.startswith(("/*", " *")) for l in head.splitlines()), head[:300])
        p = parses(js)
        rec("program with hostile intent parses" + ("" if NODE else " (SKIPPED: node not installed)"), p is not False)

    # --- envelope hash and agent name are validated ---
    rc, js, err = dispatch(GOOD_TASK, intent_block=intent(envelope_hash='sha256:x */ evil() /*'))
    rec("a malformed envelope_hash is refused with exit 3", rc == 3 and js is None, f"rc={rc}")
    rc, js, err = dispatch(GOOD_TASK, agent='a"; evil(); "')
    rec("a malformed agent name is refused with exit 1", rc == 1 and js is None, f"rc={rc}")

    # --- schema keys are data ---
    rc, js, err = dispatch(GOOD_TASK, schema={"properties": {"ok": {}, "x: null }; globalThis.pwned = 1; ({ y": {}}})
    rec("a hostile schema key renders", rc == 0 and js is not None, f"rc={rc}")
    if js:
        rec("the hostile key is one string literal", '"x: null }; globalThis.pwned = 1; ({ y": null,' in js)
        p = parses(js)
        rec("program with hostile schema key parses" + ("" if NODE else " (SKIPPED: node not installed)"),
            p is not False)

    # --- substitution is one pass: a placeholder name in intent text pulls nothing in ---
    rc, js, err = dispatch({"trajectory_id": "t", "steps": [{"tool": "edr__lookup", "args": {"n": "*/ evil() /*"}}]},
                           intent_block=intent(hard_limits=["<<PER_TASK_TOOL_CALLS>>"]))
    rec("a placeholder name inside intent text is not expanded (render refused, exit 4)",
        rc == 4 and js is None, f"rc={rc} {err[:120]}")

    print(f"\n{PASS} passed, {FAIL} failed" + ("" if NODE else "  (node not installed: syntax checks skipped)"))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())
