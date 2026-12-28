#!/usr/bin/env python3
"""tests/test-token-budget.py: the token count, the cap and the pause, run the way hooks.json runs them (MC-8)."""

import contextlib
import fcntl
import glob
import importlib.util
import json
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import time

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
        return os.path.join(self.dir, "projects", "secret-name", session + (f"/subagents/agent-{agent}" if agent else "") + ".jsonl")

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
        return {**kept, "CLAUDE_PLUGIN_ROOT": ROOT, "CLAUDE_PROJECT_DIR": self.work, "XDG_CACHE_HOME": os.path.join(self.dir, "cache"), "CLAUDE_CONFIG_DIR": self.dir, **({"CONDUCTOR_TOKEN_CAP": setting} if setting else {})}

    def start(self, text="new a thing", **more):
        answer = self.hook("UserPromptSubmit", prompt="/conductor-dev:conduct " + text, **more)
        path = os.path.join(self.work, "conductor-state.json")
        if os.path.exists(path):  # the conductor writes the state of the new run
            os.utime(path)
        return answer

    def call(self, tool="Bash", **event):
        return self.hook("PreToolUse", tool, **event)

    def run(self, *args):
        done = subprocess.run([sys.executable, SCRIPT, *args], cwd=self.work, text=True, capture_output=True, env=self.variables())
        self.code = done.returncode
        return done.stdout

    def record(self):
        found = glob.glob(os.path.join(self.dir, "cache", "conductor-kernel", "token-use", "*", "token-use.json"))
        return found[0] if len(found) == 1 else os.path.join(self.dir, "none")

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
    r.reply(5_000_000, message="old")
    r.start()
    check(r.code == 0 and r.total() is None, "what the session used before the run is not counted", r.err)
    r.reply(1000, lines=4)
    r.reply(2000, agent="a")
    r.reply(4000, agent="b")
    r.reply(8000, agent="workflows/w/c")
    r.call()
    check(r.total() == 15000, "a reply counts once however many lines it has; parallel and nested subagents count", r.total())
    r.reply(1000, agent="d", message="m2")
    r.reply(5_000_000, agent="d", message="old")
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
    big = Run(run_mode={"mode": "interactive"})
    big.start()
    check("ASK-TOKEN-CAP: yes" in r.run("estimate", "--tier", "STANDARD") and "ASK-TOKEN-CAP: yes" in big.run("estimate", "--tier", "MAJOR"), "STANDARD and MAJOR: ask the user once")
    unknown = Run(run_mode={})
    unknown.start()
    check("ASK-TOKEN-CAP: no" in unknown.run("estimate", "--tier", "STANDARD"), "nobody is asked while the run mode is not known")
    small = Run(run_mode={"mode": "interactive"})
    small.start()
    check("ASK-TOKEN-CAP: no" in small.run("estimate", "--tier", "MINOR"), "smaller tiers: no question")
    answer(r, "Go on with the default cap")
    check(r.cap() == 120_000_000 and "ASK-TOKEN-CAP: no" in r.run("estimate", "--tier", "STANDARD"), "going on with the default is an answer too")
    r.start()
    answer(r, "Lower cap: 60M")
    check(r.cap() == 60_000_000 and "ASK-TOKEN-CAP: no" in r.run("estimate", "--tier", "STANDARD"), "the answer lowers the cap, and nobody asks again")
    odd = answer(r, "somewhere around 2.3M I think")
    check(r.cap() == 60_000_000 and "nothing changed" in odd["hookSpecificOutput"]["additionalContext"], "an answer that is no number changes nothing, and says so", odd)
    for words in ("50 million", "50M", "50 M", "Lower cap: 50M"):
        answer(r, "Lower cap: 60M")
        check("nothing changed" not in answer(r, words)["hookSpecificOutput"]["additionalContext"] and r.cap() == 50_000_000, f"the user can type it: {words}", r.cap())
    answer(r, "Lower cap: 500M")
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
    early = r.call(agent_id="a")
    check("81%" in early.get("systemMessage", "") and "additionalContext" not in early["hookSpecificOutput"] and not denied(early) and r.call(agent_id="b") == {},
          "80% reached in an agent: a warning there, once for all agents", early)
    told = r.call()
    check("Tell the user" in told.get("hookSpecificOutput", {}).get("additionalContext", ""), "and the conductor tells the user at its own next call", told)
    warned = told
    message = warned.get("systemMessage", "")
    check("81%" in message and "in phase 2" in message and "phase 3, 4" in message and not denied(warned), "80%: a warning with the phase and what is ahead", warned)
    check(r.call() == {} and r.call(agent_id="c") == {}, "once")
    r.start("resume --token-cap 100k")
    check("81%" in r.call().get("systemMessage", ""), "and again after a resume")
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
    batch = [r.call("Bash") for _ in range(9)]
    check(all(denied(b) and "continue" not in b for b in batch) and r.call("Write", tool_input={"file_path": state}) == {}, "nine calls in one reply stop nobody, and the state can still be saved")
    check(r.call("TaskStop") == {}, "background work can be ended")
    with open(state, "w", encoding="utf-8") as fh:
        fh.write(json.dumps({**json.loads(before), "workflow_status": "stopped"}))
    check(denied(r.call("Agent")), "a status 'stopped' written at the cap does not lift the pause")
    with open(state, "w", encoding="utf-8") as fh:
        fh.write(before)
    for _ in range(7):
        r.reply(100)
        last = r.call("Bash")
    check(last.get("continue") is False and denied(last) and "PAUSED" in last.get("stopReason", "") and "resume --token-cap" in r.err, "an agent that does not stop is stopped", last)
    with open(state, encoding="utf-8") as fh:
        check(fh.read() == before, "the hook never touches the state file, so no gate")
    check("Only the user can raise the cap" in reason(paused) and "above the cap" in reason(paused) and "Only the user" in text, "both say who raises the cap, and that the count can end above it")
    check("PAUSED at the token cap, not finished" in r.run("report") and bool(r.data().get("paused")), "the report says paused")
    r.hook("UserPromptSubmit", prompt="show me the diff")
    check(r.call("Bash") == {} and denied(r.call("Agent")), "the user can still talk to a paused session; agents stay off")
    check(denied(r.call("Bash", agent_id="b")), "and an agent that was running stays refused")
    check("stays paused" in r.start("resume").get("systemMessage", "") and denied(r.call("Agent")) and denied(r.call("Bash")), "resume without a higher cap stays paused")
    r.start("resume --token-cap 200k")
    check(r.call("Agent") == {} and "PAUSED" not in r.run("report") and not os.path.exists(note), "resume with a higher cap goes on, and the note is gone")


def paused(before=lambda run: None, umask=0o022):
    """A run at its cap; `before` prepares the project folder."""
    r = Run(phase="2")
    before(r)
    old = os.umask(umask)
    try:
        r.start("new x --token-cap 1k")
        r.reply(5000)
        held = denied(r.call())
    finally:
        os.umask(old)
    return r, held, os.path.join(r.work, ".conductor-cache", "TOKEN-CAP-PAUSED.txt"), os.path.join(r.work, ".conductor", "TOKEN-CAP-PAUSED.txt")


def content(path):
    with open(path, encoding="utf-8") as fh:
        return fh.read()


def mode(path):
    return oct(os.lstat(path).st_mode & 0o7777)


FAULT = """
import os, runpy, sys
what, _, stop = sys.argv[1].partition(":")
real = getattr(os, what)
def fault(*args, **more):
    if what == "replace" and "dst_dir_fd" not in more:  # the record is saved with it, too
        return real(*args, **more)
    if what == "close":
        real(*args)
    if stop:
        os._exit(9)
    raise RuntimeError("x")
setattr(os, what, fault)
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""


def the_copy_of_the_note():
    for umask in (0o022, 0o077):
        r, held, note, copy = paused(umask=umask)
        check(held and content(copy) == content(note) and mode(copy) == "0o644", f"the note is also in .conductor, for others to read (umask {umask:03o})")
        check(mode(os.path.dirname(copy)) == "0o755", f"in a folder that others can enter (umask {umask:03o})", mode(os.path.dirname(copy)))
        check(mode(note) == "0o600" and os.listdir(os.path.dirname(copy)) == ["TOKEN-CAP-PAUSED.txt"], "the first one stays private, and nothing else is left", mode(note))
        if umask == 0o022:
            r.start("resume --token-cap 200k")
        else:
            time.sleep(0.05)
            r.start("new y")
            r.state(phase="0", phase_history=[{"phase": "0", "started_at": "2026-02-02T00:00:00Z"}])
            r.call()
        check(not os.path.exists(note) and not os.path.exists(copy) and r.err == "", f"both are gone after {'a resume' if umask == 0o022 else 'a new run'}", r.err)

    def linked(run):
        os.mkdir(os.path.join(run.dir, "other"))
        os.symlink(os.path.join(run.dir, "other"), os.path.join(run.work, ".conductor"))

    def a_file(run):
        with open(os.path.join(run.work, ".conductor"), "w", encoding="utf-8") as fh:
            fh.write("mine")

    def closed(run):
        os.mkdir(os.path.join(run.work, ".conductor"), 0o500)

    for before, what in ((linked, "a link"), (a_file, "a file"), (closed, "not writable")):
        if before is closed and os.geteuid() == 0:
            continue
        r, held, note, copy = paused(before)
        told = [line for line in r.err.splitlines() if "TOKEN-CAP-PAUSED.txt was not written" in line]
        check(held and r.code == 0 and "PAUSED" in content(note) and not os.path.exists(copy) and len(told) == len(r.err.splitlines()) == 1, f".conductor is {what}: the pause and the first note hold, with one line about it", r.err)
        if before is linked:
            outside = os.path.join(r.dir, "other", "TOKEN-CAP-PAUSED.txt")
            with open(outside, "w", encoding="utf-8") as fh:
                fh.write("mine")
            r.start("resume --token-cap 200k")
            check(content(outside) == "mine" and r.err.count("was not removed") == 1 and r.call("Agent") == {}, "a resume removes nothing behind the link, says so and goes on", r.err)

    r, held, note, copy = paused(lambda run: os.mkdir(os.path.join(run.work, ".conductor"), 0o700))
    check(held and "PAUSED" in content(copy) and mode(os.path.dirname(copy)) == "0o700", "a folder that was there keeps its mode", mode(os.path.dirname(copy)))
    child = os.path.join(r.work, "child")
    os.mkdir(child)
    r.work = child
    r.hook("UserPromptSubmit", session="s2", prompt="/conductor-dev:conduct new y")
    r.reply(1000, session="s2")
    check(r.call(session="s2") == {} and os.path.exists(note) and os.path.exists(copy), "a run in a folder below leaves both", (os.path.exists(note), os.path.exists(copy)))

    event = {"hook_event_name": "PreToolUse", "session_id": "s1", "tool_name": "Agent", "tool_input": {}}
    for what in ("urandom", "replace"):  # any fault, not only one of the files
        r = Run(phase="2")
        r.start("new x --token-cap 1k")
        r.reply(5000)
        done = subprocess.run([sys.executable, "-c", FAULT, what, SCRIPT, "guard"],
                              input=json.dumps({**event, "cwd": r.work, "transcript_path": r.path()}), text=True, capture_output=True, env=r.variables())
        cache = os.path.join(r.work, ".conductor-cache")
        check(done.returncode == 0 and '"deny"' in done.stdout and r.data().get("paused") and "was not written: RuntimeError" in done.stderr and os.listdir(cache) == ["TOKEN-CAP-PAUSED.txt"],
              f"a fault in os.{what} stops the copy, not the pause, and leaves nothing", (done.stdout, done.stderr))
    r = Run(phase="2")
    r.start("new x --token-cap 1k")
    r.reply(5000)
    done = subprocess.run([sys.executable, "-c", FAULT, "close", SCRIPT, "guard"],
                          input=json.dumps({**event, "cwd": r.work, "transcript_path": r.path()}), text=True, capture_output=True, env=r.variables())
    check(done.returncode == 0 and '"deny"' in done.stdout and r.data().get("paused"), "nor does one in os.close", (done.stdout, done.stderr))
    r = Run(phase="2")
    r.start("new x --token-cap 1k")
    r.reply(5000)
    done = subprocess.run([sys.executable, "-c", FAULT, "replace:stop", SCRIPT, "guard"],
                          input=json.dumps({**event, "cwd": r.work, "transcript_path": r.path()}), text=True, capture_output=True, env=r.variables())
    left = [sorted(os.listdir(os.path.join(r.work, folder))) for folder in (".conductor-cache", ".conductor")]
    check(done.returncode == 9 and len(left[0]) == 2 and "TOKEN-CAP-PAUSED.txt" in left[0] and left[1] == [], "until it is moved into place the copy is in .conductor-cache, not in .conductor", (done.returncode, left))

    r, held, note, copy = paused()
    target = os.path.join(r.dir, "target")
    with open(target, "w", encoding="utf-8") as fh:
        fh.write("mine")
    os.remove(copy)
    os.symlink(target, copy)  # of a paused run, so that nothing clears it before the next note
    check(denied(r.call("Agent")) and content(target) == "mine" and not os.path.islink(copy) and content(copy) == content(note), "a link at the name of the copy is replaced, not followed")

    if os.geteuid() != 0:
        r, held, note, copy = paused()
        os.chmod(os.path.dirname(copy), 0o500)
        r.start("resume --token-cap 200k")
        check(r.err.count("was not removed") == 1 and not os.path.exists(note) and r.call("Agent") == {}, "a copy that can not be removed is said once, and the run goes on", r.err)
        os.chmod(os.path.dirname(copy), 0o700)
        r, held, note, copy = paused()
        os.chmod(os.path.dirname(copy), 0o500)
        time.sleep(0.05)
        r.start("new y")
        r.state(phase="0", phase_history=[{"phase": "0", "started_at": "2026-02-02T00:00:00Z"}])
        check(r.call() == {} and r.err.count("was not removed") == 1, "also once when a new run begins", r.err)
        os.chmod(os.path.dirname(copy), 0o700)
        r, held, note, copy = paused()
        first = content(note)
        os.chmod(note, 0o400)
        r.reply(3000)
        check(denied(r.call("Agent")) and content(note) == first and content(copy) == first, "when the first note can not be written again, the copy keeps the same text", (content(note), content(copy)))
        r, held, note, copy = paused()
        os.chmod(os.path.dirname(note), 0o500)
        r.start("resume --token-cap 200k")
        check(os.path.exists(note) and os.path.exists(copy) and r.call("Agent") == {}, "when the first note can not be removed, the copy stays with it, and the run goes on", (os.path.exists(note), os.path.exists(copy)))
        os.chmod(os.path.dirname(note), 0o700)

    r = Run(phase="2")
    git = ["git", "-C", r.work, "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "commit", "-q", "--allow-empty", "-m", "x"], check=True)
    spec = importlib.util.spec_from_file_location("record_run", os.path.join(ROOT, "scripts", "record-run.py"))
    runs = importlib.util.module_from_spec(spec)
    sys.modules["record_run"] = runs
    spec.loader.exec_module(runs)
    first = runs.code_fingerprint(pathlib.Path(r.work))
    r.start("new x --token-cap 1k")
    r.reply(5000)
    check(denied(r.call()) and runs.code_fingerprint(pathlib.Path(r.work)) == first, "the copy does not make a recorded check look out of date")
    with open(os.path.join(ROOT, "hooks", "scripts", "post-state-write.sh"), encoding="utf-8") as fh:
        body = re.search(r"^_ratchet_dirty\(\) \{.*?^\}\n", fh.read(), re.M | re.S).group(0)
    with open(os.path.join(r.work, ".conductor-cache", ".TOKEN-CAP-PAUSED.txt.0123456789abcdef"), "w", encoding="utf-8") as fh:
        fh.write("half")
    check(runs.code_fingerprint(pathlib.Path(r.work)) == first, "nor does the file it is written as")
    dirty = ["bash", "-c", body + '_ratchet_dirty "$1"', "x", r.work]
    clean = subprocess.run(dirty, capture_output=True).returncode
    below = os.path.join(r.work, "a", "child", ".conductor")
    os.makedirs(below)
    with open(os.path.join(below, "TOKEN-CAP-PAUSED.txt"), "w", encoding="utf-8") as fh:
        fh.write("PAUSED")
    check(runs.code_fingerprint(pathlib.Path(r.work)) == first, "the copy of a project in a folder below does not change the fingerprint either")
    check(subprocess.run(dirty, capture_output=True).returncode == 1, "nor does that one count as a change to commit")
    near = os.path.join(r.work, "a", "x.conductor")
    os.mkdir(near)
    with open(os.path.join(near, "TOKEN-CAP-PAUSED.txt"), "w", encoding="utf-8") as fh:
        fh.write("x")
    check(runs.code_fingerprint(pathlib.Path(r.work)) != first and subprocess.run(dirty, capture_output=True).returncode == 0, "the same name in a folder of another name counts in both")
    os.remove(os.path.join(near, "TOKEN-CAP-PAUSED.txt"))
    with open(os.path.join(r.work, ".conductor", "other.txt"), "w", encoding="utf-8") as fh:
        fh.write("x")
    check(clean == 1 and subprocess.run(dirty, capture_output=True).returncode == 0, "nor does it count as a change to commit; another file there does", clean)


def the_right_run():
    r = Run(phase="7", tier="MAJOR", workflow_status="completed")
    time.sleep(0.05)
    r.hook("UserPromptSubmit", prompt="/conductor-dev:conduct --token-cap 1k new x")
    r.reply(5000)
    check(denied(r.call()) and r.data().get("cap_source") == "your --token-cap", "the cap also counts before the word new; the state of an earlier run is not this run's")
    r.start("new y")
    check(r.call() == {} and not os.path.exists(os.path.join(r.work, ".conductor-cache", "TOKEN-CAP-PAUSED.txt")), "a new run takes the note of the paused one away")
    r = Run(tier="MAJOR", phase="3")
    time.sleep(0.05)
    r.hook("UserPromptSubmit", prompt="/conductor-dev:conduct new x")
    r.reply(1000)
    r.call()
    check(r.cap() == 120_000_000, "the tier of an earlier run sets no cap", r.cap())
    r.state(tier="TRIVIAL")
    r.call()
    check(r.cap() == 10_000_000, "the run's own tier does, and a smaller one lowers it", r.cap())
    r.state(tier="MAJOR")
    r.start("resume")
    check(r.cap() == 10_000_000, "a bare resume does not raise it", r.cap())
    r.state(tier=["x"])
    check(r.call() == {} and "not counted" not in r.err, "an odd tier does no harm", r.err)
    os.remove(os.path.join(r.work, "conductor-state.json"))
    r.reply(20_000_000)
    check(r.call("Agent") == {}, "after /conduct reset nothing is paused")
    r = Run()
    r.start("new x --token-cap 1k")
    r.reply(5000)
    inner = os.path.join(r.work, "inner")
    os.makedirs(os.path.join(inner, ".git"))
    outer, r.work = r.work, inner
    r.start("new y")
    r.reply(700)
    check(r.total() == 700, "a repository inside another project has its own count", r.total())
    r.work = outer
    check(denied(r.call()), "and the outer run stays as it was")
    r = Run(phase="2")
    r.start(setting="60 M")
    r.reply(1000)
    check("CONDUCTOR_TOKEN_CAP is not a cap" in r.start("resume", setting="60 M").get("systemMessage", ""), "a CONDUCTOR_TOKEN_CAP that is no number is named")


def one_cap():
    """The cap on the screen is the cap that holds, and it belongs to one run."""
    r = Run(tier="TRIVIAL", phase="0", run_mode={"mode": "interactive"})
    r.start()
    r.call()
    check("Token cap: 120.0M (the default for STANDARD)" in r.run("estimate", "--tier", "STANDARD") and r.cap() == 120_000_000, "the first estimate names the tier of the run", r.cap())
    text = r.run("estimate", "--tier", "MAJOR")
    check("Token cap: 120.0M (the default for STANDARD)" in text and "Token cap: 200" not in text and r.cap() == 120_000_000, "a tier raised later: the estimate shows the cap that still holds", text)
    said = answer(r, "Smaller tier: MINOR")["hookSpecificOutput"]["additionalContext"]
    check("40.0M (the default for MINOR)" in said and r.cap() == 40_000_000, "the answer 'smaller tier' lowers the cap at once", said)
    r.reply(41_000_000)
    r.call()
    r.run("estimate", "--tier", "STANDARD")
    check(r.cap() == 40_000_000 and denied(r.call()), "and an estimate at the cap raises nothing")
    r = Run()
    r.start()
    r.reply(11_000_000)
    r.call()
    r.run("estimate", "--tier", "TRIVIAL")
    check(denied(r.call()), "tokens count before there is a state file too")
    with open(os.path.join(ROOT, "docs", "TOKEN-BUDGET.md"), encoding="utf-8") as fh:
        doc = fh.read()
    for tier, cap in (("TRIVIAL", 10), ("MINOR", 40), ("STANDARD", 120), ("MAJOR", 200)):
        r = Run()
        r.start()
        text = r.run("estimate", "--tier", tier)
        check(r.cap() == cap * 1_000_000 and f"{cap}.0M (the default for {tier})" in text and f"{tier} {cap}M" in doc, f"default cap of {tier}, in the script and in the docs", text)
    check("90 to 440 million" in text and "200M is inside this range" in text and "resume --token-cap" in text and "not on top" in text, "a default cap inside the range is named as such", text)
    check("70 to 114M" in Run().run("estimate", "--tier", "STANDARD"), "the simulated figure is shown as one")
    r = Run()
    r.start("new x --token-cap 5M", setting="7M")
    r.reply(6_000_000)
    check(denied(r.call(setting="7M")), "the typed cap wins over the environment")
    r = Run()
    r.start("new add a --token-cap flag to the tool --token-cap 60M")
    check(r.cap() == 60_000_000, "the last --token-cap is the user's", r.cap())
    check(r.start("new x --token-cap 60").get("decision") == "block", "60 is not taken as sixty tokens")
    r = Run()
    shown = r.start("build a todo app --token-cap 60M").get("systemMessage", "")
    check("60.0M" in shown and r.cap() == 60_000_000, "a plain description starts a run too", shown)
    for text in ("status", "reset", "skill publish x"):
        check(Run().start(text) == {}, f"no run, no estimate: {text}")
    check(Run(phase="2").start("add requirement REQ-050") == {}, "a directive for a run at work starts none")
    r = Run(phase="2")
    r.start("new x --token-cap 1k")
    r.reply(5000)
    held = denied(r.call())
    child = os.path.join(r.work, "child")
    os.mkdir(child)
    outer, r.work = r.work, child
    r.start("new y --token-cap 9M")
    r.reply(700)
    check(r.data().get("total") == 700 and r.data().get("cap") == 9_000_000, "a new run below another project has its own record", r.data())
    r.work = outer
    check(held and denied(r.call()), "and the one above keeps its count and its cap")
    r = Run(phase="2")
    r.start("new x --token-cap 100k")
    r.reply(200_000)
    held = denied(r.call())
    time.sleep(0.05)
    r.hook("UserPromptSubmit", prompt="/conductor-dev:conduct new --prd missing.md")
    r.hook("UserPromptSubmit", prompt="/conductor-dev:conduct resume")
    note = os.path.join(r.work, ".conductor-cache", "TOKEN-CAP-PAUSED.txt")
    there = os.path.exists(note)
    check(held and there and r.cap() == 100_000 and (r.total() or 0) >= 200_000 and denied(r.call()), "a `new` that never began (a refused PRD) loses nothing: resume finds the paused run", r.data())
    for done in ({"phase": "7", "current_step": {"status": "completed"}}, {"workflow_complete": True}, {"workflow_status": "completed"}):
        r = Run(phase="2")
        r.start()
        r.reply(10_000)
        r.state(**done)
        r.call()
        r.reply(5_000_000)
        r.call()
        check(r.total() == 10_000, f"the count of a finished run stands still: {done}", r.total())


def at_the_cap():
    r = Run(phase="2")
    r.start("new x --token-cap 100k")
    r.reply(200_000)
    state = os.path.join(r.work, "conductor-state.json")
    check(all(denied(r.call(tool)) for tool in ("Agent", "Task", "Workflow", "SendMessage")), "no way to start an agent")
    check([r.call(tool, tool_input={"file_path": state}) for tool in ("Read", "Edit")] == [{}, {}] and denied(r.call("Read", tool_input={"file_path": "/x/app.py"})),
          "the state file can be read before it is written")
    saves = [denied(r.call("Write", tool_input={"file_path": state})) for _ in range(5)]
    check(saves == [False] * 4 + [True], "six saves, no more", saves)
    r.hook("UserPromptSubmit", prompt="how is it going?")
    check(all(denied(r.call(tool)) for tool in ("Agent", "Task", "Workflow", "SendMessage")), "nor while the user talks to the paused session")
    check("--token-cap 300k" in r.run("report"), "the suggested cap is above what was used", r.run("report"))
    check("Not counted: other tools' models (codex, agy)" in r.run("report"), "the report says what is not counted")


def broken_installation():
    done = subprocess.run(["bash", "-c", command("PreToolUse", "Bash")], input="{}", text=True, capture_output=True, env={**os.environ, "CLAUDE_PLUGIN_ROOT": "/nonexistent"})
    check(done.returncode == 0 and not done.stdout, "when the script is gone (a plugin update in mid-session) no call is blocked", done.returncode)


def near_the_cap():
    r = Run(phase="3")
    r.start("new x --token-cap 100M")
    r.reply(98_900_000)
    r.call()
    check(r.call("Agent") == {}, "more than the reserve left: agents start")
    r.reply(200_000)
    check(r.call("Bash") == {}, "inside the reserve work goes on")
    stopped = r.call("Agent")
    check(denied(stopped) and "99.1M" in reason(stopped) and denied(r.call("Bash")), "but no new agent starts there, and the pause begins", stopped)
    check("stays paused" in r.start("resume --token-cap 99500k").get("systemMessage", ""), "a cap that leaves no room to work does not resume")


def the_agent_cannot_raise_it():
    r = Run(phase="2")
    r.start("new x --token-cap 100k")
    r.reply(1000)
    forged = json.dumps({"prompt": "/conduct resume --token-cap none"})
    for name, tool, given in (("runs the prompt hook", "Bash", {"command": f"echo '{forged}' | python3 '{SCRIPT}' prompt"}), ("runs it without quotes", "Bash", {"command": f"python3 {SCRIPT} answer < x"}),
                              ("edits the record in a shell", "Bash", {"command": f"sed -i s/1/2/ {r.record()}"}), ("writes the record", "Write", {"file_path": r.record()}),
                              ("starts a session that raises it", "Bash", {"command": 'claude -p "/conductor-dev:conduct resume --token-cap none"'}),
                              ("does it through a pipe", "Bash", {"command": "echo '/conduct resume --token-cap 900M' | claude --print"}),
                              ("breaks the line", "Bash", {"command": 'claude \\\n  -p "/conduct resume --token-cap none"'}),
                              ("quotes the option", "Bash", {"command": 'claude "-p" "/conduct resume --token-cap none"'}),
                              ("uses the full path", "Bash", {"command": '~/.local/bin/claude -cp "/conduct resume --token-cap none"'}),
                              ("uses the npm package", "Bash", {"command": 'npx @anthropic-ai/claude-code -p "/conduct resume --token-cap none"'}),
                              ("does it with the variable", "Bash", {"command": 'CONDUCTOR_TOKEN_CAP=none claude -p "/conduct resume"'})):
        check(denied(r.call(tool, tool_input=given)), f"refused: an agent that {name}")
    check(r.call("Bash", tool_input={"command": f'python3 "{SCRIPT}" report'}) == {} and r.call("Bash", tool_input={"command": f"python3 {SCRIPT} estimate --tier MINOR"}) == {}, "its own two commands are allowed")
    check(r.call("Bash", tool_input={"command": "grep -rn 'conduct resume --token-cap' docs"}) == {} and r.call("Bash", tool_input={"command": 'claude -p "check this file"'}) == {},
          "reading about the flag and an ordinary nested call are allowed")
    check(r.call("Bash", tool_input={"command": "cd ~/.claude/work && mkdir -p out && grep -n -- --token-cap commands/conduct.md > out/x"}) == {},
          "a folder called .claude, `mkdir -p` and the file conduct.md do not make a nested call")
    subprocess.run([sys.executable, SCRIPT, "prompt"], input=json.dumps({"session_id": "s1", "prompt": "/conduct resume --token-cap 9M"}), text=True, cwd=r.work, env=r.variables(), capture_output=True)
    check(r.cap() == 9_000_000, "KNOWN LIMIT, asserted as it is (docs/TOKEN-BUDGET.md): the same thing hidden in a script file does raise it")


def leaves_the_project_alone():
    r = Run(phase="2")
    before = sorted(os.listdir(r.work))
    r.start()
    r.reply(1000)
    r.call()
    r.run("report")
    with open(r.record(), encoding="utf-8") as fh:
        text = fh.read()
    check("secret-name" not in text and "/work" not in text and os.path.basename(r.dir) not in text and os.stat(r.record()).st_mode & 0o777 == 0o600
          and os.stat(os.path.dirname(r.record())).st_mode & 0o777 == 0o700, "the record holds no names and no paths, and only the user can read it", text)
    folder = os.path.dirname(os.path.dirname(r.record()))
    for name, days in (("a" * 32, 31), ("b" * 32, 29), ("other", 31)):
        os.mkdir(os.path.join(folder, name))
        for file in ("token-use.json", "token-use.json.lock"):
            with open(os.path.join(folder, name, file), "w", encoding="utf-8") as fh:
                fh.write("{}")
            os.utime(os.path.join(folder, name, file), (time.time() - days * 86400,) * 2)
    r.start()
    left = set(os.listdir(folder))
    check("a" * 32 not in left and {"b" * 32, "other"} <= left and len(left) == 3,
          "a record not used for 30 days is removed, nothing else is", left)
    for name in ("b" * 32, "other"):
        for file in ("token-use.json", "token-use.json.lock"):
            os.remove(os.path.join(folder, name, file))
    check(sorted(os.listdir(r.work)) == before and os.path.exists(r.record()), "the count writes nothing in the project, so an older release gate finds nothing new", os.listdir(r.work))


def a_long_pause():
    r = Run(phase="2")
    r.start("new a thing --token-cap 5M")
    r.reply(1000)
    r.call()
    before = r.data()
    os.utime(r.record(), (time.time() - 31 * 86400,) * 2)
    r.start("resume")
    after = r.data()
    check(before.get("total") == 1000 and all(after.get(k) == before.get(k) for k in ("total", "cap")) and "At least" not in r.run("report"),
          "a run resumed after more than 30 days keeps its count and the user's cap", (before, after))


def old_records():
    r, other = Run(phase="2"), Run()
    r.start("new a thing --token-cap 5M")
    r.reply(1000)
    r.call()
    before, path = r.data(), r.record()
    with open(path, encoding="utf-8") as fh:
        rec = {**json.load(fh), "caps": {}, "paused": None}
    folder, over = os.path.dirname(os.path.dirname(path)), {**rec, "done": True}
    cases = {"finished": (over, False), "unreadable": ("{broken", False), "nested too deep": ("[" * 200000, False), "open": (rec, True), "paused": ({**over, "paused": {"at": "x"}}, True),
             "a cap the user typed": ({**over, "caps": {"prompt": 5000000}}, True), "no cap, typed": ({**over, "caps": {"prompt": 0}}, True),
             "an open run before it": ({**over, "before": rec}, True), "finished, and in use": (over, True)}
    names = {name: f"{n:032x}" for n, name in enumerate(cases)}
    for name, (body, _) in cases.items():
        os.mkdir(os.path.join(folder, names[name]))
        with open(os.path.join(folder, names[name], "token-use.json"), "w", encoding="utf-8") as fh:
            fh.write(body if isinstance(body, str) else json.dumps(body))
        open(fh.name + ".lock", "w").close()
    for one in glob.glob(os.path.join(folder, "*", "token-use.json")):
        os.utime(one, (time.time() - 31 * 86400,) * 2)
    other.dir, other.work = r.dir, os.path.join(r.dir, "other")  # another project of the same user
    os.mkdir(other.work)
    with open(os.path.join(folder, names["finished, and in use"], "token-use.json.lock"), "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        other.start(session="s2")
    left = os.listdir(folder)
    for name, (_, kept) in cases.items():
        check((names[name] in left) is kept, f"a new run after 31 days {'keeps' if kept else 'removes'} the record of another project: {name}")
        with contextlib.suppress(OSError):
            os.remove(os.path.join(folder, names[name], "token-use.json"))
    r.start("resume")
    after = r.data()
    check(before.get("cap") == 5_000_000 and all(after.get(k) == before.get(k) for k in ("total", "cap")),
          "a new run in another project leaves an old open run its count and the user's cap", (before, after))


def never_stops_a_build():
    r = Run(phase="2", run_mode={"mode": "unattended", "session_id": "s1"})
    r.reply(500)
    check(r.call() == {} and r.code == 0, "a run that began without a record is picked up")
    r.reply(1500)
    check(r.total() == 1500 and "At least" in r.run("report"), "and counts from there, saying so", r.total())
    with open(r.record(), "w", encoding="utf-8") as fh:
        fh.write("{broken")
    check(r.call() == {} and r.code == 0, "a broken record does not stop the call")
    r.reply(1500)
    r.call()
    check("unreadable" in r.run("report"), "and is reported", r.run("report"))
    for raw in ("", "[]", "{broken"):
        check(r.call(raw=raw) == {} and r.code == 0 and "not counted" in r.err, f"input {raw!r}: the call goes on, with a line on stderr", r.err)
    with open(r.path(), "a", encoding="utf-8") as fh:
        fh.write('{"type":"assistant","message":{"id":"y","usage":{"output_tokens":Infinity}}}\n' + '{"usage":' * 100000 + "\n")
        fh.write('{"type":"assistant","message":{"id":"x","usage":"?"}}\n{"usage"\n[1,"usage"]\n')
    before = r.total()
    r.reply(100)
    check(r.call() == {} and r.code == 0 and r.total() == (before or 0) + 100, "odd transcript lines are skipped")
    r = Run(phase="2")
    r.start("new x --token-cap 1k")
    r.reply(5000)
    r.state(workflow_status="completed")
    check(r.call() == {} and r.code == 0, "a finished run is not paused")
    r = Run(phase="2")
    os.symlink(r.dir, os.path.join(r.work, ".conductor-cache"))
    r.start("new x --token-cap 1k")
    r.reply(5000)
    check(denied(r.call()) and not os.path.exists(os.path.join(r.dir, "TOKEN-CAP-PAUSED.txt")), "a linked folder is not written to, and the pause holds")
    r = Run(phase="2")
    check(r.call() == {} and r.code == 0 and not os.path.exists(r.record()), "a session that runs no workflow leaves no trace")
    check("unknown" in r.run("report"), "without a record the report says unknown")


def a_new_that_never_began():
    """`new` with a refused PRD: no state file of its own ever appears."""
    r = Run()
    r.start("new --prd missing.md")
    r.hook("UserPromptSubmit", prompt="fix the typo in app.py")
    r.reply(130_000_000)
    check(r.call("Edit", tool_input={"file_path": "/x/app.py"}) == {}, "an ordinary session after a refused `new` is never paused")
    r = Run()
    r.start("new x --token-cap 1M")
    r.hook("UserPromptSubmit", prompt="the second one")
    r.reply(400_000)
    r.call()
    r.state()
    r.call()
    r.reply(1_100_000)
    check(denied(r.call()) and r.cap() == 1_000_000 and r.total() == 1_100_000, "a run that begins after a typed answer keeps its cap and counts from its first save", r.data())
    check("At least" in r.run("report"), "and the report says that something is missing")
    r = Run()
    r.start("new x --token-cap 1M")
    r.hook("UserPromptSubmit", prompt="the second one")
    r.run("estimate", "--tier", "MINOR")
    r.reply(1_100_000)
    check(denied(r.call()), "the estimate shows that the run is on: it counts before the first save")

    begun = [{"phase": "0", "started_at": "2026-01-01T00:00:00Z"}]
    r = Run()
    r.start("new x --token-cap 100k")
    r.state(phase="2", phase_history=begun)
    r.call()
    r.start("resume", session="s2")
    r.reply(200_000)
    held = denied(r.call())
    note = os.path.join(r.work, ".conductor-cache", "TOKEN-CAP-PAUSED.txt")
    time.sleep(0.05)
    for name in ("missing.md", "missing2.md"):
        r.hook("UserPromptSubmit", prompt=f"/conductor-dev:conduct new --prd {name}")
        check(held and os.path.exists(note), f"a refused `new` leaves the note of the paused run, which the release gate reads: {name}")
    check(denied(r.call("Agent", session="s2")) and denied(r.call("Bash", session="s2")), "another session of the paused run stays paused")
    r.hook("UserPromptSubmit", prompt="then go on with the old one")
    check(r.call("Bash") == {} and denied(r.call("Agent")), "back in the paused run: the user can talk, agents stay off")
    r.state(phase="2", phase_history=begun)
    check(denied(r.call("Agent")) and os.path.exists(note), "a save of the old run is not the start of the new one")
    check("PAUSED" in r.run("report") and r.cap() == 100_000, "the report shows the paused run", r.data())
    r.hook("UserPromptSubmit", prompt="/conductor-dev:conduct resume")
    check(r.cap() == 100_000 and denied(r.call("Agent")), "two refused `new` lose nothing", r.data())
    time.sleep(0.05)
    r.hook("UserPromptSubmit", prompt="/conductor-dev:conduct new y")
    r.state(phase="0", phase_history=[{"phase": "0", "started_at": "2026-02-02T00:00:00Z"}])
    check(r.call("Agent") == {} and not os.path.exists(note) and r.cap() == 120_000_000, "a `new` that begins takes the note away and has its own cap", r.data())


def no_way_out_after_a_refused_new():
    """A paused run stays paused whatever its agent does after a refused `new` and a message."""
    for name, history in (("with its first phase recorded", {"phase_history": [{"phase": "0", "started_at": "2026-01-01T00:00:00Z"}]}), ("without a phase history", {})):
        r = Run()
        r.start("new x --token-cap 1M")
        r.state(phase="2", **history)
        r.reply(2_000_000)
        held = denied(r.call())
        time.sleep(0.05)
        r.hook("UserPromptSubmit", prompt="/conductor-dev:conduct new --prd missing.md")
        r.hook("UserPromptSubmit", prompt="hello")
        r.run("estimate", "--tier", "MAJOR")
        check(held and denied(r.call("Agent")) and r.cap() == 1_000_000 and r.total() == 2_000_000, f"a paused run {name}: the estimate command does not lift the pause", r.data())
        r.state(phase="3", **history)
        note = os.path.join(r.work, ".conductor-cache", "TOKEN-CAP-PAUSED.txt")
        check(denied(r.call("Agent")) and r.cap() == 1_000_000 and os.path.exists(note), f"a paused run {name}: nor does its next save", r.data())
        r.state(phase="0", phase_history=[{"phase": "0", "started_at": "2026-02-02T00:00:00Z"}])
        check(r.call("Agent") == {} and not os.path.exists(note), f"a paused run {name}: the first save of a new run does")


def damaged_then_repaired():
    """A state file that is damaged when `new` is refused and repaired later is still the paused run."""
    begun = [{"phase": "0", "started_at": "2026-01-01T00:00:00Z"}]
    for name, broken_first in (("before a refused `new`", True), ("between two refused `new`", False)):
        r = Run()
        r.start("new x --token-cap 1M")
        r.state(phase="2", phase_history=begun)
        r.reply(2_000_000)
        held = denied(r.call())
        time.sleep(0.05)
        for broken in (broken_first, True):
            if broken:
                with open(os.path.join(r.work, "conductor-state.json"), "w", encoding="utf-8") as fh:
                    fh.write('{"tier": ')
            r.hook("UserPromptSubmit", prompt="/conductor-dev:conduct new --prd missing.md")
        r.hook("UserPromptSubmit", prompt="hello")
        r.state(phase="2", phase_history=begun)
        note = os.path.join(r.work, ".conductor-cache", "TOKEN-CAP-PAUSED.txt")
        check(held and denied(r.call("Agent")) and r.cap() == 1_000_000 and os.path.exists(note), f"a state file damaged {name} and then repaired: the run stays paused", r.data())
        r.state(phase="0", phase_history=[{"phase": "0", "started_at": "2026-02-02T00:00:00Z"}])
        check(r.call("Agent") == {} and not os.path.exists(note), f"a state file damaged {name}: a new run still starts")


def the_nested_check_is_fast():
    """The hook has 10 seconds; long commands must not use them up."""
    spec = importlib.util.spec_from_file_location("token_budget_words", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    for text in ("claude ", "claude -x ", "claude --token-cap /conduct ", "/conduct --token-cap claude ", "/aaaa-", " -p --token-cap /conduct "):
        began = time.perf_counter()
        module.nested((text * 400_000)[:400_000])
        took = time.perf_counter() - began
        check(took < 1, f"400 KB of {text!r} are read in under a second", took)


def a_damaged_state_file():
    r = Run(phase="2")
    r.start("new x --token-cap 100k")
    r.reply(200_000)
    held = denied(r.call())
    state = os.path.join(r.work, "conductor-state.json")
    for text in ('{"tier":', "", "[]"):
        with open(state, "w", encoding="utf-8") as fh:
            fh.write(text)
        check(held and denied(r.call()), f"a state file that cannot be read does not lift the pause: {text!r}")
    os.remove(state)
    check(r.call() == {}, "a reset does")
    r = Run(phase="2")
    r.start("new x --token-cap 100k")
    r.reply(10_000)
    r.state(workflow_status="completed")
    r.call()
    with open(os.path.join(r.work, "conductor-state.json"), "w", encoding="utf-8") as fh:
        fh.write("{")
    r.reply(200_000)
    check(r.call() == {}, "a finished run stays finished when its state file is damaged later")


def odd_transcripts():
    r = Run(phase="2")
    r.start()
    r.reply(1000, message="same", lines=9)
    r.call()
    os.remove(r.path())
    r.reply(300)
    check(r.total() == 1300, "a transcript that became shorter is read from its start", r.total())


def a_held_lock():
    r = Run(phase="2")
    r.start()
    r.reply(1000)
    r.call()
    with open(r.record() + ".lock", "w", encoding="utf-8") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        began = time.time()
        r.call(session="other")
        check(time.time() - began < 1.5, "another session in the folder does not wait for the record", time.time() - began)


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
    check(emitter.SEVERITY_BY_EVENT.get("workflow.tier_classified") == "info", "with a severity")
    check(events(first, {**first, "current_phase": {"number": 1}}) == [], "the same tier is no second event")
    sent = events(first, {**first, "tier": "MAJOR"})
    check(len(sent) == 1 and sent[0]["from_tier"] == "MINOR" and sent[0]["tier"] == "MAJOR", "a changed tier is an event with the old one", sent)


for part in (a_new_that_never_began, damaged_then_repaired, the_nested_check_is_fast, no_way_out_after_a_refused_new, a_damaged_state_file, odd_transcripts, a_held_lock, tier_event, the_right_run, a_long_pause, old_records, one_cap, at_the_cap, broken_installation, near_the_cap, the_agent_cannot_raise_it, leaves_the_project_alone, counting, before_the_run, question, pause, the_copy_of_the_note, never_stops_a_build):
    try:
        part()
    except Exception as exc:
        check(False, f"{part.__name__} ran to its end", f"{type(exc).__name__}: {exc}")
print(f"{sum(results)} passed, {len(results) - sum(results)} failed")
sys.exit(0 if all(results) else 1)
