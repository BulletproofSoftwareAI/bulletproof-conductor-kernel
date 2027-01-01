#!/usr/bin/env python3
"""tests/test-efficiency-guard.py: the token-saving hook, run the way hooks.json runs it (MC-1, MC-2).

It moves agents of a headless workflow to the foreground. Its rule for Bash (a command that only sleeps and looks) is tested
here by giving the same command a Bash event; hooks.json starts it for Bash with the same command.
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
               if "efficiency-guard" in h["command"] and re.fullmatch(g["matcher"], "Agent") and re.fullmatch(g["matcher"], "Task")
               and not re.fullmatch(g["matcher"], "Bash")]
    fh.seek(0)
    ON_BASH = [h["command"] for g in json.load(fh)["hooks"].get("PreToolUse", []) for h in g["hooks"]
               if "efficiency-guard" in h["command"] and g["matcher"] == "Bash"]
    fh.seek(0)
    ON_MESSAGE = [h["command"] for g in json.load(fh)["hooks"].get("PreToolUse", []) for h in g["hooks"]
                  if "efficiency-guard" in h["command"] and g["matcher"] == "SendMessage"]
check(ON_MESSAGE == COMMAND[:1] and COMMAND, "hooks.json starts the script for SendMessage too, with the same command", ON_MESSAGE)
check(ON_BASH == COMMAND[:1] and COMMAND, "hooks.json starts the script for Bash too, with the same command", ON_BASH)
tmp = tempfile.TemporaryDirectory()
WORK = tmp.name


def state(**fields):
    with open(os.path.join(WORK, "conductor-state.json"), "w", encoding="utf-8") as fh:
        json.dump({"workflow_status": "in_progress", **fields}, fh)


def hook(tool, given, entry="sdk-cli", raw=None, attended="0", **event):
    if not COMMAND:
        return {"missing": "no efficiency-guard in hooks.json"}
    env = {**os.environ, "CLAUDE_PLUGIN_ROOT": ROOT, "CLAUDE_CODE_ENTRYPOINT": entry, "CLAUDE_CODE_SESSION_ATTENDED": attended}
    event = {"hook_event_name": "PreToolUse", "session_id": "s", "cwd": WORK, "tool_name": tool, "tool_input": given, **event}
    done = subprocess.run(["bash", "-c", COMMAND[0]], input=raw or json.dumps(event), text=True, capture_output=True, env=env)
    if done.returncode:
        return {"exit": done.returncode, "stderr": done.stderr}
    return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else {}


state()
MESSAGE = {"to": "a1", "message": "look again"}
for name, more in (("in the main session", {}), ("in auto mode", {"permission_mode": "auto"}), ("when the main session is a conductor agent", {"agent_type": "conductor-dev:conductor", "cwd": "/"})):
    answer = hook("SendMessage", MESSAGE, **more)
    check(answer.get("permissionDecision") == "deny" and all(word in answer["permissionDecisionReason"] for word in ("fresh agent", "foreground", "spec", "findings", "commit")),
          f"headless: a message to an agent is refused {name}, and the text says what to do", answer)
for name, more in (("an interactive session", {"entry": "cli"}), ("a person attends an SDK session", {"entry": "sdk-ts", "attended": "1"}),
                   ("a helper agent", {"agent_id": "a", "agent_type": "conductor-dev:conductor-builder"}), ("no workflow", {"cwd": "/"}),
                   ("the workflow of another session", {"state": {"run_mode": {"session_id": "other"}}}), ("a finished workflow", {"state": {"workflow_complete": True}})):
    state(**more.pop("state", {}))
    check(hook("SendMessage", MESSAGE, **more) == {}, f"a message is left alone: {name}")
state()
AGENT = {"subagent_type": "conductor-kernel:ciso", "prompt": "x", "run_in_background": True}
answer = hook("Agent", AGENT)
check(answer.get("updatedInput") == {**AGENT, "run_in_background": False} and "permissionDecision" not in answer,
      "headless: an agent runs in the foreground, and nothing else of the call or its permission changes", answer)
check(hook("Agent", {"prompt": "x"}).get("updatedInput") == {"prompt": "x", "run_in_background": False}, "headless: also without the parameter")
FOREGROUND = {**AGENT, "run_in_background": False}
os.mkdir(os.path.join(WORK, "src"))
check(hook("Task", AGENT, cwd=os.path.join(WORK, "src")).get("updatedInput") == FOREGROUND, "also Task, and in a directory below the workflow")
check(hook("Agent", AGENT, cwd="/", agent_type="conductor-dev:conductor", agent_id="a").get("updatedInput") == FOREGROUND, "a conductor agent, in any directory")
for name, answer in (("interactive session", hook("Agent", AGENT, entry="cli")), ("auto mode", hook("Agent", AGENT, permission_mode="auto")),
                     ("a person attends an SDK session", hook("Agent", AGENT, entry="sdk-ts", attended="1")),
                     ("already in the foreground", hook("Agent", FOREGROUND)), ("a fork", hook("Agent", {**AGENT, "subagent_type": "fork"})),
                     ("no workflow", hook("Agent", AGENT, cwd="/")), ("input that is not JSON", hook("Agent", AGENT, raw="not json"))):
    check(answer == {}, f"left alone: {name}", answer)


def refused(command, **more):
    answer = hook("Bash", {"command": command}, **more)
    return answer.get("permissionDecision") == "deny" and "nothing ran" in answer.get("permissionDecisionReason", "")


for command in ("sleep 60; cat x", "sleep 60", "sleep 5m && tail -n 5 out.log | grep -c done", "sleep 540; ls -la docs 2>/dev/null; git log --oneline | head -3",
                "cat x\nsleep 6\nsleep 6\ncat x", "/bin/sleep 30; ps aux 2>&1 | grep agent",
                "sleep 60; date -u +%T; sort -k 2 x | uniq -c; sed -n 1,5p x; git log --oneline",
                "sleep 10; uniq -f 1 input.txt", "sleep 10; uniq -c -s 2 -w 3 input.txt"):
    check(refused(command), f"main session: refused, it only sleeps and looks: {command!r}")
check(refused("sleep 60; cat x", entry="cli") and refused("sleep 60; cat x", permission_mode="auto"), "also in an interactive session and in auto mode")
for command in ("npm test", "sleep 2; cat server.log", "until [ -f done ]; do sleep 5; done", "while sleep 30; do cat x; done", "sleep 60; npm test", "sleep 20; curl -sf localhost:1/healthz",
                "sleep 60; echo ok > done", "sleep 60; sed -i s/a/b/ x", "sleep 10 && sort -o sorted.txt input.txt", "sleep 60; sort -uo out in", "sleep 60; sort --output=out in",
                "sleep 60; sort --outp out in", "sleep 60; uniq in out", "sleep 10; uniq - out.txt", "sleep 10; uniq -f 1 in out", "sleep 60; sed -n 'w out' in", "sleep 60; sed s/a/b/w x", "sleep 60; awk '{print > \"out\"}' in", "sleep 60; git diff --output=out",
                "sleep 60; git log -p --output out", "sleep 60; rg --pre ./run x", "sleep 60; date 010100002030", "sleep 60; date -s 12:00", "sleep 60; jobs -x ./run", "sleep 60; file -C -m magic",
                "sleep 60 & cat x", "sleep $(cat n); cat x", "echo 'sleep 60; cat x'", "sleep 60; cat 'open", "git commit -m 'sleep 60'"):
    check(hook("Bash", {"command": command}) == {}, f"left alone: {command!r}")
check(hook("Bash", {"command": "sleep 60; cat x"}, agent_id="a", agent_type="conductor-dev:conductor-builder") == {}, "left alone: an agent that waits for its own command")
check(hook("Bash", {"command": "sleep 60; cat x", "run_in_background": True}) == {}, "left alone: a command in the background")
check(hook("Bash", {"command": "sleep 60; cat x"}, cwd="/") == {}, "left alone: a session without a workflow")

for name, fields in (("finished workflow", {"workflow_status": "completed"}), ("finished workflow, older field", {"workflow_status": None, "status": "completed"}),
                     ("another session's workflow", {"run_mode": {"session_id": "other"}})):
    state(**fields)
    check(hook("Agent", AGENT) == {}, f"left alone: {name}")
with open(os.path.join(WORK, "conductor-state.json"), "w", encoding="utf-8") as fh:
    fh.write("[broken")
check(hook("Agent", AGENT) == {}, "left alone: a broken state file")
os.rename(os.path.join(WORK, "conductor-state.json"), os.path.join(WORK, "workflow-state.json"))
with open(os.path.join(WORK, "workflow-state.json"), "w", encoding="utf-8") as fh:
    fh.write('{"workflow_status": "in_progress"}')
check(hook("Agent", AGENT).get("updatedInput") == FOREGROUND, "a workflow-state.json counts too")

agents = glob.glob(os.path.join(ROOT, "agents", "*.md"))
missing = [os.path.basename(p) for p in agents if not re.search(r"(?m)\A---\n(?:(?!---\n).*\n)*?autoCompactWindow: 150000\n", open(p, encoding="utf-8").read())]
check(agents and not missing, "every agent sets autoCompactWindow: 150000", missing)
with open(os.path.join(ROOT, "lib", "dispatcher-core.md"), encoding="utf-8") as fh:
    core = fh.read()
check("### 2.10 Waiting for Agents (No Polling)" in core and "Never wait with `sleep`" in core and "claude --autocompact 150k" in core, "the canonical block has both rules")

check("take the result from its exit code, never from its output" in core and "kill -0" not in core, "the result of a long command is its exit code")
check("with a Bash `timeout` of 600000: `curl -sf --max-time 5 --retry 60" in core, "the documented wait for a service cannot hang on a silent one")
texts = ""
for path in ("CHANGELOG.md", "docs/EFFICIENCY.md", "skills/workflow-reference/SKILL.md", "skills/workflow-reference/references/phase-workflows.md"):
    with open(os.path.join(ROOT, path), encoding="utf-8") as fh:
        texts += fh.read()
check("performance(sized)" not in texts and "short concurrency" not in texts and "- `conductor-performance` agent: Load tests" in texts,
      "the performance phase is the full one: no text names a check that conductor-dev does not ship")
check("Every figure includes the full performance phase" in texts, "the savings are stated with the full performance phase")
check("polling is only discouraged" not in texts and "refused, in headless and in interactive sessions" in texts, "EFFICIENCY.md says that a polling shell command is refused in an interactive session too")
check("Agent SDK sessions that a person attends" in texts, "EFFICIENCY.md names attended SDK sessions, which the hook leaves alone")

# Every place that limits what a dispatch passes on: L1, L2 and the fresh context list; the rows MONITOR, APPROACHING, CRITICAL.
for path in ("SKILL.md", "references/budget-thresholds.md"):
    with open(os.path.join(ROOT, "skills", "context-management", path), encoding="utf-8") as fh:
        text = fh.read()
    lines = [l for l in text.splitlines() if re.match(r"Lean spawn\. Include|3\. Spawn subagent|- INCLUDE: single spec|\| (?:MONITOR|APPROACHING|CRITICAL) \|", l)]
    check(len(lines) == 3 and all("and the paths of everything the task or review needs" in l for l in lines) and "+ current spec" not in text and not re.search(r"Include ONLY|(?:spec|summary) only|previous attempts", text),
          f"at every context level a dispatch keeps the inputs of its task or review: {path}")

print(f"\n{sum(results)} passed, {len(results) - sum(results)} failed")
sys.exit(0 if all(results) else 1)
