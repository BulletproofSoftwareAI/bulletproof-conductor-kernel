#!/usr/bin/env python3
"""run-end.py: Stop and SessionEnd hook: a headless run that ends unfinished and unexplained must not look like a success.

It acts only in a headless session (as efficiency-guard.py) whose own unattended workflow is not finished and has no
`run_mode.stopped`. The first time Claude wants to stop it asks once to go on, or to record why not and to say so in the final
message. When the session ends like that all the same, it writes `run_mode.abnormal_end` {at, session_id, phase, reason} into the
state file. It never asks twice in a row and never holds up the end: always exits 0, also on an internal error, which it
reports on stderr. The record goes again at the next stop after the run went on, was explained or was finished.
"""

import json
import os
import sys
import tempfile
from datetime import datetime, timezone

FINISHED = {"completed", "complete", "released", "failed", "cancelled", "stopped"}  # as efficiency-guard.py
REASON = "the session ended before the workflow was finished, and no reason was recorded in run_mode.stopped"
ASK = ("WORKFLOW INCOMPLETE: this unattended run is in phase {phase}, is not finished, and run_mode.stopped is empty. Go on with the next step now. If "
       "every phase of its tier is done, set workflow_status to completed instead. If you cannot go on, set run_mode.stopped to {{ask_point, reason, at}} in the state file, and start your final message with WORKFLOW INCOMPLETE, the phase "
       "and the reason. Never present the run as done.")


def part(state, name):
    value = state.get(name)
    return value if isinstance(value, dict) else {}


def own_state(event):
    """(path, state) of the nearest workflow at or above the working directory, or (None, {})."""
    here = os.path.abspath(event.get("cwd") or ".")
    while True:
        for name in ("conductor-state.json", "workflow-state.json"):
            path = os.path.join(here, name)
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    state = json.load(fh)
                return os.path.realpath(path), state if isinstance(state, dict) else {}
        if os.path.dirname(here) == here:
            return None, {}
        here = os.path.dirname(here)


def phase_of(state):
    phase = state.get("current_phase")
    return str((phase.get("number") if isinstance(phase, dict) else phase) or "unknown")


def unexplained(state):
    run_mode = part(state, "run_mode")
    return (run_mode.get("mode") == "unattended"
            and not run_mode.get("stopped") and state.get("workflow_complete") is not True
            and str(state.get("workflow_status") or state.get("status") or "").lower() not in FINISHED
            and not (phase_of(state) == "7" and part(state, "current_step").get("status") == "completed"))


def save(path, state):
    fd, temporary = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".run-end.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(state, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.chmod(temporary, os.stat(path).st_mode & 0o777)
        os.replace(temporary, path)
    except BaseException:
        os.unlink(temporary)
        raise


def handle(event, env):
    """The hook's output, or None."""
    if event.get("agent_id"):
        return None
    path, state = own_state(event)
    if not path or part(state, "run_mode").get("session_id") not in (None, event.get("session_id")):
        return None
    headless = env.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-") and env.get("CLAUDE_CODE_SESSION_ATTENDED") != "1"
    unfinished = headless and unexplained(state)
    recorded = part(part(state, "run_mode"), "abnormal_end").get("session_id") == event.get("session_id")
    if "abnormal_end" in part(state, "run_mode") and not (unfinished and recorded):
        del state["run_mode"]["abnormal_end"]
        save(path, state)
    if not unfinished:
        return None
    phase = phase_of(state)
    if event.get("hook_event_name") == "Stop" and not event.get("stop_hook_active") and not recorded:
        return {"decision": "block", "reason": ASK.format(phase=phase)}
    state["run_mode"]["abnormal_end"] = {"at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "session_id": event.get("session_id"),
                                         "phase": phase, "reason": REASON}
    save(path, state)
    return {"systemMessage": f"WORKFLOW INCOMPLETE: recorded as an abnormal end in phase {phase} (run_mode.abnormal_end)."}


def main():
    try:
        answer = handle(json.load(sys.stdin), os.environ)
    except Exception as exc:
        print(f"run-end: the end of this run was not checked: {type(exc).__name__}: {exc}", file=sys.stderr)
        return
    if answer:
        print(json.dumps(answer))


if __name__ == "__main__":
    main()
