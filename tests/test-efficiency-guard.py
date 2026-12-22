#!/usr/bin/env python3
"""test-efficiency-guard.py: no polling (MC-1) and the context cap (MC-2).

Runs the hook the way Claude Code does (hooks/hooks.json -> launcher -> script, JSON on stdin)
against synthetic workflows, and checks that every agent carries the cap. On the released
0.2.16 the hook and the cap do not exist, so every deny, rewrite and frontmatter case fails.

KERNEL_ROOT=<dir> runs the suite against another checkout (the negative control).
Usage: python3 tests/test-efficiency-guard.py      Exit 0 = all pass.
"""

import glob
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.environ.get("KERNEL_ROOT") or os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
PASS = FAIL = 0


def check(cond, msg, detail=""):
    global PASS, FAIL
    PASS, FAIL = PASS + bool(cond), FAIL + (not cond)
    print(f"{'ok  ' if cond else 'FAIL'} {msg}" + (f"\n     {str(detail)[:300]}" if detail and not cond else ""))


with open(os.path.join(ROOT, "hooks", "hooks.json"), encoding="utf-8") as fh:
    PRE = json.load(fh)["hooks"].get("PreToolUse", [])


def run_hook(event, env=None):
    """The merged decision of every PreToolUse hook that matches the tool and mentions the guard."""
    full = {k: v for k, v in os.environ.items() if not k.startswith(("CLAUDE_CODE", "CONDUCTOR"))}
    full.update({"CLAUDE_PLUGIN_ROOT": ROOT, **(env or {})})
    for group in PRE:
        if not re.fullmatch(group.get("matcher", ".*"), event["tool_name"]):
            continue
        for hook in group["hooks"]:
            if "efficiency-guard" not in hook["command"]:
                continue
            done = subprocess.run(["bash", "-c", hook["command"]], input=json.dumps(event), text=True,
                                  capture_output=True, env=full, timeout=30)
            if done.returncode != 0 or done.stderr:
                return {"error": done.returncode, "stderr": done.stderr}
            return json.loads(done.stdout)["hookSpecificOutput"] if done.stdout.strip() else {}
    return {"missing": True}


tmp = tempfile.TemporaryDirectory()
WORK = os.path.join(tmp.name, "project")
PLAIN = os.path.join(tmp.name, "plain")
os.makedirs(WORK)
os.makedirs(PLAIN)
SESSION = "11111111-2222-3333-4444-555555555555"
TRANSCRIPT = os.path.join(tmp.name, f"{SESSION}.jsonl")
SUBAGENTS = os.path.join(tmp.name, SESSION, "subagents")
os.makedirs(SUBAGENTS)
HEADLESS = {"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}
TERMINAL = {"CLAUDE_CODE_ENTRYPOINT": "cli"}


def state(**extra):
    with open(os.path.join(WORK, "conductor-state.json"), "w", encoding="utf-8") as fh:
        json.dump({"workflow_status": "in_progress", "run_mode": {"session_id": SESSION}, **extra}, fh)


def usage(path, tokens, compacted=False):
    rows = [{"type": "assistant", "message": {"model": "m", "usage": {
        "input_tokens": 1, "cache_read_input_tokens": tokens - 2, "cache_creation_input_tokens": 1, "output_tokens": 9}}}]
    if compacted:
        rows.append({"type": "system", "subtype": "compact_boundary"})
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("\n".join(json.dumps(r) for r in rows) + "\n")


def event(tool, given, agent=None, cwd=WORK, session=SESSION, **extra):
    e = {"hook_event_name": "PreToolUse", "tool_name": tool, "tool_input": given, "cwd": cwd,
         "session_id": session, "transcript_path": TRANSCRIPT, "permission_mode": "bypassPermissions", **extra}
    if agent:
        e.update(agent_id="a1", agent_type=agent)
    return e


def bash(command, **kw):
    return event("Bash", {"command": command}, **kw)


def denied(result, word=""):
    return result.get("permissionDecision") == "deny" and word in result.get("permissionDecisionReason", "")


state()
usage(TRANSCRIPT, 50_000)

# 1. Polling, as recorded in the measured run --------------------------------------------------
POLLS = {
    "fixed sleep, then look": "sleep 150; ls -la docs/security/ 2>/dev/null",
    "loop that watches a file": "for i in $(seq 1 22); do [ -s docs/threat-model.md ] && break; sleep 5; done; ls -la docs",
    "work first, then a watching loop": "cd /w; python3 rec.py x >/dev/null; for i in $(seq 1 23); do [ -s a.md ] && break; sleep 5; done",
    "sleep and read a task output": "sleep 5; cat /tmp/claude-1/-work/x/tasks/bfm55o8nh.output",
    "loop over an agent transcript": "for i in $(seq 1 23); do grep -q end_turn <(tail -c 3000 /tmp/x/tasks/a00d.output) && "
                                     "[ $(( $(date +%s) - $(stat -c %Y f) )) -gt 20 ] && break; sleep 5; done",
    "unbounded until loop on a file": "until [ -f done.txt ]; do sleep 2; done",
    "while loop on a process": "while pgrep -f load.py >/dev/null; do sleep 10; done; cat out.txt",
    "start a job, then sleep": "nohup python3 t3.py > t3.out 2>&1 &\nsleep 100; cat t3.out",
    "minutes": "sleep 2m && git status --short",
    "duration in a variable": "T=90; sleep $T; ls",
    "brace range": "for i in {1..40}; do test -f x && break; sleep 1; done",
    "C-style loop": "for ((i=0; i<30; i++)); do [ -f x ] && break; sleep 5; done",
    "nested shell": "bash -c 'sleep 90; ls docs'",
    "loop that watches for a commit": 'for i in $(seq 1 23); do [ "$(git log -1 --format=%h)" != "26b9204" ] && break; sleep 5; done; git log --oneline | head -3',
    "done inside a file name": "for i in $(seq 1 60); do [ -f done.txt ] && break; sleep 5; done",
    "done as an argument": "while true; do grep -q done out.log && break; sleep 5; done",
    "background sleep and wait": "sleep 120 & wait; ls docs",
    "background group and wait": "(sleep 120; ls docs) & wait",
    "sleep as a condition": "if sleep 120; then ls; fi",
    "negated sleep": "! sleep 120",
    "sleep after an assignment": "FOO=1 sleep 120",
    "sleep after a redirect": "sleep >/dev/null 120",
    "arithmetic duration": "sleep $((120))",
    "git with a directory": "for i in $(seq 1 30); do git -C /app status; sleep 5; done",
    "brace range with a step": "for i in {1..60..1}; do [ -f x ] && break; sleep 5; done",
    "loop in inline python": "python3 -c 'import time; [time.sleep(5) for _ in range(30)]'",
    "here-document mark in a string": 'echo "<<EOF"\nsleep 150; ls',
    "shift in inline python": 'python3 -c "x = 1 << n"\nsleep 150; ls',
    "apostrophes in comments around a sleep": "# it's\nsleep 150\n# don't",
    "loop with its output redirected": "while [ ! -f x ]; do sleep 5; done 2>&1",
    "follow, then more": "tail -f out.log; ls",
    "follow into a pipe": "tail -f out.log | head -20",
    "long form of follow": "tail --follow out.log",
    "follow a task output under timeout": "timeout 25 tail -f /tmp/x/tasks/abc.output",
    "a shell under timeout that reads a task output": "timeout 20 bash -c 'sleep 10; cat /tmp/x/tasks/abc.output'",
    "nested subshells": "((sleep 120); ls)",
    "sleep after a file redirect": "sleep >/tmp/out 120",
    "range with a start": "python3 -c 'import time; [time.sleep(5) for _ in range(1, 30)]'",
    "sleep infinity": "sleep infinity",
    "gsleep": "gsleep 120; ls",
    "sleep in eval": "eval 'sleep 120'; ls",
    "wait for a saved pid": "sleep 120 & P=$!; wait $P; ls",
    "quoted duration": 'sleep "90"; ls',
    "counter loop": "i=0; while [ ! -f docs/r.md ] && [ $i -lt 1000 ]; do sleep 5; i=$((i+1)); done",
    "a network tool that is only a word": "for i in $(seq 1 60); do ls docker; [ -f x ] && break; sleep 5; done",
    "sleep under timeout": "timeout 120 sleep 100; ls",
    "following a task output": "timeout 300 tail -f /tmp/x/tasks/abc.output",
    "imported sleep": "python3 -c 'from time import sleep; sleep(100)'",
    "inline python": "python3 -c 'import time; time.sleep(100)'; ls docs",
}
for name, command in POLLS.items():
    result = run_hook(bash(command), HEADLESS)
    check(denied(result, "NO POLLING"), f"denied in the orchestrator: {name}", result)
result = run_hook(bash("sleep 100; cat /tmp/perf/t3.out", agent="conductor-dev:conductor-performance"), HEADLESS)
check(denied(result, "foreground"), "denied in a worker, with the worker's way to wait", result)
result = run_hook(bash("sleep 100; ls", agent="conductor-kernel:ciso", cwd=PLAIN), HEADLESS)
check(denied(result), "denied in a conductor agent before any state file exists", result)
result = run_hook(bash("sleep 100; ls"), TERMINAL)
check(denied(result, "End your turn"), "a terminal session is told to end the turn", result)
result = run_hook(bash("sleep 100; ls"), HEADLESS)
check(denied(result, "run_in_background: false"), "a headless session is told to use the foreground", result)

# 2. Legitimate waits --------------------------------------------------------------------------
FINE = {
    "server start, fixed": "./start.sh & sleep 2; curl -s localhost:8080/healthz",
    "server start, probed": "for i in $(seq 1 60); do curl -sf http://127.0.0.1:8080/healthz && break; sleep 1; done",
    "unbounded network probe": "until curl -sf http://127.0.0.1:8080/healthz; do sleep 1; done",
    "database probe": "until pg_isready -h localhost; do sleep 1; done; psql -c 'select 1'",
    "scan status over HTTP": "while true; do S=$(bash codehardener-curl.sh /api/v1/scans/1 | jq -r .status); [ \"$S\" = completed ] && break; sleep 10; done",
    "loop that does work": "for i in $(seq 1 20); do python3 -m pytest -q tests/test_flaky.py || break; sleep 2; done",
    "sleep in a program being written": "cat > load.py <<'EOF'\nimport time\ntime.sleep(100)\nEOF\npython3 load.py",
    "sleep in a shell script being written": "cat > w.sh <<'EOF'\nsleep 100\nEOF\nchmod +x w.sh",
    "sleep in a quoted search": "grep -rn 'sleep 100' scripts/",
    "watchdog": "(sleep 60; kill $PID) & ./run-tests.sh",
    "wait for a child": "python3 load.py > out.txt 2>&1 & wait $!; cat out.txt",
    "short file wait": "for i in 1 2 3 4 5; do [ -f port.txt ] && break; sleep 1; done; cat port.txt",
    "stop and check": "kill -TERM 4242; sleep 1; pgrep -f app",
    "no sleep": "git status --short",
    "follow in the background": "tail -f server.log & ./run-tests.sh; kill $!",
    "program as condition": "until make test; do sleep 2; done",
    "scan status through a wrapper": 'while [ "$(bash "$CH" GET "/api/v1/scans/$SCAN_ID" | jq -r .data.status)" != completed ]; do sleep 10; done',
    "database client": "until mysql -e 'select 1'; do sleep 1; done",
    "probe in a script": "until ./scripts/healthcheck.sh; do sleep 1; done",
    "probe in inline python": "until python3 -c 'import socket; socket.create_connection((\"127.0.0.1\", 1))'; do sleep 1; done",
    "probe with apostrophes in comments": "for i in $(seq 1 60); do\n  # check server's health\n  curl -sf http://127.0.0.1:8080/healthz && break\n  # don't spin\n  sleep 1\ndone",
    "sleep in a quoted commit message": 'git commit -m "wait: sleep 90; it is \\"fine\\""',
    "nested quotes in a probe": 'until [ "$(curl -s -H "A: b" http://127.0.0.1:8080/)" = ok ]; do sleep 1; done',
    "probe in a quoted substitution": "until [ \"$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8080/healthz)\" = 200 ]; do sleep 1; done",
    "container health": "until [ \"$(docker ps -q -f health=healthy)\" ]; do sleep 2; done",
    "unix socket": "until test -S /tmp/app.sock; do sleep 1; done",
    "port in use": "until lsof -i :8080; do sleep 1; done",
    "watchdog in braces": "{ sleep 60; kill $P; } & ./run-tests.sh",
    "sampler in the background": "while true; do ps -o rss -p $P; sleep 1; done > mem.log & ./load.sh; kill $!",
    "wait bounded by timeout": "timeout 20 bash -c 'until grep -q ready s.log; do sleep 1; done'",
    "wait for a pid without looking": "tail --pid=4242 -f /dev/null",
}
for name, command in FINE.items():
    result = run_hook(bash(command), HEADLESS)
    run_hook(bash("make"), HEADLESS)  # work: starts the row count again
    check(result == {}, f"allowed: {name}", result)

row = [run_hook(bash("sleep 10; ls docs"), HEADLESS) for _ in range(4)]
check(row[:3] == [{}, {}, {}] and denied(row[3], "in a row"), "the fourth short wait-and-look in a row is denied", row)
check(run_hook(bash("sleep 10; ls docs", agent="conductor-dev:conductor-qa"), HEADLESS) == {},
      "the row is counted per agent")
run_hook(bash("make test"), HEADLESS)
check(run_hook(bash("sleep 10; ls docs"), HEADLESS) == {}, "work in between starts the count again")
run_hook(bash("make test"), HEADLESS)
row = [run_hook(bash(c), HEADLESS) for _ in range(4) for c in ("sleep 25", "tail -5 /tmp/x/tasks/abc.output")]
check(denied(row[6], "in a row"), "a look between two sleeps does not start the count again", row)
run_hook(bash("make test"), HEADLESS)
row = [run_hook(bash("sleep 30; python3 parse.py out"), HEADLESS) for _ in range(4)]
check(denied(row[3], "in a row"), "a long sleep counts as a wait even with a program after it", row)
run_hook(bash("make test"), HEADLESS)
row = [run_hook(e, HEADLESS) for _ in range(4) for e in (event("Edit", {"file_path": "a.py"}), bash("sleep 2; tail -5 dev.log"))]
check(row == [{}] * 8, "edit, wait for the reload, look: never a row of waits", row)
short = bash("until grep -q ready server.log; do sleep 1; done")
short["tool_input"]["timeout"] = 5000
check(run_hook(short, HEADLESS) == {}, "a wait that the Bash timeout ends after 5 s is a short wait")
target = os.path.join(tmp.name, "victim")
os.makedirs(target)
os.symlink(target, os.path.join(WORK, ".conductor-cache"))
run_hook(bash("sleep 10; ls docs"), HEADLESS)
check(os.listdir(target) == [], "nothing is written through a symlink in the project")
run_hook(bash("make test"), HEADLESS)

# 3. Only inside a workflow --------------------------------------------------------------------
POLL = "sleep 150; ls"
check(run_hook(bash(POLL, cwd=PLAIN), HEADLESS) == {}, "no workflow: untouched")
check(run_hook(bash(POLL, session="another"), HEADLESS) == {}, "another session in the same project: untouched")
for finished in ({"workflow_status": "completed"}, {"workflow_status": "stopped"}, {"workflow_complete": True}):
    state(**finished)
    check(run_hook(bash(POLL), HEADLESS) == {}, f"finished workflow {finished}: untouched")
state()
with open(os.path.join(PLAIN, "conductor-state.json"), "w", encoding="utf-8") as fh:
    fh.write("{broken")
check(run_hook(bash(POLL, cwd=PLAIN), HEADLESS) == {}, "unreadable state: allowed (fails open)")
os.unlink(os.path.join(PLAIN, "conductor-state.json"))

# 4. Headless dispatch -------------------------------------------------------------------------
AGENT = {"subagent_type": "conductor-kernel:ciso", "description": "d", "prompt": "p"}
for given in (AGENT, {**AGENT, "run_in_background": True}):
    result = run_hook(event("Agent", given), HEADLESS)
    check(result.get("updatedInput") == {**AGENT, "run_in_background": False} and "permissionDecision" not in result,
          f"headless: background dispatch becomes foreground, nothing else changes ({given.get('run_in_background')})", result)
check(run_hook(event("Agent", {**AGENT, "run_in_background": False}), HEADLESS) == {}, "headless: foreground is left alone")
result = run_hook(event("Agent", AGENT, permission_mode="auto"), HEADLESS)
check(denied(result, "run_in_background: false"), "headless, auto mode: denied with the instruction, input not changed", result)
check(run_hook(event("Agent", {**AGENT, "run_in_background": True}), TERMINAL) == {}, "terminal: background is left alone")
with open(os.path.join(SUBAGENTS, "agent-abc123.meta.json"), "w", encoding="utf-8") as fh:
    json.dump({"agentType": "conductor-kernel:ciso", "finished": True}, fh)
with open(os.path.join(SUBAGENTS, "agent-running1.meta.json"), "w", encoding="utf-8") as fh:
    json.dump({"agentType": "conductor-kernel:ciso", "finished": False}, fh)
with open(os.path.join(SUBAGENTS, "agent-running2.meta.json"), "w", encoding="utf-8") as fh:
    json.dump({"agentType": "conductor-kernel:ciso"}, fh)
check(run_hook(event("SendMessage", {"to": "running2", "message": "note"}), HEADLESS) == {}, "nor one whose end is not recorded")
check(run_hook(event("SendMessage", {"to": "running1", "message": "note"}), HEADLESS) == {}, "a message to a running agent is left alone")
check(denied(run_hook(event("Agent", {"subagent_type": "fork", "prompt": "x"}), HEADLESS), "FRESH CONTEXT"), "headless: no forks of the whole conversation")
result = run_hook(event("SendMessage", {"to": "abc123", "message": "again"}), HEADLESS)
check(denied(result, "FRESH CONTEXT"), "headless: resuming a finished agent is denied", result)
check(run_hook(event("SendMessage", {"to": "abc123", "message": "again"}), TERMINAL) == {}, "terminal: SendMessage is left alone")
check(run_hook(event("SendMessage", {"to": "someone", "message": "hi"}), HEADLESS) == {}, "a message to a non-agent is left alone")

# 5. The cap -----------------------------------------------------------------------------------
DISPATCH = event("Agent", {**AGENT, "run_in_background": False})
usage(TRANSCRIPT, 150_001)
result = run_hook(DISPATCH, HEADLESS)
check(denied(result, "CONTEXT CAP") and denied(result, "--autocompact 150k") and denied(result, "Do not skip a check"),
      "orchestrator over the cap: no dispatch, save and pause, no check skipped", result)
check(denied(run_hook(DISPATCH, TERMINAL), "/autocompact 150k"), "terminal: told how to shrink the context")
check(run_hook(bash("git status"), HEADLESS) == {}, "orchestrator over the cap may still work and save its state")
check(run_hook(DISPATCH, {**HEADLESS, "CONDUCTOR_CONTEXT_CAP": "200k"}) == {}, "the cap can be raised")
check(run_hook(DISPATCH, {**HEADLESS, "CONDUCTOR_CONTEXT_CAP": "off"}) == {}, "the cap check can be turned off")
check(denied(run_hook(DISPATCH, {**HEADLESS, "CONDUCTOR_CONTEXT_CAP": "nonsense"})), "an unreadable cap value means the default")
usage(TRANSCRIPT, 150_000)
check(run_hook(DISPATCH, HEADLESS) == {}, "at the cap: allowed")
usage(TRANSCRIPT, 160_000)
check(denied(run_hook(event("SendMessage", {"to": "x", "message": "go on"}), {}), "CONTEXT CAP"), "over the cap no agent is resumed either")
with open(TRANSCRIPT, "a", encoding="utf-8") as fh:
    fh.write('["usage"]\n')
check(denied(run_hook(DISPATCH, HEADLESS), "CONTEXT CAP"), "a malformed record does not switch the cap off")
with open(TRANSCRIPT, "a", encoding="utf-8") as fh:
    fh.write(json.dumps({"type": "user", "message": {"content": "x" * 2_500_000}}) + "\n")
check(denied(run_hook(DISPATCH, HEADLESS), "CONTEXT CAP"), "a very large tool result does not hide the size")
usage(TRANSCRIPT, 180_000, compacted=True)
check(run_hook(DISPATCH, HEADLESS) == {}, "just compacted: the old size no longer counts")

SUB = os.path.join(SUBAGENTS, "agent-a1.jsonl")
BUILDER = "conductor-dev:conductor-builder"
usage(TRANSCRIPT, 300_000)
usage(SUB, 90_000)
check(run_hook(event("Read", {"file_path": "x"}, agent=BUILDER), HEADLESS) == {}, "a subagent is measured on its own transcript")
usage(SUB, 160_000)
for tool, given in (("Read", {"file_path": "x"}), ("Bash", {"command": "make test"}),
                    ("Bash", {"command": "git status; make test"}), ("Grep", {"pattern": "x"})):
    check(denied(run_hook(event(tool, given, agent=BUILDER), HEADLESS), "handoff"), f"subagent over the cap: {tool} {given} denied")
check(run_hook(event("Bash", {"command": "git commit -m 'handoff'"}, agent=BUILDER), HEADLESS) == {},
      "subagent over the cap may commit")
check(run_hook(event("Write", {"file_path": "docs/handoffs/x.md", "content": "x"}, agent=BUILDER), HEADLESS).get("permissionDecision") is None,
      "subagent over the cap may write its handoff")

agents = sorted(glob.glob(os.path.join(ROOT, "agents", "*.md")))
check(len(agents) >= 19, "agents found", len(agents))
for path in agents:
    with open(path, encoding="utf-8") as fh:
        front = fh.read().split("\n---", 1)[0]
    cap = re.search(r"(?m)^autoCompactWindow: (\d+)$", front)
    check(cap and 100_000 <= int(cap.group(1)) <= 150_000, f"{os.path.basename(path)} caps its context")

# 6. Prose -------------------------------------------------------------------------------------
with open(os.path.join(ROOT, "lib", "dispatcher-core.md"), encoding="utf-8") as fh:
    core = " ".join(fh.read().split())
for phrase in ("### 2.10 Waiting for Agents (No Polling)", "several calls in ONE message", "`run_in_background: false`",
               "about 150,000 tokens for every agent, the orchestrator included", "claude --autocompact 150k",
               "The cap never drops a check"):
    check(phrase in core, f"canonical block: {phrase}")
check("at 60% of the model's window" not in core, "canonical block: the window-relative rule that never fired is gone")

tmp.cleanup()
sys.path.insert(0, os.path.join(ROOT, "scripts"))
spec = importlib.util.spec_from_file_location("guard", os.path.join(ROOT, "scripts", "efficiency-guard.py"))
if os.path.isfile(spec.origin):
    guard = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(guard)
    HEREDOC_COMMIT = """git commit -m "$(cat <<'EOF'\n1) Fixed "auth" bug (a -> b)\nEOF\n)\""""
    for command, want in (("git add docs/handoffs/05.md && git commit -m 'handoff' 2>&1", True), ("git status 2>/dev/null", True),
                          (HEREDOC_COMMIT, True), ("git add -A && git commit -q -m x 2>&1 | tail -3", True), ("git diff --stat", True),
                          ("git commit -m 'a & b > c'", True), ("git diff --stat --patch", False), ("git diff", False),
                          ("git status\nmake test", False), ("git -c alias.x='!make test' x", False), ("git push --exec='make test' . HEAD", False),
                          ("git log -p", False), ("git commit -m \"$(make test)\"", False), ("cat big.log", False)):
        got = getattr(guard, "saves_work", lambda _: None)(command)
        check(got is want, f"over the cap, {'allowed' if want else 'denied'}: {command[:50]!r}", got)

print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
