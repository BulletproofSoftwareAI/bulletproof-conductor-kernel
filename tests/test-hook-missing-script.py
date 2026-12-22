#!/usr/bin/env python3
"""tests/test-hook-missing-script.py: a hook whose script is gone (a plugin update in mid-session) blocks nothing,
and a gate says that it was not checked.

python3 exits 2 when it cannot open its script. In a real session (Claude Code 2.1.355, headless) exit 2 from a
PreToolUse hook blocked the call; from a UserPromptSubmit hook the prompt went on, and nothing said so.
"""

import json
import os
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HELP = {"efficiency-guard.py", "session-start.sh"}  # may stay silent; every other script is a gate and must say so
failed = 0
with open(os.path.join(ROOT, "hooks", "hooks.json"), encoding="utf-8") as fh:
    hooks = json.load(fh)["hooks"]
for event, groups in hooks.items():
    for hook in (h for g in groups for h in g["hooks"]):
        command = hook["command"]
        name = next(part for part in command.replace('"', " ").replace(";", " ").replace("/", " ").split() if part.endswith((".sh", ".py")))
        gone = subprocess.run(["sh", "-c", command], input="{}", text=True, capture_output=True, env={**os.environ, "CLAUDE_PLUGIN_ROOT": "/nonexistent"})
        said = json.loads(gone.stdout).get("systemMessage", "") if gone.stdout.strip() else ""
        there = os.path.isfile(os.path.join(ROOT, "scripts", name)) or os.path.isfile(os.path.join(ROOT, "hooks", "scripts", name))
        ok = gone.returncode == 0 and there and (said == "" if name in HELP else "NOT CHECKED" in said and name in said)
        failed += not ok
        print(("ok   " if ok else "FAIL ") + f"{event} {name}: exit {gone.returncode}, {'says: ' + said if said else 'silent'}")
print(f"{failed} failed")
sys.exit(1 if failed else 0)
