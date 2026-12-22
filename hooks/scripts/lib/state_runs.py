#!/usr/bin/env python3
"""state_runs.py: whether a folder's two state files both name a run. Then no gate and no phase change passes there.

A project has one state file, conductor-state.json or workflow-state.json. The last phase, the recorded runs and the
design records are kept once per folder, so with two runs nothing shows whose they are. scripts/record-run.py imports
this file and hooks/scripts/post-state-write.sh runs it; conductor-dev ships the same file. What names a run is defined
as in conductor-dev's release gate (scripts/rc-gate.py), so that both refuse the same folders.

Usage: state_runs.py <folder>   exit 0: at most one run; 3: two, the reason on stdout; anything else: not checked.
"""
import json
import os
import sys

STATE_FILES = ("conductor-state.json", "workflow-state.json")
RUN_KEYS = ("workflow_id", "initiated_at", "session_started_at", "current_phase", "tier", "review_budget")
MARKER = os.path.join(".conductor-cache", "two_runs")


def runs(folder, written=None):
    """(name, state) of each state file that names a run; the state is None when the file cannot be read, for it may
    name one. `written` is (name, text): that file as a write is about to leave it."""
    found = []
    for name in STATE_FILES:
        path = os.path.join(str(folder), name)
        try:
            if written and written[0] == name:
                text = written[1]
            elif os.path.lexists(path):
                with open(path, encoding="utf-8") as fh:
                    text = fh.read()
            else:
                continue
            state = json.loads(text[1:] if text.startswith("\ufeff") else text)
        except (OSError, ValueError, RecursionError):
            found.append((name, None))
            continue
        if isinstance(state, dict):
            if any(state.get(key) not in (None, "") for key in RUN_KEYS):
                found.append((name, state))
        elif name == STATE_FILES[0]:  # a workflow-state.json that is no object is another tool's file
            found.append((name, None))
    return found


def two_runs(folder, written=None):
    """Why nothing passes in this folder, and the ways out; "" when it has at most one run."""
    found = runs(folder, written)
    if len(found) < 2:
        return ""
    said = []
    for name, state in found:
        ids = [state[key] for key in RUN_KEYS[:3] if isinstance(state.get(key), str) and state[key]] if state else []
        said.append(f"{name} cannot be read and may name a run" if state is None else
                    f"{name} names the run {json.dumps(ids[0][:80])}" if ids else f"{name} names a run without an id")
    return (f"{' and '.join(said)}, so nothing shows whose phase and records count, and no gate and no phase change "
            "passes. Move the state file of the finished run out of the project and commit that; if both are finished, "
            "keep the one of the run this release comes from; if it is one run, remove one of them; if both go on, "
            "finish one of them in a folder of its own, for example a git worktree; if one is another tool's, which "
            f"counts as a run when it has one of {', '.join(RUN_KEYS)}, use that tool in a folder of its own")


def mark(folder):
    """Remember that two runs were on disk here: the last phase on record may be the other run's."""
    if all(os.path.lexists(os.path.join(str(folder), name)) for name in STATE_FILES):
        path = os.path.join(str(folder), MARKER)
        os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
        if not os.path.lexists(path):
            with open(path, "x", encoding="utf-8"):
                pass


if __name__ == "__main__":
    REASON = two_runs(sys.argv[1])
    if REASON:
        print(REASON)
        try:
            mark(sys.argv[1])
        except OSError as exc:
            print(f"(the folder could not be marked: {exc.strerror or type(exc).__name__})", file=sys.stderr)
    sys.exit(3 if REASON else 0)
