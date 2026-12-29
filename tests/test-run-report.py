#!/usr/bin/env python3
"""tests/test-run-report.py: the report of a run, on transcripts made here (MC-1, MC-2, MC-5, MC-7, MC-9)."""

import json
import os
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(("ok   " if ok else "FAIL ") + name + (f"\n     {str(detail)[:600]}" if detail and not ok else ""))


tmp = tempfile.TemporaryDirectory()
BASE = os.path.realpath(tmp.name)
WORK = os.path.join(BASE, "work")
os.mkdir(WORK)
ENV = {**{k: v for k, v in os.environ.items() if k != "CONDUCTOR_TOKEN_CAP"}, "CLAUDE_PROJECT_DIR": WORK, "XDG_CACHE_HOME": os.path.join(BASE, "cache"), "CLAUDE_CONFIG_DIR": BASE}
MAIN = os.path.join(BASE, "projects", "p", "s1.jsonl")
clock = [0]


def run(script, *args, given=None):
    done = subprocess.run([sys.executable, "-I", os.path.join(ROOT, "scripts", script), *args], cwd=WORK, env=ENV, text=True, capture_output=True,
                          input=json.dumps(given) if given else "")
    check(done.returncode == 0 and not done.stderr, f"{script} {' '.join(args)}: exit 0 and nothing on stderr", done.stderr)
    return done.stdout


def state(**fields):
    with open(os.path.join(WORK, "conductor-state.json"), "w", encoding="utf-8") as fh:
        json.dump({"tier": "STANDARD", "current_phase": {"number": 3}, **fields}, fh)


def turn(agent=None, kind="", model="model-a", context=1000, tool=None, year="2099", result="done", error=False, more=(), session="s1", **given):
    """One reply with one tool call, and `more` of them: (tool, input). Transcripts repeat a reply on several lines; so does this."""
    clock[0] += 1
    n = clock[0]
    main = MAIN.replace("s1.jsonl", session + ".jsonl")
    path = main if agent is None else os.path.join(main[:-len(".jsonl")], "subagents", f"agent-{agent}.jsonl")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    if agent and kind:
        with open(path[:-len(".jsonl")] + ".meta.json", "w", encoding="utf-8") as fh:
            json.dump({"agentType": kind}, fh)
    at = f"{year}-01-01T{n // 60:02d}:{n % 60:02d}:00.000Z"
    content = [{"type": "tool_use", "id": f"t{n}", "name": tool, "input": given}] if tool else [{"type": "text", "text": "x"}]
    content += [{"type": "tool_use", "id": f"t{n}-{i}", "name": name, "input": what} for i, (name, what) in enumerate(more)]
    entry = {"type": "assistant", "timestamp": at, "message": {"id": f"m{n}", "model": model, "content": content,
             "usage": {"input_tokens": 1, "cache_read_input_tokens": context - 1, "cache_creation_input_tokens": 0, "output_tokens": 10}}}
    with open(path, "a", encoding="utf-8") as fh:
        fh.write(2 * (json.dumps(entry) + "\n"))
        for call in content if result else ():
            if call["type"] == "tool_use":
                fh.write(json.dumps({"type": "user", "timestamp": at, "message": {"content": [
                    {"type": "tool_result", "tool_use_id": call["id"], "content": result, "is_error": error}]}}) + "\n")


def report():
    run("token-budget.py", "report")  # counts the run, as the conductor does before it asks for this report
    return json.loads(run("run-report.py", "--json"))


def hook(session):
    run("token-budget.py", "guard", given={"hook_event_name": "PreToolUse", "session_id": session, "cwd": WORK, "transcript_path": MAIN.replace("s1.jsonl", session + ".jsonl"), "tool_name": "Bash", "tool_input": {}})


# Without a record: unknown, not zero, and the gates are still named.
state(hardening={"status": "skipped_unavailable", "reason": "codehardener_unreachable", "resolved_url": "http://localhost:4000"},
      adversarialReview={"geminiStatus": "UNAVAILABLE"}, verification_status={"post_qa": "skipped", "post_ciso": "pass", "post_architect": None},
      gemini_validations=[{"agent_validated": "x", "phase": 2, "step": 1, "verdict": "ERROR", "summary": "timeout"}, {"agent_validated": "x", "phase": 2, "step": 1, "verdict": "PASS"},
                          {"agent_validated": "y", "phase": 3, "step": 1, "verdict": "ERROR", "summary": "no answer"}],
      skipped_gates=[{"gate": "dast", "reason": "no target | url\nx"}, {"gate": "hardening", "reason": "named twice"}])
text = run("run-report.py")
check("- gate skipped: hardening: skipped_unavailable: codehardener_unreachable (http://localhost:4000)" in text, "a gate that could not be reached is named with its reason", text)
check("adversarial review, second model: UNAVAILABLE" in text and "post_qa: skipped: no reason recorded" in text and "dast: skipped: no target url x" in text, "so are the other skipped ones", text)
check("validation of y: ERROR: no answer" in text and "validation of x" not in text, "a validation without a verdict is named, one that was repeated with a verdict is not", text)
check(text.count("gate skipped: hardening") == 1 and "post_ciso" not in text and "post_architect" not in text, "each once, and no gate that passed or is still to come", text)
check("unknown (no transcript" in text and json.loads(run("run-report.py", "--json"))["agents"] is None, "without a transcript the rest is unknown, not zero")
state(verification_status={"post_qa": "skipped", "post_ciso": "skip"}, skipped_gates=[{"gate": "post_qa", "reason": "test lab unavailable"}])
text = run("run-report.py")
check("post_qa: skipped: test lab unavailable" in text and text.count("post_qa") == 1, "a skipped gate has the reason that the state records elsewhere", text)
check("post_ciso: skip: no reason recorded" in text, "the older status skip counts too", text)
state(gemini_validations=[{"agent_validated": "qa", "verdict": "ERROR"}], skipped_gates=[{"gate": "validation of qa", "reason": "reviewer offline"}])
text = run("run-report.py")
check("validation of qa: ERROR: reviewer offline" in text, "a validation that ended in ERROR has the recorded reason, too", text)
state()
check("The state file names none." in run("run-report.py"), "no skipped gate, none named")

turn(tool="Write", file_path=os.path.join(WORK, "docs", "OLD.md"), year="2001")
run("token-budget.py", "prompt", given={"hook_event_name": "UserPromptSubmit", "session_id": "s1", "cwd": WORK, "transcript_path": MAIN, "prompt": "/conductor-dev:conduct new x"})
os.utime(os.path.join(WORK, "conductor-state.json"))
turn(tool="Bash", command="sleep 60; cat out.log")
turn(tool="Bash", command="sleep 60; cat out.log", result="POLLING REFUSED: nothing ran.")
turn(tool="Bash", command="npm test")
turn("a", "conductor-dev:conductor-architect", model="model-b", context=160_000, tool="Write", file_path=os.path.join(WORK, "docs", "PLAN.md"))
turn("a", tool="Read", file_path=os.path.join(WORK, "docs", "PLAN.md"), model="model-b")
turn("a", tool="Write", file_path=os.path.join(WORK, "docs", "NOTES.md"), model="model-b")
turn("a", tool="Write", file_path=os.path.join(WORK, "docs", "LOGGED.md"), model="model-b")
turn("a", tool="Write", file_path=os.path.join(WORK, "README.md"), model="model-b")
for name in ("conductor-state.json", ".conductor/design.json", "src/app.py", "/elsewhere/X.md"):
    turn("a", tool="Write", file_path=os.path.join(WORK, name), model="model-b")
turn("b", "conductor-dev:conductor-builder", context=150_000, tool="Read", file_path="docs/PLAN.md")
turn("b", tool="Bash", command="sleep 60; cat docs/LOGGED.md")
turn("b", tool="Bash", command="ls docs/NOTES.md.bak old-docs/NOTES.md")
out = report()
rows = {row["path"]: row for row in out["documents"]}
check(set(rows) == {"docs/PLAN.md", "docs/NOTES.md", "docs/LOGGED.md", "README.md"}, "documents only: no state, no record, no code, nothing outside the project or before the run", sorted(rows))
check(rows["docs/PLAN.md"]["readers"] == ["conductor-dev:conductor-builder"] and rows["docs/PLAN.md"]["writers"] == ["conductor-dev:conductor-architect"],
      "a document names its writer and its reader; the writer itself is no reader", rows["docs/PLAN.md"])
check(rows["docs/LOGGED.md"]["readers"] == ["conductor-dev:conductor-builder"], "a shell command that names a document reads it")
check(out["unread"] == ["docs/NOTES.md"], "what no agent read is unread; a file for people is not", out["unread"])
peaks = {who["agent"]: (who["peak_context"], who["over_cap"]) for who in out["agents"]}
check(peaks == {"main session": (1000, False), "conductor-dev:conductor-architect": (160_000, True), "conductor-dev:conductor-builder": (150_000, False)},
      "the largest context of each agent, and who went over the cap", peaks)
check(out["polls"] == {"made": 1, "refused": 1}, "polls of the main session are counted, refused ones apart, those of an agent not", out["polls"])
check(out["models"] == {"model-a": 3 * 1010 + 150_010 + 2 * 1010, "model-b": 160_010 + 8 * 1010}, "tokens per model, each reply once", out["models"])
text = run("run-report.py")
check("docs/NOTES.md: written by conductor-dev:conductor-architect; read by NOBODY" in text and "README.md: written by conductor-dev:conductor-architect; read by for people" in text
      and "| conductor-dev:conductor-architect | model-b | 9 | 160,000 | YES |" in text and "only slept and looked: 1 (and 1 refused)" in text, "the text says the same", text)

# A reply is a turn, however many calls it makes.
wait = {"command": "sleep 10; ls"}
turn(tool="Bash", **wait, more=[("Bash", wait)])
turn(tool="Bash", **wait, more=[("Write", {"file_path": os.path.join(WORK, "docs", "MORE.md")})])
turn(tool="Bash", **wait, more=[("Bash", wait)], result="POLLING REFUSED: nothing ran.", error=True)
out = report()
check(out["polls"] == {"made": 2, "refused": 2}, "two polls in one reply are one turn, and a reply that also writes is none", out["polls"])

# What failed did nothing.
turn("a", tool="Write", file_path=os.path.join(WORK, "docs", "DENIED.md"), model="model-b", result="permission denied", error=True)
turn("a", tool="Write", file_path=os.path.join(WORK, "docs", "OPEN.md"), model="model-b", result=None)
turn("b", tool="Read", file_path=os.path.join(WORK, "docs", "NOTES.md"), result="permission denied", error=True)
turn("b", tool="Bash", command="cat docs/NOTES.md", result="permission denied", error=True)
out = report()
check(not {"docs/DENIED.md", "docs/OPEN.md"} & {row["path"] for row in out["documents"]}, "a refused write, or one without a result, wrote nothing", out["documents"])
check("docs/NOTES.md" in out["unread"], "a refused read read nothing", out["unread"])

# A second session: only what it did after it joined, and nothing after the end of the run.
before = out["models"]
turn(session="s2", tool="Write", file_path=os.path.join(WORK, "docs", "UNRELATED.md"), model="model-c")
state(run_mode={"mode": "interactive", "session_id": "s2"})
hook("s2")
turn(session="s2", tool="Write", file_path=os.path.join(WORK, "docs", "JOINED.md"), model="model-d")
out = report()
paths = {row["path"] for row in out["documents"]}
check("model-c" not in out["models"] and "docs/UNRELATED.md" not in paths, "what a session did before it joined is not the run's", (out["models"], paths))
check(out["models"].get("model-d") == 1010 and "docs/JOINED.md" in paths, "what it did afterwards is", (out["models"], paths))
state(run_mode={"mode": "interactive", "session_id": "s2"}, workflow_status="completed")
hook("s2")
turn(session="s2", tool="Write", file_path=os.path.join(WORK, "docs", "LATER.md"), model="model-e")
hook("s2")
out = report()
check("model-e" not in out["models"] and "docs/LATER.md" not in {row["path"] for row in out["documents"]} and out["models"] == {**before, "model-d": 1010},
      "nor is what came after the end", out["models"])

# Unknown is not zero.
agent = os.path.join(MAIN[:-len(".jsonl")], "subagents", "agent-a.jsonl")
os.rename(agent, agent + ".gone")
out = json.loads(run("run-report.py", "--json"))
check(out["agents"] is out["models"] is out["unread"] is None and "missing" in out["unknown"], "with the transcript of a counted agent missing, too", out)
os.rename(agent + ".gone", agent)
check(json.loads(run("run-report.py", "--json"))["agents"], "and with it back, they are known")
other = MAIN.replace("s1.jsonl", "s2.jsonl")
for what in ("unreadable", "missing"):
    if what == "unreadable":
        os.chmod(other, 0)
    else:
        os.rename(other, other + ".gone")
    if what == "missing" or not os.access(other, os.R_OK):  # root can read everything
        out, text = json.loads(run("run-report.py", "--json")), run("run-report.py")
        check(out["agents"] is out["models"] is out["polls"] is out["unread"] is None and "unknown (a transcript of this run is missing or cannot be read)" in text,
              f"with a transcript {what}, agents, models, polls and documents are unknown", text)
    if what == "unreadable":
        os.chmod(other, 0o600)

print(f"\n{sum(results)} passed, {len(results) - sum(results)} failed")
sys.exit(0 if all(results) else 1)
