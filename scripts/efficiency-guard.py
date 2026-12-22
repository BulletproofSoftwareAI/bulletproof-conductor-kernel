#!/usr/bin/env python3
"""efficiency-guard.py: PreToolUse hook that saves tokens in a conductor workflow (docs/EFFICIENCY.md).

In a headless session (claude -p, the Agent SDK without a person attending) it changes every agent dispatch to a foreground one,
so the call returns when the agent is done and there is nothing to poll. It never denies a call, it
changes nothing but `run_in_background`, and it is not a security control. Always exits 0; on an
internal error it leaves the call as it is and says so on stderr.
"""

import json
import os
import re
import sys

FINISHED = {"completed", "complete", "released", "failed", "cancelled", "stopped"}


def goes_on(path, event):
    """The state file's workflow is unfinished and not another session's."""
    with open(path, encoding="utf-8") as fh:
        state = json.load(fh)
    run_mode = state.get("run_mode")
    owner = run_mode.get("session_id") if isinstance(run_mode, dict) else None
    return (state.get("workflow_complete") is not True
            and str(state.get("workflow_status") or state.get("status") or "").lower() not in FINISHED
            and (not owner or owner == event.get("session_id")))


def in_workflow(event):
    """A conductor agent, or a session whose directory has its own unfinished workflow."""
    if re.match(r"conductor-(?:dev|kernel):", str(event.get("agent_type") or "")):
        return True
    here = os.path.abspath(event.get("cwd") or ".")
    while True:
        paths = [os.path.join(here, name) for name in ("conductor-state.json", "workflow-state.json")]
        paths = [path for path in paths if os.path.isfile(path)]
        if paths:  # a finished workflow does not hide one that goes on
            return any(goes_on(path, event) for path in paths)
        if os.path.dirname(here) == here:
            return False
        here = os.path.dirname(here)


def decide(event, env):
    given = event.get("tool_input") or {}
    # In auto mode a call whose input a hook changed can be refused, so it is left alone there. A fork
    # always runs in the background.
    if (event.get("tool_name") not in ("Agent", "Task") or not env.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-")
            or env.get("CLAUDE_CODE_SESSION_ATTENDED") == "1" or event.get("permission_mode") == "auto" or given.get("run_in_background") is False
            or given.get("subagent_type") == "fork" or not in_workflow(event)):
        return None
    return {"updatedInput": {**given, "run_in_background": False}}


def main():
    try:
        decision = decide(json.load(sys.stdin), os.environ)
    except Exception as exc:
        print(f"efficiency-guard: call left as it is: {type(exc).__name__}: {exc}", file=sys.stderr)
        return
    if decision:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **decision}}))


if __name__ == "__main__":
    main()
