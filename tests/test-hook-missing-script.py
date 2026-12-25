#!/usr/bin/env python3
"""tests/test-hook-missing-script.py: a hook whose script is gone (a plugin update in mid-session) blocks nothing,
and a gate says that it was not checked.

python3 exits 2 when it cannot open its script. In a real session (headless) exit 2 from a PreToolUse hook
blocks the call, and exit 2 from a UserPromptSubmit hook blocks the prompt (Claude Code 2.1.358).
"""

import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HELP = {"efficiency-guard.py", "session-start.sh", "token-budget.py"}  # may stay silent; every other script is a gate and must say so
ARGS = {("PreToolUse", "Write|Edit|MultiEdit", "code-gate-runs.sh"): "--pre",  # what a line passes to its script
        ("PreToolUse", "Agent|Task", "code-gate-runs.sh"): "--dispatch", ("PostToolUse", "AskUserQuestion", "code-gate-runs.sh"): "--answer",
        ("PostToolUse", "AskUserQuestion", "token-budget.py"): "answer",
        ("PreToolUse", "*", "token-budget.py"): "guard",
        ("UserPromptSubmit", None, "token-budget.py"): "prompt"}
failed = 0
with open(os.path.join(ROOT, "hooks", "hooks.json"), encoding="utf-8") as fh:
    hooks = json.load(fh)["hooks"]
for event, groups in hooks.items():
    for matcher, hook in ((g.get("matcher"), h) for g in groups for h in g["hooks"]):
        command = hook["command"]
        name = next(part for part in command.replace('"', " ").replace(";", " ").replace("/", " ").split() if part.endswith((".sh", ".py")))
        gone = subprocess.run(["sh", "-c", command], input="{}", text=True, capture_output=True, env={**os.environ, "CLAUDE_PLUGIN_ROOT": "/nonexistent"})
        said = json.loads(gone.stdout).get("systemMessage", "") if gone.stdout.strip() else ""
        ok = gone.returncode == 0 and (said == "" if name in HELP else "NOT CHECKED" in said and name in said)
        # with the script there, the line runs exactly it: arguments, input, output and exit code go through
        path = command.split("${CLAUDE_PLUGIN_ROOT}/")[1].split('"')[0]
        with tempfile.TemporaryDirectory(prefix="a b") as root:
            os.makedirs(os.path.join(root, os.path.dirname(path)))
            with open(os.path.join(root, path), "w", encoding="utf-8") as fh:
                fh.write("import sys\nprint('[' + ' '.join(sys.argv[1:]) + ']', sys.stdin.read())\nsys.exit(2)\n" if path.endswith(".py") else 'echo "[$*] $(cat)"; exit 2\n')
            runs = subprocess.run(["sh", "-c", command], input="in", text=True, capture_output=True, env={**os.environ, "CLAUDE_PLUGIN_ROOT": root})
        ok = ok and os.path.isfile(os.path.join(ROOT, path)) and runs.returncode == 2 and runs.stdout.strip() == f"[{ARGS.get((event, matcher, name), '')}] in"
        failed += not ok
        print(("ok   " if ok else "FAIL ") + f"{event} {name}: exit {gone.returncode}, {'says: ' + said if said else 'silent'}")
# a stopped gate judges nothing: on a busy machine 10 seconds were not always enough
limits = [h["timeout"] for g in hooks["PostToolUse"] for h in g["hooks"] if "post-state-write.sh" in h["command"]]
failed += limits != [60]
print(("ok   " if limits == [60] else "FAIL ") + f"post-state-write.sh: time limit {limits}")
print(f"{failed} failed")
sys.exit(1 if failed else 0)
