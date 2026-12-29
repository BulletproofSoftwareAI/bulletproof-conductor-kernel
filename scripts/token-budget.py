#!/usr/bin/env python3
"""token-budget.py: what a conductor run costs in tokens, and a cap the user sets (docs/TOKEN-BUDGET.md).

  prompt     UserPromptSubmit hook. On `/conduct new|resume`: starts or joins the count, reads
             `--token-cap 60M` from the user's own prompt, shows the estimate and the cap.
  guard      PreToolUse hook. Counts what is new in the transcripts, warns once at 80% of the cap and
             pauses the run at the cap. A phase over its own budget gives one ESCALATE; with a person
             there, no new agent starts until they answered. It never changes a gate, a check or the state file.
  answer     PostToolUse hook on AskUserQuestion. The answer to "Token cap" can only lower the cap; one to
             "Phase budget" lets agents start again.
  estimate   --tier TIER   Prints the estimate, the cap, the budget per phase, and whether to ask the user about the cap.
  report     [--json]      Prints the tokens per phase.
  reviewer   PROJECT       Adds the use of a validation by a separate Claude; claude-validate.py calls it, JSON on stdin.

Tokens are read from Claude Code's own transcripts: the session's file and its subagents' files, each
reply once. A cap saves tokens; it is not a security control. If counting fails the number is unknown and
the build goes on: the hooks exit 0, except for a --token-cap that is not a number, which stops the prompt.
"""

import contextlib
import fcntl
import glob
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
RECORD, NOTE = "token-use.json", os.path.join(".conductor-cache", "TOKEN-CAP-PAUSED.txt")
COPY = "token-cap-status.out"  # in .conductor/runs, for a status page that runs as another user; JSON. record-run.py reserves
# the name. Not .json: conductor-dev takes every other .json there for the record of a check.
MOMENT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z")  # what now() writes
FIELDS = ("cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens", "input_tokens")
LABELS = ("re-read context", "new context", "new text", "uncached input")
FINISHED = {"completed", "complete", "released", "failed", "cancelled", "stopped"}
SAVES = {"conductor-state.json", "workflow-state.json", "BRD-tracker.json", "claude_progress.txt"}
STARTS = ("Agent", "Task", "Workflow", "SendMessage")
RESERVE = 1_000_000  # no new agent this close to the cap (at most a tenth of it), so that closing the run fits below it
STOPS = ("TaskStop", "KillShell", "KillBash")  # ending background work is always allowed
WRAP_UP = 6  # saves each agent still gets at the cap, and refused replies before it is stopped
OTHERS = {"status", "reset", "validate", "workflow", "rc", "agent-status", "agent-suspend", "agent-unsuspend", "refresh-skill-index", "skill",
          "promote-skill", "promote-skill-patch"}  # subcommands of /conduct that start no run
COMMAND = re.compile(r"\s*/((?:[\w-]+:)?conduct)\b(.*)", re.S)
REVIEWER_GAP = "a validation by a separate Claude was stopped or gave no usage, so its tokens are not counted"
KEEP_DAYS = 30  # the record of a finished run that nobody used for this long is removed when a new run starts
OVER = "The count can end above the cap: 0.5M on one measured run, more with agents still at work."
OWN = re.compile(r"token-use\.json|token-budget\.py[\"']?\s+(?:prompt|guard|answer)\b")
CLAUDE = re.compile(r"(?<![\w.-])claude(?:-code)?(?![\w./-])")  # the program, not a folder such as ~/.claude
PRINT = re.compile(r"[\s\"'](?:-[a-z]{0,6}p|--print)\b")
CONDUCT = re.compile(r"(?:^|[\s\"'])/(?:[\w-]{1,40}:)?conduct\b(?!\.)")
PLAN = "What share of your plan this is cannot be shown: Claude Code does not tell a plugin."


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_cap(text):
    """'60M', '800k' or '60000000' as a number, 0 for 'none', None when it is not a cap (as '60', surely meant as 60M)."""
    if text.lower() == "none":
        return 0
    found = re.fullmatch(r"(\d{1,12}(?:\.\d{1,3})?)([kKmM]?)", text)
    value = int(float(found[1]) * {"": 1, "k": 1e3, "m": 1e6}[found[2].lower()]) if found else 0
    return value if value >= 1000 else None


def show(tokens):
    return f"{tokens / 1e6:.1f}M" if tokens >= 1e6 else f"{tokens / 1e3:.0f}k" if tokens >= 1e3 else str(tokens)


def above(start, *names):
    """The nearest directory from start upwards that holds one of the files, else None."""
    here = os.path.abspath(start)
    while True:
        if any(os.path.isfile(os.path.join(here, name)) for name in names):
            return here
        if os.path.dirname(here) == here:
            return None
        here = os.path.dirname(here)


def folder_of(project):
    """Where the project's record is: in the user's cache, never in the project, where release gates count files."""
    base = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "conductor-kernel", "token-use", hashlib.sha256(project.encode()).hexdigest()[:32])


def counted(project):
    return os.path.exists(os.path.join(folder_of(project), RECORD))


def home(event, new=False):
    """The project whose record belongs to this event: the nearest one up to the repository's top, else (and for a new run) the session's."""
    start = here = os.path.realpath(os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or ".")
    while not new and not counted(here):
        if os.path.dirname(here) == here or os.path.lexists(os.path.join(here, ".git")):
            return start
        here = os.path.dirname(here)
    return here


def read_state(event, since=0):
    """The run's state file. One last written before `since` belongs to an earlier run."""
    for start in (event.get("cwd") or ".", os.environ.get("CLAUDE_PROJECT_DIR") or "."):
        where = above(start, "conductor-state.json", "workflow-state.json")
        for name in ("conductor-state.json", "workflow-state.json") if where else ():
            with contextlib.suppress(OSError, ValueError), open(os.path.join(where, name), encoding="utf-8") as fh:
                state = json.load(fh)
                if isinstance(state, dict) and os.fstat(fh.fileno()).st_mtime >= since:
                    return state
    return {}


def part(state, name):
    return state[name] if isinstance(state.get(name), dict) else {}


def finished(state):
    return (state.get("workflow_complete") is True
            or str(state.get("workflow_status") or state.get("status") or "").lower() in FINISHED
            or str(part(state, "current_phase").get("number")) == "7" and part(state, "current_step").get("status") == "completed")


def state_there(event, since):
    """Whether a state file of this run exists, readable or not: a damaged one is no reset."""
    for start in (event.get("cwd") or ".", os.environ.get("CLAUDE_PROJECT_DIR") or "."):
        where = above(start, "conductor-state.json", "workflow-state.json")
        for name in ("conductor-state.json", "workflow-state.json") if where else ():
            with contextlib.suppress(OSError):
                if os.path.getmtime(os.path.join(where, name)) >= since:
                    return True
    return False


def closed(rec, state, event):
    """The run is over: finished and counted to its end, or reset by the user (its state file is gone)."""
    return bool(rec.get("done") and (finished(state) or not state)
                or rec.get("begun") and not state and not state_there(event, rec.get("since", 0)))


def nested(command):
    """Whether a shell command starts another session that could change the cap. Plain searches: the hook's time is short."""
    if "--token-cap" not in command and "CONDUCTOR_TOKEN_CAP" not in command:
        return False
    program = CLAUDE.search(command)
    return bool(program and PRINT.search(command, program.end()) and CONDUCT.search(command))


def run_id(state):
    """When the run entered its first phase: what tells two runs in one folder apart."""
    history = state.get("phase_history")
    first = history[0] if isinstance(history, list) and history and isinstance(history[0], dict) else {}
    return first["started_at"] if isinstance(first.get("started_at"), str) else None


def own_state(event, rec):
    """The state file, if this run wrote it. After a `new` the run before it can still save its own."""
    state = read_state(event, rec.get("since", 0))
    return {} if "before" in rec and rec.get("old") is not None and (run_id(state) or "") == rec["old"] else state


def current(rec, session, state):
    """The run that a session works in. Until a `new` has saved its first state ("before" is there), that is the run before it
    for every other session, and for its own one once the user typed something else: a refused PRD starts nothing."""
    waiting = "before" in rec and not state
    return rec["before"] if waiting and (rec.get("idle") or session not in rec["sessions"]) else rec


def wake(rec):
    if rec.pop("idle", None):
        rec["gaps"].append("what was used between your next message and the start of the work is not counted")


@contextlib.contextmanager
def record(where):
    """The record of this run, locked and saved on the way out. Yields a dict that may be empty."""
    folder = folder_of(where)
    os.makedirs(folder, mode=0o700, exist_ok=True)
    path = os.path.join(folder, RECORD)
    with open(os.open(path + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w", encoding="utf-8") as lock:
        for attempt in range(100):
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                time.sleep(0.02)
        else:
            raise TimeoutError("the record is locked")  # nothing is lost: the next call reads on from here
        rec = {}
        if os.path.exists(path):
            try:
                with open(path, encoding="utf-8") as fh:
                    rec = json.load(fh)
                rec["files"], rec["sessions"], rec["phases"], rec["seen"]
            except (ValueError, KeyError, TypeError):
                rec = fresh("an earlier record was unreadable")
        before = json.dumps(rec)
        yield rec
        after = json.dumps(rec)
        if after != before:
            fd, tmp = tempfile.mkstemp(dir=folder, prefix="token-use.", suffix=".tmp")
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(after)
            os.replace(tmp, path)


def fresh(gap=None):
    return {"started": now(), "since": 0 if gap else time.time(), "sessions": {}, "files": {}, "seen": {}, "phases": {}, "phase": "start",
            "gaps": [gap] if gap else [], "caps": {}, "paused": None, "calls": {}}


def transcripts(main):
    return [main, *glob.glob(glob.escape(main[:-len(".jsonl")]) + "/subagents/**/*.jsonl", recursive=True)]


def peek(where):
    """The record without its lock, only to see whose it is; it is replaced in one step, so it is never half written."""
    with contextlib.suppress(OSError, ValueError), open(os.path.join(folder_of(where), RECORD), encoding="utf-8") as fh:
        rec = json.load(fh)
        return rec if isinstance(rec, dict) else {}
    return {}


def skip(rec, event):
    """Read on without counting: these tokens are not the run's. Their ids are kept, so that a copy in a later file (a fork) is known."""
    kept, known = json.dumps(rec["phases"]), set(rec["seen"])
    count(rec, {}, event)
    rec["phases"] = json.loads(kept)
    for key in rec["seen"].keys() - known:
        rec["seen"][key] = 0  # known, but not the run's: run-report.py leaves it out, too


def join(rec, event):
    """Count this session from here on: what is already in its files belongs to earlier work."""
    session, main = event.get("session_id"), event.get("transcript_path") or ""
    if session and session not in rec["sessions"] and main.endswith(".jsonl"):
        count(rec, {})
        rec["sessions"][session] = 1
        skip(rec, event)


def count(rec, state, event=None):
    """Add what the transcripts gained since the last call to the phase that was running.

    A hook reads its own session; without an event every session of the run is read, found by its id. The record
    holds ids, no paths: a path would name the project.
    """
    places = glob.escape(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude"))
    mains = [event["transcript_path"]] if event else [
        path for session in rec["sessions"] for path in glob.glob(f"{places}/projects/*/{glob.escape(session)}.jsonl")]
    for main in mains:
        for path in transcripts(main):
            key_of_file = os.path.basename(main)[:-len(".jsonl")] + path[len(main) - len(".jsonl"):]
            try:
                with open(path, "rb") as fh:
                    if os.fstat(fh.fileno()).st_size < rec["files"].get(key_of_file, 0):
                        rec["files"][key_of_file] = 0  # written anew: read it again, the ids keep replies from counting twice
                    fh.seek(rec["files"].get(key_of_file, 0))
                    new = fh.read()
            except OSError:
                continue  # not written yet, or cleaned up: what was counted stays counted
            new = new[:new.rfind(b"\n") + 1]
            rec["files"][key_of_file] = rec["files"].get(key_of_file, 0) + len(new)
            for line in new.split(b"\n"):
                if b'"usage"' not in line and b'"compactMetadata"' not in line:
                    continue
                with contextlib.suppress(Exception):  # one odd line never stops the count
                    entry = json.loads(line)
                    if entry.get("subtype") == "compact_boundary":  # the call that shortens a context is not in the transcript, its size is
                        key, usage = entry["uuid"], {FIELDS[0]: entry["compactMetadata"]["preTokens"]}
                    else:
                        key, usage = entry["message"]["id"], entry["message"]["usage"] if entry["type"] == "assistant" else {}
                    if key and usage and key not in rec["seen"]:
                        used = [int(usage.get(field) or 0) for field in FIELDS]
                        rec["seen"][key] = 1
                        rec["phases"][rec["phase"]] = [a + b for a, b in zip(rec["phases"].get(rec["phase"], [0] * 4), used)]
    phase = state.get("current_phase")
    number = str(phase.get("number") if isinstance(phase, dict) else phase if type(phase) in (int, float, str) else "")
    if re.fullmatch(r"[\w.-]{1,12}", number) and number != "None":
        rec["phase"] = re.sub(r"^0+(?=\d)", "", number)  # "02.5" is 2.5


def used(rec):
    return sum(sum(fields) for fields in rec["phases"].values())


def estimates():
    with open(os.path.join(ROOT, "lib", "token-estimates.json"), encoding="utf-8") as fh:
        return json.load(fh)


def cap_of(rec, tier):
    """The one place that decides the cap: the user's prompt, the environment, the user's answer, the default."""
    default = estimates()["tiers"].get(tier) or estimates()["tiers"]["STANDARD"]
    given = os.environ.get("CONDUCTOR_TOKEN_CAP", "")
    env = parse_cap(given)
    base = int(default["default_cap"] * 1e6)
    for value, source in ((rec["caps"].get("prompt"), "your --token-cap"), (env, "CONDUCTOR_TOKEN_CAP")):
        if value is not None:
            return value, source
    if rec["caps"].get("answer") and rec["caps"]["answer"] < base:
        return rec["caps"]["answer"], "your answer"
    return base, f"the default for {tier or 'STANDARD'}" + ("; CONDUCTOR_TOKEN_CAP is not a cap and was ignored" if given and env is None else "")


def group_of(phase):
    """The phase of the estimates that a phase number belongs to: 2.5 counts for 2, everything from 4 on is one.
    What is no number ("start", before the first state) is a group of its own, without a budget."""
    number = re.match(r"\d+", phase)
    return phase if not number else str(int(number[0])) if int(number[0]) < 4 else "4 and later"


def phase_budgets(limit):
    """The cap divided over the phases as the largest recorded STANDARD runs used them. No cap, no budgets."""
    high = {phase: row[1] for phase, row in estimates()["tiers"]["STANDARD"]["phases"].items() if phase != "runs"}
    return {phase: int(limit * part / sum(high.values())) for phase, part in high.items()} if limit else {}


def phase_use(rec):
    total = {}
    for phase, fields in rec["phases"].items():
        total[group_of(phase)] = total.get(group_of(phase), 0) + sum(fields)
    return total


def escalate(rec, state, limit, tool):
    """Say once per phase that it is over its budget. True when this call has got its answer.

    Every phase is looked at, not only the one that runs: the last use of a phase can show after it ended, and an
    unanswered question still holds then."""
    spent, budgets = phase_use(rec), phase_budgets(limit)
    first = [phase for phase, budget in budgets.items() if spent.get(phase, 0) > budget and phase not in rec.get("escalations", {})]
    for phase in first:
        rec.setdefault("escalations", {})[phase] = {"at": now(), "used": spent[phase], "budget": budgets[phase], "answered": False}
    asked = part(state, "run_mode").get("mode") == "interactive"
    waiting = [phase for phase in budgets if not rec.get("escalations", {}).get(phase, {"answered": True})["answered"]] if asked else first
    if not waiting:
        return False
    first = bool(first)
    facts = "ESCALATE: " + "; ".join(f"phase {phase} used {show(spent.get(phase, 0))} tokens, its budget is {show(budgets[phase])}" for phase in waiting) + (
        f" (its share of the {show(limit)} cap).")
    if not asked:
        if first:
            hook_output("PreToolUse", f"{facts} Nobody can be asked, so the run goes on and the cap still holds. Name this in the final report, and what used the tokens. "
                        "Start no further round or agent that no gate asks for. Skip and shorten no check because of it.", systemMessage=facts)
        return first
    ask = (f"{facts} Ask the user now with AskUserQuestion, header \"Phase budget\": what used the tokens, what is left, and the options "
           "\"Go on\" and \"Stop here\". Until they answer, no new agent starts. Skip and shorten no check because of it.")
    if tool in STARTS:
        deny(ask)
        return True
    if first:
        hook_output("PreToolUse", ask, systemMessage=facts)
    return first


def answered(rec):
    for one in rec.get("escalations", {}).values():
        one["answered"] = True


def set_tier(rec, state, tier=None):
    """The default cap follows the first tier of the run, and a lower one after it: only the user raises the cap.

    The tier comes from the estimate or the user's answer; the state file, which can lag behind, counts only until then."""
    tiers, tier = estimates()["tiers"], tier or not rec.get("estimated") and state.get("tier")
    if isinstance(tier, str) and tier in tiers and (
            not rec.get("tier") or tiers[tier]["default_cap"] < tiers[rec["tier"]]["default_cap"]):
        rec["tier"] = tier


def note_of(event, where):
    """The pause note lies beside the state file, where the release gate looks."""
    return os.path.join(above(event.get("cwd") or ".", "conductor-state.json", "workflow-state.json") or where, NOTE)


def publish(event, where, paused=None):
    """Whether the run is paused, for a reader that may not enter .conductor-cache: only checked figures, written in one step,
    through no link. In .conductor/runs, which git ignores, because the file stays there during a run. Nothing that goes wrong
    here reaches the hook's decision."""
    opened, new, flags = [], None, os.O_RDONLY | os.O_DIRECTORY
    try:
        doc = {"paused": bool(paused)}
        if paused:
            at, *figures = (paused.get(k) if isinstance(paused, dict) else None for k in ("at", "used", "cap"))
            used_, cap = (n if type(n) is int and n >= 0 else None for n in figures)
            doc.update(since=at if isinstance(at, str) and MOMENT.fullmatch(at) else None, used=used_, cap=cap)
        opened.append(os.open(os.path.dirname(os.path.dirname(note_of(event, where))), flags))
        for name in (".conductor", "runs"):
            made = False
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, 0o755, dir_fd=opened[-1])
                made = True
            opened.append(os.open(name, flags | os.O_NOFOLLOW, dir_fd=opened[-1]))
            if made:
                os.fchmod(opened[-1], 0o755)  # whatever the umask is; a folder that was there keeps its mode
        into = opened[-1]

        def create(name):
            return open(os.open(name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=into), "w", encoding="utf-8")
        with contextlib.suppress(FileExistsError), create(".gitignore") as fh:  # as record-run.py writes it
            fh.write("# recorded runs (scripts/record-run.py): evidence, not code\n*\n")
        with contextlib.suppress(OSError, ValueError), open(os.open(COPY, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=into), encoding="utf-8") as fh:
            if fh.read(1000) == json.dumps(doc):
                return
        name = f".{COPY}.{os.urandom(8).hex()}"
        with create(name) as fh:
            new = name
            fh.write(json.dumps(doc))
            os.fchmod(fh.fileno(), 0o644)
        os.replace(new, COPY, src_dir_fd=into, dst_dir_fd=into)
        new = None
    except Exception as exc:
        print(f"token-budget: .conductor/runs/{COPY} was not written: {getattr(exc, 'strerror', None) or type(exc).__name__}", file=sys.stderr)
    finally:
        with contextlib.suppress(OSError):
            if new:
                os.remove(new, dir_fd=opened[-1])
        for fd in opened:
            os.close(fd)


def write_note(event, where, facts, again, paused):
    note = note_of(event, where)
    with contextlib.suppress(OSError):  # the pause holds without the note
        with contextlib.suppress(FileExistsError):
            os.mkdir(os.path.dirname(note), 0o700)
        if not os.path.islink(os.path.dirname(note)):
            with open(os.open(note, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w", encoding="utf-8") as fh:
                fh.write(f"PAUSED at the token cap, not finished and not failed.\n{facts}. {OVER}\n"
                         f"The work so far is on disk; the state file says where the run stands.\n{again}.\n")
    publish(event, where, paused)


def drop_note(event, where):
    with contextlib.suppress(OSError):
        os.remove(note_of(event, where))
    publish(event, where)


def unpause(rec, event, where):
    if rec.get("paused"):
        drop_note(event, where)
    rec["paused"], rec["calls"] = None, {}


def over(path):
    """Whether nobody needs this record again: every run in it is finished, not paused, and without a cap the user typed.
    An unreadable one is over, too: record() would replace it, so nothing in it can still be used."""
    try:
        with open(path, encoding="utf-8") as fh:
            rec = json.load(fh)
        rec["files"], rec["sessions"], rec["phases"], rec["seen"]
        return all(run.get("done") and not run["paused"] and run["caps"].get("prompt") is None for run in (rec, rec.get("before")) if run or run is rec)
    except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
        return True


def sweep():
    """Remove the records of finished runs that nobody used for KEEP_DAYS."""
    for path in glob.glob(os.path.join(glob.escape(os.path.dirname(folder_of(""))), "[0-9a-f]" * 32, RECORD)):
        with contextlib.suppress(OSError):
            if os.path.getmtime(path) >= time.time() - KEEP_DAYS * 86400:
                continue
            with open(os.open(path + ".lock", os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600), "w", encoding="utf-8") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)  # held: the run is in use
                if os.path.getmtime(path) < time.time() - KEEP_DAYS * 86400 and over(path):
                    os.remove(path)
                    os.remove(path + ".lock")
                    os.rmdir(os.path.dirname(path))


def cap_line(cap, source, change="The user changes it with `/conductor-dev:conduct resume --token-cap <n>`; the number is for the whole run, not on top."):
    if not cap:
        return "Token cap: none, as you asked. Nothing pauses this run."
    return (f"Token cap: {show(cap)} ({source}). At the cap the run saves its state and pauses; no check is skipped. {OVER} {change}")


def estimate_text(tier):
    data = estimates()
    row = data["tiers"][tier]
    if row["low"] is None:
        text = f"{tier}: no estimate, because there is no usable record of a run of this tier."
    else:
        text = f"{tier}: {row['low']} to {row['high']} million tokens, from {row['runs']} runs of the maintainers with older versions."
        if row["high"] > row["default_cap"]:
            text += f" The default cap of {row['default_cap']}M is inside this range: a run like the larger ones pauses there."
    if row["simulated"]:
        text += f" The current version should use less: {row['simulated']}."
    if row["phases"]:
        text += f"\n  By phase, in millions ({row['phases']['runs']} runs or fewer): " + ", ".join(
            f"{phase}: {low}" + (f" to {high}" if high != low else "") for phase, (low, high) in list(row["phases"].items())[1:])
    return text


def split_text():
    data = estimates()
    parts = ", ".join(f"{name} {value}M" for name, value in list(data["example_split"].items())[1:])
    return (f"{data['context_share']} of these tokens are the conversation being read again (cache), not new text. One recorded run: "
            f"{parts}. This is an estimate, not a measurement of your run. {PLAN}")


def hook_output(name, context=None, **more):
    out = {"hookEventName": name, **({"additionalContext": context} if context else {})}
    print(json.dumps({**more, "hookSpecificOutput": out}))


def cmd_prompt(event):
    typed = COMMAND.match(str(event.get("prompt") or ""))
    flag = r"(?:^|\s)--token-cap(?:[ =]+(\S+))?"
    wanted = ([None, *re.finditer(flag, typed[2])] if typed else [None])[-1]  # the last one counts: a description can name the flag too
    cap = parse_cap(wanted[1] or "") if wanted else None
    if wanted and cap is None:
        print(json.dumps({"decision": "block", "reason": "--token-cap needs a number of tokens, such as 60M or 800k, or none. Nothing was started."}))
        return
    words = re.sub(flag, "", typed[2]).split() if typed else []
    route = next((w for w in words if not w.startswith("--")), "")
    if route and route not in OTHERS and not read_state(event):  # plain text starts a run too, when there is none
        route = "resume" if route == "resume" else "new"
    if route not in ("new", "resume"):
        where = home(event)
        if counted(where):
            with record(where) as rec:
                session, own = event.get("session_id"), own_state(event, rec)
                if "before" in rec and not own and not rec["paused"] and session in rec["sessions"]:
                    rec["idle"] = True  # perhaps nothing was started: hold this session to no cap until the run shows itself
                run = current(rec, session, own)
                if session in part(run, "sessions") and str(event.get("prompt") or "").strip():
                    answered(run)  # a person is there and has seen it
                if run.get("paused") and session in run["sessions"]:
                    run["paused"]["talk"] = True  # the user goes on in a paused session: only agents stay off
        return
    state, where = read_state(event) if route == "resume" else {}, home(event, route == "new")
    if route == "new":  # a resumed run goes on with its record, however old that is
        sweep()
    with record(where) as rec:
        waiting = "before" in rec and not own_state(event, rec)
        if route == "new" or not rec:  # the note of a paused run stays until this one begins: the release gate reads it
            before = rec["before"] if waiting else {k: v for k, v in rec.items() if k not in ("before", "old", "idle")}
            there = read_state(event) if route == "new" else {}
            open_run = before and not before.get("done") and (there or state_there(event, 0))
            old = run_id(there) or before.get("run") or ("" if open_run else None)  # "": an unfinished run that cannot be told by its id
            rec.clear()
            rec.update(fresh("this run started before the count did" if route == "resume" else None), before=before, old=old)
        elif waiting and (rec["before"] or rec.get("idle")):  # the new run never began (a refused PRD): back to the one before
            before = rec["before"] or fresh("this run started before the count did")
            rec.clear()
            rec.update(before)
        join(rec, event)
        count(rec, state)
        if wanted:
            rec["caps"]["prompt"] = cap
        rec["warned"] = rec["told"] = False
        answered(rec)
        set_tier(rec, state)
        limit, source = cap_of(rec, rec.get("tier"))
        total = used(rec)
        if not limit or total < limit - reserve(limit):
            unpause(rec, event, where)
        still = rec["paused"]
        if still:
            still["talk"], rec["calls"] = False, {}
            write_note(event, where, f"{show(total)} tokens used, cap {show(limit)} ({source})", f"To go on, {resume_command(total)}", still)
    if route == "resume":
        text = f"Tokens so far in this run: {show(total)}. {cap_line(limit, source)}"
        if still:
            text += f"\nThe run stays paused: the cap is not above what was used. To go on, {resume_command(total)}."
    else:
        text = "Token estimate before this run starts (the tier is decided first):\n" + "\n".join(
            estimate_text(name) for name in estimates()["tiers"]) + "\n" + split_text() + "\n"
        text += cap_line(limit, source, "Change it with `--token-cap 60M` at the end of the command.") if source != "the default for STANDARD" else (
            "Token cap: the default of the tier (" + ", ".join(f"{name} {row['default_cap']}M" for name, row in estimates()["tiers"].items())
            + "; chosen by judgment, not measured). At the cap the run saves its state and pauses; no check is skipped. Set your own with `--token-cap 60M` at the end of the command.")
    script = f'python3 "{os.path.abspath(__file__)}"'
    hook_output("UserPromptSubmit", "TOKEN-BUDGET. Show this to the user as your first output, then go on:\n" + text
                + f"\nCommands for you: `{script} estimate --tier <TIER>` once the tier is known, `{script} report` for the final report.", systemMessage=text)


def resume_command(total):
    return (f"type `/conductor-dev:conduct resume --token-cap {show(total * 1.5)}` (or more). "
            "Only the user can raise the cap; no agent can do it for them")


def reserve(limit):
    return min(RESERVE, limit // 10)


def cmd_guard(event):
    where, state = home(event), read_state(event)
    owner = part(state, "run_mode").get("session_id")
    mine = bool(state) and owner is not None and owner == event.get("session_id")
    session = event.get("session_id")
    if not mine:  # nearly every session: no lock, so none waits for a run that is not its own
        seen = peek(where)
        if not any(session in part(run, "sessions") for run in (seen, part(seen, "before"))) and "sessions" in seen or not counted(where):
            return
    with record(where) as rec:
        if not rec:
            rec.update(fresh("this run started before the count did"))
        state = own_state(event, rec)
        if mine and state:
            join(rec, event)
        run = current(rec, session, state)
        if run is not rec:
            if rec.get("idle") and session in rec["sessions"]:
                skip(rec, event)
            rec, state = run, read_state(event, run.get("since", 0))
        if session not in rec.get("sessions", {}):
            return
        if state:
            rec["begun"] = True
            rec["run"] = run_id(state) or rec.get("run")  # kept, because the file can be unreadable when a `new` is refused
            if "before" in rec:
                wake(rec)
                rec.pop("before")
                rec.pop("old", None)
                if not rec["paused"]:
                    drop_note(event, where)  # of the run before this one
        if closed(rec, state, event):
            if rec.get("paused"):  # reset by the user
                drop_note(event, where)
            return
        count(rec, state, event)
        rec["done"] = finished(state) and not rec["paused"]
        if rec["done"]:
            return
        set_tier(rec, state)
        limit, source = cap_of(rec, rec.get("tier"))
        total, agent = used(rec), event.get("agent_id")
        phase, tool, given = rec["phase"], str(event.get("tool_name")), event.get("tool_input") or {}
        if OWN.search(f"{given.get('command') or ''}\n{given.get('file_path') or ''}"):
            deny("The token record and the token-budget hooks are not yours to change: only the user raises the cap, with --token-cap.")
            return
        if tool == "Bash" and nested(str(given.get("command") or "")):
            deny("A nested session cannot set the token cap: only the user raises it, with --token-cap in a prompt of their own.")
            return
        bound = limit - (reserve(limit) if tool in STARTS else 0)
        if rec["paused"] and not isinstance(rec["paused"], dict):  # damaged, and still a pause
            rec["paused"] = {"at": None}
        if not rec["paused"] and (not limit or total < bound):
            if state and not os.path.lexists(note_of(event, where)):
                publish(event, where)
            if state and not agent and escalate(rec, state, limit, tool):  # an agent's is given at the conductor's next call
                return
            if limit and total >= 0.8 * limit and not (rec.get("warned") if agent else rec.get("told")):
                rec["warned"], rec["told"] = True, not agent  # a headless session does not show an agent's: the conductor gives it again
                order = list((estimates()["tiers"]["STANDARD"]["phases"] or {}))[1:]
                ahead = [p for p in order if p[:1] > phase[:1]] if phase[:1].isdigit() else order
                text = (f"Token warning: {show(total)} of the {show(limit)} cap are used ({100 * total // limit}%), in phase {phase}. "
                        f"Still ahead: the rest of this phase{', then phase ' + ', '.join(ahead) if ahead else ''}. At the cap the run saves and pauses.")
                hook_output("PreToolUse", None if agent else text + " Tell the user this now, in one line. Skip and shorten no check because of it.", systemMessage=text)
            return
        if tool in STOPS:
            return
        if not rec["paused"]:
            rec["paused"] = {"at": now(), "phase": phase, "used": total, "cap": limit}
            rec["calls"] = {}
        facts = f"{show(total)} tokens used, cap {show(limit)} ({source}), phase {phase}"
        again = f"To go on, {resume_command(total)}"
        write_note(event, where, facts, again, rec["paused"])
        if rec["paused"].get("talk") and not agent:
            if tool in STARTS:
                deny(f"The run is paused at its token cap ({facts}), so no agent starts. {again}.")
            return
        key = agent or "main"
        saves, refused, seen_at = rec["calls"].get(key, [0, 0, -1])
        name = os.path.basename(str(given.get("file_path") or ""))
        saving = tool in ("Read", "Write", "Edit", "MultiEdit") and (name in SAVES or name.endswith(".md")) and saves < WRAP_UP
        # calls sent in one reply are one refusal: the agent has not read the first one yet
        rec["calls"][key] = [saves + saving, refused + (not saving and seen_at != total), seen_at if saving else total]
        if saving:
            return
        if rec["calls"][key][1] > WRAP_UP:
            print(f"token-budget: PAUSED at the token cap: {facts}. {again}", file=sys.stderr)
            deny(f"PAUSED at the token cap: {facts}. {again}", stop=True)
        else:
            deny(f"TOKEN CAP REACHED: {facts}. The run pauses here; it is not failed and not done. " + (
                "Write what is done and what is left to your handoff file (.md), then return with that; start nothing else." if agent else
                "Save the state file as it stands: change no gate, mark nothing passed, skipped or completed. Start nothing else. Then end your turn "
                f"and tell the user: the run is paused at the token cap, {facts}, what is done, what is left. {OVER} {again}."))


def deny(reason, stop=False):
    print(json.dumps({**({"continue": False, "stopReason": reason, "systemMessage": reason} if stop else {}), "hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}))


def cmd_answer(event):
    response = event.get("tool_response")
    answers = response.get("answers") if isinstance(response, dict) else None
    answers = answers if isinstance(answers, dict) else {}
    if counted(home(event)) and any(q.get("header") == "Phase budget" and str(answers.get(q.get("question")) or "").strip()
                                    for q in (event.get("tool_input") or {}).get("questions") or []):
        with record(home(event)) as rec:
            run = current(rec, event.get("session_id"), own_state(event, rec))
            if event.get("session_id") in part(run, "sessions"):  # another session in the folder answers for its own work
                answered(run)
    asked = [q.get("question") for q in (event.get("tool_input") or {}).get("questions") or [] if q.get("header") == "Token cap"]
    where = home(event)
    if not asked or not counted(where):
        return
    chosen = str(answers.get(asked[0]) or "")
    with record(where) as rec:
        rec["asked"] = True
        number = parse_cap(re.sub(r"^\s*lower cap:|illion|\s", "", chosen, flags=re.I))
        smaller = re.search(r"\b(?:TRIVIAL|MINOR|STANDARD)\b", "" if "default" in chosen.lower() else chosen)
        if number:
            rec["caps"]["answer"] = number
        set_tier(rec, own_state(event, rec), smaller and smaller[0])
        limit, source = cap_of(rec, rec.get("tier"))
    unclear = "" if number or smaller or "default" in chosen.lower() else "The answer named no lower cap and no tier, so nothing changed: tell the user. "
    hook_output("PostToolUse", f"TOKEN-BUDGET: {unclear}{cap_line(limit, source)} An answer can lower the cap; to raise it the user types --token-cap.")


def cmd_estimate(tier):
    event = {}
    if tier not in estimates()["tiers"]:
        sys.exit(f"--tier must be one of {', '.join(estimates()['tiers'])}")
    where, rec = home(event), fresh()
    if counted(where):
        with record(where) as rec:
            if not rec.get("before") or rec["before"].get("done"):
                wake(rec)  # only the conductor asks for this: the run is on. An unfinished one before it holds until the new one saves its state
            if rec.get("estimated") or rec["paused"]:
                set_tier(rec, {}, tier)
            else:  # the first estimate says what the run was classified as
                rec["tier"], rec["estimated"] = tier, True
    limit, source = cap_of(rec, rec.get("tier") or tier)  # the cap that holds, also when the tier was raised later
    print(estimate_text(tier) + "\n" + split_text() + "\n" + cap_line(limit, source))
    if limit:
        print("PHASE-BUDGETS: " + json.dumps({phase: {"budget_tokens": tokens} for phase, tokens in phase_budgets(limit).items()})
              + "\nWrite that object into the state file as token_budget.by_phase. A phase over its budget gives an ESCALATE.")
    mode = part(read_state(event), "run_mode").get("mode")
    ask = tier in ("STANDARD", "MAJOR") and mode == "interactive" and source.startswith("the default") and not rec.get("asked")
    print("ASK-TOKEN-CAP: " + ("yes" if ask else "no"))


def cmd_report(as_json):
    where = home({})
    if not counted(where):
        print(json.dumps({"total": None, "reason": "no record"}) if as_json else "Tokens: unknown (this run has no token record).")
        return
    with record(where) as rec:
        rec = current(rec, next(iter(rec["sessions"]), None), own_state({}, rec)) or rec
        state = own_state({}, rec)
        if not closed(rec, state, {}):
            count(rec, state)
        set_tier(rec, state)
        limit, source = cap_of(rec, rec.get("tier"))
    total = used(rec)
    known = bool(rec["phases"])
    spent, budgets, asked = phase_use(rec), phase_budgets(limit), rec.get("escalations", {})
    if as_json:
        print(json.dumps({"total": total if known else None, "cap": limit or None, "cap_source": source, "since": rec["started"], "sessions": len(rec["sessions"]),
                          "paused": rec["paused"], "gaps": rec["gaps"], "escalations": asked,
                          "budgets": {phase: {"budget": tokens, "used": spent.get(phase, 0), "over": spent.get(phase, 0) > tokens} for phase, tokens in budgets.items()}, "phases": {p: dict(zip(FIELDS, v)) for p, v in rec["phases"].items()}}, indent=1))
        return
    if not known:
        print("Tokens: unknown (nothing could be read from the transcripts).")
        return
    print(f"| Phase | Total | {' | '.join(LABELS)} |\n|{'---|' * 6}")
    for phase, fields in [*rec["phases"].items(), ("all", [sum(column) for column in zip(*rec["phases"].values())])]:
        print(f"| {phase} | {show(sum(fields))} | {' | '.join(show(f) for f in fields)} |")
    print(f"\nCounted from Claude Code's transcripts since {rec['started']}, {len(rec['sessions'])} session(s), subagents and a separate Claude reviewer included. "
          "Not counted: other tools' models (codex, agy), and the text of context summaries. " + PLAN)
    print(cap_line(limit, source))
    if budgets:
        print("Budget per phase (the cap, divided as recorded runs used it): " + ", ".join(
            f"{phase}: {show(spent.get(phase, 0))} of {show(tokens)}{' OVER' if spent.get(phase, 0) > tokens else ''}" for phase, tokens in budgets.items()) + ".")
    for phase, one in asked.items():
        print(f"ESCALATED: phase {phase} went over its budget of {show(one['budget'])} at {one['at']}.")
    for gap in rec["gaps"]:
        print(f"At least this much: {gap}.")
    if rec["paused"]:
        print(f"PAUSED at the token cap, not finished. To go on, {resume_command(total)}.")


def cmd_reviewer(project):
    """Add the tokens of a validation by a separate Claude (claude-validate.py), which leaves no transcript. It can only add."""
    with contextlib.suppress(Exception):  # counting never stops a validation
        told = json.load(sys.stdin)
        event = {"cwd": project}
        where = home(event)
        if not counted(where):
            return
        with record(where) as whole:
            if not whole:
                return
            rec = current(whole, None, own_state(event, whole))
            use, key = told.get("tokens"), told.get("id")
            if not (isinstance(key, str) and key and isinstance(use, list) and len(use) == len(FIELDS)
                    and all(type(n) is int and n >= 0 for n in use) and sum(use)):
                if REVIEWER_GAP not in rec["gaps"]:
                    rec["gaps"].append(REVIEWER_GAP)
            elif key not in rec["seen"]:
                rec["seen"][key] = 1
                rec["phases"][rec["phase"]] = [a + b for a, b in zip(rec["phases"].get(rec["phase"], [0] * 4), use)]


def main(argv):
    if argv[:1] == ["reviewer"] and len(argv) == 2:
        return cmd_reviewer(argv[1])
    if argv[:1] == ["estimate"] and argv[1:2] == ["--tier"] and len(argv) == 3:
        return cmd_estimate(argv[2])
    if argv in (["report"], ["report", "--json"]):
        return cmd_report("--json" in argv)
    if len(argv) != 1 or argv[0] not in ("prompt", "guard", "answer"):
        sys.exit(__doc__)
    try:
        {"prompt": cmd_prompt, "guard": cmd_guard, "answer": cmd_answer}[argv[0]](json.load(sys.stdin))
    except Exception as exc:  # a failure to count never stops a build
        print(f"token-budget: tokens not counted for this call: {type(exc).__name__}: {exc}", file=sys.stderr)


if __name__ == "__main__":
    main(sys.argv[1:])
