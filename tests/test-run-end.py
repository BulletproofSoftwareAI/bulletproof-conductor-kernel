#!/usr/bin/env python3
"""tests/test-run-end.py: an unfinished headless run that gives no reason is recorded as an abnormal end, run as hooks.json runs it."""

import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
failed = 0


def check(ok, name, detail=""):
    global failed
    failed += not ok
    print(("ok   " if ok else "FAIL ") + name + (f"\n     {detail}" if detail and not ok else ""))


with open(os.path.join(ROOT, "hooks", "hooks.json"), encoding="utf-8") as fh:
    HOOKS = json.load(fh)["hooks"]
COMMANDS = {event: [h["command"] for g in HOOKS.get(event, []) for h in g["hooks"] if "run-end.py" in h["command"]] for event in ("Stop", "SessionEnd")}
check(all(len(c) == 1 for c in COMMANDS.values()), "hooks.json starts the script once for Stop and once for SessionEnd", COMMANDS)
tmp = tempfile.TemporaryDirectory()
STATE = os.path.join(tmp.name, "conductor-state.json")


def write(run_mode=None, **fields):
    value = {"current_phase": {"number": 3}, "note": "é", "run_mode": {"mode": "unattended", "source": "x", "session_id": "s", **(run_mode or {})}, **fields}
    with open(STATE, "w", encoding="utf-8") as fh:
        json.dump(value, fh)
    return value


def read():
    with open(STATE, encoding="utf-8") as fh:
        return json.load(fh)


def hook(name="Stop", again=False, entry="sdk-cli", attended="0", raw=None, **event):
    env = {**os.environ, "CLAUDE_PLUGIN_ROOT": ROOT, "CLAUDE_CODE_ENTRYPOINT": entry, "CLAUDE_CODE_SESSION_ATTENDED": attended}
    event = {"hook_event_name": name, "session_id": "s", "cwd": tmp.name, **({"stop_hook_active": again} if name == "Stop" else {"reason": "other"}), **event}
    done = subprocess.run(["bash", "-c", (COMMANDS[name] or ["exit 9"])[0]], input=raw or json.dumps(event), text=True, capture_output=True, env=env)
    return done.returncode, json.loads(done.stdout) if done.stdout.strip() else {}, done.stderr


before = write()
rc, said, _ = hook()
check(rc == 0 and said.get("decision") == "block" and "phase 3" in said["reason"] and "run_mode.stopped" in said["reason"] and read() == before,
      "the first stop of an unfinished run: asked once to go on or to say why not; nothing recorded yet", said)
rc, said, _ = hook(again=True)
end = read()["run_mode"].get("abnormal_end", {})
check(rc == 0 and "decision" not in said and "WORKFLOW INCOMPLETE" in said.get("systemMessage", "")
      and (end.get("session_id"), end.get("phase")) == ("s", "3") and "no reason was recorded" in end.get("reason", ""),
      "the second stop goes through and is recorded as an abnormal end", (said, end))
rest = read()
del rest["run_mode"]["abnormal_end"]
check(rest == before, "nothing else in the state file changes", rest)
check("decision" not in hook()[1], "a session that has the record is not asked again: it can always end")
write()
rc, said, _ = hook("SessionEnd")
check(rc == 0 and read()["run_mode"].get("abnormal_end", {}).get("phase") == "3", "a session that ends without a stop (an error, a kill) is recorded at SessionEnd", said)
write({"abnormal_end": {"session_id": "earlier"}})
check(hook()[1].get("decision") == "block", "the record of an earlier session does not count for this one")
write({"session_id": None})
check(hook()[1].get("decision") == "block", "a workflow without a session id counts too")

for name, fields, call in (
        ("a recorded stop", dict(run_mode={"stopped": {"ask_point": "x", "reason": "y"}}), {}),
        ("workflow_complete", dict(workflow_complete=True), {}), ("status completed", dict(workflow_status="completed"), {}),
        ("the last step of phase 7 completed", dict(current_phase={"number": 7}, current_step={"status": "completed"}), {}),
        ("an interactive run", dict(run_mode={"mode": "interactive"}), {}), ("an interactive session", {}, dict(entry="cli")),
        ("a person attends an SDK session", {}, dict(entry="sdk-ts", attended="1")), ("the workflow of another session", {}, dict(session_id="other")),
        ("a helper agent", {}, dict(agent_id="a")), ("no workflow", {}, dict(cwd="/"))):
    for event, again in (("Stop", False), ("Stop", True), ("SessionEnd", False)):
        before = write(**fields)
        answer = hook(event, again, **call)
        check(answer == (0, {}, "") and read() == before, f"left alone: {name} ({event}{', again' if again else ''})", answer)
for name, raw in (("input that is not JSON", "not json"), ("a broken state file", None)):
    with open(STATE, "w", encoding="utf-8") as fh:
        fh.write("{")
    rc, said, err = hook(raw=raw)
    check(rc == 0 and said == {} and "was not checked" in err, f"{name}: the session ends, and stderr says it was not checked", (rc, said, err))
if os.getuid():
    write()
    os.chmod(tmp.name, 0o500)
    rc, said, err = hook(again=True)
    os.chmod(tmp.name, 0o700)
    check(rc == 0 and said == {} and "was not checked" in err, "a folder that cannot be written: the session still ends", (rc, said, err))
check(os.listdir(tmp.name) == ["conductor-state.json"], "no temporary file is left", os.listdir(tmp.name))
tmp.cleanup()
print(f"{failed} failed")
sys.exit(1 if failed else 0)
