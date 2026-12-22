#!/usr/bin/env python3
"""tests/test-token-budget.py: the token count, the cap and the pause, run the way hooks.json runs them (MC-8)."""

import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
SCRIPT = os.path.join(ROOT, "scripts", "token-budget.py")
results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(("ok   " if ok else "FAIL ") + name + (f"\n     {detail}" if detail and not ok else ""))


with open(os.path.join(ROOT, "hooks", "hooks.json"), encoding="utf-8") as fh:
    HOOKS = json.load(fh)["hooks"]


def command(event, tool=None):
    found = [h["command"] for group in HOOKS.get(event, []) for h in group["hooks"] if "token-budget.py" in h["command"]
             and (tool is None or group.get("matcher") == "*" or re.fullmatch(group.get("matcher", ""), tool))]
    return found[0] if len(found) == 1 else "echo no single hook >&2; exit 99"


class Run:
    """One project folder with its transcripts."""

    def __init__(self, **state):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        self.work = os.path.join(self.dir, "work")
        os.mkdir(self.work)
        self.n = 0
        if state:
            self.state(**state)

    def state(self, phase="3", tier="STANDARD", **more):
        with open(os.path.join(self.work, "conductor-state.json"), "w", encoding="utf-8") as fh:
            json.dump({"tier": tier, "current_phase": {"number": phase}, **more}, fh)

    def path(self, session="s1", agent=None):
        return os.path.join(self.dir, session + (f"/subagents/agent-{agent}" if agent else "") + ".jsonl")

    def reply(self, tokens, session="s1", agent=None, message=None, lines=1, torn=False):
        self.n += 1
        path = self.path(session, agent)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        entry = json.dumps({"type": "assistant", "message": {"id": message or f"m{self.n}", "usage": {
            "input_tokens": 1, "output_tokens": 9, "cache_creation_input_tokens": 90, "cache_read_input_tokens": tokens - 100}}})
        with open(path, "a", encoding="utf-8") as fh:
            fh.write((entry + "\n") * lines if not torn else entry[:40])
        return entry[40:] + "\n"

    def hook(self, name, tool=None, session="s1", raw=None, setting=None, **event):
        event = {"hook_event_name": name, "session_id": session, "cwd": self.work, "transcript_path": self.path(session),
                 **({"tool_name": tool, "tool_input": {}} if tool else {}), **event}
        done = subprocess.run(["bash", "-c", command(name, tool)], input=raw if raw is not None else json.dumps(event), text=True,
                              capture_output=True, env=self.variables(setting))
        self.err, self.code = done.stderr, done.returncode
        return json.loads(done.stdout) if done.stdout.strip() else {}

    def variables(self, setting=None):
        kept = {k: v for k, v in os.environ.items() if k != "CONDUCTOR_TOKEN_CAP"}
        return {**kept, "CLAUDE_PLUGIN_ROOT": ROOT, "CLAUDE_PROJECT_DIR": self.work, **({"CONDUCTOR_TOKEN_CAP": setting} if setting else {})}

    def start(self, text="new a thing", **more):
        return self.hook("UserPromptSubmit", prompt="/conductor-dev:conduct " + text, **more)

    def call(self, tool="Bash", **event):
        return self.hook("PreToolUse", tool, **event)

    def run(self, *args):
        done = subprocess.run([sys.executable, SCRIPT, *args], cwd=self.work, text=True, capture_output=True, env=self.variables())
        self.code = done.returncode
        return done.stdout

    def data(self):
        return json.loads(self.run("report", "--json") or "{}")

    def total(self):
        return self.data().get("total")

    def cap(self):
        return self.data().get("cap")


def denied(answer):
    return answer.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


def reason(answer):
    return answer.get("hookSpecificOutput", {}).get("permissionDecisionReason", "")


def counting():
    r = Run(phase="2")
    r.reply(5_000_000)
    r.start()
    check(r.code == 0 and r.total() is None, "what the session used before the run is not counted", r.err)
    r.reply(1000, lines=4)
    r.reply(2000, agent="a")
    r.reply(4000, agent="b")
    r.reply(8000, agent="workflows/w/c")
    r.call()
    check(r.total() == 15000, "a reply counts once however many lines it has; parallel and nested subagents count", r.total())
    r.reply(1000, agent="d", message="m2")
    rest = r.reply(500, torn=True)
    check(r.total() == 15000, "a reply copied to another file and a half-written line do not count", r.total())
    with open(r.path(), "a", encoding="utf-8") as fh:
        fh.write(rest)
    check(r.total() == 15500, "the half-written line counts once it is whole", r.total())
    with open(r.path(), "a", encoding="utf-8") as fh:
        fh.write(2 * (json.dumps({"type": "system", "subtype": "compact_boundary", "uuid": "u1", "compactMetadata": {"preTokens": 3000}}) + "\n"))
    check(r.total() == 18500, "a shortened context counts once, with the size Claude Code recorded", r.total())
    r.state(phase="3")
    r.call()
    r.reply(7000)
    data = r.data()
    check(data.get("total") == 25500 and data["phases"].get("3") == {"cache_read_input_tokens": 6900, "cache_creation_input_tokens": 90, "output_tokens": 9, "input_tokens": 1},
          "tokens go to the phase that was running, with the four fields apart", data)
    text = r.run("report")
    check("| 3 | 7k |" in text and "| all | 26k |" in text and "$" not in text and "USD" not in text, "the report shows tokens per phase and no money", text)
    r.reply(9000, session="s2")
    r.call(session="s2")
    check(r.total() == 25500, "another session in the same folder is left alone", r.total())
    r.start("resume", session="s2")
    r.reply(3000, session="s2")
    check(r.total() == 28500, "a session that resumes the run adds up from there", r.total())
    if os.path.exists(r.path()):
        os.remove(r.path())
    check(r.total() == 28500, "a transcript that was cleaned up keeps its count")
    r.start("new something else", session="s2")
    r.reply(700, session="s2")
    check(r.total() == 700, "a second run in the same session starts at zero", r.total())


def before_the_run():
    r = Run()
    first = r.start()
    shown = first.get("systemMessage", "")
    check(all(w in shown for w in ("STANDARD: 107 to 278 million tokens, from 7 runs of the maintainers", "read again (cache)", "MINOR: no estimate", "not a measurement",
                                   "share of your plan", "STANDARD 120M", "judgment", "--token-cap")) and "$" not in shown, "before the run: range, source, cache, plan and cap", shown)
    check(shown and shown in first.get("hookSpecificOutput", {}).get("additionalContext", ""), "the conductor gets the same text to show, for a run without a terminal")
    for text, cap in (("new x --token-cap 60M", 60_000_000), ("new x --token-cap=800k", 800_000), ("--unattended new x --token-cap 1.5m", 1_500_000), ("new x --token-cap none", None)):
        r.start(text)
        r.reply(1000)
        check(r.data().get("cap", 0) == cap and r.data().get("cap_source") == "your --token-cap", f"the user's prompt sets the cap: {text}", r.data())
    for text in ("new x --token-cap", "new x --token-cap lots", "new x --token-cap 0", "new x --token-cap -5M"):
        check(r.start(text).get("decision") == "block", f"a cap that is not a number starts nothing: {text}")
    check(r.hook("UserPromptSubmit", prompt="tell me about --token-cap 5M") == {} and r.code == 0, "any other prompt is left alone")
    r.start("new x", setting="5k")
    r.state()
    r.reply(6000)
    check(denied(r.call(setting="5k")), "CONDUCTOR_TOKEN_CAP sets the cap")


def answer(run, chosen, header="Token cap"):
    question = [{"header": header, "question": "Go on?", "options": []}]
    return run.hook("PostToolUse", "AskUserQuestion", tool_input={"questions": question}, tool_response={"questions": question, "answers": {"Go on?": chosen}})


def question():
    r = Run(run_mode={"mode": "interactive"})
    r.start()
    r.reply(1000)
    check("ASK-TOKEN-CAP: yes" in r.run("estimate", "--tier", "STANDARD") and "ASK-TOKEN-CAP: yes" in r.run("estimate", "--tier", "MAJOR"), "STANDARD and MAJOR: ask the user once")
    check("ASK-TOKEN-CAP: no" in r.run("estimate", "--tier", "MINOR"), "smaller tiers: no question")
    answer(r, "Go on with the default cap")
    check(r.cap() == 120_000_000 and "ASK-TOKEN-CAP: no" in r.run("estimate", "--tier", "STANDARD"), "going on with the default is an answer too")
    r.start()
    answer(r, "Lower cap: 60M")
    check(r.cap() == 60_000_000 and "ASK-TOKEN-CAP: no" in r.run("estimate", "--tier", "STANDARD"), "the answer lowers the cap, and nobody asks again")
    answer(r, "Raise to 500M")
    check(r.cap() == 120_000_000, "an answer never goes above the default", r.cap())
    answer(r, "Lower cap: 60M")
    answer(r, "9M", header="Colour")
    check(r.cap() == 60_000_000, "the answer to another question changes nothing")
    r.start("resume --token-cap 90M")
    check(r.cap() == 90_000_000 and "ASK-TOKEN-CAP: no" in r.run("estimate", "--tier", "STANDARD"), "a typed cap wins, and then nobody asks")
    r.start("new x --token-cap 50M")
    check("ASK-TOKEN-CAP: no" in r.run("estimate", "--tier", "STANDARD"), "a cap typed at the start: no question")
    r = Run()
    r.start()
    r.state()
    r.call()
    r.reply(1000)
    r.state(tier="MAJOR")
    r.call()
    check(r.cap() == 120_000_000, "a tier raised during the run does not raise the cap", r.cap())
    r = Run(run_mode={"mode": "unattended"})
    r.start()
    check("ASK-TOKEN-CAP: no" in r.run("estimate", "--tier", "STANDARD"), "unattended: no question")


def pause():
    r = Run(phase="2")
    r.start("new x --token-cap 100k")
    r.reply(79_000)
    check(r.call() == {} and r.code == 0, "below 80%: silent")
    r.reply(2000)
    check(r.call(agent_id="a") == {}, "the warning waits for the main session")
    warned = r.call()
    message = warned.get("systemMessage", "")
    check("81%" in message and "in phase 2" in message and "phase 3, 4" in message and not denied(warned), "80%: a warning with the phase and what is ahead", warned)
    check(r.call() == {}, "once")
    state = os.path.join(r.work, "conductor-state.json")
    with open(state, encoding="utf-8") as fh:
        before = fh.read()
    r.reply(20_000)
    paused = r.call("Agent")
    check(denied(paused) and "continue" not in paused and all(w in reason(paused) for w in ("101k", "cap 100k", "your --token-cap", "phase 2", "resume --token-cap", "change no gate", "tell the user")),
          "at the cap: the next call is refused with what to save and how to go on", paused)
    check(r.call("Write", tool_input={"file_path": state}) == {} and r.call("Edit", tool_input={"file_path": "/x/docs/handoff-3.md"}) == {}, "the state and a handoff can still be written")
    check(denied(r.call("Write", tool_input={"file_path": "/x/src/app.py"})), "code can not")
    worker = r.call("Read", agent_id="a")
    check(denied(worker) and "handoff" in reason(worker), "a subagent is told to hand off and return", worker)
    check(r.call("Agent", session="other") == {}, "another session in the folder is not paused")
    note = os.path.join(r.work, ".conductor-cache", "TOKEN-CAP-PAUSED.txt")
    text = ""
    if os.path.exists(note):
        with open(note, encoding="utf-8") as fh:
            text = fh.read()
    check(all(w in text for w in ("PAUSED", "not failed", "101k", "resume --token-cap")), "a file says so too", text)
    last = [r.call("Bash") for _ in range(3)][-1]
    check(last.get("continue") is False and denied(last) and "PAUSED" in last.get("stopReason", "") and "resume --token-cap" in r.err, "an agent that does not stop is stopped", last)
    with open(state, encoding="utf-8") as fh:
        check(fh.read() == before, "the hook never touches the state file, so no gate")
    check("PAUSED at the token cap, not finished" in r.run("report") and bool(r.data().get("paused")), "the report says paused")
    r.hook("UserPromptSubmit", prompt="show me the diff")
    check(r.call("Bash") == {} and denied(r.call("Agent")), "the user can still talk to a paused session; agents stay off")
    check("stays paused" in r.start("resume").get("systemMessage", "") and denied(r.call("Agent")), "resume without a higher cap stays paused")
    r.start("resume --token-cap 200k")
    check(r.call("Agent") == {} and "PAUSED" not in r.run("report") and not os.path.exists(note), "resume with a higher cap goes on, and the note is gone")


def never_stops_a_build():
    r = Run(phase="2", run_mode={"mode": "unattended", "session_id": "s1"})
    r.reply(500)
    check(r.call() == {} and r.code == 0, "a run that began without a record is picked up")
    r.reply(1500)
    check(r.total() == 1500 and "At least" in r.run("report"), "and counts from there, saying so", r.total())
    path = os.path.join(r.work, ".conductor-cache", "token-use.json")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as fh:
        fh.write("{broken")
    check(r.call() == {} and r.code == 0, "a broken record does not stop the call")
    r.reply(1500)
    r.call()
    check("unreadable" in r.run("report"), "and is reported", r.run("report"))
    for raw in ("", "[]", "{broken"):
        check(r.call(raw=raw) == {} and r.code == 0 and "not counted" in r.err, f"input {raw!r}: the call goes on, with a line on stderr", r.err)
    with open(r.path(), "a", encoding="utf-8") as fh:
        fh.write('{"type":"assistant","message":{"id":"x","usage":"?"}}\n{"usage"\n[1,"usage"]\n')
    before = r.total()
    r.reply(100)
    check(r.call() == {} and r.code == 0 and r.total() == (before or 0) + 100, "odd transcript lines are skipped")
    r = Run(phase="2")
    r.start("new x --token-cap 1k")
    r.reply(5000)
    r.state(workflow_status="completed")
    check(r.call() == {} and r.code == 0, "a finished run is not paused")
    r = Run()
    os.symlink(r.dir, os.path.join(r.work, ".conductor-cache"))
    r.start()
    check(r.code == 0 and not os.path.exists(os.path.join(r.dir, "token-use.json")), "a linked cache folder is not written to")
    r = Run(phase="2")
    check(r.call() == {} and r.code == 0 and not os.path.exists(os.path.join(r.work, ".conductor-cache")), "a session that runs no workflow leaves no trace")
    check("unknown" in r.run("report"), "without a record the report says unknown")


def tier_event():
    spec = importlib.util.spec_from_file_location("audit_emitter", os.path.join(ROOT, "hooks", "scripts", "lib", "audit_emitter.py"))
    emitter = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(emitter)

    def events(before, after):
        return [e["payload"] for e in emitter.detect_events(before, after) if e["event_type"] == "workflow.tier_classified"]

    first = {"project_name": "p", "tier": "MINOR", "tier_score": 2.1, "tier_rationale": "small", "tier_signals": {"scope": 2}}
    sent = events({}, first)
    check(len(sent) == 1 and sent[0]["tier"] == "MINOR" and sent[0]["score"] == 2.1 and sent[0]["rationale"] == "small" and sent[0]["signals"] == {"scope": 2} and sent[0]["from_tier"] is None,
          "the first tier of a run is one audit event with score, rationale and signals", sent)
    check(events(first, {**first, "current_phase": {"number": 1}}) == [], "the same tier is no second event")
    sent = events(first, {**first, "tier": "MAJOR"})
    check(len(sent) == 1 and sent[0]["from_tier"] == "MINOR" and sent[0]["tier"] == "MAJOR", "a changed tier is an event with the old one", sent)


for part in (tier_event, counting, before_the_run, question, pause, never_stops_a_build):
    try:
        part()
    except Exception as exc:
        check(False, f"{part.__name__} ran to its end", f"{type(exc).__name__}: {exc}")
print(f"{sum(results)} passed, {len(results) - sum(results)} failed")
sys.exit(0 if all(results) else 1)
