#!/usr/bin/env python3
"""test-context-guard-refs.py — the context-management skill names context-guard as it installs.

THE HOLE. skills/context-management told the orchestrator to call `mcp__context-guard__context_budget`
and to read context-guard's per-session `effective` file from `<plugin dir>/state/`. Both were
true only for a hand-registered MCP server and a pre-3.8 context-guard. Installed as a plugin
(the marketplace install), context-guard's `.mcp.json` declares the server `context-budget`, and
Claude Code names a plugin's MCP tools `mcp__plugin_<plugin>_<server>__<tool>`, so the tool is
`mcp__plugin_context-guard_context-budget__context_budget`. Since context-guard 3.8.0 its state
lives in `${CONTEXT_GUARD_STATE_DIR:-${CLAUDE_CONFIG_DIR:-~/.claude}/context-guard/state}`, outside
the plugin, so the old path finds nothing after an update.

THE FIX UNDER TEST.
  1. The skill (SKILL.md and references/) names the plugin-install tool.
  2. Every line that names the hand-registration form `mcp__context-guard__context_budget` says
     it is the hand-registered form (the line also carries "by hand"), so it is never the
     only name given.
  3. The state path the skill points at is the 3.8+ one: it honours CONTEXT_GUARD_STATE_DIR and
     ends in `context-guard/state`, and no line places the state under `plugins/local/context-guard/`.
  4. Optional cross-check: with CONTEXT_GUARD_ROOT set to a context-guard checkout, the expected
     tool name is derived from its `.claude-plugin/plugin.json` name and `.mcp.json` server, and
     must equal the pinned name. Without the checkout this SKIPS with a notice.

Controls: a fixture that names only `mcp__context-guard__context_budget` fails check 1 and 2,
and a fixture that places the state under `plugins/local/context-guard/` fails check 3.

Usage: python3 tests/test-context-guard-refs.py
Exit 0 = all pass.
"""

import json
import os
import re
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SKILL = ROOT / "skills" / "context-management"
PLUGIN_TOOL = "mcp__plugin_context-guard_context-budget__context_budget"
HAND_TOOL = "mcp__context-guard__context_budget"
STATE_DIR = "${CONTEXT_GUARD_STATE_DIR:-${CLAUDE_CONFIG_DIR:-~/.claude}/context-guard/state}"
OLD_STATE = re.compile(r"plugins/local/context-guard/?")
PASS = FAIL = 0


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name}{(' -- ' + detail) if detail else ''}")


def problems(text):
    """Return the list of problems in one skill corpus (the joined text of its files)."""
    out = []
    if PLUGIN_TOOL not in text:
        out.append(f"plugin-install tool name {PLUGIN_TOOL} is never given")
    for i, line in enumerate(text.splitlines(), 1):
        if HAND_TOOL in line and "by hand" not in line:
            out.append(f"line {i} names {HAND_TOOL} without saying it is the hand-registered form")
        if OLD_STATE.search(line):
            out.append(f"line {i} places context-guard state under plugins/local/context-guard/")
    if STATE_DIR not in text:
        out.append(f"state directory {STATE_DIR} is never given")
    return out


def corpus(directory):
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(directory.rglob("*.md")))


# 1-3. The shipped skill.
found = problems(corpus(SKILL))
rec("skills/context-management names context-guard's tool and state as a plugin install exposes them",
    not found, "; ".join(found))

# Controls: the pre-fix wording must be caught.
with tempfile.TemporaryDirectory() as tmp:
    d = Path(tmp)
    (d / "a.md").write_text(
        "prefer the\n`mcp__context-guard__context_budget` tool, which returns it directly.\n"
        "2. context-guard's `state/sessions/<session_id>/effective` file, under the\n"
        "   `${CLAUDE_CONFIG_DIR:-~/.claude}/plugins/local/context-guard/`)\n",
        encoding="utf-8")
    got = problems(corpus(d))
    rec("control: the old tool name alone is caught",
        any("plugin-install tool name" in g for g in got) and any(HAND_TOOL in g for g in got),
        "; ".join(got))
    rec("control: the old plugins/local state path is caught",
        any("plugins/local/context-guard" in g for g in got), "; ".join(got))

# 4. Optional cross-check against a context-guard checkout.
cg = os.environ.get("CONTEXT_GUARD_ROOT", "").strip()
if not cg:
    print("SKIP: CONTEXT_GUARD_ROOT not set; tool name not cross-checked against a context-guard checkout")
else:
    cgp = Path(cg)
    try:
        plugin = json.loads((cgp / ".claude-plugin" / "plugin.json").read_text())["name"]
        servers = json.loads((cgp / ".mcp.json").read_text())["mcpServers"]
        derived = [f"mcp__plugin_{plugin}_{srv}__{tool}"
                   for srv, spec in servers.items() for tool in spec.get("tools", [])
                   if tool == "context_budget"]
        rec("pinned tool name matches the context-guard checkout's plugin.json + .mcp.json",
            derived == [PLUGIN_TOOL], f"derived={derived}")
    except (OSError, KeyError, ValueError) as exc:
        rec("context-guard checkout is readable", False, f"{cg}: {exc}")

print(f"test-context-guard-refs: {PASS} passed, {FAIL} failed")
sys.exit(0 if FAIL == 0 else 1)
