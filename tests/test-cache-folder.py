#!/usr/bin/env python3
"""tests/test-cache-folder.py: another user can pass through .conductor-cache to a name it knows, and no more.

Every script of the kernel that creates the folder gives it 0711, and the files in it are private by themselves.
How the pause opens a folder of an older version is in tests/test-token-budget.py.
"""

import importlib.util
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = os.path.abspath(os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
HOOK = os.path.join(ROOT, "hooks", "scripts", "post-state-write.sh")
STATE = {"project_name": "p", "initiated_at": "2026-01-01T00:00:00Z", "tier": "STANDARD", "current_phase": {"number": 1}}
LOG_CALL = f'set -e; . "{ROOT}/scripts/lib/skill-mining-helpers.sh"; sm_audit_emit skill_promoted \'{{"a": 1}}\''
results = []


def check(ok, name, detail=""):
    results.append(bool(ok))
    print(("ok   " if ok else "FAIL ") + name + (f"\n     {detail}" if detail and not ok else ""))


def load(*path):
    spec = importlib.util.spec_from_file_location(path[-1][:-3].replace("-", "_"), os.path.join(ROOT, *path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def mode(path):
    return oct(stat.S_IMODE(os.lstat(path).st_mode)) if os.path.lexists(path) else "missing"


def modes(folder):
    return {name: mode(os.path.join(folder, name)) for name in sorted(os.listdir(folder))}


class Project:
    def __init__(self, folder_mode=None, **files):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.realpath(self.tmp.name)
        os.chmod(self.dir, 0o755)
        self.state = os.path.join(self.dir, "conductor-state.json")
        self.cache = os.path.join(self.dir, ".conductor-cache")
        with open(self.state, "w", encoding="utf-8") as fh:
            json.dump(STATE, fh)
        if folder_mode is not None:
            os.mkdir(self.cache)
            for name, text in files.items():
                self.write(name, text)
            os.chmod(self.cache, folder_mode)

    def write(self, name, text="secret finding"):
        """As a file-writing tool does: with the usual mode."""
        path = os.path.join(self.cache, name)
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.chmod(path, 0o644)
        return path

    def run(self, *command, umask=0o022, tool_file=None, **variables):
        home = os.path.join(self.dir, "home")
        os.makedirs(home, exist_ok=True)
        env = {**{k: v for k, v in os.environ.items() if k not in ("SESSION_DIR", "SHELLOPTS", "POSIXLY_CORRECT")},
               "HOME": home, "CLAUDE_PROJECT_DIR": self.dir, "CLAUDE_PLUGIN_ROOT": ROOT, **variables}
        return subprocess.run(command, cwd=self.dir, env=env, text=True, capture_output=True, umask=umask,
                              input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": tool_file or self.state}}))

    def save(self, **more):
        return self.run("bash", HOOK, self.state, **more)


def the_hook():
    for umask in (0o022, 0o027, 0o077, 0o000):
        p = Project()
        done = p.save(umask=umask)
        check(mode(p.cache) == "0o711", f"the hook creates the folder with 0711 (umask {umask:03o})", (mode(p.cache), done.stderr))
        found = modes(p.cache) if os.path.isdir(p.cache) else {}
        check(found and set(found.values()) == {"0o600"}, f"its files are 0600 (umask {umask:03o})", found)
    p = Project(0o700, **{"round-findings.json": "x", "audit-events.jsonl": "y"})
    p.save()
    check(mode(p.cache) == "0o711", "the hook opens a folder of an older version", mode(p.cache))
    check(set(modes(p.cache).values()) == {"0o600"}, "and what was in it is private", modes(p.cache))
    p.write("round-findings.json")
    p.save()
    check(mode(os.path.join(p.cache, "round-findings.json")) == "0o600", "a file an agent wrote later is private after the next save")
    path = p.write("escalation-question.txt")
    done = p.run("bash", HOOK, tool_file=path)
    check(mode(path) == "0o600" and done.returncode == 0 and not done.stdout, "and at once where a file tool wrote it", (mode(path), done.stdout, done.stderr))
    path = p.write("backlog-evidence.txt")
    p.run("bash", HOOK, tool_file=".conductor-cache/backlog-evidence.txt")
    check(mode(path) == "0o600", "also where the tool named it from the project folder", mode(path))
    notes = os.path.join(p.cache, "notes")
    os.mkdir(notes, 0o700)
    p.run("bash", HOOK, tool_file=os.path.join(notes, "x"))
    readme = os.path.join(p.dir, "README")
    open(readme, "w").close()
    os.chmod(readme, 0o644)
    p.run("bash", HOOK, tool_file=os.path.join(p.cache, "..", "README"))
    other = os.path.join(p.dir, "other", ".conductor-cache")
    os.makedirs(other, 0o700)
    os.chmod(other, 0o700)
    p.run("bash", HOOK, tool_file=os.path.join(other, "x"))
    check((mode(notes), mode(readme), mode(other)) == ("0o700", "0o644", "0o700"), "a write elsewhere changes no mode", (mode(notes), mode(readme), mode(other)))
    for spelled in ("./round-findings.json", "notes/evidence"):
        os.chmod(notes, 0o755)
        path = p.write(spelled)
        p.run("bash", HOOK, tool_file=os.path.join(p.cache, spelled))
        check(mode(notes) == "0o700" and (mode(path) == "0o600" or "notes" in spelled), f"{spelled}: nothing in the folder is left for others", (mode(notes), mode(path)))
    log = p.write("audit-events.jsonl")
    os.chmod(log, 0o244)
    p.run("bash", "-c", LOG_CALL, CONDUCTOR_STATE_PATH=p.state)
    check(mode(log) == "0o200", "a log its owner can only write is private before the next event", mode(log))
    run = p.write("run.sh")
    os.chmod(run, 0o755)
    p.save()
    check(mode(run) == "0o600", "a file with rights to run becomes 0600", mode(run))
    p = Project(0o711, **{"prior_state.json": "{}"})
    snapshot = os.path.join(p.cache, "prior_state.json")
    os.chmod(snapshot, 0o000)
    p.save()
    check(mode(snapshot) == "0o0", "a file its owner can not read stays that way", mode(snapshot))
    p = Project(0o700)
    inner = os.path.join(p.cache, "sub")
    os.mkdir(inner)
    os.chmod(inner, 0o755)
    p.save()
    check((mode(p.cache), mode(inner)) == ("0o711", "0o700"), "a subfolder is closed before the folder is opened", (mode(p.cache), mode(inner)))
    helper = load("hooks", "scripts", "lib", "cache_folder.py")
    p = Project(0o700, x="1")
    helper.SECONDS = -1
    helper.prepare(p.cache)
    check(mode(p.cache) == "0o700", "a folder that takes too long to read stays closed", mode(p.cache))
    helper.SECONDS = 60
    real = os.geteuid
    here = os.stat(p.cache).st_uid
    asked = []

    def another():
        asked.append(1)
        return here if len(asked) == 1 else here + 1
    helper.os.geteuid = another
    try:
        helper.prepare(p.cache)
    finally:
        helper.os.geteuid = real
    check(mode(p.cache) == "0o700", "one with a file of another user in it too", mode(p.cache))
    for other in (0o750, 0o755, 0o500):
        p = Project(other)
        p.save()
        check(mode(p.cache) == oct(other), f"a folder with the mode {other:o} keeps it", mode(p.cache))
        os.chmod(p.cache, 0o700)


def links():
    p = Project()
    outside = os.path.join(p.dir, "outside")
    os.mkdir(outside, 0o700)
    victim = os.path.join(outside, "file")
    open(victim, "w").close()
    os.chmod(victim, 0o644)
    os.symlink(outside, p.cache)
    p.save()
    check(mode(outside) == "0o700" and mode(victim) == "0o644", "a linked folder is not opened, nor are its files changed", (mode(outside), mode(victim)))
    budget = load("scripts", "review-budget.py")
    os.close(budget._lock(p.state))
    p.run("bash", "-c", LOG_CALL, CONDUCTOR_STATE_PATH=p.state)
    check(mode(outside) == "0o700" and mode(victim) == "0o644", "nor by a review or the skill log", (mode(outside), mode(victim)))
    p = Project(0o700)
    victim = os.path.join(p.dir, "README")
    open(victim, "w").close()
    os.chmod(victim, 0o644)
    os.symlink(victim, os.path.join(p.cache, "link"))
    os.link(victim, os.path.join(p.cache, "hard"))
    p.save()
    p.run(sys.executable, os.path.join(ROOT, "scripts", "review-budget.py"), "report", "--state", p.state)
    check(mode(victim) == "0o644", "a file outside that a link in the folder names keeps its mode", mode(victim))
    check(mode(p.cache) == "0o700", "and a folder in which it can be read by a second name stays closed", mode(p.cache))


def review_rounds():
    p = Project()
    budget = load("scripts", "review-budget.py")
    for umask in (0o027, 0o077, 0o022):
        p = Project()
        before = os.umask(umask)
        os.close(budget._lock(p.state))
        os.umask(before)
        check(mode(p.cache) == "0o711", f"review-budget.py creates the folder with 0711 (umask {umask:03o})", mode(p.cache))
    p.write("round-findings.json")
    os.close(budget._lock(p.state))
    check(set(modes(p.cache).values()) == {"0o600"}, "and makes the findings an agent wrote there private", modes(p.cache))


def without_the_helper():
    """A copy of review-budget.py alone still records a round."""
    p = Project()
    alone = os.path.join(p.dir, "alone", "scripts")
    os.makedirs(alone)
    shutil.copy(os.path.join(ROOT, "scripts", "review-budget.py"), alone)
    budget = load(alone, "review-budget.py")
    before = os.umask(0o077)
    os.close(budget._lock(p.state))
    os.umask(before)
    check(mode(p.cache) == "0o711", "without cache_folder.py the lock is taken all the same", mode(p.cache))


def the_emitter():
    p = Project()
    emitter = load("hooks", "scripts", "lib", "audit_emitter.py")
    before = os.umask(0o027)
    fd, why = emitter.acquire_lock(p.state)
    os.umask(before)
    check(fd is not None and mode(p.cache) == "0o711", "the audit emitter creates the folder with 0711", (mode(p.cache), why))
    if fd is not None:
        emitter.release_lock(fd)
    os.environ["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = os.path.join(p.dir, "none.json")
    emitter.effective_sink(p.state, {"audit_sink": {"enabled": True, "transport": "file", "syslog_target": "/nowhere"}})
    check(modes(p.cache).get(emitter.SINK_NOTICE_MARKER) == "0o600", "its marker is private", modes(p.cache))


def the_skill_log():
    p = Project()
    done = p.run("bash", "-c", LOG_CALL, CONDUCTOR_STATE_PATH=p.state)
    log = os.path.join(p.cache, "audit-events.jsonl")
    check(mode(p.cache) == "0o711" and mode(log) == "0o600", "the skill-mining log: folder 0711, file 0600", (mode(p.cache), mode(log), done.stderr))
    os.chmod(log, 0o644)
    p.run("bash", "-c", LOG_CALL, CONDUCTOR_STATE_PATH=p.state)
    with open(log, encoding="utf-8") as fh:
        lines = fh.readlines()
    check(mode(log) == "0o600" and len(lines) == 2, "a log of an older version becomes private and keeps its lines", (mode(log), lines))


def another_user():
    """The same with a real second user, where this one may become it."""
    try:
        can_not = subprocess.run(["sudo", "-n", "-u", "nobody", "true"], capture_output=True).returncode
    except OSError:
        can_not = True
    if can_not:
        print("skip another user: no sudo without a password here")
        return
    with tempfile.TemporaryDirectory(dir="/tmp") as top:
        os.chmod(top, 0o755)
        cache = os.path.join(top, ".conductor-cache")
        with open(os.path.join(top, "conductor-state.json"), "w", encoding="utf-8") as fh:
            json.dump(STATE, fh)
        p = Project()
        p.dir, p.state, p.cache = top, os.path.join(top, "conductor-state.json"), cache
        p.save()
        note = os.path.join(cache, "conductor_run_phase")

        def can(*command):
            return subprocess.run(["sudo", "-n", "-u", "nobody", *command], capture_output=True).returncode == 0
        check(can("test", "-f", note), "another user sees that a file it can name is there")
        check(not can("test", "-f", note + "x"), "and that one is not")
        check(not can("cat", note) and not can("ls", cache) and not can("touch", os.path.join(cache, "new")), "but reads, lists and writes nothing")


for part in (the_hook, links, review_rounds, without_the_helper, the_emitter, the_skill_log, another_user):
    try:
        part()
    except Exception as exc:
        check(False, f"{part.__name__} ran to its end", f"{type(exc).__name__}: {exc}")
print(f"{sum(results)} passed, {len(results) - sum(results)} failed")
sys.exit(0 if all(results) else 1)
