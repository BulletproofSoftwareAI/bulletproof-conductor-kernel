#!/usr/bin/env python3
"""token-budget.py: what a conductor run costs in tokens, and a cap the user sets (docs/TOKEN-BUDGET.md).

  prompt     UserPromptSubmit hook. On `/conduct new|resume`: starts or joins the count, reads
             `--token-cap 60M` from the user's own prompt, shows the estimate and the cap.
  guard      PreToolUse hook. Counts what is new in the transcripts, warns once at 80% of the cap and
             pauses the run at the cap. It never changes a gate, a check or the state file.
  answer     PostToolUse hook on AskUserQuestion. The answer to "Token cap" can only lower the cap.
  estimate   --tier TIER   Prints the estimate, the cap, and whether to ask the user about it.
  report     [--json]      Prints the tokens per phase.

Tokens are read from Claude Code's own transcripts: the session's file and its subagents' files, each
reply once. A cap saves tokens; it is not a security control. If counting fails the number is unknown and
the build goes on: the hooks exit 0, except for a --token-cap that is not a number, which stops the prompt.
"""

import contextlib
import fcntl
import glob
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE, RECORD, NOTE = ".conductor-cache", "token-use.json", "TOKEN-CAP-PAUSED.txt"
FIELDS = ("cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens", "input_tokens")
LABELS = ("re-read context", "new context", "new text", "uncached input")
FINISHED = {"completed", "complete", "released", "failed", "cancelled", "stopped"}
SAVES = {"conductor-state.json", "workflow-state.json", "BRD-tracker.json", "claude_progress.txt"}
WRAP_UP = 6  # calls each agent still gets at the cap, to save its state, before the hard stop
COMMAND = re.compile(r"\s*/((?:[\w-]+:)?conduct)\b(.*)", re.S)
PLAN = "What share of your plan this is cannot be shown: Claude Code does not tell a plugin."


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_cap(text):
    """'60M', '800k' or '60000000' as a number, 0 for 'none', None when it is not a cap."""
    if text.lower() == "none":
        return 0
    found = re.fullmatch(r"(\d{1,12}(?:\.\d{1,3})?)([kKmM]?)", text)
    value = int(float(found[1]) * {"": 1, "k": 1e3, "m": 1e6}[found[2].lower()]) if found else 0
    return value or None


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


def home(event):
    """The directory whose record belongs to this event: the session's project."""
    start = os.environ.get("CLAUDE_PROJECT_DIR") or event.get("cwd") or "."
    return above(start, os.path.join(CACHE, RECORD)) or os.path.abspath(start)


def read_state(event):
    for start in (event.get("cwd") or ".", os.environ.get("CLAUDE_PROJECT_DIR") or "."):
        where = above(start, "conductor-state.json", "workflow-state.json")
        for name in ("conductor-state.json", "workflow-state.json") if where else ():
            with contextlib.suppress(OSError, ValueError), open(os.path.join(where, name), encoding="utf-8") as fh:
                state = json.load(fh)
                if isinstance(state, dict):
                    return state
    return {}


def part(state, name):
    return state[name] if isinstance(state.get(name), dict) else {}


def finished(state):
    return (state.get("workflow_complete") is True
            or str(state.get("workflow_status") or state.get("status") or "").lower() in FINISHED
            or str(part(state, "current_phase").get("number")) == "7" and part(state, "current_step").get("status") == "completed")


@contextlib.contextmanager
def record(where):
    """The record of this run, locked and saved on the way out. Yields a dict that may be empty."""
    folder = os.path.join(where, CACHE)
    if os.path.islink(folder):
        raise OSError(f"{CACHE} is a symbolic link")
    os.makedirs(folder, exist_ok=True)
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
    return {"started": now(), "sessions": {}, "files": {}, "seen": {}, "phases": {}, "phase": "start",
            "gaps": [gap] if gap else [], "caps": {}, "paused": None, "calls": {}}


def transcripts(main):
    return [main, *glob.glob(glob.escape(main[:-len(".jsonl")]) + "/subagents/**/*.jsonl", recursive=True)]


def join(rec, event):
    """Count this session from here on: what is already in its files belongs to earlier work."""
    session, main = event.get("session_id"), event.get("transcript_path") or ""
    if session and session not in rec["sessions"] and main.endswith(".jsonl"):
        rec["sessions"][session] = main
        for path in transcripts(main):
            if os.path.exists(path):
                rec["files"][path] = os.path.getsize(path)


def count(rec, state):
    """Add what the transcripts gained since the last call to the phase that was running."""
    for main in rec["sessions"].values():
        for path in transcripts(main):
            try:
                with open(path, "rb") as fh:
                    fh.seek(rec["files"].get(path, 0))
                    new = fh.read()
            except OSError:
                continue  # not written yet, or cleaned up: what was counted stays counted
            new = new[:new.rfind(b"\n") + 1]
            rec["files"][path] = rec["files"].get(path, 0) + len(new)
            for line in new.split(b"\n"):
                if b'"usage"' not in line and b'"compactMetadata"' not in line:
                    continue
                with contextlib.suppress(ValueError, AttributeError, TypeError, KeyError):
                    entry = json.loads(line)
                    if entry.get("subtype") == "compact_boundary":  # the call that shortens a context is not in the transcript, its size is
                        key, usage = entry["uuid"], {FIELDS[0]: entry["compactMetadata"]["preTokens"]}
                    else:
                        key, usage = entry["message"]["id"], entry["message"]["usage"] if entry["type"] == "assistant" else {}
                    if key and usage and key not in rec["seen"]:
                        used = [int(usage.get(field) or 0) for field in FIELDS]
                        rec["seen"][key] = 1
                        rec["phases"][rec["phase"]] = [a + b for a, b in zip(rec["phases"].get(rec["phase"], [0] * 4), used)]
    number = part(state, "current_phase").get("number")
    if re.fullmatch(r"[\w.-]{1,12}", str(number)) and number is not None:
        rec["phase"] = str(number)


def used(rec):
    return sum(sum(fields) for fields in rec["phases"].values())


def estimates():
    with open(os.path.join(ROOT, "lib", "token-estimates.json"), encoding="utf-8") as fh:
        return json.load(fh)


def cap_of(rec, tier):
    """The one place that decides the cap: the user's prompt, the environment, the user's answer, the default."""
    default = estimates()["tiers"].get(tier) or estimates()["tiers"]["STANDARD"]
    env = parse_cap(os.environ.get("CONDUCTOR_TOKEN_CAP", ""))
    base = int(default["default_cap"] * 1e6)
    for value, source in ((rec["caps"].get("prompt"), "your --token-cap"), (env, "CONDUCTOR_TOKEN_CAP")):
        if value is not None:
            return value, source
    if rec["caps"].get("answer") and rec["caps"]["answer"] < base:
        return rec["caps"]["answer"], "your answer"
    return base, f"the default for {tier if tier in estimates()['tiers'] else 'STANDARD'}"


def cap_line(cap, source):
    if not cap:
        return "Token cap: none, as you asked. Nothing pauses this run."
    return (f"Token cap: {show(cap)} ({source}). At the cap the run saves its state and pauses; no check is skipped. "
            "Change it with `--token-cap 60M` at the end of the command.")


def estimate_text(tier):
    data = estimates()
    row = data["tiers"][tier]
    if row["low"] is None:
        text = f"{tier}: no estimate, because there is no usable record of a run of this tier."
    else:
        text = f"{tier}: {row['low']} to {row['high']} million tokens, from {row['runs']} runs of the maintainers with older versions."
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
    words = typed[2].split() if typed else []
    route = next((w for w in words if not w.startswith("--")), "")
    if route not in ("new", "resume"):
        where = home(event)
        if os.path.exists(os.path.join(where, CACHE, RECORD)):
            with record(where) as rec:
                if rec["paused"] and event.get("session_id") in rec["sessions"]:
                    rec["paused"]["talk"] = True  # the user goes on in a paused session: only agents stay off
        return
    wanted = re.search(r"(?:^|\s)--token-cap(?:[ =]+(\S+))?", typed[2])
    cap = parse_cap(wanted[1] or "") if wanted else None
    if wanted and cap is None:
        print(json.dumps({"decision": "block", "reason": "--token-cap needs a number of tokens, such as 60M or 800k, or none. Nothing was started."}))
        return
    state = read_state(event) if route == "resume" else {}
    with record(home(event)) as rec:
        if route == "new" or not rec:
            rec.clear()
            rec.update(fresh("this run started before the count did" if route == "resume" else None))
        join(rec, event)
        count(rec, state)
        if wanted:
            rec["caps"]["prompt"] = cap
        rec["warned"] = False
        rec["tier"] = state.get("tier")
        limit, source = cap_of(rec, rec["tier"])
        total = used(rec)
        if rec["paused"] and (not limit or total < limit):
            rec["paused"], rec["calls"] = None, {}
            with contextlib.suppress(OSError):
                os.remove(os.path.join(home(event), CACHE, NOTE))
        still = rec["paused"]
        if still:
            still["talk"] = True
    if route == "resume":
        text = f"Tokens so far in this run: {show(total)}. {cap_line(limit, source)}"
        if still:
            text += f"\nThe run stays paused: the cap is not above what was used. Resume with `/{typed[1]} resume --token-cap {show(total * 1.5)}` or more."
    else:
        text = "Token estimate before this run starts (the tier is decided first):\n" + "\n".join(
            estimate_text(name) for name in estimates()["tiers"]) + "\n" + split_text() + "\n"
        text += cap_line(limit, source) if source[:3] != "the" else (
            "Token cap: the default of the tier (" + ", ".join(f"{name} {row['default_cap']}M" for name, row in estimates()["tiers"].items())
            + "; chosen by judgment, not measured). At the cap the run saves its state and pauses; no check is skipped. Set your own with `--token-cap 60M` at the end of the command.")
    script = f'python3 "{os.path.abspath(__file__)}"'
    hook_output("UserPromptSubmit", "TOKEN-BUDGET. Show this to the user as your first output, then go on:\n" + text
                + f"\nCommands for you: `{script} estimate --tier <TIER>` once the tier is known, `{script} report` for the final report.", systemMessage=text)


def resume_command(total):
    return f"/conductor-dev:conduct resume --token-cap {show(total * 1.5)}"


def cmd_guard(event):
    where, state = home(event), read_state(event)
    owner = part(state, "run_mode").get("session_id")
    mine = bool(state) and owner is not None and owner == event.get("session_id")
    if not os.path.exists(os.path.join(where, CACHE, RECORD)) and not mine or finished(state):
        return
    with record(where) as rec:
        if not rec:
            rec.update(fresh("this run started before the count did"))
        if mine:
            join(rec, event)
        if event.get("session_id") not in rec["sessions"]:
            return
        count(rec, state)
        rec["tier"] = rec.get("tier") or state.get("tier")  # a tier raised later does not raise the cap: only the user does
        limit, source = cap_of(rec, rec["tier"])
        total, agent = used(rec), event.get("agent_id")
        phase = rec["phase"]
        if not limit or total < limit:
            rec["paused"] = None
            if limit and total >= 0.8 * limit and not rec.get("warned") and not agent:
                rec["warned"] = True
                order = list((estimates()["tiers"]["STANDARD"]["phases"] or {}))[1:]
                ahead = [p for p in order if p[:1] > phase[:1]] if phase[:1].isdigit() else order
                text = (f"Token warning: {show(total)} of the {show(limit)} cap are used ({100 * total // limit}%), in phase {phase}. "
                        f"Still ahead: the rest of this phase{', then phase ' + ', '.join(ahead) if ahead else ''}. At the cap the run saves and pauses.")
                hook_output("PreToolUse", text + " Tell the user this now, in one line. Skip and shorten no check because of it.", systemMessage=text)
            return
        if not rec["paused"]:
            rec["paused"] = {"at": now(), "phase": phase, "used": total, "cap": limit}
            rec["calls"] = {}
        facts = f"{show(total)} tokens used, cap {show(limit)} ({source}), phase {phase}"
        again = f"To go on: {resume_command(total)}"
        with open(os.open(os.path.join(where, CACHE, NOTE), os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600), "w", encoding="utf-8") as fh:
            fh.write(f"PAUSED at the token cap, not finished and not failed.\n{facts}.\nThe work so far is on disk; the state file says where the run stands.\n{again}\n")
        tool, given = str(event.get("tool_name")), event.get("tool_input") or {}
        if rec["paused"].get("talk"):
            if tool in ("Agent", "Task", "Workflow", "SendMessage"):
                deny(f"The run is paused at its token cap ({facts}), so no agent starts. {again}. Only the user can type that.")
            return
        key = agent or "main"
        rec["calls"][key] = rec["calls"].get(key, 0) + 1
        name = os.path.basename(str(given.get("file_path") or ""))
        if rec["calls"][key] > WRAP_UP:
            print(f"token-budget: PAUSED at the token cap: {facts}. {again}", file=sys.stderr)
            deny(f"PAUSED at the token cap: {facts}. {again}", stop=True)
        elif not (tool in ("Write", "Edit", "MultiEdit") and (name in SAVES or name.endswith(".md"))):
            deny(f"TOKEN CAP REACHED: {facts}. The run pauses here; it is not failed and not done. " + (
                "Write what is done and what is left to your handoff file (.md), then return with that; start nothing else." if agent else
                "Save the state file as it stands: change no gate, mark nothing passed, skipped or completed. Start nothing else. Then end your turn "
                f"and tell the user: the run is paused at the token cap, {facts}, what is done, what is left. {again}"))


def deny(reason, stop=False):
    print(json.dumps({**({"continue": False, "stopReason": reason, "systemMessage": reason} if stop else {}), "hookSpecificOutput": {
        "hookEventName": "PreToolUse", "permissionDecision": "deny", "permissionDecisionReason": reason}}))


def cmd_answer(event):
    asked = [q.get("question") for q in (event.get("tool_input") or {}).get("questions") or [] if q.get("header") == "Token cap"]
    where = home(event)
    if not asked or not os.path.exists(os.path.join(where, CACHE, RECORD)):
        return
    response = event.get("tool_response")
    answers = response.get("answers") if isinstance(response, dict) else None
    chosen = str((answers if isinstance(answers, dict) else {}).get(asked[0]) or "")
    with record(where) as rec:
        rec["asked"] = True
        number = re.search(r"\b(\d+(?:\.\d+)?[kKmM])\b", chosen)
        if number:
            rec["caps"]["answer"] = parse_cap(number[1])
        limit, source = cap_of(rec, rec.get("tier") or read_state(event).get("tier"))
    hook_output("PostToolUse", f"TOKEN-BUDGET: {cap_line(limit, source)} An answer can lower the cap; to raise it the user types --token-cap.")


def cmd_estimate(tier):
    event = {}
    if tier not in estimates()["tiers"]:
        sys.exit(f"--tier must be one of {', '.join(estimates()['tiers'])}")
    where, rec = home(event), fresh()
    if os.path.exists(os.path.join(where, CACHE, RECORD)):
        with record(where) as rec:
            pass
    limit, source = cap_of(rec, tier)
    print(estimate_text(tier) + "\n" + split_text() + "\n" + cap_line(limit, source))
    mode = part(read_state(event), "run_mode").get("mode")
    ask = tier in ("STANDARD", "MAJOR") and mode == "interactive" and source[:3] == "the" and not rec.get("asked")
    print("ASK-TOKEN-CAP: " + ("yes" if ask else "no"))


def cmd_report(as_json):
    where, state = home({}), read_state({})
    if not os.path.exists(os.path.join(where, CACHE, RECORD)):
        print(json.dumps({"total": None, "reason": "no record"}) if as_json else "Tokens: unknown (this run has no token record).")
        return
    with record(where) as rec:
        count(rec, state)
        limit, source = cap_of(rec, rec.get("tier") or state.get("tier"))
    total = used(rec)
    known = bool(rec["phases"])
    if as_json:
        print(json.dumps({"total": total if known else None, "cap": limit or None, "cap_source": source, "since": rec["started"], "sessions": len(rec["sessions"]),
                          "paused": rec["paused"], "gaps": rec["gaps"], "phases": {p: dict(zip(FIELDS, v)) for p, v in rec["phases"].items()}}, indent=1))
        return
    if not known:
        print("Tokens: unknown (nothing could be read from the transcripts).")
        return
    print(f"| Phase | Total | {' | '.join(LABELS)} |\n|{'---|' * 6}")
    for phase, fields in [*rec["phases"].items(), ("all", [sum(column) for column in zip(*rec["phases"].values())])]:
        print(f"| {phase} | {show(sum(fields))} | {' | '.join(show(f) for f in fields)} |")
    print(f"\nCounted from Claude Code's transcripts since {rec['started']}, {len(rec['sessions'])} session(s), subagents included. "
          "Not counted: other tools' models (codex, agy), and the text of context summaries. " + PLAN)
    print(cap_line(limit, source))
    for gap in rec["gaps"]:
        print(f"At least this much: {gap}.")
    if rec["paused"]:
        print(f"PAUSED at the token cap, not finished. To go on: {resume_command(total)}")


def main(argv):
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
