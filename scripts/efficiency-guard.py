#!/usr/bin/env python3
"""efficiency-guard.py: PreToolUse hook that stops wait-and-look turns and oversized contexts.

Every model turn re-sends the whole conversation, so a turn that only sleeps and looks costs as
much as a turn that works. This hook acts only inside a conductor workflow: in an agent of a
conductor plugin, or in a session whose directory holds an unfinished conductor-state.json /
workflow-state.json of that session. It never touches a security, privacy or quality check.

What it does (docs/EFFICIENCY.md)
  Bash         denies a command that waits for an agent or a background task by sleeping. Allowed:
               short waits (30 s or less in one command, at most 3 with no work between them), a loop
               that probes a service, a loop that does work, a sleep inside a program.
  Agent, Task  in a headless session, turns a background dispatch into a foreground one, because
               `claude -p` waits for foreground agents without any turn and stops background agents
               after 10 idle minutes. In auto mode it denies with the instruction instead.
               In the main session, denies a dispatch when the context is over the cap.
  SendMessage  in a headless session, denies resuming a finished agent: it runs in the background
               and re-reads its whole old conversation. Dispatch a fresh agent on the files.
  Agent, Read, Grep, Glob, WebFetch, WebSearch, Bash (except git)
               denied to a subagent that is over the cap, so that it writes its handoff and returns.
               The first line of defence is `autoCompactWindow` in each agent's frontmatter; this is
               the backstop where Claude Code ignored it.

Environment
  CONDUCTOR_CONTEXT_CAP   tokens, at least 100000 (default 150000); "off" disables the cap check.

Input: the hook JSON on stdin. Output: nothing (allow), or a PreToolUse decision. Always exits 0:
a guard for cost must never break a run, so bad input or an unreadable file allows the call.
Only the Python standard library is used.
"""

import json
import os
import re
import stat
import sys
import tempfile

DEFAULT_CAP = 150_000
MIN_CAP = 100_000
MAX_WAIT = 30          # seconds of sleep one command may contain
MAX_WAITS_IN_ROW = 3   # consecutive commands that wait, with no work between them
LONG_WAIT = 15         # from here a command counts as a wait whatever else it does
UNKNOWN_SLEEP = 5      # a duration we cannot read
UNBOUNDED = 1_000_000  # iterations of a while/until loop
BLOCK, MAX_TAIL = 1_000_000, 64_000_000
STATE_FILES = ("conductor-state.json", "workflow-state.json")
FINISHED = {"completed", "complete", "released", "failed", "cancelled", "stopped"}
CONDUCTOR_AGENT = re.compile(r"^conductor-(?:dev|kernel):")
CAPPED_TOOLS = {"Read", "Grep", "Glob", "WebFetch", "WebSearch", "Bash", "Agent", "Task"}

HEREDOC = re.compile(r"<<-?[ \t]*(['\"]?)([A-Za-z_]\w*)\1")
TASK_OUTPUT = re.compile(r"/tasks/[\w-]+\.output\b|/subagents/agent-[\w-]+")
START = r"(?:^|[;&|(){}`\n!]|\b(?:do|then|else|elif|if|while|until|time|exec|env|command|nohup|sudo)\s)\s*(?:\w+=\S*\s+)*"
NETWORK = re.compile(START + r"(?:\S*/)?(?:curl|wget|nc|ncat|http|https|pg_isready|redis-cli|mysqladmin|psql|docker|podman|"
                     r"kubectl|gh|openssl|grpcurl|websocat|lsof|ss|netstat)\s|/dev/tcp/|codehardener-curl\.sh|"
                     r"(?:\[|\btest)\s+(?:!\s+)?-S\s")
UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
DURATION = r"(?:\d+(?:\.\d+)?|\.\d+)[smhd]?"
SLEEP = re.compile(START + r"(?:/usr/bin/|/bin/)?g?sleep((?:[ \t]+[^\s;&|(){}<>`]+)+)")
TIMEOUT = r"\bg?timeout\s+(?:-\S+\s+)*(" + DURATION + r")\s+"
TIMEOUT_SHELL = re.compile(TIMEOUT + r"(?:ba|z|da)?sh\s+-\w*c\s+('[^']*'|\"(?:\\.|[^\"\\])*\")")
TIMEOUT_WAIT = re.compile(TIMEOUT + r"(?:sleep\s+(" + DURATION + r")|tail\s+(?!.*--pid)(?:-\S+\s+)*-\w*[fF]\w*[^;&|\n]*)")
FOLLOW = re.compile(START + r"tail\s+(?![^;&|\n]*--pid)(?:-\S+\s+)*(?:-\w*[fF]\w*|--follow\S*)(?=\s)[^;&|\n]*(?!&(?!&)|[^;&|\n])")
DO, DONE = r"[;\n]\s*do(?=[\s;])", r"[;\n&)}]\s*done(?![\w.=/-])"
LOOP = re.compile(r"(^|[;&|(){}`\n!]|\b(?:do|then|else|if)\s)\s*(for|while|until)\b((?:(?!" + DO + r").)*)" + DO
                  + r"((?:(?!" + DO + "|" + DONE + r").)*)" + DONE, re.S)
BACKGROUND = r"\s*&(?!&)(?!\s*(?:\w+=\$!\s*[;\n]\s*)?wait\b)"
KEYWORDS = {"do", "then", "else", "elif", "if", "fi", "done", "for", "while", "until", "!", "time", "in", "case", "esac"}
LOOK = {"[", "[[", "]", "]]", "test", "true", "false", ":", "break", "continue", "exit", "return", "sleep", "echo",
        "printf", "cat", "tail", "head", "ls", "stat", "wc", "grep", "egrep", "fgrep", "rg", "jq", "sed", "awk", "tr",
        "cut", "sort", "uniq", "date", "find", "ps", "pgrep", "kill", "cd", "pwd", "seq", "expr", "basename", "dirname",
        "diff", "cmp", "md5sum", "sha256sum", "du", "file", "xargs", "let", "wait", "less", "more", "nl"}
GIT_LOOK = {"status", "log", "diff", "show", "rev-parse", "branch", "ls-files"}


# -- shell text ------------------------------------------------------------------------------

def closing(text, i, opened, closed):
    """The index after the bracket that closes the one before i, past quotes."""
    depth, words = 1, []
    while i < len(text) and depth:
        c = text[i]
        mark = HEREDOC.match(text, i) if c == "<" and text[i - 1] != "<" else None
        if mark:
            words.append(mark.group(2))
            i = mark.end()
            continue
        if c == "\n" and words:  # skip the bodies: a bracket or a quote in them closes nothing
            i += 1
            while words and i < len(text):
                end = text.find("\n", i)
                end = len(text) if end < 0 else end
                if text[i:end].strip() == words[0]:
                    words.pop(0)
                i = end + 1
            continue
        if c == "\\":
            i += 1
        elif c == "'":
            i = max(text.find("'", i + 1), i)
        elif c == '"':
            i = end_of_string(text, i + 1) - 1
        depth += (c == opened) - (c == closed)
        i += 1
    return i


def end_of_string(text, i):
    """The index after the double quote that ends the string that starts at i."""
    while i < len(text) and text[i] != '"':
        if text[i] == "\\":
            i += 2
        elif text.startswith("$(", i):
            i = closing(text, i + 2, "(", ")")
        else:
            i += 1
    return i + 1


def substitutions(text):
    """The commands that a double-quoted string runs."""
    found, i = [], 0
    while i < len(text):
        if text[i] == "\\":
            i += 2
        elif text.startswith("$(", i) and not text.startswith("$((", i):
            end = closing(text, i + 2, "(", ")")
            found.append(text[i + 2:end - 1])
            i = end
        elif text[i] == "`":
            end = text.find("`", i + 1)
            end = len(text) if end < 0 else end
            found.append(text[i + 1:end])
            i = end + 1
        else:
            i += 1
    return found


def shell_text(command, strings=None, scripts=None):
    """The command without comments, here-document bodies and quoted text, in one pass.

    Kept: a quoted duration or variable, what a double-quoted string runs, and the script given to a
    shell. strings collects the quoted text, scripts what another program is given with -c.
    """
    strings = [] if strings is None else strings
    scripts = [] if scripts is None else scripts
    out, pending, i, n = [], [], 0, len(command)
    while i < n:
        c = command[i]
        if c == "\\":
            out.append(" " if command[i + 1:i + 2] == "\n" else command[i:i + 2])
            i += 2
        elif c in "'\"":
            end = (command.find("'", i + 1) + 1 or n + 1) if c == "'" else end_of_string(command, i + 1)
            inner, before = command[i + 1:end - 1], "".join(out)[-80:]
            strings.append(inner)
            if re.search(r"(?:ba|z|da)?sh\s+(?:-\w+\s+)*-\w*c\s*$|\beval\s*$", before):
                out.append("\n" + shell_text(inner, strings, scripts) + "\n")
            elif re.fullmatch(DURATION + r"|\$\{?\w+\}?", inner):
                out.append(inner)
            else:
                if re.search(r"\s-c\s*$", before):
                    scripts.append(inner)
                runs = substitutions(inner) if c == '"' else []
                out.append(" ".join(f"$({shell_text(x, strings, scripts)})" for x in runs) or ("Q" if inner else ""))
            i = end
        elif c == "#" and (i == 0 or command[i - 1] in " \t\n;&|()"):
            i = command.find("\n", i) if "\n" in command[i:] else n
        elif (command.startswith("((", i) and command[closing(command, i + 2, "(", ")"):][:1] == ")"
              and not re.search(r"\bfor\s*$", "".join(out[-5:]))):
            end = closing(command, i + 1, "(", ")")
            inner = command[i + 2:end - 2].strip()
            if out and out[-1] == "$":
                out.append(inner if inner.isdigit() else "ARITHMETIC")
                if inner.isdigit():
                    del out[-2]
            else:
                out.append(" true ")
            i = end
        elif command.startswith("<<<", i):
            out.append(" ")
            i += 3
        elif HEREDOC.match(command, i):
            m = HEREDOC.match(command, i)
            line = "".join(out).rsplit("\n", 1)[-1]
            pending.append((m.group(2), re.search(r"(?:^|[\s;&|/])(?:ba|z|da)?sh\b[^;&|]*$", line) is not None))
            out.append(" ")
            i = m.end()
        elif c == "\n" and pending:
            i += 1
            for word, shell in pending:
                body = []
                while i < n:
                    end = command.find("\n", i)
                    end = n if end < 0 else end
                    line, i = command[i:end], end + 1
                    if line.strip() == word:
                        break
                    body.append(line)
                if shell:
                    out.append("\n" + shell_text("\n".join(body), strings, scripts))
            pending = []
            out.append("\n")
        else:
            out.append(c)
            i += 1
    return "".join(out)


def duration(word):
    unit = word[-1] if word[-1] in "smhd" else ""
    return float(word[:-1] if unit else word) * UNITS[unit]


def seconds(args, variables):
    total = 0.0
    for word in args.split():
        name = re.fullmatch(r"\$\{?(\w+)\}?", word)
        if name:
            word = variables.get(name.group(1), "")
        total += UNBOUNDED if word == "infinity" else duration(word) if re.fullmatch(DURATION, word) else UNKNOWN_SLEEP
    return total


def iterations(kind, head, variables):
    if kind != "for":
        return UNBOUNDED
    def value(word):
        name = re.fullmatch(r"\$\{?(\w+)\}?", word)
        word = variables.get(name.group(1), "") if name else word
        return int(word) if word.isdigit() else None
    m = re.search(r"\bseq\s+(\S+?)(?:\s+(\S+?))?(?:\s+(\S+?))?\s*[)`]", head)
    if m:
        numbers = [value(g) for g in m.groups() if g]
        if None in numbers:
            return 60
        if len(numbers) == 1:
            return numbers[0]
        first, last, step = numbers[0], numbers[-1], numbers[1] if len(numbers) == 3 else 1
        return max(0, (last - first) // max(step, 1) + 1)
    m = re.search(r"\{(\d+)\.\.(\d+)(?:\.\.(\d+))?\}", head)
    if m:
        return abs(int(m.group(2)) - int(m.group(1))) // max(int(m.group(3) or 1), 1) + 1
    m = re.search(r"<=?\s*(\S+?)\s*;", head)
    if m:
        return value(m.group(1)) or 60
    words = re.search(r"\bin\b(.*)", head, re.S)
    return len(words.group(1).replace(";", " ").split()) if words else 60


def only_looks(text):
    """True when every command in the text waits, reads or tests, and none does work."""
    for segment in re.split(r"[;&|(){}`\n]", text):
        words = [w for w in segment.split() if not re.match(r"^\w+=", w) and w not in KEYWORDS and w != "$"]
        words = [w for w in words if not re.match(r"^\d*[<>]", w)]
        if not words or segment.strip().startswith("for "):
            continue
        first = words[0].rsplit("/", 1)[-1]
        if first == "git":
            rest = re.sub(r"\s-[Cc]\s+\S+", "", " ".join(words)).split()[1:]
            rest = [w for w in rest if not w.startswith("-")]
            if rest and rest[0] in GIT_LOOK:
                continue
            return False
        # A number, an option, an operator or a quoted word opens a segment only after a split test.
        if first in LOOK or first == "Q" or re.match(r"-|\d+$|[!=<>+*%]", first):
            continue
        if len(words) == 1 and re.fullmatch(r"\$\w+", first):
            continue
        return False
    return True


def script_sleep(script):
    """Seconds a program given with -c sleeps, unless it probes a service."""
    if re.search(r"\b(?:urllib|http|socket|requests|httpx|subprocess)\b", script):
        return 0.0
    times = re.search(r"\brange\(\s*(\d+)\s*(?:,\s*(\d+)\s*)?(?:,\s*(\d+)\s*)?\)", script)
    first, last, step = (int(g) if g else None for g in times.groups()) if times else (0, 0, 0)
    factor = len(range(*((first,) if last is None else (first, last, step or 1)))) if times else UNBOUNDED if re.search(r"\bwhile\b", script) else 1
    return factor * sum(float(n) for n in re.findall(r"\bsleep\(\s*(\d+(?:\.\d+)?)\s*\)", script))


def analyse(command):
    """(seconds of waiting, does the command only wait and look, does it sleep and read a task's output)."""
    seen = []

    def limited_shell(m):
        waited, looks, reads_one = analyse(m.group(2)[1:-1])
        seen.append(reads_one)
        return f"sleep {min(waited, duration(m.group(1))):.3f}" + ("" if looks else "; work")

    strings, scripts = [], []
    text = TIMEOUT_SHELL.sub(limited_shell, command)
    text = shell_text(text, strings, scripts)
    reads = TASK_OUTPUT.search("\n".join([text, *strings])) is not None
    text = TIMEOUT_WAIT.sub(lambda m: f"sleep {min(duration(m.group(1)), duration(m.group(2) or m.group(1))):.3f}", text)
    text = re.sub(r"\d*>&\d|&?\d*>>?\s*(?!/dev/tcp/)[^\s;&|()<>]+", " ", text)
    inline = sum(script_sleep(x) for x in scripts)
    variables = dict(re.findall(r"(?:^|[\s;])(\w+)=(\d+(?:\.\d+)?[smhd]?)(?=[\s;]|$)", text))
    # What runs in the background does not hold the command: (sleep 60; kill $P) &, { ...; } &, sleep 5 &
    text = re.sub(r"\([^()]*\)" + BACKGROUND + r"|\{[^{}]*\}" + BACKGROUND, " ", text)
    text = re.sub(r"\bsleep[ \t]+[^\s&;]+[ \t]*" + BACKGROUND, " ", text)
    text = FOLLOW.sub(f"\nsleep {UNBOUNDED}\n", text)
    looks = only_looks(text)
    reads_task = any(seen) or reads and (inline > 0 or SLEEP.search("\n" + text) is not None)
    while True:
        m = LOOP.search(text)
        if not m:
            break
        before, kind, head, body = m.groups()
        if re.match(r"[^;&|\n]*" + BACKGROUND, text[m.end():]):
            text = text[:m.start()] + before + " true " + text[m.end():]
            continue
        inner = head + "\n" + body
        wait = sum(seconds(x, variables) for x in SLEEP.findall("\n" + inner))
        # A loop that runs a program, in its condition or in its body, probes or works.
        if NETWORK.search("\n" + inner) or not only_looks(body) or (kind != "for" and not only_looks(head)):
            replacement = " work "
        else:
            replacement = f"\nsleep {wait * iterations(kind, head, variables):.0f}\n" if wait else " true "
        text = text[:m.start()] + before + replacement + text[m.end():]
    return inline + sum(seconds(x, variables) for x in SLEEP.findall("\n" + text)), looks, reads_task


def saves_work(command):
    """True for the git commands an agent needs to hand over: nothing that reads much or runs a program."""
    text = re.sub(r"\d*>&\d|&?\d*>>?\s*/dev/null", " ", shell_text(command))
    for part in re.split(r"&&|[;&|\n(){}`]", text):
        part = part.strip().rstrip("$").strip()
        if part and not re.fullmatch(r"cat|(?:tail|head)(?:\s+-n?\s?\d+)?|cd\s+[^\s<>]+|git\s+(?:-C\s+[^\s<>]+\s+)?(?:(?:status|add|commit|rev-parse)\b[^<>]*|"
                                     r"log\s+(?:--oneline\s+)?-n?\s?\d{1,2}(?:\s+--oneline)?|diff\s+--(?:stat|name-only)(?:\s+[^\s<>-][^\s<>]*)*)", part):
            return False
    return "git" in command


# -- where are we ----------------------------------------------------------------------------

def find_state(cwd):
    """The nearest state file at or above cwd, or None."""
    here = os.path.abspath(cwd or ".")
    while True:
        for name in STATE_FILES:
            path = os.path.join(here, name)
            if os.path.isfile(path):
                try:
                    with open(path, encoding="utf-8") as fh:
                        state = json.load(fh)
                except (OSError, ValueError):
                    return None
                return state if isinstance(state, dict) else None
        parent = os.path.dirname(here)
        if parent == here:
            return None
        here = parent


def in_workflow(event, state):
    if CONDUCTOR_AGENT.match(str(event.get("agent_type") or "")):
        return True
    if not state or state.get("workflow_complete") is True:
        return False
    if str(state.get("workflow_status") or "").lower() in FINISHED:
        return False
    run_mode = state.get("run_mode")
    owner = run_mode.get("session_id") if isinstance(run_mode, dict) else None
    return not owner or owner == event.get("session_id")


def headless(env):
    """claude -p and the Agent SDK: the sessions in which Claude can wait for an agent."""
    entry = env.get("CLAUDE_CODE_ENTRYPOINT", "")
    return entry.startswith("sdk-") or (not entry and env.get("CLAUDE_CODE_SESSION_ATTENDED") == "0")


def context_cap(env):
    raw = str(env.get("CONDUCTOR_CONTEXT_CAP", "")).strip().lower()
    if raw in ("off", "0", "false", "no"):
        return None
    m = re.fullmatch(r"(\d+)(k?)", raw)
    if not m:
        return DEFAULT_CAP
    return max(MIN_CAP, int(m.group(1)) * (1000 if m.group(2) else 1))


def lines_from_end(path):
    """The lines of a file, last first, however long they are, back to MAX_TAIL bytes."""
    try:
        with open(path, "rb") as fh:
            position, rest = fh.seek(0, os.SEEK_END), b""
            stop = max(0, position - MAX_TAIL)
            while position > stop:
                size = min(BLOCK, position - stop)
                position -= size
                fh.seek(position)
                parts = (fh.read(size) + rest).split(b"\n")
                rest = parts[0]
                yield from reversed(parts[1:])
            if position == 0:
                yield rest
    except OSError:
        return


def context_tokens(event):
    """Tokens in the last request of this agent, or None when unknown or just compacted."""
    path = str(event.get("transcript_path") or "")
    if event.get("agent_id"):
        if not re.fullmatch(r"[\w-]+", str(event["agent_id"])) or not path.endswith(".jsonl"):
            return None
        path = os.path.join(path[:-len(".jsonl")], "subagents", f"agent-{event['agent_id']}.jsonl")
    for line in lines_from_end(path):
        if b'"compact_boundary"' not in line and b'"usage"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if not isinstance(entry, dict):
            continue
        if entry.get("subtype") == "compact_boundary":
            return None  # compacted after the last recorded request; the next one will tell
        if not event.get("agent_id") and entry.get("isSidechain"):
            continue
        message = entry.get("message")
        usage = message.get("usage") if entry.get("type") == "assistant" and isinstance(message, dict) else None
        if isinstance(usage, dict) and message.get("model") != "<synthetic>":
            keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            return sum(usage[k] for k in keys if isinstance(usage.get(k), int))
    return None


# -- decisions -------------------------------------------------------------------------------

def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def counter_path(event):
    """A counter file for this agent in a private directory of this user, or None."""
    owner = os.getuid() if hasattr(os, "getuid") else 0
    folder = os.path.join(tempfile.gettempdir(), f"conductor-efficiency-{owner}")
    try:
        os.mkdir(folder, 0o700)
    except FileExistsError:
        pass
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != owner or stat.S_IMODE(info.st_mode) & 0o077:
        return None
    key = re.sub(r"[^\w-]", "", f"{event.get('session_id', '')}-{event.get('agent_id') or 'main'}")[:120]
    return os.path.join(folder, key)


def waits_in_row(event, kind):
    """Count the waits of one agent. kind: "wait" adds one, "work" starts again, "look" changes nothing."""
    try:
        path = counter_path(event)
        if path is None or kind == "look":
            return 0
        if kind == "work":
            if os.path.lexists(path):
                os.unlink(path)
            return 0
        flags = os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        with os.fdopen(os.open(path, flags, 0o600), "r+", encoding="ascii") as fh:
            count = int(fh.read(8) or 0) + 1
            fh.seek(0)
            fh.write(str(count))
            fh.truncate()
        return count
    except (OSError, ValueError):
        return 0


def how_to_wait(event, env):
    if event.get("agent_id"):
        return ("Run the command itself in the foreground with a long enough `timeout` (up to 600000 ms), or start it "
                "with `&` and use `wait` in the same call; split a job that needs longer. If you end your turn, your "
                "background commands are stopped.")
    if headless(env):
        return ("Dispatch agents in the foreground (`run_in_background: false`), several in one message when they are "
                "independent: the call returns when they finish and costs no turn. Run a long command in the "
                "foreground with a `timeout` up to 600000 ms.")
    return ("End your turn now. The completion notification of a background agent or command wakes you; you do not "
            "need to look.")


def check_bash(event, env):
    command = str((event.get("tool_input") or {}).get("command") or "")
    waited, looks, reads_task = analyse(command)
    limit = (event.get("tool_input") or {}).get("timeout")
    if isinstance(limit, (int, float)) and limit > 0:  # the Bash tool ends the command then
        waited = min(waited, limit / 1000)
    advice = how_to_wait(event, env)
    server = ("Waiting for a service to start is fine: probe it, e.g. "
              "`for i in $(seq 1 60); do curl -sf URL && break; sleep 1; done`. A test that must let time pass "
              "(an expiry, a lockout) sleeps inside its test program.")
    if reads_task:
        return deny(f"NO POLLING: this command sleeps and then reads the output of a background task. {advice}")
    if waited > MAX_WAIT:
        how_long = "without a limit" if waited >= UNBOUNDED / 100 else f"up to {waited:.0f} s"
        return deny(f"NO POLLING: this command sleeps {how_long} (allowed: {MAX_WAIT} s). Every look re-sends "
                    f"the whole conversation. {advice} {server}")
    waits = (waited >= 1 and looks) or waited >= LONG_WAIT
    if waits_in_row(event, "wait" if waits else "look" if looks else "work") > MAX_WAITS_IN_ROW:
        return deny(f"NO POLLING: more than {MAX_WAITS_IN_ROW} waits in a row with no work between them. {advice} {server}")
    return None


def over_cap(event, env):
    cap = context_cap(env)
    tokens = context_tokens(event) if cap else None
    return (tokens, cap) if tokens is not None and tokens > cap else None


def check_cap(event, env):
    tool = event.get("tool_name")
    if event.get("agent_id"):
        if tool not in CAPPED_TOOLS:
            return None
        command = str((event.get("tool_input") or {}).get("command") or "")
        if tool == "Bash" and saves_work(command):
            return None
        over = over_cap(event, env)
        return over and deny(
            f"CONTEXT CAP: this agent is at {over[0]} tokens, over the {over[1]} cap. Stop here. Write a handoff file "
            "with the Write tool (done, files changed, checks run and their result, what remains, next step), commit "
            "with git, and return its path. The orchestrator gives the remaining work to a fresh agent. Report every "
            "check you did not run as not run. If you have no Write tool, return your findings so far and list exactly "
            "what you did not review.")
    if tool not in ("Agent", "Task", "SendMessage"):
        return None
    over = over_cap(event, env)
    if not over:
        return None
    start = "`claude --autocompact 150k`"
    fix = (f"Then end your turn: say the run is paused at the context cap and continues with {start} and the workflow's "
           "resume command." if headless(env) else
           "Then ask the operator to run `/autocompact 150k` (or `/compact`) here; the context shrinks at the next "
           f"turn and dispatches work again. Next time start with {start}.")
    return deny(f"CONTEXT CAP: the orchestrator is at {over[0]} tokens, over the {over[1]} cap. Bring the state file up to "
                f"date first, with every open check still listed as open. {fix} Do not skip a check because of the cap.")


def check_dispatch(event, env):
    given = event.get("tool_input")
    if not headless(env) or not isinstance(given, dict):
        return None
    if given.get("subagent_type") == "fork":
        return deny("FRESH CONTEXT: a fork copies this whole conversation and runs in the background. Dispatch a named "
                    "agent in the foreground and give it the files it needs.")
    if given.get("run_in_background") is False:
        return None
    if event.get("permission_mode") == "auto":  # auto mode may refuse a call whose input a hook changed
        return deny("NO POLLING: in a headless run dispatch agents with `run_in_background: false`, several in one "
                    "message when they are independent. Send the same call again with that parameter.")
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                   "updatedInput": {**given, "run_in_background": False}}}


def check_message(event, env):
    target = str((event.get("tool_input") or {}).get("to") or "")
    transcript = str(event.get("transcript_path") or "")
    if not headless(env) or not re.fullmatch(r"[\w-]+", target) or not transcript.endswith(".jsonl"):
        return None
    meta = os.path.join(transcript[:-len(".jsonl")], "subagents", f"agent-{target}.meta.json")
    try:
        with open(meta, encoding="utf-8") as fh:
            if json.load(fh).get("finished") is not True:
                return None  # still running: a message steers it, nothing is resumed
    except (OSError, ValueError, AttributeError):
        return None
    return deny("FRESH CONTEXT: do not resume a finished agent in a headless run. It re-reads its whole old conversation "
                "and runs in the background, where nothing waits for it. Dispatch a new agent of the same type in the "
                "foreground and give it the files: the spec, the findings or report to act on, and the commit.")


def decide(event, env):
    if not in_workflow(event, find_state(event.get("cwd"))):
        return None
    tool = event.get("tool_name")
    decision = check_cap(event, env)
    if tool in ("Edit", "Write", "MultiEdit", "NotebookEdit", "Agent", "Task"):
        waits_in_row(event, "work")
    if not decision and tool == "Bash":
        decision = check_bash(event, env)
    elif not decision and tool in ("Agent", "Task"):
        decision = check_dispatch(event, env)
    elif not decision and tool == "SendMessage":
        decision = check_message(event, env)
    return decision


def main():
    try:
        event = json.load(sys.stdin)
        decision = decide(event, os.environ) if isinstance(event, dict) else None
    except Exception as exc:  # fail open, and say so
        print(f"efficiency-guard: not checked: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 0
    if decision:
        print(json.dumps(decision))
    return 0


if __name__ == "__main__":
    sys.exit(main())
