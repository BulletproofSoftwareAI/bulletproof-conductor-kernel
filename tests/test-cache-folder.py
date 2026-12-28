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
import uuid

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


def usual(path, text="", umask=0o022):
    """A new file, with the mode that a file-writing tool gives it."""
    if os.path.lexists(path):
        os.remove(path)
    before = os.umask(umask)
    try:
        with open(path, "w", encoding="utf-8") as fh:
            fh.write(text)
    finally:
        os.umask(before)
    return path


def new_folder(path, mode):
    before = os.umask(0)
    try:
        os.mkdir(path, mode)
    finally:
        os.umask(before)


class Project:
    def __init__(self, folder_mode=None, **files):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = os.path.join(os.path.realpath(self.tmp.name), "project")
        new_folder(self.dir, 0o755)
        self.state = os.path.join(self.dir, "conductor-state.json")
        self.cache = os.path.join(self.dir, ".conductor-cache")
        with open(self.state, "w", encoding="utf-8") as fh:
            json.dump(STATE, fh)
        if folder_mode is not None:
            new_folder(self.cache, folder_mode)
            for name, text in files.items():
                self.write(name, text)

    def write(self, name, text="secret finding", umask=0o022):
        return usual(os.path.join(self.cache, name), text, umask)

    def run(self, *command, umask=0o022, tool_file=None, cwd=None, **variables):
        home = os.path.join(self.dir, "home")
        os.makedirs(home, exist_ok=True)
        env = {**{k: v for k, v in os.environ.items() if k not in ("SESSION_DIR", "SHELLOPTS", "POSIXLY_CORRECT")},
               "HOME": home, "CLAUDE_PROJECT_DIR": self.dir, "CLAUDE_PLUGIN_ROOT": ROOT, **variables}
        return subprocess.run(command, cwd=cwd or self.dir, env=env, text=True, capture_output=True, umask=umask,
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
    readme = usual(os.path.join(p.dir, "README"))
    p.run("bash", HOOK, tool_file=os.path.join(p.cache, "..", "README"))
    other = os.path.join(p.dir, "other", ".conductor-cache")
    os.makedirs(other, 0o700)
    os.chmod(other, 0o700)
    p.run("bash", HOOK, tool_file=os.path.join(other, "x"))
    check((mode(notes), mode(readme), mode(other)) == ("0o700", "0o644", "0o700"), "a write elsewhere changes no mode", (mode(notes), mode(readme), mode(other)))
    for spelled in ("./round-findings.json", "notes/evidence"):
        shutil.rmtree(notes)
        new_folder(notes, 0o755)
        path = p.write(spelled)
        p.run("bash", HOOK, tool_file=os.path.join(p.cache, spelled))
        check(mode(notes) == "0o700" and (mode(path) == "0o600" or "notes" in spelled), f"{spelled}: nothing in the folder is left for others", (mode(notes), mode(path)))
    alias = os.path.join(p.dir, "alias")
    os.symlink(p.cache, alias)
    for tool_file, cwd in ((os.path.join(alias, "found.json"), p.dir), ("found.json", p.cache)):
        path = p.write("found.json")
        p.run("bash", HOOK, tool_file=tool_file, cwd=cwd)
        check(mode(path) == "0o600", f"private too when named as {os.path.basename(os.path.dirname(tool_file))}/found.json from {os.path.basename(cwd)}", mode(path))
    path = p.write("found.json")
    link = os.path.join(p.dir, "alias.json")
    os.symlink(path, link)
    p.run("bash", HOOK, tool_file=link)
    check(mode(path) == "0o600", "and when written through a link to the file", mode(path))
    done = p.run("bash", HOOK, tool_file=os.path.join(p.dir, "gone", "x.txt"))
    check((done.returncode, done.stdout, done.stderr) == (0, "", ""), "a folder that is not there stops no hook", (done.returncode, done.stderr))
    path = p.write("workflow-state.json", "{}")
    p.run("bash", HOOK, tool_file=path)
    check(mode(path) == "0o600", "and with the name of a state file", mode(path))
    os.symlink(p.state, os.path.join(p.cache, "latest"))
    os.chmod(p.cache, 0o711)
    p.run("bash", HOOK, tool_file=os.path.join(p.cache, "latest"))
    check(mode(p.cache) == "0o700", "a write through a link that leads out of the folder closes it", mode(p.cache))
    os.remove(os.path.join(p.cache, "latest"))
    nested = os.path.join(p.cache, "archive", ".conductor-cache")
    os.makedirs(nested)
    os.chmod(p.cache, 0o711)
    p.run("bash", HOOK, tool_file=usual(os.path.join(nested, "found.json")))
    check(mode(os.path.join(p.cache, "archive")) == "0o700", "a folder of the same name inside it hides nothing", mode(os.path.join(p.cache, "archive")))
    logged = Project()
    os.remove(logged.state)
    logged.run("bash", "-c", LOG_CALL, CONDUCTOR_STATE_PATH=logged.state)
    path = logged.write("found.json")
    logged.run("bash", HOOK, tool_file=path)
    check(mode(path) == "0o600", "and in the folder that the skill log made", mode(path))
    foreign = Project(0o711)
    os.remove(foreign.state)
    path = foreign.write("build.sh")
    foreign.run("bash", HOOK, tool_file=foreign.write("x"))
    check(mode(path) == "0o644", "one of that name without a run is left alone, whatever its mode", mode(path))
    early = Project(0o711)
    early.write("TOKEN-CAP-PAUSED.txt")
    os.remove(early.state)
    path = early.write("found.json")
    early.run("bash", HOOK, tool_file=path)
    check(mode(path) == "0o600", "and before there is a state file", mode(path))
    early = Project()
    early.save(umask=0o422)
    check(mode(early.cache) == "0o711", "an umask that takes the owner's own rights does not break the folder", mode(early.cache))
    log = p.write("audit-events.jsonl", umask=0o422)
    check(mode(log) == "0o244", "(a log its owner can only write)", mode(log))
    p.run("bash", "-c", LOG_CALL, CONDUCTOR_STATE_PATH=p.state)
    check(mode(log) == "0o200", "a log its owner can only write is private before the next event", mode(log))
    run = shutil.copy("/bin/sh", os.path.join(p.cache, "run.sh"))
    p.save()
    check(mode(run) == "0o600", "a file with rights to run becomes 0600", mode(run))
    p = Project(0o711, **{"prior_state.json": "{}"})
    snapshot = os.path.join(p.cache, "prior_state.json")
    os.chmod(snapshot, 0o000)
    p.save()
    check(mode(snapshot) == "0o0", "a file its owner can not read stays that way", mode(snapshot))
    p = Project(0o700)
    inner = os.path.join(p.cache, "sub")
    new_folder(inner, 0o755)
    p.save()
    check((mode(p.cache), mode(inner)) == ("0o711", "0o700"), "a subfolder is closed before the folder is opened", (mode(p.cache), mode(inner)))
    helper = load("hooks", "scripts", "lib", "cache_folder.py")
    p = Project(0o700, x="1")
    helper.SECONDS = -1
    helper.prepare(p.cache)
    check(mode(p.cache) == "0o700", "a folder that takes too long to read stays closed", mode(p.cache))
    os.chmod(p.cache, 0o711)
    helper.written(p.write("found.json"))
    check(mode(p.cache) == "0o700", "and an open one is closed again", mode(p.cache))
    check(mode(os.path.join(p.cache, "found.json")) == "0o600", "but the file just written is private all the same")
    helper.SECONDS = 60
    os.chmod(p.cache, 0o711)
    read = os.scandir

    def broken(folder):
        raise OSError("input/output error")
    helper.os.scandir = broken
    try:
        helper.prepare(p.cache)
    finally:
        helper.os.scandir = read
    check(mode(p.cache) == "0o700", "one that can not be read is closed as well", mode(p.cache))
    def no_locks(fd, how):
        raise OSError("not supported")
    os.chmod(p.cache, 0o711)
    lock, helper.fcntl.flock = helper.fcntl.flock, no_locks
    try:
        helper.prepare(p.cache)
    finally:
        helper.fcntl.flock = lock
    check(mode(p.cache) == "0o700", "on a disk without locks the folder is closed", mode(p.cache))
    fd = os.open(p.cache, os.O_RDONLY)
    helper.fcntl.flock(fd, helper.fcntl.LOCK_EX)
    helper.SECONDS = 0.1
    os.chmod(p.cache, 0o711)
    helper.prepare(p.cache)
    check(mode(p.cache) == "0o700", "while another call looks through it, nobody else opens it", mode(p.cache))
    os.close(fd)
    helper.SECONDS = 60
    helper.prepare(p.cache)
    check(mode(p.cache) == "0o711", "and the next one alone does", mode(p.cache))
    change, late = helper.os.fchmod, []

    def stalled(item, wanted):
        if wanted == 0o711 and not late:  # another call adds a file, waits in vain for this one and goes
            late.append(p.write("late.json"))
            os.link(late[0], os.path.join(p.dir, "second-name"))
        change(item, wanted)
    helper.os.fchmod = stalled
    try:
        helper.prepare(p.cache)
    finally:
        helper.os.fchmod = change
    check(late and mode(p.cache) == "0o700", "what was added while it looked has the last word", mode(p.cache))
    os.remove(late[0])
    os.chmod(p.cache, 0o1700)
    helper.prepare(p.cache)
    check(mode(p.cache) == "0o1700", "a folder with another mode, such as 1700, keeps it", mode(p.cache))
    os.chmod(p.cache, 0o700)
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
    victim = usual(os.path.join(outside, "file"))
    os.symlink(outside, p.cache)
    p.save()
    check(mode(outside) == "0o700" and mode(victim) == "0o644", "a linked folder is not opened, nor are its files changed", (mode(outside), mode(victim)))
    budget = load("scripts", "review-budget.py")
    os.close(budget._lock(p.state))
    p.run("bash", "-c", LOG_CALL, CONDUCTOR_STATE_PATH=p.state)
    check(mode(outside) == "0o700" and mode(victim) == "0o644", "nor by a review or the skill log", (mode(outside), mode(victim)))
    p = Project(0o700)
    victim = os.path.join(p.dir, "README")
    os.symlink(victim, os.path.join(p.cache, "latest"))
    p.save()
    check(mode(p.cache) == "0o700", "a folder with a link in it stays closed", mode(p.cache))
    os.chmod(p.cache, 0o711)
    usual(victim)
    p.save()
    check((mode(p.cache), mode(victim)) == ("0o700", "0o644"), "an open one is closed, and the file outside keeps its mode", (mode(p.cache), mode(victim)))
    p = Project(0o711)
    victim = usual(os.path.join(p.dir, "README"))
    os.link(victim, os.path.join(p.cache, "hard"))
    p.save()
    p.run(sys.executable, os.path.join(ROOT, "scripts", "review-budget.py"), "report", "--state", p.state)
    check(mode(victim) == "0o644", "a file outside that a link in the folder names keeps its mode", mode(victim))
    check(mode(p.cache) == "0o700", "and an open folder in which it can be read by a second name is closed", mode(p.cache))


def review_rounds():
    p = Project()
    budget = load("scripts", "review-budget.py")
    for umask in (0o027, 0o077, 0o022):
        p = Project()
        before = os.umask(umask)
        os.close(budget._lock(p.state))
        os.umask(before)
        check(mode(p.cache) == "0o711", f"review-budget.py creates the folder with 0711 (umask {umask:03o})", mode(p.cache))
    linked = Project()
    os.symlink(os.path.join(ROOT, "scripts", "review-budget.py"), os.path.join(linked.dir, "rb"))
    linked.run(sys.executable, os.path.join(linked.dir, "rb"), "report", "--state", linked.state)
    check(mode(linked.cache) == "0o711", "also when it is called by a link", mode(linked.cache))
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
    check(mode(p.cache) == "0o700", "without cache_folder.py the lock is taken all the same, and the folder is closed", mode(p.cache))


def the_emitter():
    p = Project()
    emitter = load("hooks", "scripts", "lib", "audit_emitter.py")
    before = os.umask(0o027)
    fd, why = emitter.acquire_lock(p.state)
    os.umask(before)
    check(fd is not None and mode(p.cache) == "0o711", "the audit emitter creates the folder with 0711", (mode(p.cache), why))
    if fd is not None:
        emitter.release_lock(fd)
    single = Project()
    alone = os.path.join(single.dir, "alone")
    os.makedirs(alone)
    shutil.copy(os.path.join(ROOT, "hooks", "scripts", "lib", "audit_emitter.py"), alone)
    load(alone, "audit_emitter.py").make_cache_dir(single.state)
    check(mode(single.cache) == "0o700", "a copy of it alone creates the folder closed", mode(single.cache))
    os.environ["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = os.path.join(p.dir, "none.json")
    emitter.effective_sink(p.state, {"audit_sink": {"enabled": True, "transport": "file", "syslog_target": "/nowhere"}})
    check(modes(p.cache).get(emitter.SINK_NOTICE_MARKER) == "0o600", "its marker is private", modes(p.cache))


def the_skill_log():
    p = Project()
    done = p.run("bash", "-c", LOG_CALL, CONDUCTOR_STATE_PATH=p.state)
    log = os.path.join(p.cache, "audit-events.jsonl")
    check(mode(p.cache) == "0o711" and mode(log) == "0o600", "the skill-mining log: folder 0711, file 0600", (mode(p.cache), mode(log), done.stderr))
    p.write("audit-events.jsonl", "{}\n")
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
    top = os.path.join("/tmp", f"cache-folder-{uuid.uuid4().hex}")  # the other user has to get there
    new_folder(top, 0o755)
    try:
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
    finally:
        shutil.rmtree(top)


for part in (the_hook, links, review_rounds, without_the_helper, the_emitter, the_skill_log, another_user):
    try:
        part()
    except Exception as exc:
        check(False, f"{part.__name__} ran to its end", f"{type(exc).__name__}: {exc}")
print(f"{sum(results)} passed, {len(results) - sum(results)} failed")
sys.exit(0 if all(results) else 1)
