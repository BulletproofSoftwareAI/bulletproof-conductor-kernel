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
HELP = {"efficiency-guard.py", "run-end.py", "session-start.sh", "token-budget.py"}  # may stay silent; every other script is a gate and must say so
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
# POSIX mode comes in through an exported SHELLOPTS or POSIXLY_CORRECT; bash before 5.1 (macOS) then cannot parse `< <(...)`
HOOK = os.path.join(ROOT, "hooks", "scripts", "post-state-write.sh")
clean = {k: v for k, v in os.environ.items() if k not in ("SHELLOPTS", "POSIXLY_CORRECT", "SESSION_DIR")}
for bash in ("bash", "/bin/bash"):
    said = []
    for extra in ({}, {"SHELLOPTS": "posix"}, {"POSIXLY_CORRECT": "1"}):
        with tempfile.TemporaryDirectory() as folder:
            state = os.path.join(folder, "conductor-state.json")
            with open(state, "w", encoding="utf-8") as fh:
                json.dump({"tier": "MAJOR", "domain": "dev", "current_phase": {"number": 4}, "verification_status": {}}, fh)
            ran = subprocess.run([bash, HOOK], input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": state}}),
                                 text=True, capture_output=True, env={**clean, **extra})
            said.append((ran.returncode, ran.stdout, "syntax error" in ran.stderr))
    ok = said[0][0] == 2 and "Phase transition blocked" in said[0][1] and said[1] == said[2] == said[0]
    failed += not ok
    print(("ok   " if ok else "FAIL ") + f"post-state-write.sh judges in POSIX mode as without it ({bash}): {[s[0::2] for s in said]}")
with open(HOOK, encoding="utf-8") as fh:
    code = [line.strip() for line in fh if line.strip() and not line.startswith("#")]
ok = code[0] == "set +o posix"
failed += not ok
print(("ok   " if ok else "FAIL ") + "post-state-write.sh leaves POSIX mode before anything else")
print(f"{failed} failed")
sys.exit(1 if failed else 0)
