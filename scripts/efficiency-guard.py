#!/usr/bin/env python3
"""efficiency-guard.py: PreToolUse hook that saves tokens in a conductor workflow (docs/EFFICIENCY.md).

In a headless session (claude -p, the Agent SDK without a person attending) it changes every agent dispatch to a foreground one,
so the call returns when the agent is done and there is nothing to poll. It refuses in the
main session of a workflow a shell command that only sleeps and looks, and in a headless one also SendMessage, which re-sends the
whole conversation of a finished agent. It changes nothing but `run_in_background`, and it is not a security control: a poll written in another way goes through. Always exits 0; on an internal error it leaves the call
as it is and says so on stderr. scripts/run-report.py counts polls with the same rule.
"""

import json
import os
import re
import shlex
import sys

FINISHED = {"completed", "complete", "released", "failed", "cancelled", "stopped"}
LOOKS = {"cat", "tail", "head", "ls", "wc", "grep", "egrep", "fgrep", "rg", "stat", "ps", "pgrep", "jobs", "date", "echo", "printf", "pwd", "true", "du", "test", "[",
         "sed", "jq", "cut", "sort", "uniq", "tr", "cd"}
LOOKS_GIT = {"log", "status", "diff", "show"}
# An argument with which a program of LOOKS, or git, writes a file, starts a program or sets something. Too wide is right here: such a command is left alone.
DOES = {"sort": r"-[^-]*o|--[oc]", "git": r"--ou|--ext|--textconv", "rg": r"--pre|--hostname", "jobs": r"-", "date": r"(?!\+|-u$)"}
SHORTEST = 10  # seconds: a shorter sleep is a pause for something just started, not a poll
REFUSED = "POLLING REFUSED"
INSTEAD = (REFUSED + ": nothing ran. This command only sleeps and looks, and every such turn re-sends the whole conversation. For agents: start them in the "
           "foreground (run_in_background: false), independent ones in one message; the call returns when they are done. In an interactive session, end the turn: "
           "a finished background agent wakes it. For a command or a service: wait in ONE command that ends by itself, with a Bash timeout, for example "
           "`until <check>; do sleep 5; done` or `curl --retry`.")
FRESH = ("MESSAGE REFUSED: nothing was sent. In a headless workflow a message wakes a finished agent in the background with its whole old conversation. Start a "
         "fresh agent instead, in the foreground (run_in_background: false), and give it the files: the spec, the findings and the commit.")


def in_workflow(event):
    """A conductor agent, or a session whose directory has its own unfinished workflow."""
    if re.match(r"conductor-(?:dev|kernel):", str(event.get("agent_type") or "")):
        return True
    here = os.path.abspath(event.get("cwd") or ".")
    while True:
        for name in ("conductor-state.json", "workflow-state.json"):
            path = os.path.join(here, name)
            if os.path.isfile(path):
                with open(path, encoding="utf-8") as fh:
                    state = json.load(fh)
                run_mode = state.get("run_mode")
                owner = run_mode.get("session_id") if isinstance(run_mode, dict) else None
                return (state.get("workflow_complete") is not True
                        and str(state.get("workflow_status") or state.get("status") or "").lower() not in FINISHED
                        and (not owner or owner == event.get("session_id")))
        if os.path.dirname(here) == here:
            return False
        here = os.path.dirname(here)


def looks(name, rest):
    """Whether a command only reads. When in doubt it does not."""
    if name == "git":
        known = bool(rest) and rest[0] in LOOKS_GIT
    elif name == "sed":  # only "print these lines": its scripts can write files
        known = len(rest) > 1 and rest[0] == "-n" and bool(re.fullmatch(r"[\d,$]+p", rest[1])) and not any(word.startswith("-") for word in rest[2:])
    elif name == "uniq":  # a second file name is the one it writes; "-" is one, the number after -f, -s and -w is none
        words = re.sub(r"(^| )-[a-zA-Z]*[fsw] \d+(?= |$)", "", " ".join(rest)).split()
        known = "--" not in words and sum(word == "-" or not word.startswith("-") for word in words) < 2
    else:
        known = name in LOOKS
    return known and not (name in DOES and any(re.match(DOES[name], word) for word in rest))


def polls(command):
    """Whether a shell command only sleeps (SHORTEST seconds or more in all) and looks. When in doubt it does not."""
    text = re.sub(r"\d?>\s*/dev/null|\d>&\d", " ", str(command)).replace("\n", " ; ")
    if "sleep" not in text or "`" in text or "$(" in text:
        return False
    lexer = shlex.shlex(text, posix=True, punctuation_chars=True)
    lexer.whitespace_split, lexer.commenters = True, ""
    try:
        words = list(lexer)
    except ValueError:  # an open quote
        return False
    parts, slept = [[]], 0.0
    for word in words:
        if word in (";", "&&", "||", "|"):
            parts.append([])
        elif re.fullmatch(r"[();<>|&]+", word):  # a redirection, a subshell, the background
            return False
        else:
            parts[-1].append(word)
    for part in filter(None, parts):
        name, rest = os.path.basename(part[0]), part[1:]
        if name == "sleep":
            for given in rest:
                time = re.fullmatch(r"(\d{1,9}(?:\.\d{1,9})?)([smhd]?)", given)
                if not time:
                    return False
                slept += float(time[1]) * {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}[time[2]]
        elif not looks(name, rest):
            return False
    return slept >= SHORTEST


def decide(event, env):
    given = event.get("tool_input") or {}
    if event.get("tool_name") == "Bash":  # an agent may wait for its own command; a command in the background holds up no turn
        if event.get("agent_id") or given.get("run_in_background") is True or not polls(given.get("command") or "") or not in_workflow(event):
            return None
        return {"permissionDecision": "deny", "permissionDecisionReason": INSTEAD}
    headless = env.get("CLAUDE_CODE_ENTRYPOINT", "").startswith("sdk-") and env.get("CLAUDE_CODE_SESSION_ATTENDED") != "1"
    if event.get("tool_name") == "SendMessage":  # an agent may answer or ask another one
        return {"permissionDecision": "deny", "permissionDecisionReason": FRESH} if headless and not event.get("agent_id") and in_workflow(event) else None
    # In auto mode a call whose input a hook changed can be refused, so it is left alone there. A fork
    # always runs in the background.
    if (event.get("tool_name") not in ("Agent", "Task") or not headless
            or event.get("permission_mode") == "auto" or given.get("run_in_background") is False
            or given.get("subagent_type") == "fork" or not in_workflow(event)):
        return None
    return {"updatedInput": {**given, "run_in_background": False}}


def main():
    try:
        decision = decide(json.load(sys.stdin), os.environ)
    except Exception as exc:
        print(f"efficiency-guard: call left as it is: {type(exc).__name__}: {exc}", file=sys.stderr)
        return
    if decision:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", **decision}}))


if __name__ == "__main__":
    main()
