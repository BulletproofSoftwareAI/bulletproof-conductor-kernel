#!/usr/bin/env python3
"""The data-flow diagram in SECURITY.md names the same stream scripts, audit transports, Gemini agents and
agents with web tools as the code, with the same destinations. The other lines of the diagram are not checked. Exit 0 = pass."""
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
failed = 0


def same(name, diagram, code):
    global failed
    good = diagram == code and bool(code)
    failed += not good
    print(f"{'PASS' if good else 'FAIL'}: {name}{'' if good else f': diagram {diagram}, code {code}'}")


found = re.search(r"```mermaid\n(.*?)```", (ROOT / "SECURITY.md").read_text(encoding="utf-8"), re.S)
if not found:
    print("FAIL: SECURITY.md has no data-flow diagram")
    sys.exit(1)
text = found[1]
inside = text[text.index("subgraph"):text.index("\n  end\n")]
labels = {m[1]: re.split(r"<br/>|, *", m[2].rstrip(",")) for m in re.finditer(r'^ +(\w+)(?:\[\(|\[)"(.*?)"', text, re.M)}
edges = [(m[1], m[2]) for m in re.finditer(r'^ +(\w+) -\.?->(?:\|".*?"\|)? (\w+)$', text, re.M)]

# Stream scripts and where each one sends data.
code = {}
for path in sorted((ROOT / "lib/stream").glob("*.sh")):
    source = re.sub(r"^\s*#.*$", "", path.read_text(encoding="utf-8"), flags=re.M)
    code[path.name] = sorted(
        (["audit"] if re.search(r"^\s*kernel_audit_emit ", source, re.M) else [])
        + (["n8n"] if '"$N8N_URL/' in source else []) + (["qdrant"] if '"$QDRANT_URL/' in source else []))
drawn = {}
for node, names in labels.items():
    for script in names:
        if script.startswith("stream-"):
            drawn[script] = sorted(to for frm, to in edges if frm == node)
same("stream scripts and their destinations", drawn, code)

emitter = (ROOT / "hooks/scripts/lib/audit_emitter.py").read_text(encoding="utf-8")
body = emitter[emitter.index("def emit_event("):]
body = body[:body.index("raise ValueError")]
tests = re.findall(r"if transport (?:in \((.*?)\)|== (\".*?\")):", body)
same("audit transports", sorted(w for w in labels.get("sink", []) if w and w != "audit sink"),
     sorted(w for pair in tests for w in re.findall(r'"(.*?)"', "".join(pair))))

same("agents that send content to Gemini", sorted(labels.get("agy_agents", [])),
     sorted(p.stem for p in (ROOT / "agents").glob("*.md")
            if re.search(r"scripts/(agy-print|gemini-validate)\.sh", p.read_text(encoding="utf-8"))))

same("agents with web tools", sorted(labels.get("web_agents", [])) if ("web_agents", "web") in edges else [],
     sorted(p.stem for p in (ROOT / "agents").glob("*.md")
            if re.search(r'^tools:.*"Web\w+"', p.read_text(encoding="utf-8"), re.M)))

services = {"web", "sink", "n8n", "qdrant", "gemini", "claude", "memory", "ollama"}
same("services outside the trust boundary",
     sorted(s for s in services if s in labels and not re.search(rf"^ +{s}[\[(]", inside, re.M)), sorted(services))

print(f"test-data-flow-diagram: {'FAIL' if failed else 'ALL PASS'}")
sys.exit(1 if failed else 0)
