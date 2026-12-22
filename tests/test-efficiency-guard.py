#!/usr/bin/env python3
"""tests/test-efficiency-guard.py: the token-saving hook, run the way hooks.json runs it (MC-1, MC-2).

The hook is allowed to miss a wait. It is not allowed to stop work, so most cases here are commands
that must pass.
"""

import glob
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(("ok   " if ok else "FAIL ") + name + (f"\n     {detail}" if detail and not ok else ""))


with open(os.path.join(ROOT, "hooks", "hooks.json"), encoding="utf-8") as fh:
    COMMAND = [h["command"] for g in json.load(fh)["hooks"].get("PreToolUse", []) for h in g["hooks"]
               if "efficiency-guard" in h["command"] and re.fullmatch(g["matcher"], "Bash") and re.fullmatch(g["matcher"], "Agent")]
tmp = tempfile.TemporaryDirectory()
WORK = tmp.name


def state(**fields):
    with open(os.path.join(WORK, "conductor-state.json"), "w", encoding="utf-8") as fh:
        json.dump({"workflow_status": "in_progress", **fields}, fh)


def hook(tool, given, entry="sdk-cli", raw=None, **event):
    if not COMMAND:
        return {"missing": "no efficiency-guard in hooks.json"}
    env = {**os.environ, "CLAUDE_PLUGIN_ROOT": ROOT, "CLAUDE_CODE_ENTRYPOINT": entry}
    event = {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": WORK, "tool_name": tool, "tool_input": given, **event}
    done = subprocess.run(["bash", "-c", COMMAND[0]], input=raw or json.dumps(event), text=True, capture_output=True, env=env)
    if done.returncode:
        return {"exit": done.returncode, "stderr": done.stderr}
    return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else {}


def denied(answer):
    return answer.get("permissionDecision") == "deny" and "NO POLLING" in answer.get("permissionDecisionReason", "")


state()
for command in (
        "sleep 60; cat docs/report.md", "cd /work && sleep 90; tail -5 out.log | head -2", "sleep 45\nls docs; git log --oneline | head -3",
        "for i in $(seq 1 23); do [ -f docs/a.md ] && break; sleep 5; done; ls docs",
        "until [ -s /tmp/x/tasks/abc.output ]; do sleep 15; done; cat /tmp/x/tasks/abc.output",
        'cd /work; for i in $(seq 1 23); do grep -q "Round 2; done" docs/r.md 2>/dev/null && break; sleep 5; done; head docs/r.md',
        'for i in $(seq 1 23); do [ "$(git log -1 --format=%h)" != "26b9204" ] && break; sleep 5; done; git log --oneline | head -3'):
    check(denied(hook("Bash", {"command": command})), f"denied: {command[:80]!r}")
for command in (
        "git status --short", "sleep 5; cat out.log", "sleep 30; tail out.log", "make test; sleep 60; make smoke", "sleep 61; ./login-again.sh",
        "for i in $(seq 1 60); do curl -sf http://127.0.0.1:8080/healthz && break; sleep 5; done",
        'until [ "$(curl -s -o /dev/null -w "%{http_code}" http://127.0.0.1:8080/)" = 200 ]; do sleep 5; done',
        "until test -S /tmp/app.sock; do sleep 5; done", "until grep -q listening server.log; do sleep 1; done",
        "until make test; do sleep 5; done", "while [ -f queue ]; do ./worker; sleep 5; done", "(sleep 60; kill $P) & ./run-tests.sh",
        "for f in *.json; do [ -f $f ] && python3 import.py $f; sleep 5; done", "docker run -d app sh -c 'while true; do sleep 3600; done'",
        "cat > wait.sh <<'EOF'\nuntil [ -f x ]; do ./tick; sleep 5; done\nEOF", "cat > wait.sh <<'EOF'\nuntil [ -f x ]; do sleep 5; done\nEOF",
        "sleep 60; cat draft.md > published.md", "make build && until test -f ready; do sleep 5; done; make verify",
        "./server > s.log 2>&1 & until grep -q listening s.log; do sleep 3; done; ./run-tests.sh", "sleep 60; echo $(./deploy.sh)",
        "sleep 60; test/e2e.sh", "sleep 45 && test-runner --all", "for i in 1 2 3; do test/flaky.sh; sleep 5; done",
        'sleep 45; echo "$STATUS"; npm test; echo "done"', 'for f in 1 2; do echo "$f"; ./import.sh; echo "ok"; sleep 5; done',
        "sleep 31; git diff --output=report.patch HEAD", "for f in *.json; do jq -c . $f; sleep 3; done",
        "(while true; do echo still running; sleep 30; done) & npm test; kill %1", "sleep 60; echo timeout & ./run-tests.sh",
        "while kill -0 4242 2>/dev/null; do sleep 5; done; tail -5 suite.log", "while x; do sleep 5\n" * 1500, "sleep", "for ((", "'"):
    answer = hook("Bash", {"command": command})
    check(answer == {}, f"allowed: {command[:80]!r}", answer)
POLL = {"command": "sleep 60; cat x"}
check(hook("Bash", {**POLL, "run_in_background": True}) == {}, "allowed: a wait that itself runs in the background")
check(denied(hook("Bash", POLL, cwd="/", agent_type="conductor-dev:conductor-builder", agent_id="a")), "conductor agents are covered in any directory")
check("End your turn" in hook("Bash", POLL, entry="cli").get("permissionDecisionReason", ""), "an interactive session is told to end its turn")

AGENT = {"subagent_type": "conductor-kernel:ciso", "prompt": "x", "run_in_background": True}
answer = hook("Agent", AGENT)
check(answer.get("updatedInput") == {**AGENT, "run_in_background": False} and "permissionDecision" not in answer,
      "headless: an agent runs in the foreground, and nothing else of the call or its permission changes", answer)
check(hook("Agent", {"prompt": "x"}).get("updatedInput") == {"prompt": "x", "run_in_background": False}, "headless: also without the parameter")
for name, answer in (("interactive session", hook("Agent", AGENT, entry="cli")), ("auto mode", hook("Agent", AGENT, permission_mode="auto")),
                     ("already in the foreground", hook("Agent", {**AGENT, "run_in_background": False}))):
    check(answer == {}, f"dispatch left alone: {name}", answer)

for name, fields in (("finished workflow", {"workflow_status": "completed"}),
                     ("finished workflow, older field", {"workflow_status": None, "status": "completed"}), ("another session's workflow", {"run_mode": {"session_id": "other"}})):
    state(**fields)
    check(hook("Bash", POLL) == {} and hook("Agent", AGENT) == {}, f"not active: {name}")
check(hook("Bash", POLL, cwd="/") == {}, "not active: no workflow")
with open(os.path.join(WORK, "conductor-state.json"), "w", encoding="utf-8") as fh:
    fh.write("[broken")
check(hook("Bash", POLL) == {}, "a broken state file allows the call")
check(hook("Bash", POLL, raw="not json") == {}, "input that is not JSON allows the call")

agents = glob.glob(os.path.join(ROOT, "agents", "*.md"))
missing = [os.path.basename(p) for p in agents if not re.search(r"(?m)\A---\n(?:(?!---\n).*\n)*?autoCompactWindow: 150000\n", open(p, encoding="utf-8").read())]
check(agents and not missing, "every agent sets autoCompactWindow: 150000", missing)
with open(os.path.join(ROOT, "lib", "dispatcher-core.md"), encoding="utf-8") as fh:
    core = fh.read()
check("### 2.10 Waiting for Agents (No Polling)" in core and "claude --autocompact 150k" in core, "the canonical block has both rules")

print(f"\n{sum(results)} passed, {len(results) - sum(results)} failed")
sys.exit(0 if all(results) else 1)
