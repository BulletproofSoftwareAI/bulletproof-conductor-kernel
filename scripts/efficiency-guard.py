#!/usr/bin/env python3
"""efficiency-guard.py: PreToolUse hook that stops wait-and-look turns and oversized contexts.

Every model turn re-sends the whole conversation, so a turn that only sleeps and looks costs as
much as a turn that works. This hook acts only inside a conductor workflow: in an agent of a
conductor plugin, or in a session whose directory holds an unfinished conductor-state.json /
workflow-state.json of that session. It never touches a security, privacy or quality check.

What it does (docs/EFFICIENCY.md)
  Bash         denies a command that waits for an agent or a background task by sleeping. Allowed:
               short waits (30 s or less in one command, at most 3 such commands in a row), a loop
               that probes a service over the network, a loop that does work, a sleep inside a program.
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
import sys

DEFAULT_CAP = 150_000
MIN_CAP = 100_000
MAX_WAIT = 30          # seconds of sleep one command may contain
MAX_WAITS_IN_ROW = 3   # consecutive commands that only wait and look
UNKNOWN_SLEEP = 5      # a duration we cannot read
UNBOUNDED = 1_000_000  # iterations of a while/until loop
TAIL_BYTES = 1_000_000
STATE_FILES = ("conductor-state.json", "workflow-state.json")
FINISHED = {"completed", "complete", "released", "failed", "cancelled", "stopped"}
CONDUCTOR_AGENT = re.compile(r"^conductor-(?:dev|kernel):")
CAPPED_TOOLS = {"Read", "Grep", "Glob", "WebFetch", "WebSearch", "Bash", "Agent", "Task"}

HEREDOC = re.compile(r"<<-?\s*(['\"]?)([A-Za-z_]\w*)\1")
TASK_OUTPUT = re.compile(r"/tasks/[\w-]+\.output\b|/subagents/agent-[\w-]+")
NETWORK = re.compile(r"(?:^|[\s;&|(`])(?:curl|wget|nc|ncat|http|https|pg_isready|redis-cli|mysqladmin|psql|"
                     r"docker|podman|kubectl|gh|openssl|grpcurl|websocat|codehardener-curl\.sh)\b|/dev/tcp/|"
                     r"codehardener-curl\.sh")
UNITS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}
SLEEP = re.compile(r"(?:^|[;&|(){}`\n]|\b(?:do|then|else|time|exec|env|command|nohup)\s)\s*"
                   r"(?:/usr/bin/|/bin/)?sleep((?:[ \t]+[^\s;&|(){}<>`]+)+)")
LOOP = re.compile(r"\b(for|while|until)\b((?:(?!\bdo\b|\bfor\b|\bwhile\b|\buntil\b).)*)\bdo\b"
                  r"((?:(?!\bdo\b|\bdone\b).)*)\bdone\b", re.S)
KEYWORDS = {"do", "then", "else", "elif", "if", "fi", "done", "for", "while", "until", "!", "time", "in", "case", "esac"}
LOOK = {"[", "[[", "]", "]]", "test", "true", "false", ":", "break", "continue", "exit", "return", "sleep", "echo",
        "printf", "cat", "tail", "head", "ls", "stat", "wc", "grep", "egrep", "fgrep", "rg", "jq", "sed", "awk", "tr",
        "cut", "sort", "uniq", "date", "find", "ps", "pgrep", "kill", "cd", "pwd", "seq", "expr", "basename", "dirname",
        "diff", "cmp", "md5sum", "sha256sum", "du", "file", "xargs"}
GIT_LOOK = {"status", "log", "diff", "show", "rev-parse", "branch", "ls-files"}


# -- shell text ------------------------------------------------------------------------------

def strip_heredocs(command):
    """Drop here-document bodies: text for a file or a program is not a wait of this command."""
    out, pending = [], []
    for line in command.split("\n"):
        if pending:
            word, keep = pending[0]
            if line.strip() == word:
                pending.pop(0)
            elif keep:
                out.append(line)
            continue
        shell = re.search(r"(?:^|[\s;&|/])(?:ba|z|da)?sh\b[^;&|]*<<", line) is not None
        pending = [(m.group(2), shell) for m in HEREDOC.finditer(line)]
        out.append(HEREDOC.sub(" ", line))
    return "\n".join(out)


def strip_quotes(text):
    """Blank quoted strings, except the script given to a shell with -c."""
    def replace(m):
        before = text[:m.start()]
        if re.search(r"(?:ba|z|da)?sh\s+(?:-\w+\s+)*-\w*c\s*$", before):
            return "\n" + m.group(0)[1:-1] + "\n"
        return "Q" if len(m.group(0)) > 2 else ""
    return re.sub(r"'[^']*'|\"(?:\\.|[^\"\\])*\"", replace, text)


def seconds(args, variables):
    total = 0.0
    for word in args.split():
        name = re.fullmatch(r"\$\{?(\w+)\}?", word)
        if name:
            word = variables.get(name.group(1), "")
        number = re.fullmatch(r"(\d+(?:\.\d+)?|\.\d+)([smhd]?)", word)
        total += float(number.group(1)) * UNITS[number.group(2)] if number else UNKNOWN_SLEEP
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
    m = re.search(r"\{(\d+)\.\.(\d+)\}", head)
    if m:
        return abs(int(m.group(2)) - int(m.group(1))) + 1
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
            rest = [w for w in words[1:] if not w.startswith("-")]
            if rest and rest[0] in GIT_LOOK:
                continue
            return False
        # A number, an option or a quoted word opens a segment only inside $(( )) or a split test.
        if first in LOOK or first == "Q" or re.match(r"-|\d+$", first):
            continue
        if len(words) == 1 and re.fullmatch(r"\$\w+", first):
            continue
        return False
    return True


def analyse(command):
    """(seconds of waiting, does the command only wait and look, does it sleep and read a task's output)."""
    raw = strip_heredocs(command)
    inline = sum(float(n) for script in re.findall(r"\s-c\s+('[^']*'|\"(?:\\.|[^\"\\])*\")", raw)
                 for n in re.findall(r"\btime\.sleep\(\s*(\d+(?:\.\d+)?)\s*\)", script))
    text = strip_quotes(raw)
    text = re.sub(r"(?m)(^|\s)#.*$", " ", text)
    variables = dict(re.findall(r"(?:^|[\s;])(\w+)=(\d+(?:\.\d+)?[smhd]?)(?=[\s;]|$)", text))
    # A watchdog in the background does not hold the command: (sleep 60; kill $P) & and sleep 5 &
    text = re.sub(r"\([^()]*\)\s*&(?!&)", " ", text)
    text = re.sub(r"\bsleep[ \t]+\S+[ \t]*&(?!&)", " ", text)
    looks = only_looks(text)
    reads_task = (inline > 0 or SLEEP.search("\n" + text) is not None) and TASK_OUTPUT.search(raw) is not None
    while True:
        m = LOOP.search(text)
        if not m:
            break
        kind, head, body = m.groups()
        inner = head + "\n" + body
        wait = sum(seconds(s, variables) for s in SLEEP.findall("\n" + inner))
        if NETWORK.search(inner) or not only_looks(body):
            replacement = " work "
        else:
            replacement = f"\nsleep {wait * iterations(kind, head, variables):.0f}\n" if wait else " "
        text = text[:m.start()] + replacement + text[m.end():]
    return inline + sum(seconds(s, variables) for s in SLEEP.findall("\n" + text)), looks, reads_task


# -- where are we ----------------------------------------------------------------------------

def find_state(cwd):
    """(directory, state) of the nearest state file at or above cwd, or (None, None)."""
    here = os.path.abspath(cwd or ".")
    while True:
        for name in STATE_FILES:
            path = os.path.join(here, name)
            if os.path.isfile(path):
                try:
                    with open(path, encoding="utf-8") as fh:
                        state = json.load(fh)
                except (OSError, ValueError):
                    return None, None
                return (here, state) if isinstance(state, dict) else (None, None)
        parent = os.path.dirname(here)
        if parent == here:
            return None, None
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


def context_tokens(event):
    """Tokens in the last request of this agent, or None when unknown or just compacted."""
    path = str(event.get("transcript_path") or "")
    if event.get("agent_id"):
        if not re.fullmatch(r"[\w-]+", str(event["agent_id"])) or not path.endswith(".jsonl"):
            return None
        path = os.path.join(path[:-len(".jsonl")], "subagents", f"agent-{event['agent_id']}.jsonl")
    try:
        with open(path, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            fh.seek(max(0, size - TAIL_BYTES))
            lines = fh.read().split(b"\n")
    except OSError:
        return None
    for line in reversed(lines[1:] if size > TAIL_BYTES else lines):
        if b'"compact_boundary"' not in line and b'"usage"' not in line:
            continue
        try:
            entry = json.loads(line)
        except ValueError:
            continue
        if entry.get("subtype") == "compact_boundary":
            return None  # compacted after the last recorded request; the next one will tell
        if not event.get("agent_id") and entry.get("isSidechain"):
            continue
        message = entry.get("message")
        usage = message.get("usage") if entry.get("type") == "assistant" and isinstance(message, dict) else None
        if isinstance(usage, dict) and message.get("model") != "<synthetic>":
            keys = ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")
            return sum(usage.get(k) or 0 for k in keys)
    return None


# -- decisions -------------------------------------------------------------------------------

def deny(reason):
    return {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                   "permissionDecisionReason": reason}}


def waits_in_row(directory, event, pure):
    """Count consecutive wait-and-look commands of one agent in the hook cache."""
    if not directory:
        return 0
    key = re.sub(r"[^\w-]", "", f"{event.get('session_id', '')}-{event.get('agent_id') or 'main'}")[:120]
    cache = os.path.join(directory, ".conductor-cache")
    path = os.path.join(cache, f"waits-{key}")
    try:
        if not pure:
            if os.path.exists(path):
                os.unlink(path)
            return 0
        os.makedirs(cache, exist_ok=True)
        count = 0
        if os.path.exists(path):
            with open(path, encoding="utf-8") as fh:
                count = int(fh.read(16) or 0)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(str(count + 1))
        return count + 1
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


def check_bash(event, env, directory):
    command = str((event.get("tool_input") or {}).get("command") or "")
    if "sleep" not in command:
        waits_in_row(directory, event, False)
        return None
    waited, looks, reads_task = analyse(command)
    advice = how_to_wait(event, env)
    server = ("Waiting for a service to start is fine: probe it, e.g. "
              "`for i in $(seq 1 60); do curl -sf URL && break; sleep 1; done`.")
    if reads_task:
        return deny(f"NO POLLING: this command sleeps and then reads the output of a background task. {advice}")
    if waited > MAX_WAIT:
        return deny(f"NO POLLING: this command sleeps up to {waited:.0f} s (limit {MAX_WAIT} s). Every look re-sends "
                    f"the whole conversation. {advice} {server}")
    if waits_in_row(directory, event, waited >= 1 and looks) > MAX_WAITS_IN_ROW:
        return deny(f"NO POLLING: more than {MAX_WAITS_IN_ROW} commands in a row only waited and looked. {advice} {server}")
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
        if tool == "Bash" and re.fullmatch(r"\s*(?:cd\s+[^\s;&|]+\s*&&\s*)?git\s[^;&|`$<>]*", command):
            return None
        over = over_cap(event, env)
        return over and deny(
            f"CONTEXT CAP: this agent is at {over[0]} tokens, over the {over[1]} cap. Stop here. Write a handoff file "
            "with the Write tool (done, files changed, checks run and their result, what remains, next step), commit "
            "with git, and return its path. The orchestrator gives the remaining work to a fresh agent. Report every "
            "check you did not run as not run.")
    if tool not in ("Agent", "Task"):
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
    if not headless(env) or not isinstance(given, dict) or given.get("subagent_type") == "fork":
        return None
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
    if not os.path.isfile(meta):
        return None
    return deny("FRESH CONTEXT: do not resume a finished agent in a headless run. It re-reads its whole old conversation "
                "and runs in the background, where nothing waits for it. Dispatch a new agent of the same type in the "
                "foreground and give it the files: the spec, the findings or report to act on, and the commit.")


def decide(event, env):
    directory, state = find_state(event.get("cwd"))
    if not in_workflow(event, state):
        return None
    tool = event.get("tool_name")
    decision = check_cap(event, env)
    if not decision and tool == "Bash":
        decision = check_bash(event, env, directory)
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
