#!/usr/bin/env python3
"""run-report.py: what the agents of a conductor run did with their tokens and documents (docs/EFFICIENCY.md, section 3).

  run-report.py [--json]     run it in the project, after token-budget.py has counted the run

It reads Claude Code's transcripts of the run (the sessions in the record of token-budget.py) and the state file, and prints
  - gates that did not run, with the reason the state file gives,
  - every agent with its model, its turns and its largest context, against the 150,000-token cap,
  - the tokens per model,
  - turns of the main session that only slept and looked (the rule of efficiency-guard.py),
  - every document an agent wrote, with the agents that read it afterwards, and those that nobody read.

It only reads and changes no gate. It counts the replies that token-budget.py counted for this run: not what a session did before
it joined, nor after the end. A call that failed, or whose result is not there, wrote and read nothing. It does not see a document
written by a shell command or a script, and takes a shell command that names a document for a reader. Paths outside the project are
left out. When a transcript is missing or cannot be read, all but the gates is "unknown".
"""

import contextlib
import importlib.util
import json
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CONTEXT_CAP = 150_000
DOCUMENTS = (".md", ".txt", ".rst", ".html", ".pdf", ".json", ".yaml", ".yml")
NO_DOCUMENT = {"conductor-state.json", "workflow-state.json", "BRD-tracker.json", "claude_progress.txt", "feature_list.json", "package.json", "package-lock.json",
               "tsconfig.json", "requirements.txt"}  # the state of the run and files that programs read
FOR_PEOPLE = {"README.md", "CHANGELOG.md", "SUMMARY.md", "OPEN-ITEMS.md", "COMPLIANCE-OVERVIEW.md", "LICENSE.txt"}  # an agent need not read them
SKIPPED = ("skipped", "skip", "unavailable", "error")


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), os.path.join(HERE, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def plain(value, limit=200):
    return " ".join(re.sub(r"[\x00-\x1f\x7f|]", " ", str(value)).split())[:limit]


def skipped_gates(state):
    """[{gate, status, reason}] for each gate that the state file shows as not run."""
    found = []
    entries = [one for one in state.get("skipped_gates") if isinstance(one, dict) and one.get("gate")] if isinstance(state.get("skipped_gates"), list) else []
    reasons = {plain(one["gate"], 80): one.get("reason") for one in entries}

    def add(gate, status, reason, otherwise="no reason recorded"):
        found.append({"gate": plain(gate, 80), "status": plain(status, 60), "reason": plain(reason or reasons.get(plain(gate, 80)) or "") or otherwise})

    hardening = state.get("hardening") if isinstance(state.get("hardening"), dict) else {}
    if str(hardening.get("status")).startswith("skip"):
        where = f" ({plain(hardening['resolved_url'], 100)})" if hardening.get("resolved_url") else ""
        add("hardening", hardening["status"], f"{hardening.get('reason') or reasons.get('hardening') or 'no reason recorded'}{where}")
    review = state.get("adversarialReview") if isinstance(state.get("adversarialReview"), dict) else {}
    if str(review.get("geminiStatus")).lower() in SKIPPED:
        add("adversarial review, second model", review["geminiStatus"], review.get("geminiReason"), "the reviewer did not run")
    status = state.get("verification_status") if isinstance(state.get("verification_status"), dict) else {}
    for gate, value in status.items():
        if value in ("skipped", "skip"):
            add(gate, value, "")
    last = {}
    for one in state.get("gemini_validations") if isinstance(state.get("gemini_validations"), list) else []:
        if isinstance(one, dict):  # a repeated validation is a new entry with the same three: the last one counts
            last[tuple(str(one.get(k)) for k in ("agent_validated", "phase", "step"))] = one
    for one in last.values():
        if one.get("verdict") == "ERROR":
            add(f"validation of {one.get('agent_validated')}", "ERROR", one.get("summary"), "no verdict")
    named = {one["gate"] for one in found}
    for one in entries:
        if plain(one["gate"], 80) not in named:
            add(one["gate"], one.get("status") or "skipped", one.get("reason") or "")
    return found


def name_of(path, main):
    if path == main:
        return "main session"
    with contextlib.suppress(OSError, ValueError, AttributeError), open(path[:-len(".jsonl")] + ".meta.json", encoding="utf-8") as fh:
        return plain(json.load(fh).get("agentType") or "agent", 80)
    return "agent"


def entries(path):
    with open(path, encoding="utf-8", errors="replace") as fh:
        for line in fh:
            with contextlib.suppress(ValueError):
                entry = json.loads(line)
                if isinstance(entry, dict) and isinstance(entry.get("message"), dict):
                    yield entry


def read_run(files, project, counted, polls, refused):
    """Agents, tokens per model, polling turns and document events of the transcripts [(path, its main)]. counted: {id of a reply: whether it is the run's}."""
    agents, models, events, seen, waiting, replies = [], {}, [], set(), {}, {}
    for path, main in files:
        who = {"agent": name_of(path, main), "id": os.path.basename(path)[:-len(".jsonl")], "models": [], "turns": 0, "peak_context": 0}
        for entry in entries(path):
            message, at = entry["message"], str(entry.get("timestamp") or "")
            blocks = [b for b in message.get("content") if isinstance(b, dict)] if isinstance(message.get("content"), list) else []
            for block in blocks:
                call = waiting.pop(str(block.get("tool_use_id")), None) if block.get("type") == "tool_result" else None
                if call and call["poll"] and refused in json.dumps(block.get("content")):
                    replies[call["reply"]]["refused"] = True
                elif call and call["did"] and block.get("is_error") is not True:
                    events.append((at, *call["did"]))
            usage, key = message.get("usage"), message.get("id")
            if entry.get("type") != "assistant" or not counted.get(key):
                continue
            if isinstance(usage, dict) and key and key not in seen:
                seen.add(key)
                sent = sum(int(usage.get(f) or 0) for f in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"))
                model = plain(message.get("model") or "unknown", 60)
                who["turns"] += 1
                who["peak_context"] = max(who["peak_context"], sent)
                if model not in who["models"]:
                    who["models"].append(model)
                models[model] = models.get(model, 0) + sent + int(usage.get("output_tokens") or 0)
            for block in blocks:
                call = block.get("id")
                if block.get("type") != "tool_use" or not call or call in seen:
                    continue
                seen.add(call)
                given, did, poll = block.get("input") if isinstance(block.get("input"), dict) else {}, None, False
                if block.get("name") == "Bash":
                    command = str(given.get("command") or "")
                    poll = path == main and given.get("run_in_background") is not True and polls(command)
                    did = (who["id"], who["agent"], "command", command)
                elif block.get("name") in ("Write", "Edit", "MultiEdit", "Read") and given.get("file_path"):
                    full = os.path.realpath(os.path.join(project, str(given["file_path"])))
                    if full.startswith(project + os.sep):
                        did = (who["id"], who["agent"], "read" if block["name"] == "Read" else "write", os.path.relpath(full, project))
                waiting[str(call)] = {"did": did, "poll": poll, "reply": key}
                reply = replies.setdefault(key, {"only": True, "refused": False})
                reply["only"] = reply["only"] and poll
        if who["turns"]:
            who["over_cap"] = who["peak_context"] > CONTEXT_CAP
            agents.append(who)
    return agents, models, [reply["refused"] for reply in replies.values() if reply["only"]], events


def is_document(path):
    name = os.path.basename(path)
    return name.lower().endswith(DOCUMENTS) and name not in NO_DOCUMENT and not path.startswith((".conductor" + os.sep, ".conductor-cache" + os.sep, ".claude" + os.sep, ".git" + os.sep))


def documents(events):
    """[{path, writers, readers, for_people}]. A reader is another agent than the one that wrote it last, after it was written."""
    found = {}
    for at, one, who, kind, what in sorted(events, key=lambda e: e[0]):
        if kind == "write" and is_document(what):
            row = found.setdefault(what, {"path": what, "writers": [], "readers": [], "for_people": os.path.basename(what) in FOR_PEOPLE, "last": one})
            row["last"] = one
            if who not in row["writers"]:
                row["writers"].append(who)
        elif kind != "write":
            for path, row in found.items():
                hit = what == path if kind == "read" else re.search(r"(?<![\w.-])" + re.escape(path) + r"(?![\w-]|\.\w)", what)
                if hit and one != row["last"] and who not in row["readers"]:
                    row["readers"].append(who)
    for row in found.values():
        del row["last"]
    return sorted(found.values(), key=lambda row: row["path"])


def report():
    budget, guard = load("token-budget"), load("efficiency-guard")
    where = budget.home({})
    rec, state = budget.peek(where), budget.read_state({})
    if rec.get("before") and not budget.own_state({}, rec):
        rec = rec["before"]
    sessions, files, whole = rec.get("sessions") or {}, [], True
    base = os.path.join(os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude"), "projects")
    for session in sessions:
        mains = budget.glob.glob(f"{budget.glob.escape(base)}/*/{budget.glob.escape(session)}.jsonl")
        whole = whole and bool(mains)
        for main in mains:
            files += [(path, main) for path in budget.transcripts(main)]
            for folder in (main[:-len(".jsonl")], os.path.join(main[:-len(".jsonl")], "subagents")):
                whole = whole and (not os.path.isdir(folder) or os.access(folder, os.R_OK | os.X_OK))
    there = {os.path.basename(main)[:-len(".jsonl")] + path[len(main) - len(".jsonl"):] for path, main in files}  # named as token-budget.py names them
    whole = whole and all(key in there for key in rec.get("files") or {} if re.split(r"/|\.jsonl$", key)[0] in sessions)
    out = {"gates_not_run": skipped_gates(state), "transcripts": len(files)}
    agents, unknown = [], "no transcript of this run was found" if not files else "a transcript of this run is missing or cannot be read"
    if files and whole:
        with contextlib.suppress(OSError):
            agents, models, polled, events = read_run(files, where, rec.get("seen") or {}, guard.polls, guard.REFUSED)
            unknown = "token-budget.py has counted nothing of this run"
    if not agents:
        return {**out, "unknown": unknown, "agents": None, "models": None, "polls": None, "documents": None, "unread": None}
    papers = documents(events)
    return {**out, "agents": agents, "models": models, "polls": {"made": polled.count(False), "refused": polled.count(True)}, "documents": papers,
            "unread": [row["path"] for row in papers if not row["readers"] and not row["for_people"]]}


def show(out):
    print("## Gates that did not run\n")
    for one in out["gates_not_run"]:
        print(f"- gate skipped: {one['gate']}: {one['status']}: {one['reason']}")
    if not out["gates_not_run"]:
        print("The state file names none.")
    if out["agents"] is None:
        print(f"\nAgents, models, polling and documents: unknown ({out['unknown']}).")
        return
    print(f"\n## Agents\n\n| Agent | Model | Turns | Largest context | Over {CONTEXT_CAP:,} |\n|---|---|---|---|---|")
    for who in out["agents"]:
        print(f"| {who['agent']} | {', '.join(who['models'])} | {who['turns']} | {who['peak_context']:,} | {'YES' if who['over_cap'] else 'no'} |")
    total = sum(out["models"].values()) or 1
    print("\n## Tokens per model\n")
    for model, tokens in sorted(out["models"].items(), key=lambda row: -row[1]):
        print(f"- {model}: {tokens:,} ({100 * tokens / total:.0f}%)")
    print(f"\n## Polling\n\nTurns of the main session that only slept and looked: {out['polls']['made']} (and {out['polls']['refused']} refused).")
    print("\n## Documents and who read them\n")
    for row in out["documents"]:
        readers = ", ".join(row["readers"]) or ("for people" if row["for_people"] else "NOBODY")
        print(f"- {plain(row['path'])}: written by {', '.join(row['writers'])}; read by {readers}")
    if not out["documents"]:
        print("No agent wrote a document with a file tool.")
    print(f"\nUnread: {len(out['unread'])}. A document written or read by a script is not seen here.")


def main(argv):
    if argv not in ([], ["--json"]):
        sys.exit(__doc__)
    out = report()
    if argv:
        print(json.dumps(out, indent=1))
    else:
        show(out)


if __name__ == "__main__":
    main(sys.argv[1:])
