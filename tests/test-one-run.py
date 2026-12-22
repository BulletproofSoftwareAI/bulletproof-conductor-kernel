#!/usr/bin/env python3
"""One run per folder: while conductor-state.json and workflow-state.json both name a run, nothing passes there
(hooks/scripts/lib/state_runs.py), and what the other run left behind opens nothing once one of them is gone.

Every case runs the shipped hooks and scripts/record-run.py as processes on real files. conductor-dev ships a copy of
post-state-write.sh that runs on the same writes; PEER_HOOK names a real one, else the hook without the new rule stands
in for the copy of an older version.

Run: python3 tests/test-one-run.py
"""
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("design_gate_tests", ROOT / "tests" / "test-design-gate.py")
base = importlib.util.module_from_spec(spec)
spec.loader.exec_module(base)
put, sh = base.put, base.sh
ONE_AT_A_TIME, JOBS = threading.Lock(), []


def check(*args):
    with ONE_AT_A_TIME:
        base.check(*args)


def later(work, *args):
    """A case with a folder of its own: they run side by side."""
    JOBS.append((work, args))

HOOK = ROOT / "hooks" / "scripts" / "post-state-write.sh"
A, B = FILES = ("conductor-state.json", "workflow-state.json")
TWO = "so nothing shows whose phase and records count"
CLEAN = {k: v for k, v in os.environ.items() if k not in ("SESSION_DIR", "CLAUDE_PROJECT_DIR", "CONDUCTOR_UNATTENDED")}
GATES = {1: ("post_ciso", "post_extraction"), 2: ("post_architect", "post_qa"),
         3: ("post_implementation",),
         4: ("pre_release", "post_pentest"), 5: ("post_documentation", "post_supply_chain")}


def run(name, phase, passed=(), **more):
    """A state in `phase` with the exit gates of the phases in `passed`."""
    st = {"workflow_id": name, "tier": "STANDARD", "domain": "dev", "current_phase": {"number": phase, "name": "x"},
          "verification_status": {g: "pass" for n in passed for g in GATES[n]}, **more}
    if 2 in passed:
        st["spec_alignment"] = {"verdict": "ALIGNED"}
    if 3 in passed:
        st |= {"builder_readback": {"verdict": "PROCEED"}, "hardening": {"status": "completed"},
               "adversarial_review": {"status": "completed"}}
    return st


def event(path, new=None):
    ti = {"file_path": str(path)} if new is None else {"file_path": str(path), "content": new if isinstance(new, str) else json.dumps(new)}
    return json.dumps({"tool_name": "Write", "tool_input": ti})


def pre(p, name, new, **env):
    """The check before the write: (allowed, what it says)."""
    done = subprocess.run(["bash", str(base.LAUNCHER), "--pre"], input=event(p / name, new), env={**CLEAN, **env},
                          capture_output=True, text=True, cwd=p)
    return '"deny"' not in done.stdout, done.stdout + done.stderr


class Folder:
    """A committed folder in which each write is followed by the phase hook, alone or beside conductor-dev's copy."""

    def __init__(self, tmp, peer=None, **env):
        self.dir, self.said, self.vars = Path(tmp) / "proj", "", {**CLEAN, **env}
        self.dir.mkdir()
        self.hooks = {None: [HOOK], "first": [PEER, HOOK], "second": [HOOK, PEER]}[peer]
        (self.dir / ".gitignore").write_text(".conductor-cache/\n")
        base.git(self.dir, "init", "-q", ".")

    def commit(self):
        base.git(self.dir, "add", "-A")
        base.git(self.dir, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "--allow-empty", "-m", "x")

    def write(self, name, *state, **more):
        """Whether the kernel's hook lets the landed write stand."""
        put(self.dir, name, run(name[0], *state, **more) if state else more)
        self.commit()
        for hook in self.hooks:
            done = subprocess.run(["bash", str(hook)], input=event(self.dir / name), env=self.vars, capture_output=True,
                                  text=True, cwd=self.dir)
            if hook == HOOK:
                self.said, passed = f"exit {done.returncode}: {done.stdout}{done.stderr}", done.returncode == 0
        return passed

    def away(self, name):
        (self.dir / name).rename(self.dir.parent / f"away-{name}")
        self.commit()

    def back(self, name, to=None):
        (self.dir.parent / f"away-{name}").rename(self.dir / (to or name))
        self.commit()

    marker = property(lambda self: (self.dir / ".conductor-cache/two_runs").exists())


def after(p, name, launcher=None):
    """What a hook says once the write of the file as it is has landed: (exit code, output)."""
    done = subprocess.run(["bash", str(launcher or HOOK)], input=event(p / name), env=CLEAN, capture_output=True, text=True, cwd=p)
    return done.returncode, done.stdout


def test_table():
    """{A, B} x {missing, no run, running, finished, unreadable} for every place that asks."""
    kinds = {"missing": None, "no run": {"notes": "x"}, "running": 1, "finished": 1, "unreadable": "{\"tier\": "}

    def pair(a, b):
        with tempfile.TemporaryDirectory() as t:
            p = base.project(t, st=False)
            label, counts = f"{a} + {b}", 0
            for name, kind in ((A, a), (B, b)):
                if os.path.lexists(p / name):
                    (p / name).unlink()
                st = "[1]" if kind == "no object" else kinds[kind]
                if st == 1:
                    st = run(name[0], 2, (1,), **({"workflow_status": "completed"} if kind == "finished" else {}))
                if st is not None:
                    put(p, name, st)
                counts += kind in ("running", "finished", "unreadable")
            shutil.rmtree(p / ".conductor-cache", ignore_errors=True)
            two, there = counts == 2, [n for n in FILES if (p / n).exists()]
            asked = {"gate": base.gate(p), "record": base.record(p), "design": base.design(p, "--red"),
                     "accept-plan": base.accept(p)}
            for what, (code, out, err) in asked.items():
                check(f"table: {label}: {what} {'refuses and names both' if two else 'does not speak of two runs'}",
                      (code != 0 and TWO in out + err and A in out + err and B in out + err) if two
                      else TWO not in out + err, (code, out + err))
            dec, why, note, _ = base.dispatch(p)
            check(f"table: {label}: a builder {'is refused for it' if two else 'is judged as before'}",
                  (dec == "deny" and TWO in why) if two else TWO not in f"{why}{note}", why)
            for name in there:
                text = (p / name).read_text()
                ok, said = pre(p, name, text)
                check(f"table: {label}: the write of {name} {'does not happen' if two else 'is not refused for it'}",
                      (not ok and TWO in said) if two else TWO not in said, said)
                for who, hook in (("phase hook", HOOK), ("check of the gates", base.LAUNCHER)):
                    code, said = after(p, name, hook)
                    check(f"table: {label}: after the write of {name} the {who} {'blocks' if two else 'does not speak of it'}",
                          (code == 2 and TWO in said) if two else TWO not in said, said)
            check(f"table: {label}: the folder is {'' if two else 'not '}marked",
                  (p / ".conductor-cache/two_runs").exists() == two)
    for one in kinds:
        for other in (*kinds, "no object"):
            later(pair, one, other)


def test_early_exits():
    """Nothing leaves a hook before the question when the written file is one of the two."""
    odd = {"no JSON": b"{", "no UTF-8": b'{"tier": "\xff"}', "empty": b"", "two values": b'{"tier": "MINOR"} {}', "no permission": None}
    for name, other in (FILES, FILES[::-1]):
        for kind, text in odd.items():
            with tempfile.TemporaryDirectory() as t:
                p = base.project(t, st=False)
                put(p, other, run("other", 2))
                (p / name).write_bytes(text or b'{"tier": "MINOR"}')
                if text is None:
                    (p / name).chmod(0)
                    if os.access(p / name, os.R_OK):  # root reads everything
                        continue
                for who, hook in (("phase hook", HOOK), ("check of the gates", base.LAUNCHER)):
                    code, said = after(p, name, hook)
                    check(f"early exits: {name} written with {kind}: the {who} blocks", code == 2 and TWO in said, (code, said))
                (p / name).chmod(0o600)
        with tempfile.TemporaryDirectory() as t:
            p = base.project(t, st=False)
            put(p, name, run("one", 2))
            put(p, other, run("two", 2))
            for tool, ti in (("Edit", {"old_string": '"one"', "new_string": '"uno"'}),
                             ("MultiEdit", {"edits": [{"old_string": '"one"', "new_string": '"uno"'}]}),
                             ("Edit", {"old_string": "not there", "new_string": "x"})):
                dec, why, _, _ = base.launch({"tool_name": tool, "tool_input": {"file_path": str(p / name), **ti}}, "--pre")
                check(f"early exits: {tool} of {name} {ti.get('old_string', '')} does not happen", dec == "deny", why)
            link = p.parent / "other-name.json"
            link.symlink_to(p / name)
            code, said = after(p.parent, link.name, base.LAUNCHER)
            check(f"early exits: {name} written through a link of another name: blocked", code == 2 and TWO in said, said)


def test_words():
    """The refusal says whose runs they are and leads out, never into moving a file back."""
    with tempfile.TemporaryDirectory() as t:
        p = base.project(t, st=run("one", 2))
        put(p, B, run("two", 2))
        out = base.gate(p)[1]
        check("words: both runs and the ways out", all(w in out for w in (
            f"{A} names the run \"one\"", f"{B} names the run \"two\"", "Move the state file of the finished run out of the "
            "project and commit that", "if it is one run, remove one of them", "in a folder of its own", "another tool's")), out)
        check("words: never bring it back", "bring" not in out and "back" not in out, out)
        put(p, B, {"tier": "gold"})
        out = base.gate(p)[1]
        check("words: another tool's file with one of the keys counts, and the keys are named",
              TWO in out and "a run without an id" in out and "current_phase, tier, review_budget" in out, out)
        for key, value, counts in (("tier", "", False), ("tier", None, False), ("started_at", "x", False),
                                   ("created_at", "x", False), ("review_budget", {}, True), ("current_phase", 0, True)):
            put(p, B, {key: value})
            check(f"words: {key}={value!r} {'names a run' if counts else 'names none'}", (TWO in base.gate(p)[1]) == counts)
        (p / B).unlink()
        (p / B).symlink_to("nowhere.json")
        check("words: a link to nothing counts", "cannot be read and may name a run" in base.gate(p)[1])


def test_before_the_write():
    """The second run does not even start; what leaves one run passes."""
    with tempfile.TemporaryDirectory() as t:
        p = base.project(t, st=run("one", 2, (1,)))
        ok, said = pre(p, B, run("two", 1))
        check("before: a second run does not start", not ok and TWO in said, said)
        check("before: and leaves no mark, for it was never there", not (p / ".conductor-cache/two_runs").exists())
        ok, said = pre(p, B, run("two", 1), CONDUCTOR_UNATTENDED="1")
        check("before: nor in an unattended run", not ok and TWO in said, said)
        check("before: the first run goes on", pre(p, A, run("one", 2, (1,), note="n"))[0])
        put(p, B, run("two", 1))
        ok, said = pre(p, A, run("one", 3, (1, 2)))
        check("before: with both there the first is refused too, and the folder is marked",
              not ok and TWO in said and (p / ".conductor-cache/two_runs").exists(), said)
        ok, said = pre(p, B, {"jobs": []})
        check("before: a write that leaves one run passes", ok and TWO not in said, said)
        ok, said = pre(p, A, {"notes": 1})
        check("before: also when it is the other file", ok and TWO not in said, said)
        ok, said = pre(p, "src/app.py", "x = 1\n")
        check("before: other files are written as always", ok and TWO not in said, said)
        (p.parent / "link.json").symlink_to(p / B)
        ok, said = pre(p.parent, "link.json", run("two", 2))
        check("before: a write through a link is refused too", not ok and TWO in said, said)
        text = json.dumps({"tool_name": "AskUserQuestion", "cwd": str(p)})
        put(p, A, base.findings_state(status="open"))
        out = base.answer(p, "Which?", ["Drop 3:security_impl:F-1", "Keep"], "Drop 3:security_impl:F-1")
        check("before: an operator's answer is given to neither run, and a note says so",
              not (p / ".conductor/runs/design-answers.json").exists() and TWO in out[1], (text, out))


def orders(peer):
    """What the other run did opens nothing afterwards, whichever hook speaks first."""
    label = {None: "kernel alone", "first": "conductor-dev's copy first", "second": "conductor-dev's copy second"}[peer]

    def case(name, steps, **env):
        later(one_case, name, steps, env)

    def one_case(name, steps, env):
        with tempfile.TemporaryDirectory() as t:
            f = Folder(t, peer, **env)
            steps(f, lambda what, ok: check(f"{label}: {name}: {what}", ok, f.said))

    def pair(one, other):
        def beside(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            says("alone, the first is blocked without its gates", not f.write(one, 3, (1,)))
            put(f.dir, one, run(one[0], 2, (1,)))
            for phase, passed in ((1, ()), (2, (1,)), (3, (1, 2))):
                says(f"the second is refused in phase {phase}", not f.write(other, phase, passed) and TWO in f.said)
            says("the first is refused as well", not f.write(one, 3, (1,)) and TWO in f.said)
            says("the folder is marked", f.marker)
            f.away(other)
            says("moved away, it has opened no phase for the first", not f.write(one, 3, (1,)) and "spec_alignment" in f.said)
            says("which stays blocked", not f.write(one, 3, (1,)) and f.marker)
            says("a jump is judged from phase 1", not f.write(one, 4, (1, 3)) and "spec_alignment" in f.said)
            says("with its gates it goes on and the mark is gone", f.write(one, 3, (1, 2)) and not f.marker)
            says("and is judged as always from then on", f.write(one, 3) and not f.write(one, 4, (1, 2))
                 and "builder_readback" in f.said)
            f.back(other)
            says("the other back again: refused", not f.write(one, 3, (1, 2)) and TWO in f.said)
        case(f"{other} starts beside {one}", beside)

        def other_stays(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            f.write(one, 3, (1, 2))
            f.write(other, 2, (1,))
            f.away(one)
            says("the one that stays is judged by its own gates", not f.write(other, 3, (1,)) and "spec_alignment" in f.said)
            says("and goes on with them", f.write(other, 3, (1, 2)))
        case(f"{one} moved away, {other} stays", other_stays)

        def renamed(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            f.write(one, 3, (1, 2))
            f.write(other, 2, (1,))
            f.away(one)
            (f.dir / other).rename(f.dir / one)
            says("the renamed file takes nothing over", not f.write(one, 3, (1,)) and "spec_alignment" in f.said)
        case(f"{one} moved away, {other} renamed to it", renamed)

        def update(f, says):
            put(f.dir, one, run(one[0], 2, (1,)))
            put(f.dir, other, run(other[0], 3, (1, 2)))
            put(f.dir, ".conductor-cache/conductor_last_phase", "3 STANDARD dev 2 -\n")
            says("the first write is refused", not f.write(one, 3, (1,)) and TWO in f.said)
            f.away(other)
            says("and the old record opens nothing", not f.write(one, 3, (1,)) and "spec_alignment" in f.said)
        case(f"update with {one} and {other} there", update)

        def small(f, says):
            f.write(one, 2, (1,))
            f.write(other, 2, tier="MINOR")
            f.away(one)
            says("a MINOR run is not held to the other's tier", f.write(other, 3, tier="MINOR"))
        case(f"{other} is MINOR beside {one}", small)

        def deployed(f, says):
            f.write(one, 1)
            passed = (1,)
            for phase in (2, 3, 4, 5):
                f.write(one, phase, passed)
                passed = tuple(range(1, phase + 1))
            f.write(other, 6, (1, 2, 3, 4, 5))
            f.away(other)
            ok = f.write(one, 7, (1, 2, 3, 4, 5))
            says("phase 6 of the other run: " + ("not asked of this one" if not peer else "asked only with the way out"),
                 ok or (peer and "phase_entered_6" in f.said))
        case(f"{other} in phase 6 beside {one}", deployed)

        # with one state file at a time nothing is new: these were blocked before and stay so
        def rename_alone(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            (f.dir / one).rename(f.dir / other)
            says("blocked as before", not f.write(other, 3, (1,)) and "spec_alignment" in f.said and "COLD" not in f.said)
        case(f"one file, {one} renamed to {other}", rename_alone)

        def in_turn(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            f.away(one)
            f.write(other, 1)
            f.write(other, 2, (1,))
            f.away(other)
            f.back(one)
            says("blocked as before", not f.write(one, 3, (1,)) and "spec_alignment" in f.said and "COLD" not in f.said)
        case(f"one file, {other} ran while {one} was away", in_turn)

        def after_the_end(f, says):
            put(f.dir, ".conductor-cache/conductor_last_phase", "7 STANDARD dev 5 -\n")
            f.write(other, 1)
            f.write(other, 2, (1,))
            (f.dir / other).rename(f.dir / one)
            says("blocked as before", not f.write(one, 3, (1,)) and "spec_alignment" in f.said)
        case(f"one file, {one} ended in phase 7, {other} renamed to it", after_the_end)

    pair(A, B)
    pair(B, A)

    def one_session_dir(f, says):
        with tempfile.TemporaryDirectory() as t2:
            f.vars["SESSION_DIR"] = str(f.dir.parent)
            g = Folder(t2, peer, SESSION_DIR=str(f.dir.parent))
            f.write(A, 1)
            f.write(A, 2, (1,))
            g.write(B, 1)
            g.write(B, 2, (1,))
            says("blocked as before", not f.write(A, 3, (1,)) and "spec_alignment" in f.said and "COLD" not in f.said)
    case("two projects with one SESSION_DIR", one_session_dir)


def test_left_behind():
    """A mark or a phase 6 that an earlier run left: a new run starts, and a block says what to do."""
    with tempfile.TemporaryDirectory() as t:
        f = Folder(t)
        put(f.dir, ".conductor-cache/two_runs", "")
        check("left behind: a new run starts in phase 0 and 1", f.write(A, 0) and f.write(A, 1), f.said)
        check("left behind: and the mark is gone", not f.marker)
        put(f.dir, ".conductor-cache/two_runs", "")
        put(f.dir, A, run("a", 3, (1, 2), current_phase="building"))
        subprocess.run(["bash", str(HOOK)], input=event(f.dir / A), env=f.vars, capture_output=True, text=True, cwd=f.dir)
        check("left behind: a phase without a number settles nothing", f.marker)
    with tempfile.TemporaryDirectory() as t:
        f = Folder(t)
        put(f.dir, ".conductor-cache/conductor_last_phase", "5 STANDARD dev 4 -\n")
        put(f.dir, ".conductor-cache/phase_entered_6", "")
        check("left behind: phase 6 of an earlier run blocks and names the file and the way out",
              not f.write(A, 7, (1, 2, 3, 4, 5)) and "phase_entered_6" in f.said and "never in phase 6" in f.said, f.said)
        check("left behind: not when another gate is missing", not f.write(A, 7, (1, 2, 3, 4)) and "phase_entered_6" not in f.said, f.said)
    with tempfile.TemporaryDirectory() as t:
        p = base.project(t, st=run("one", 3), design=False)
        put(p, ".conductor-cache/conductor_last_phase", "3 STANDARD dev 2 -\n")
        put(p, ".conductor-cache/two_runs", "")
        base.record(p)
        check("left behind: with the mark the record is no sign of a run older than the design gate",
              base.OLDER not in base.gate(p, "post_implementation")[1])
        (p / ".conductor/runs/design-status.json").unlink(missing_ok=True)
        (p / ".conductor-cache/two_runs").unlink()
        check("left behind: without it it is", base.OLDER in base.gate(p, "post_implementation")[1])


def test_not_checked():
    """When the check itself cannot run it says so and the rest goes on as before."""
    with tempfile.TemporaryDirectory() as t:
        f, tools = Folder(t), Path(t) / "bin"
        tools.mkdir()
        for folder in CLEAN["PATH"].split(os.pathsep):
            for tool in Path(folder).glob("*") if Path(folder).is_dir() else []:
                if not tool.name.startswith("python") and not (tools / tool.name).is_symlink():
                    (tools / tool.name).symlink_to(tool)
        f.write(A, 1)
        put(f.dir, B, run("b", 1))
        f.vars["PATH"] = str(tools)
        check("not checked: without Python the hook says so", f.write(A, 2, (1,)) and "NOT CHECKED" in f.said and "two" in f.said, f.said)
        check("not checked: and still judges the phase", not f.write(A, 3, (1,)) and "spec_alignment" in f.said, f.said)
    with tempfile.TemporaryDirectory() as t:
        plugin = Path(t) / "plugin"
        shutil.copytree(ROOT, plugin, ignore=shutil.ignore_patterns(".git", "tests", "docs"))
        for text in (None, "raise SystemExit(1)\n", "def (\n"):
            path = plugin / "hooks/scripts/lib/state_runs.py"
            path.unlink(missing_ok=True)
            if text:
                path.write_text(text)
            label = "gone" if text is None else repr(text)
            with tempfile.TemporaryDirectory() as t2:
                f = Folder(t2)
                put(f.dir, B, run("b", 1))
                put(f.dir, A, run("a", 1))
                done = subprocess.run(["bash", str(plugin / "hooks/scripts/post-state-write.sh")], input=event(f.dir / A), env=f.vars,
                                      capture_output=True, text=True, cwd=f.dir)
                check(f"not checked: state_runs.py {label}: the phase hook says so and goes on",
                      done.returncode == 0 and "NOT CHECKED" in done.stdout, done.stdout + done.stderr)
                done = subprocess.run(["bash", str(plugin / "hooks/scripts/code-gate-runs.sh"), "--pre"], input=event(f.dir / A, run("a", 1)),
                                      env=f.vars, capture_output=True, text=True, cwd=f.dir)
                check(f"not checked: state_runs.py {label}: the check before the write says so",
                      done.returncode == 0 and ("NOT CHECKED" in done.stdout or '"deny"' in done.stdout), done.stdout + done.stderr)
                done = sh(sys.executable, plugin / "scripts/record-run.py", "gate", "--gate", "pre_release", "--project", f.dir)
                check(f"not checked: state_runs.py {label}: the gate refuses", done[0] == 1 and "REFUSED" in done[1], done)


if __name__ == "__main__":
    for key in ("CONDUCTOR_UNATTENDED", "SESSION_DIR", "CLAUDE_PROJECT_DIR"):
        os.environ.pop(key, None)
    with tempfile.TemporaryDirectory() as tmp:
        if os.environ.get("PEER_HOOK"):
            PEER = Path(os.environ["PEER_HOOK"])
        else:  # an older copy: it does not know the rule and keeps the phase record all the same
            older = Path(tmp) / "hooks" / "scripts"
            shutil.copytree(HOOK.parent, older)
            shutil.copytree(ROOT / "schemas", Path(tmp) / "schemas")
            PEER = older / HOOK.name
            PEER.write_text(HOOK.read_text().replace('_one_run "$FILE_PATH"', ":").replace("/two_runs", "/unknown"))
        wanted = sys.argv[1:]
        for test in (test_table, test_early_exits, test_words, test_before_the_write, test_left_behind, test_not_checked):
            if not wanted or test.__name__ in wanted:
                test() if test is test_table else later(test)
        for side in (None, "first", "second"):
            if not wanted or f"orders-{side}" in wanted:
                orders(side)
        with ThreadPoolExecutor(int(os.environ.get("TEST_WORKERS") or min(4, os.cpu_count() or 1))) as pool:
            for (work, args), done in [(job, pool.submit(job[0], *job[1])) for job in JOBS]:
                if done.exception():
                    check(f"{work.__name__} {args[:2]} ran to its end", False, repr(done.exception()))
    print(f"\n{base.COUNT[0] - len(base.FAILURES)}/{base.COUNT[0]} passed")
    sys.exit(1 if base.FAILURES else 0)
