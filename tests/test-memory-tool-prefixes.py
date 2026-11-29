#!/usr/bin/env python3
"""test-memory-tool-prefixes.py — every memory tool is granted under both registration names.

THE HOLE. The bulletproof-memory server documents its registration as `bulletproof-memory`, so
Claude Code names its tools `mcp__bulletproof-memory__*`. The agents only listed
`mcp__claude-memory__*`, so an operator who followed the memory docs got memory tools that no
kernel agent could call.

THE FIX UNDER TEST. Every agent or command file that grants a memory tool under one prefix grants
the same tool under the other (`tools:` for agents, `allowed-tools:` for commands). The check
parses the frontmatter with PyYAML, as scripts/verify-agent-tools.sh does.

Controls: a fixture granting only `mcp__claude-memory__memory_recall` FAILS, one granting only
`mcp__bulletproof-memory__memory_recall` FAILS, and an unrelated MCP tool (`mcp__n8n-mcp__get_node`)
is never treated as a memory tool.

Usage: python3 tests/test-memory-tool-prefixes.py
Exit 0 = all pass.
"""

import re
import sys
import tempfile
from pathlib import Path

try:
    import yaml
except ImportError:
    print("FAIL: PyYAML is not importable; this check cannot run")
    sys.exit(2)

ROOT = Path(__file__).resolve().parent.parent
PREFIXES = ("mcp__claude-memory__", "mcp__bulletproof-memory__")
MEMORY_TOOL = re.compile(r"\Amcp__(?:claude-memory|bulletproof-memory)__([A-Za-z0-9_]+)\Z")
PASS = FAIL = 0


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name}{(' -- ' + detail) if detail else ''}")


def frontmatter(path):
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        return None
    end = text.find("\n---", 4)
    if end < 0:
        return None
    data = yaml.safe_load(text[4:end])
    return data if isinstance(data, dict) else None


def unpaired(tools):
    """Memory tools granted under one prefix but not the other."""
    granted = {t for t in tools if isinstance(t, str)}
    missing = []
    for t in sorted(granted):
        m = MEMORY_TOOL.match(t)
        if not m:
            continue
        for p in PREFIXES:
            twin = p + m.group(1)
            if twin not in granted:
                missing.append(twin)
    return missing


def grants(path):
    fm = frontmatter(path)
    if fm is None:
        return []
    out = []
    for key in ("tools", "allowed-tools"):
        v = fm.get(key)
        if isinstance(v, list):
            out.extend(v)
    return out


# --- Shipped files: every memory grant is paired ------------------------------------------------
files = sorted(ROOT.glob("agents/*.md")) + sorted(ROOT.glob("examples/**/agents/*.md")) \
    + sorted(ROOT.glob("examples/**/commands/*.md")) + sorted(ROOT.glob("commands/*.md"))
memory_files = 0
for f in files:
    tools = grants(f)
    if not any(isinstance(t, str) and MEMORY_TOOL.match(t) for t in tools):
        continue
    memory_files += 1
    missing = unpaired(tools)
    rec(f"{f.relative_to(ROOT)} grants each memory tool under both prefixes", not missing,
        "missing " + ", ".join(missing))
rec("at least one shipped file grants a memory tool (the check is not vacuous)", memory_files > 0,
    f"found {memory_files}")

# --- Controls -----------------------------------------------------------------------------------
with tempfile.TemporaryDirectory() as td:
    def fixture(name, tools):
        p = Path(td) / name
        p.write_text("---\nname: fixture\ndescription: fixture\ntools: " + str(tools).replace("'", '"')
                     + "\n---\nbody\n", encoding="utf-8")
        return unpaired(grants(p))

    rec("both prefixes listed: passes",
        fixture("both.md", ["Read", "mcp__claude-memory__memory_recall",
                            "mcp__bulletproof-memory__memory_recall"]) == [])
    rec("claude-memory only: fails, naming the bulletproof-memory twin",
        fixture("cm.md", ["Read", "mcp__claude-memory__memory_recall"])
        == ["mcp__bulletproof-memory__memory_recall"])
    rec("bulletproof-memory only: fails, naming the claude-memory twin",
        fixture("bm.md", ["Read", "mcp__bulletproof-memory__memory_store"])
        == ["mcp__claude-memory__memory_store"])
    rec("negative control: an unrelated MCP tool is not a memory tool",
        fixture("other.md", ["Read", "mcp__n8n-mcp__get_node", "mcp__memory-lookalike__memory_recall"]) == [])

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
