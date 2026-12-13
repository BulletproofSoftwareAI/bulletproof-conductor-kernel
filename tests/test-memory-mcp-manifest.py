#!/usr/bin/env python3
"""test-memory-mcp-manifest.py — every memory tool this repo names exists in the memory server.

THE HOLE. Agents, docs and tests name memory tools as `mcp__<server>__<tool>`, with the
server segment `bulletproof-memory` or its legacy registration name `claude-memory`. Nothing
checked those tool names against the server. A tool renamed or removed in bulletproof-memory
left a grant here that Claude Code silently ignores, and a typo would do the same.

THE CONTRACT. bulletproof-memory publishes `contracts/mcp-tools-v<N>.json`, generated from its
live tools/list: the server name, every tool name, a hash of each input schema. A copy is
vendored at `contracts/bulletproof-memory/` and pinned by SHA-256 in `pin.json`, together
with the upstream commit it was copied from.

Checks:
  1. the vendored manifest's SHA-256 equals the pin, and the manifest is well-formed
     (contract id, version major matching the file name, server name);
  2. every `mcp__<memory-server>__<tool>` in a git-tracked file names a tool in the manifest.
     A `*` in the tool segment is a glob and must match at least one tool;
  3. the scan is not vacuous: it finds references, including memory_recall and memory_store.

Controls (built at run time, so this file contains no literal bad reference):
  - a copy with one byte changed fails the pin;
  - a reference to a tool that does not exist is reported, under either server name;
  - a glob that matches nothing is reported, while a bare `*` passes;
  - a hyphenated name is read whole, a trailing `-` is punctuation, and a name in markdown
    bold (`**...**`) is not read as a glob;
  - another server's tool with a memory-like name (`mcp__n8n-mcp__...`) is ignored.

To re-vendor after a bulletproof-memory release, copy `contracts/mcp-tools-v<N>.json` from a
bulletproof-memory commit. In the same commit, set `pin.json` to that file's SHA-256, path
and source commit. Then run this test.

Usage: python3 tests/test-memory-mcp-manifest.py
Exit 0 = all pass.
"""

import fnmatch
import hashlib
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "contracts" / "bulletproof-memory"
PIN = VENDOR / "pin.json"
CONTRACT_ID = "bulletproof-memory/mcp-tools"
EXPECTED_SERVER = "bulletproof-memory"
# Registration names an operator may have given the same server. Claude Code builds the
# tool prefix from that name, so both prefixes reach the same tools.
SERVER_ALIASES = ("claude-memory",)
PASS = FAIL = 0


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name}{(' -- ' + detail) if detail else ''}")


def sha256(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_pinned():
    """(pin, manifest, problems). problems is empty when the pin and manifest are sound."""
    problems = []
    pin = json.loads(PIN.read_text(encoding="utf-8"))
    path = VENDOR / pin["file"]
    actual = sha256(path)
    if actual != pin["sha256"]:
        problems.append(f"{path.relative_to(ROOT)} sha256 {actual} != pin {pin['sha256']}")
        return pin, {}, problems  # an unpinned file is not read as the contract
    manifest = json.loads(path.read_text(encoding="utf-8"))
    if manifest.get("contract") != CONTRACT_ID:
        problems.append(f"contract is {manifest.get('contract')!r}, expected {CONTRACT_ID!r}")
    m = re.fullmatch(r"mcp-tools-v([1-9][0-9]*)\.json", pin["file"])
    v = re.fullmatch(r"([1-9][0-9]*)\.(0|[1-9][0-9]*)\.0", str(manifest.get("version", "")))
    if not m or not v or m.group(1) != v.group(1):
        problems.append(f"file {pin['file']} and version {manifest.get('version')!r} disagree on the major")
    if not re.fullmatch(r"[0-9a-f]{40}", str(pin.get("source", {}).get("commit", ""))):
        problems.append("pin.json source.commit is not a full commit SHA")
    return pin, manifest, problems


def reference_pattern(servers):
    alt = "|".join(re.escape(s) for s in sorted(servers))
    # The tool segment: what an MCP tool name may hold (letters, digits, `_`, `-`), plus `*` for
    # grant globs. tool_name() then trims the prose and markdown around it.
    return re.compile(r"mcp__(" + alt + r")__([A-Za-z0-9_*-]+)")


def tool_name(segment):
    """The tool a matched segment names. `**` is markdown emphasis, never a glob, so the name
    ends there (`**...__memory_stor**` must not pass as the glob `memory_stor**`), and a
    trailing `-` is prose punctuation. Empty when nothing is left."""
    return segment.split("**", 1)[0].rstrip("-")


def find_references(files, pattern):
    """[(relpath, line_no, server, tool)] for every memory tool reference in files."""
    out = []
    for path, rel in files:
        # A tracked symlink is scanned at its target if that is tracked; never followed here
        # (the fixtures include a deliberate symlink loop).
        if path.is_symlink():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except (IsADirectoryError, FileNotFoundError):
            continue
        for n, line in enumerate(text.splitlines(), 1):
            for m in pattern.finditer(line):
                tool = tool_name(m.group(2))
                if tool:
                    out.append((rel, n, m.group(1), tool))
    return out


def unknown_references(refs, tool_names):
    bad = []
    for rel, n, server, tool in refs:
        if "*" in tool:
            if not fnmatch.filter(tool_names, tool):
                bad.append(f"{rel}:{n}: mcp__{server}__{tool} matches no tool")
        elif tool not in tool_names:
            bad.append(f"{rel}:{n}: mcp__{server}__{tool} is not a {EXPECTED_SERVER} tool")
    return bad


def tracked_files():
    names = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], check=True,
                           capture_output=True).stdout.decode("utf-8").split("\0")
    vendor_rel = VENDOR.relative_to(ROOT).as_posix() + "/"
    return [(ROOT / n, n) for n in names if n and not n.startswith(vendor_rel)]


# --- 1. The pin ---------------------------------------------------------------------------------
pin, manifest, problems = load_pinned()
rec("the vendored manifest matches its sha256 pin and is well-formed", not problems, "; ".join(problems))
if problems:
    print(f"\nRESULT: {PASS} passed, {FAIL} failed (stopped: the references cannot be checked against an unpinned manifest)")
    sys.exit(1)
rec(f"the manifest names the server {EXPECTED_SERVER}", manifest.get("server") == EXPECTED_SERVER,
    f"server is {manifest.get('server')!r}; a renamed server changes every mcp__ prefix here")
tool_names = sorted(t["name"] for t in manifest.get("tools", []))
rec("the manifest lists tools", len(tool_names) > 0, f"found {len(tool_names)}")

# --- 2. Every reference resolves ----------------------------------------------------------------
servers = {manifest.get("server", EXPECTED_SERVER), *SERVER_ALIASES}
pattern = reference_pattern(servers)
refs = find_references(tracked_files(), pattern)
bad = unknown_references(refs, tool_names)
rec(f"every mcp__<memory-server>__<tool> reference names a {EXPECTED_SERVER} tool "
    f"({len(refs)} references)", not bad, "\n  " + "\n  ".join(bad))

# --- 3. Not vacuous -----------------------------------------------------------------------------
named = {tool for _, _, _, tool in refs}
rec("the scan finds memory_recall and memory_store references (the check is not vacuous)",
    {"memory_recall", "memory_store"} <= named, f"found {sorted(named)}")
rec("references under both server names are scanned",
    {s for _, _, s, _ in refs} == servers, f"found {sorted({s for _, _, s, _ in refs})}")

# --- Controls -----------------------------------------------------------------------------------
with tempfile.TemporaryDirectory() as td:
    td = Path(td)
    tampered = td / "m.json"
    raw = (VENDOR / pin["file"]).read_bytes()
    tampered.write_bytes(raw.replace(b"memory_recall", b"memory_recalL", 1))
    rec("control: a copy with one byte changed fails the pin", sha256(tampered) != pin["sha256"])

    def scan(text):
        p = td / "probe.md"
        p.write_text(text, encoding="utf-8")
        return unknown_references(find_references([(p, "probe.md")], pattern), tool_names)

    ghost = "memory_" + "teleport"
    for server in sorted(servers):
        rec(f"control: a non-existent tool under {server} is reported",
            scan(f'tools: ["mcp__{server}__{ghost}"]') == [f"probe.md:1: mcp__{server}__{ghost} is not a {EXPECTED_SERVER} tool"])
    rec("control: a hyphenated name is read whole, not cut at the hyphen",
        scan(f"mcp__{EXPECTED_SERVER}__memory_store-v2") == [f"probe.md:1: mcp__{EXPECTED_SERVER}__memory_store-v2 is not a {EXPECTED_SERVER} tool"])
    rec("control: a trailing hyphen is punctuation",
        scan(f"mcp__{EXPECTED_SERVER}__memory_store- based") == [])
    rec("control: a typo in markdown bold is reported, not read as a glob",
        scan(f"**mcp__{EXPECTED_SERVER}__memory_stor**") == [f"probe.md:1: mcp__{EXPECTED_SERVER}__memory_stor is not a {EXPECTED_SERVER} tool"])
    rec("control: a correct name in markdown bold passes",
        scan(f"**mcp__{EXPECTED_SERVER}__memory_store**") == [])
    rec("control: a glob that matches nothing is reported",
        len(scan("mcp__" + EXPECTED_SERVER + "__zz_" + "*")) == 1)
    rec("control: a bare * and a matching glob pass",
        scan(f"mcp__{EXPECTED_SERVER}__* and mcp__{EXPECTED_SERVER}__memory_*") == [])
    rec("control: another server's tool is not a memory tool",
        scan("mcp__n8n-mcp__" + ghost + " mcp__memory-lookalike__" + ghost) == [])

print(f"\nRESULT: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
