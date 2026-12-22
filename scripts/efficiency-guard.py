#!/usr/bin/env python3
"""efficiency-guard.py: PreToolUse hook that saves tokens in a conductor workflow (docs/EFFICIENCY.md).

  Agent, Task  In a headless session (claude -p, the Agent SDK) a dispatch is changed to a foreground
               one, so the call returns when the agent is done and there is nothing to poll.
  Bash         Denies the two forms of sleep-and-look that recorded runs used: `sleep N; look` with N
               over 30, and a loop with sleeps of 3 s or more around a file, grep or git test.

It saves tokens. It is not a security boundary, it does not parse the shell, and other forms get
through. A command that does anything besides waiting and looking, probes a service, or is unclear is
allowed. Always exits 0; on an internal error it allows the call and says so on stderr.
"""

import json
import os
import re
import sys

MAX_SLEEP = 30
FINISHED = {"completed", "complete", "released", "failed", "cancelled", "stopped"}
SLEEP_FIRST = re.compile(r"\s*(?:cd\s+\S+\s*(?:&&|;)\s*)?sleep\s+(\d+)\s*(?:;|&&|\n)(.*)", re.S)
LOOP = re.compile(r"\b(?:while|until|for)\b(?:(?!\bdone\b).)*?[;\n]\s*do\b(?:(?!\bdone\b).)*?\bsleep\s+(?:[3-9]|\d\d).*?\bdone\b", re.S)
SERVICE = re.compile(r"curl|wget|\bnc\b|docker|/dev/tcp|pg_isready|https?:|\s-S\s")
LOOKS = re.compile(r"\s*(?:(?:do|then|if|while|until|!)\s+)*(?:for\s+\w+\s+in\b|done\b|fi\b|\[|test\b|grep\b|cat\b|tail\b|head\b|ls\b|wc\b|stat\b|pgrep\b|"
                   r"echo\b|date\b|sleep\b|break\b|true\b|cd\b|cut\b|tr\b|sed\s+-n\b|jq\b|git\s+(?:log|status|rev-parse|diff|show)\b|\d*$)")


def only_waits(text):
    return all(LOOKS.match(part) for part in re.split(r"&&|\|\||[;|\n]", re.sub(r"\d?>&\d|\d?>\s*/dev/null", "", text)))


def polls(command):
    if SERVICE.search(command):
        return False
    command = re.sub(r"'[^']*'|\"[^\"$]*\"", "Q", command)
    first = SLEEP_FIRST.match(command)
    if first and int(first.group(1)) > MAX_SLEEP and only_waits(first.group(2)):
        return True
    return any(only_waits(loop) for loop in LOOP.findall(command))


def in_workflow(event):
    """A conductor agent, or a session whose directory has its own unfinished workflow."""
    if re.match(r"conductor-(?:dev|kernel):", str(event.get("agent_type") or "")):
        return True
    here = os.path.abspath(event.get("cwd") or ".")
    while True:
        for name in ("conductor-state.json", "workflow-state.json"):
            path = os.path.join(here, name)
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    state = json.load(fh)
                run_mode = state.get("run_mode")
                owner = run_mode.get("session_id") if isinstance(run_mode, dict) else None
                return (state.get("workflow_complete") is not True
                        and str(state.get("workflow_status") or "").lower() not in FINISHED
                        and (not owner or owner == event.get("session_id")))
        if os.path.dirname(here) == here:
            return False
        here = os.path.dirname(here)


def decide(event, env):
    tool, given = event.get("tool_name"), event.get("tool_input") or {}
    headless = env.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-")
    if tool in ("Agent", "Task"):
        # In auto mode a call whose input a hook changed can be refused, so it is left alone there.
        if (not headless or event.get("permission_mode") == "auto" or given.get("run_in_background") is False
                or given.get("subagent_type") == "fork" or not in_workflow(event)):
            return None
        return {"updatedInput": {**given, "run_in_background": False}}
    if tool != "Bash" or given.get("run_in_background") or not polls(str(given.get("command") or "")) or not in_workflow(event):
        return None
    if event.get("agent_id") or headless:
        advice = ("Run the agent or the command in the foreground: the call returns when it is done and costs no turn in "
                  "between. Bash takes a `timeout` up to 600000 ms.")
    else:
        advice = "End your turn: the completion notification of a background agent or command wakes you."
    return {"permissionDecision": "deny", "permissionDecisionReason": "NO POLLING: every look re-sends the whole conversation. "
            f"{advice} Waiting for a service is fine: `for i in $(seq 1 60); do curl -sf URL && break; sleep 1; done`."}


def main():
    try:
        decision = decide(json.load(sys.stdin), os.environ)
    except Exception as exc:
        print(f"efficiency-guard: not checked: {type(exc).__name__}: {exc}", file=sys.stderr)
        return
    if decision:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **decision}}))


if __name__ == "__main__":
    main()
