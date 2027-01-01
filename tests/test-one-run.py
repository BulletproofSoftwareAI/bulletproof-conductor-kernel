#!/usr/bin/env python3
"""One run per folder: while conductor-state.json and workflow-state.json both name a run, nothing passes there
(hooks/scripts/lib/state_runs.py), and what the other run left behind opens nothing once one of them is gone.

Every case runs the shipped hooks and scripts/record-run.py as processes on real files. conductor-dev ships a copy of
post-state-write.sh that runs on the same writes; PEER_HOOK names a real one, else the hook without the new rule stands
in for the copy of an older version.

Run: python3 tests/test-one-run.py [alone | beside]   (without a word: both parts. GitHub runs each in a job of its own)
"""
import base64
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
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


def token(name):
    """What the phase record holds for a run of this workflow_id."""
    return base64.b64encode(name.encode()).decode()


def run(name, phase, passed=(), **more):
    """A state in `phase` with the exit gates of the phases in `passed`."""
    st = {"workflow_id": name, "tier": "STANDARD", "domain": "dev", "current_phase": {"number": phase, "name": "x"},
          "verification_status": {g: "pass" for n in passed for g in GATES[n]}, **more}
    if 2 in passed:
        st["spec_alignment"] = {"verdict": "ALIGNED"}
        st["review_budget"] = {"gates": {"2:spec_alignment": {"phase": "2", "gate": "spec_alignment", "rounds_used": 1, "status": "passed", "history": [
            {"round": 1, "at": "2026-08-12T00:00:00Z", "reviewer": "conductor-kernel:critic", "blocking": 0, "ids": [], "verdict": "ALIGNED"}]}}}
    if 3 in passed:
        st |= {"builder_readback": {"verdict": "PROCEED"}, "hardening": {"status": "completed"},
               "adversarial_review": {"status": "completed"}}
    return {**st, **more}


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

    def full(self, name, *state, **more):
        """The same write with every shipped hook in its order: the check before, the write, the phase hook."""
        ok, self.said = pre(self.dir, name, run(name[0], *state, **more))
        return ok and self.write(name, *state, **more)

    def found(self, record, older=False, **states):
        """The folder with this record in it, in the file of this version's hook or in the older versions' one."""
        put(self.dir, f".conductor-cache/conductor_{'last' if older else 'run'}_phase", record + "\n")
        for name, st in states.items():
            put(self.dir, {"a": A, "b": B}[name], st)
        self.commit()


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
            "project and commit that", "if it is one run, remove one of them", "if both go on, finish one first", "another tool's")), out)
        check("words: no way out leads to a folder without a phase on record", "worktree" not in out and "one of them in a folder" not in out, out)
        check("words: never bring it back", "bring" not in out and "back" not in out, out)
        put(p, B, {"tier": "gold"})
        out = base.gate(p)[1]
        check("words: another tool's file with one of the keys counts, and the keys are named",
              TWO in out and "a run without an id" in out and "current_phase, tier, review_budget" in out, out)
        for key, value, counts in (("tier", "", False), ("tier", None, False), ("started_at", "x", False),
                                   ("created_at", "x", False), ("review_budget", {}, True), ("current_phase", 0, True)):
            put(p, B, {key: value})
            check(f"words: {key}={value!r} {'names a run' if counts else 'names none'}", (TWO in base.gate(p)[1]) == counts)
        put(p, A, "[1]")
        put(p, B, run("two", 2))
        check("words: a conductor-state.json that is no object counts", f"{A} cannot be read and may name a run" in base.gate(p)[1])
        (p / B).unlink()
        for text in ("[1]", "{"):
            put(p, A, text)
            check(f"words: {text!r} alone: the gate and a builder's refusal say how to go on",
                  "Repair the file" in base.gate(p)[1] and "Repair the file" in base.dispatch(p)[1], base.dispatch(p)[1])
        put(p, A, run("one", 2))
        (p / B).symlink_to("nowhere.json")
        check("words: a link to nothing counts", "cannot be read and may name a run" in base.gate(p)[1])


def test_before_the_write():
    """The second run does not even start; what leaves one run passes."""
    with tempfile.TemporaryDirectory() as t:
        p = base.project(t, st=run("one", 2, (1,)))
        ok, said = pre(p, B, run("two", 1))
        check("before: a second run does not start", not ok and TWO in said, said)
        ok, said = pre(p, B, run("two", 1), CONDUCTOR_UNATTENDED="1")
        check("before: nor in an unattended run", not ok and TWO in said, said)
        check("before: the first run goes on", pre(p, A, run("one", 2, (1,), note="n"))[0])
        put(p, B, run("two", 1))
        ok, said = pre(p, A, run("one", 3, (1, 2)))
        check("before: with both there the first is refused too", not ok and TWO in said, said)
        ok, said = pre(p, B, {"jobs": []})
        check("before: a write that leaves one run passes", ok and TWO not in said, said)
        ok, said = pre(p, A, {"notes": 1})
        check("before: also when it is the other file", ok and TWO not in said, said)
        ok, said = pre(p, "src/app.py", "x = 1\n")
        check("before: other files are written as always", ok and TWO not in said, said)
        (p.parent / "link.json").symlink_to(p / B)
        ok, said = pre(p.parent, "link.json", run("two", 2))
        check("before: a write through a link is refused too", not ok and TWO in said, said)
        for far in ("far/state.json", f"far/{A}"):  # the target is a state file by its own name, or only by the link's
            q = Path(t) / far.replace("/", "-")
            put(q, B, run("two", 1))
            put(q.parent, far, run("one", 1))
            (q / A).symlink_to(q.parent / far)
            ok, said = pre(q, A, run("one", 1, note="n"))
            check(f"before: a link to {far} counts in the folder of the link, too", not ok and TWO in said, said)
            ok, said = pre(q, A, {"notes": 1})
            check(f"before: a link to {far} may be emptied", ok and TWO not in said, said)
            (q / B).unlink()
            ok, said = pre(q, A, run("one", 1, note="n"))
            check(f"before: a link to {far} is written when it is the only one", ok and TWO not in said, said)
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
            f.away(other)
            says("moved away, it has opened no phase for the first", not f.write(one, 3, (1,)) and "spec_alignment" in f.said)
            says("which stays blocked", not f.write(one, 3, (1,)))
            says("a jump is judged by every phase it passes", not f.write(one, 4, (1, 3)) and "spec_alignment" in f.said)
            says("with its gates it goes on", f.write(one, 3, (1, 2)))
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
            says("the renamed file takes nothing over", not f.write(one, 3, (1,), workflow_id=other[0]) and "spec_alignment" in f.said)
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
            says("without a record of its own it is asked for every gate, and the block says how to go on",
                 not f.write(other, 3, tier="MINOR") and "post_ciso" in f.said and "write its state once in phase 1" in f.said)
            says("written once in phase 1, the MINOR run is not held to the other's tier",
                 f.write(other, 1, tier="MINOR") and f.write(other, 3, tier="MINOR"))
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

        # the rows of the rule: the phase on record counts only for the run that it names. No refused write comes first.
        a, b = "ab" if one == A else "ba"
        ended = run(other[0], 7, (1, 2, 3, 4, 5), workflow_status="completed")

        def ended_run_moved(first):
            def steps(f, says):
                f.found("7 STANDARD dev 5 -", **{a: run(one[0], 1), b: ended})
                first(f)
                f.away(other)
                says("its phase opens nothing", not f.full(one, 2) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
                says("nor on a second try", not f.full(one, 2) and "post_ciso" in f.said)
                says("with its gates the run goes on", f.full(one, 2, (1,)))
                says("and is judged as always from then on", not f.write(one, 3, (1,)) and "spec_alignment" in f.said)
            return steps
        for what, first in (("at once", lambda f: None), ("after a refused gate", lambda f: base.gate(f.dir)),
                            ("after a refused record", lambda f: base.record(f.dir)),
                            ("after a refused accept-plan", lambda f: base.accept(f.dir)),
                            ("after a refused builder", lambda f: base.dispatch(f.dir)),
                            ("after a refused write", lambda f: f.full(one, 2, (1,)))):
            if peer is None or what in ("at once", "after a refused gate"):
                case(f"finished {other} moved away {what}", ended_run_moved(first))

        def emptied(f, says):
            f.found("7 STANDARD dev 5 -", **{a: run(one[0], 1), b: ended})
            says("the write that empties it passes", pre(f.dir, other, {})[0])
            put(f.dir, other, {})
            says("its phase opens nothing", not f.full(one, 2) and "post_ciso" in f.said)
        case(f"finished {other} emptied", emptied)

        def same_phase(record):
            def steps(f, says):
                f.found(record, **{a: run(one[0], 2, (1,)), b: run(other[0], 3, (1, 2))})
                f.away(other)
                says("the step into the other's phase is judged", not f.write(one, 3, (1,)) and "spec_alignment" in f.said)
                says("again on a second try", not f.write(one, 3, (1,)) and "spec_alignment" in f.said)
                says("and passes with its gates", f.write(one, 3, (1, 2)))
            return steps
        case(f"{other} in phase 3 moved away, {one} goes from 2 to 3", same_phase("3 STANDARD dev 2 -"))

        def comes_back(phases):
            def steps(f, says):
                f.write(one, 1)
                f.away(one)
                for phase in phases:
                    f.write(other, phase, tuple(range(1, phase)))
                f.away(other)
                f.back(one)
                says("the other's phase opens nothing", not f.write(one, 2) and "post_ciso" in f.said)
                says("nor on a second try", not f.write(one, 2) and "post_ciso" in f.said)
                says("with its gates it goes on", f.write(one, 2, (1,)))
            return steps
        case(f"{one} back after {other} reached phase 2 alone", comes_back((1, 2)))
        case(f"{one} back after {other} reached phase 5 alone", comes_back((1, 2, 3, 4, 5)))

        def alone(f, says):
            says("starts", f.full(one, 1))
            says("is blocked without its gates", not f.write(one, 2) and "post_ciso" in f.said and "on record" not in f.said)
            says("goes on with them", f.write(one, 2, (1,)) and f.write(one, 3, (1, 2)))
            put(f.dir, "src.py", "x = 1\n")
            put(f.dir, one, run(one[0], 3, (1, 2), note="n"))
            says("works in its phase without a commit", after(f.dir, one)[0] == 0)
            says("steps back", f.write(one, 2, (1,)) and "ROLLBACK" in f.said)
            says("a new run in the same file starts", f.write(one, 1, workflow_id="next", tier="MINOR"))
        case(f"only {one}", alone)

        def in_the_middle(f, says):
            f.found("3 STANDARD dev 2 -", **{a: run(one[0], 3, (1, 2))})
            put(f.dir, "src.py", "x = 1\n")
            put(f.dir, one, run(one[0], 3, (1, 2), note="n"))
            code, said = after(f.dir, one)
            says("uncommitted files block once, and the block says why and that it is once",
                 code == 2 and "Commit before" in said and "from phase 1 on" in said and "until one write has passed" in said)
            f.commit()
            says("after a commit it goes on", after(f.dir, one)[0] == 0)
            put(f.dir, "src.py", "x = 2\n")
            put(f.dir, one, run(one[0], 3, (1, 2), note="m"))
            says("and then works without a commit as always", after(f.dir, one)[0] == 0)
            says("and its next step is judged as always", not f.write(one, 4, (1, 2)) and "builder_readback" in f.said
                 and "on record" not in f.said)
        case(f"update in the middle of {one}", in_the_middle)

        def gates_missing(f, says):
            f.found("4 STANDARD dev 3 -", **{a: run(one[0], 4, (2, 3))})
            says("a gate it passed without blocks once and is named", not f.write(one, 4, (2, 3), note="n") and "post_ciso" in f.said
                 and "from phase 1 on" in f.said)
            says("with it the run goes on", f.write(one, 4, (1, 2, 3)))
        case(f"update of {one} that skipped a gate at a cold start or a lower tier", gates_missing)

        def phase_6(f, says):
            f.found("6 STANDARD dev 5 -", True, **{a: run(one[0], 6, (1, 2, 3, 4, 5))})
            says("phase 6 is not forgotten", not f.write(one, 7, (1, 2, 3, 4, 5)) and "post_deployment" in f.said)
        case(f"update of {one} in phase 6", phase_6)

        def no_id(f, says):
            nameless = {"workflow_id": None}
            f.write(one, 1, **nameless)
            says("a step without its gates is blocked", not f.write(one, 2, **nameless) and "post_ciso" in f.said)
            says("and the missing field is named", "initiated_at" in f.said and "from phase 1 on" in f.said)
            says("with its gates it passes", f.write(one, 2, (1,), **nameless))
            says("the next step is judged from phase 1, too", not f.write(one, 3, (2,), **nameless) and "post_ciso" in f.said)
            (f.dir / one).rename(f.dir / other)
            says("also under the other name", not f.write(other, 3, (2,), **nameless) and "post_ciso" in f.said)
            says("the id makes it a run", f.write(other, 3, (1, 2), workflow_id=None, initiated_at="2026-12-22T00:00:00Z"))
            put(f.dir, other, run("x", 3, (1, 2), workflow_id=None, initiated_at="2026-12-22T00:00:00Z", note="n"))
            says("of its own", (after(f.dir, other)[0] == 0) and not f.write(other, 2, (2,), workflow_id=7) and "post_ciso" in f.said)
        case(f"{one} without an id", no_id)

        def shed(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            for what, more in (("another id", {"workflow_id": "new"}), ("no id", {"workflow_id": None})):
                says(f"{what} and a lower tier in one write shed no gate", not f.write(one, 3, tier="MINOR", **more) and "post_ciso" in f.said)
                says(f"{what} and another domain neither", not f.write(one, 3, (1,), domain="soc", **more) and "domain changed" in f.said)
        case(f"{one} changes its id", shed)

        def new_folder(f, says):
            says("no phase on record: judged from phase 1", not f.full(one, 2) and "post_ciso" in f.said and "from phase 1 on" in f.said)
            says("a run with its gates goes on at once", f.write(one, 3, (1, 2)))
            (f.dir / ".conductor-cache/conductor_run_phase").unlink()
            says("a deleted record skips nothing, and every missing gate is named", not f.write(one, 4, (2,)) and all(
                g in f.said for g in ("post_ciso", "post_extraction", "builder_readback", "post_implementation", "hardening", "adversarial_review")))
            says("and nothing on a second try", not f.write(one, 4, (2,)))
        case(f"{one} in a new folder", new_folder)

        def small_without_record(f, says):
            for tier in ("MINOR", "TRIVIAL"):
                says(f"{tier}: a first write in phase 3 is asked for the gates of STANDARD and the block says the way out",
                     not f.write(one, 3, tier=tier) and "spec_alignment" in f.said and "write its state once in phase 1" in f.said)
                says(f"{tier}: again on a second try", not f.write(one, 3, tier=tier))
                says(f"{tier}: written once in phase 1 it goes on", f.write(one, 1, tier=tier) and "phase 1 on" not in f.said
                     and "RECLASSIFIED" not in f.said and f.write(one, 3, tier=tier))
                shutil.rmtree(f.dir / ".conductor-cache")
        case(f"{one} is small and has no record", small_without_record)

        def lowered(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            for what, more in (("the tier", {"tier": "MINOR"}), ("the tier and the id", {"tier": "TRIVIAL", "workflow_id": "new"}),
                               ("the domain", {"domain": "soc"})):
                record = f.dir / ".conductor-cache/conductor_run_phase"
                record.unlink()
                says(f"deleting the record and lowering {what} skips no gate", not f.write(one, 3, (1,), **more)
                     and "write its state once in phase 1" in f.said)
                put(f.dir, ".conductor-cache/conductor_run_phase", f"x MINOR soc 2 - {token(one[0])}\n")
                says(f"nor does a record that cannot be read ({what})", not f.write(one, 3, (1,), **more))
        case(f"{one} with its record deleted and its tier lowered", lowered)

        def cloned(phase):
            def steps(f, says):
                every = (1, 2, 3, 4, 5)
                f.write(one, phase, every[:phase - 1])
                shutil.rmtree(f.dir / ".conductor-cache")  # a clone does not have it
                says("the jump past phase 6 is asked for its gate", not f.write(one, 7, every) and "post_deployment" in f.said
                     and "OPTIONAL PHASE SKIPPED" not in f.said)
                says("the block names the way out", "never in phase 6" in f.said and "write its state once in phase 5" in f.said)
                if phase == 5:
                    says("which works, and phase 6 is passed over openly", f.write(one, 5, every[:4]) and f.write(one, 7, every)
                         and "OPTIONAL PHASE SKIPPED" in f.said)
                else:
                    says("with the gate it goes on", f.write(one, 7, every, verification_status={
                        g: "pass" for g in ("post_deployment", *sum((GATES[n] for n in every), ()))}))
            return steps
        case(f"{one} cloned in phase 6", cloned(6))
        case(f"{one} cloned in phase 5", cloned(5))

        def no_place(make, undo):
            def steps(f, says):
                (f.dir / ".gitignore").write_text(".conductor-cache\n")
                make(f.dir / ".conductor-cache")
                try:
                    says("no gate is skipped", not f.write(one, 3) and "post_ciso" in f.said and "spec_alignment" in f.said)
                    says("the block says that the record cannot be saved", "cannot be saved" in f.said and ".conductor-cache" in f.said)
                    says("a run with its gates goes on", f.write(one, 3, (1, 2)))
                    f.write(one, 1, tier="MINOR")
                    says("a MINOR run is told so, too", not f.write(one, 3, tier="MINOR") and "cannot be saved" in f.said)
                finally:
                    undo(f.dir / ".conductor-cache")
                says("and once the folder is right the way out works", f.write(one, 1, tier="MINOR") and f.write(one, 3, tier="MINOR"))
            return steps

        def record_is_folder(d):
            (d / "conductor_run_phase").mkdir(parents=True)

        def read_only(link):
            def make(d):
                d.mkdir()
                if link:  # it names a record that would open phase 3
                    (d.parent.parent / "planted").write_text(f"3 STANDARD dev 2 - {token(one[0])}\n")
                    (d / "conductor_run_phase").symlink_to(d.parent.parent / "planted")
                d.chmod(0o555)
            return make

        def writable(d):
            d.chmod(0o755)
            shutil.rmtree(d)
        for what, make, undo in (("a file", lambda d: d.write_text("x"), Path.unlink),
                                 ("a dangling link", lambda d: d.symlink_to(d.parent / "gone" / "x"), Path.unlink),
                                 ("a folder with a folder as record", record_is_folder, shutil.rmtree),
                                 *([("read-only", read_only(False), writable), ("read-only with a link as record", read_only(True), writable)]
                                   if os.geteuid() else [])):
            case(f"{one}: .conductor-cache is {what}", no_place(make, undo))

        def cut_short(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            for record in ("2", "2 STAND", "2 STANDARD", "2 STANDARD ?", "2 STANDARD d", "2 STANDARD de", "2 STANDARD dev", "2 STANDARD dev 1", f"2 STAND dev 1 - {token(one[0])}", f"2 STANDARD ? 1 - {token(one[0])}"):
                for what, more in (("a lower tier", {"tier": "MINOR"}), ("another domain", {"domain": "soc"})):
                    put(f.dir, ".conductor-cache/conductor_run_phase", record + "\n")
                    says(f"record {record[:14]!r}: {what} in the same write sheds no gate", not f.write(one, 3, (1,), **more))
            done = {k: v for k, v in run("x", 3, (1, 2, 3)).items() if k not in ("hardening", "adversarial_review")}
            for record in ("3 STANDARD d", "3 STANDARD de", "3 STANDARD dev"):
                f.found(record, **{"a" if one == A else "b": run(one[0], 3, (1, 2))})
                put(f.dir, one, {**done, "workflow_id": one[0], "current_phase": {"number": 4}, "domain": "soc"})
                f.commit()
                says(f"record {record!r}: leaving the dev domain in the same write sheds no gate",
                     subprocess.run(["bash", str(HOOK)], input=event(f.dir / one), env=f.vars, capture_output=True, text=True, cwd=f.dir).returncode == 2)
        case(f"{one} with its record cut short", cut_short)

        def two_starts(f, says):
            for field in ("initiated_at", "session_started_at"):
                first, second = ({"workflow_id": "release", field: f"2026-12-2{n}T00:00:00Z"} for n in (3, 4))
                says(f"{field}: the first run starts", f.write(one, 1, **first))
                f.write(one, 2, (1,), **first)
                says(f"{field}: and reaches phase 3", f.write(one, 3, (1, 2), **first))
                says(f"{field}: the second takes nothing over", not f.write(one, 3, **second) and "post_ciso" in f.said)
        case(f"{one}: two runs with one workflow_id", two_starts)

        def advice(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            says("the run on record may reclassify first", not f.write(one, 3, tier="MINOR") and "Reclassify without moving phase" in f.said)
            says("another run is told only what works", not f.write(one, 3, tier="MINOR", workflow_id="new")
                 and "Reclassify without" not in f.said and "write its state once in phase 1" in f.said)
            says("the same for the domain", not f.write(one, 3, domain="soc", workflow_id="new")
                 and "Change domain without" not in f.said and "write its state once in phase 1" in f.said)
        case(f"{one}: the way out after a lower tier", advice)

        def beside_another(f, says):
            every = (1, 2, 3, 4, 5)
            f.found(f"3 STANDARD dev 2 - {token('another')}")
            says("the jump past phase 6 is asked for its gate", not f.write(one, 7, every) and "post_deployment" in f.said
                 and "OPTIONAL PHASE SKIPPED" not in f.said)
            says("phase 5 as told, then 7", "write its state once in phase 5" in f.said and f.write(one, 5, every[:4])
                 and f.write(one, 7, every) and "OPTIONAL PHASE SKIPPED" in f.said)
            f.found(f"3 STANDARD dev 2 - {token('another')}")
            says("a state without an id is asked, too", not f.write(one, 7, every, workflow_id=None) and "post_deployment" in f.said)
        case(f"{one} in phase 6 comes into the folder of another run", beside_another)

        def not_saved(f, says):
            f.write(one, 1)
            for n in (2, 3, 4, 5):
                says(f"phase {n} is reached", f.write(one, n, tuple(range(1, n))))
            cache = f.dir / ".conductor-cache"
            cache.chmod(0o555)
            try:
                f.write(one, 1)
                says("a step below the old record is no rollback", not f.write(one, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
                says("the block says why", "cannot be saved" in f.said and "no phase is on record" not in f.said)
                says("and names no step that fails", "write its state once" not in f.said)
                says("a lower tier sheds nothing", not f.write(one, 3, tier="MINOR"))
                says("and is told of the folder only", "cannot be saved" in f.said and "Reclassify without" not in f.said
                     and "write its state once" not in f.said)
                says("nor does another domain", not f.write(one, 3, domain="soc") and "cannot be saved" in f.said
                     and "Change domain without" not in f.said and "write its state once" not in f.said)
                says("nor is phase 6 passed over", not f.write(one, 7, (1, 2, 3, 4, 5)) and "post_deployment" in f.said
                     and "write its state once" not in f.said)
                says("a run with its gates goes on", f.write(one, 5, (1, 2, 3, 4)))
            finally:
                cache.chmod(0o755)
            says("and once the folder is right the run goes on", f.write(one, 5, (1, 2, 3, 4)) and f.write(one, 7, (1, 2, 3, 4, 5)))
        if os.geteuid():
            case(f"{one}: its own record in a folder that became read-only", not_saved)

        def one_way_out(f, says):
            says("a MINOR clone in phase 7 is told one step", not f.write(one, 7, tier="MINOR")
                 and "write its state once in phase 1" in f.said and "write its state once in phase 5" not in f.said)
            says("which works", f.write(one, 1, tier="MINOR") and f.write(one, 7, tier="MINOR"))
        case(f"{one}: one block, one way out", one_way_out)

        # with one state file at a time nothing is new: these were blocked before and stay so
        def rename_alone(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            (f.dir / one).rename(f.dir / other)
            says("blocked as before", not f.write(other, 3, (1,)) and "spec_alignment" in f.said)
        case(f"one file, {one} renamed to {other}", rename_alone)

        def in_turn(f, says):
            f.write(one, 1)
            f.write(one, 2, (1,))
            f.away(one)
            f.write(other, 1)
            f.write(other, 2, (1,))
            f.away(other)
            f.back(one)
            says("blocked as before", not f.write(one, 3, (1,)) and "spec_alignment" in f.said)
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
            says("blocked as before", not f.write(A, 3, (1,)) and "spec_alignment" in f.said)
    case("two projects with one SESSION_DIR", one_session_dir)


def test_left_behind():
    """A mark or a phase 6 that an earlier run left: a new run starts, and a block says what to do."""
    with tempfile.TemporaryDirectory() as t:
        f = Folder(t)
        put(f.dir, ".conductor-cache/conductor_last_phase", "7 STANDARD dev 5 -\n")
        check("left behind: a new run starts in phase 0, and that is no step back", f.write(A, 0) and "ROLLBACK" not in f.said, f.said)
        check("left behind: and goes on to phase 1", f.write(A, 1), f.said)
    with tempfile.TemporaryDirectory() as t:
        f = Folder(t)
        put(f.dir, ".conductor-cache/conductor_last_phase", "5 STANDARD dev 4 -\n")
        put(f.dir, ".conductor-cache/phase_entered_6", "")
        check("left behind: phase 6 of an earlier run blocks and names the file and the way out",
              not f.write(A, 7, (1, 2, 3, 4, 5)) and "phase_entered_6" in f.said and "never in phase 6" in f.said, f.said)
        check("left behind: also when another gate is missing, which is named as well", not f.write(A, 7, (1, 2, 3, 4))
              and "phase_entered_6" in f.said and "post_documentation" in f.said, f.said)
    with tempfile.TemporaryDirectory() as t:
        p = base.project(t, st=run("one", 3), design=False)
        put(p, ".conductor-cache/conductor_last_phase", "3 STANDARD dev 2 -\n")
        base.record(p)
        check("left behind: a record without a run is a sign of a run older than the design gate", base.OLDER in base.gate(p, "post_implementation")[1])
        for whose, name in (("another run's", "two"), ("its own", "one")):
            (p / ".conductor/runs/design-status.json").unlink(missing_ok=True)
            put(p, ".conductor-cache/conductor_run_phase", f"3 STANDARD dev 2 - {token(name)}\n")
            check(f"left behind: {whose} record is {'no' if name == 'two' else 'a'} sign",
                  (base.OLDER in base.gate(p, "post_implementation")[1]) == (name == "one"))


def test_doubt():
    """A phase record counts only when it is whole, names this run, and no save failed since. Any doubt is judged from
    phase 1 with the gates of STANDARD and that of phase 6."""
    every, no_review = (1, 2, 3, 4, 5), {"hardening": None, "adversarial_review": None}

    def case(name, steps, peers=(None,)):
        for peer in peers:
            def one_case(steps=steps, peer=peer, label=f"doubt: {name}" + (f" ({peer})" if peer else "")):
                with tempfile.TemporaryDirectory() as t:
                    f = Folder(t, peer)
                    steps(f, lambda what, ok: check(f"{label}: {what}", ok, f.said))
            later(one_case)

    def reach(f, phase, **more):
        return all([f.write(A, n, every[:n - 1], **more) for n in range(1, phase + 1)])

    def on_record(f, line):
        for name in ("conductor_last_phase", "conductor_run_phase"):  # the older versions' file and this one's
            put(f.dir, f".conductor-cache/{name}", line + "\n")

    def records(f):
        return [p for p in (f.dir / ".conductor-cache").glob("conductor_*_phase")]

    # another run's tier and domain
    def lower_tier(f, says):
        says("phase 3 is reached", reach(f, 3))
        says("another run writes its state once", f.write(A, 1, workflow_id="b", tier="MINOR"))
        says("the first as MINOR passes no gate", not f.write(A, 4, every[:3], tier="MINOR", **no_review)
             and "hardening" in f.said and "adversarial_review" in f.said)
        says("nor on a second try", not f.write(A, 4, every[:3], tier="MINOR", **no_review))
        says("nor as STANDARD", not f.write(A, 4, every[:3], **no_review))
        says("with its gates it goes on", f.write(A, 4, every[:3]))
    case("another run's lower tier", lower_tier)

    def not_its_tier(f, says):
        says("phase 2 is reached", reach(f, 2))
        says("a new MINOR run is not called reclassified", f.write(A, 1, workflow_id="b", tier="MINOR") and "RECLASSIFIED" not in f.said)
    case("another run's higher tier", not_its_tier)

    def planted(line, **more):
        def steps(f, says):
            says("phase 3 is reached", reach(f, 3))
            on_record(f, line)
            says("no gate is shed", not f.write(A, 4, every[:3], **no_review, **more) and "GATES SHED" not in f.said
                 and "from phase 1 on" in f.said)
            says("the way out works", f.write(A, 1, **more) and f.write(A, 4, every[:3], **more))
        return steps
    case("another run's MINOR record", planted(f"3 MINOR dev 2 - {token('b')}", tier="MINOR"))
    case("another run's soc record", planted(f"3 STANDARD soc 2 - {token('b')}", domain="soc"))

    def nameless(f, says):
        f.write(A, 1, workflow_id=None, tier="MINOR")
        says("a lower tier sheds nothing", not f.write(A, 4, every[:3], workflow_id=None, tier="MINOR", **no_review)
             and "initiated_at" in f.said)
        more = {"workflow_id": None, "initiated_at": "2026-12-24T00:00:00Z", "tier": "MINOR"}
        says("the way out works", "in phase 1" in f.said and f.write(A, 1, **more) and f.write(A, 4, every[:3], **more, **no_review))
    case("a state without an id", nameless)

    # a save that fails
    def failed_save(make, undo, noticed=True):
        def steps(f, says):
            (f.dir / ".gitignore").write_text(".conductor-cache\n")
            says("phase 5 is reached", reach(f, 5))
            cache = f.dir / ".conductor-cache"
            make(cache)
            try:
                says("the step back passes and says that it is not saved", f.write(A, 1) and (not noticed or "could not be saved" in f.said))
                says("the next is no rollback", not f.write(A, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
            finally:
                undo(cache)
            says("nor after the repair", not f.write(A, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
            says("nor does the old phase open a later one", not f.write(A, 7, (5,)) and "post_ciso" in f.said)
            says("with its gates it goes on", f.write(A, 3, every[:2]))
            says("and is judged as always from then on", f.write(A, 4, (3,)) and "from phase 1 on" not in f.said)
        return steps

    def mode(n):
        return lambda d: d.chmod(n)

    def flag(word):
        return lambda d: [subprocess.run(["chflags", word, str(p)], check=True) for p in d.glob("conductor_*_phase")]

    def broken_mv(f, says):
        """A save that fails at the last moment, as on a full disk: `mv` cannot write."""
        says("phase 5 is reached", reach(f, 5))
        tools, path = f.dir.parent / "bin", f.vars["PATH"]
        tools.mkdir()
        (tools / "mv").write_text("#!/bin/sh\nexit 1\n")
        (tools / "mv").chmod(0o755)
        f.vars["PATH"] = f"{tools}:{path}"
        says("the step back passes and says that it is not saved", f.write(A, 1) and "could not be saved" in f.said)
        f.vars["PATH"] = path
        says("the old phase does not count", not f.write(A, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
        says("with its gates it goes on", f.write(A, 3, every[:2]) and f.write(A, 4, (3,)))
    case("the record cannot be put in place", broken_mv)

    def folder_as_record(f, says):
        """`mv` into a folder succeeds: that is no save."""
        record = f.dir / ".conductor-cache/conductor_run_phase"
        reach(f, 2)
        record.unlink()
        record.mkdir()
        says("a write that passes says that it is not saved", f.write(A, 2, (1,)) and "could not be saved" in f.said)
        says("and leaves nothing in the folder", not list(record.iterdir()))
        says("a block says what to repair", not f.write(A, 3) and "in it a file" in f.said)
    case("a folder in the place of the record", folder_as_record)

    def no_entry(f, says):
        cache = f.dir / ".conductor-cache"
        reach(f, 2)
        cache.chmod(0o600)
        try:
            says("a block says what to repair", not f.write(A, 3) and "has to be a folder that the hook can write to" in f.said)
        finally:
            cache.chmod(0o755)
    if os.geteuid():
        case("a folder that cannot be entered", no_entry)
    if os.geteuid():
        case("a read-only folder that is repaired", failed_save(mode(0o555), mode(0o755)))
        case("a folder without execute permission", failed_save(mode(0o600), mode(0o755)))
    if shutil.which("chflags"):
        case("an immutable record", failed_save(flag("uchg"), flag("nouchg")))

    def full_disk(f, says):
        """The real thing, where a small disk image can be mounted: the folder lies on it."""
        image, there = f.dir.parent / "small.dmg", f.dir.parent / "small"
        sh("hdiutil", "create", "-size", "2m", "-fs", "HFS+", "-volname", "small", image)
        there.mkdir()
        if sh("hdiutil", "attach", "-nobrowse", "-mountpoint", there, image)[0]:
            print("NOT RUN: doubt: a full disk (no image could be mounted)")
            return
        try:
            (f.dir / ".conductor-cache").symlink_to(there)
            says("phase 5 is reached", reach(f, 5))
            for size in (65536, 512, 1):
                try:
                    with open(there / f"fill{size}", "wb", buffering=0) as fill:
                        while fill.write(b"x" * size):
                            pass
                except OSError:
                    pass
            says("the step back passes and says that it is not saved", f.write(A, 1) and "could not be saved" in f.said)
            for fill in there.glob("fill*"):
                fill.unlink()
            says("with space again the old phase does not count", not f.write(A, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
        finally:
            sh("hdiutil", "detach", "-force", there)
    if shutil.which("hdiutil"):
        case("a full disk", full_disk)

    def tracked(f, says):
        reach(f, 5)
        (f.dir / ".conductor-cache").chmod(0o555)
        try:
            f.write(A, 1)
            put(f.dir, A, run("c", 3, every[:2]))
            sh("git", "-C", f.dir, "add", A)
            f.write(A, 3, every[:2])
            subprocess.run(["git", "-C", str(f.dir), "rm", "-q", "--cached", ".conductor-phase-not-saved"], capture_output=True)
            says("the note on a failed save is no uncommitted work", (f.dir / ".conductor-phase-not-saved").is_file()
                 and after(f.dir, A)[0] == 0)
        finally:
            (f.dir / ".conductor-cache").chmod(0o755)
        says("and goes with the next save", f.write(A, 3, every[:2]) and not (f.dir / ".conductor-phase-not-saved").exists())
    if os.geteuid():
        case("the note on a failed save", tracked)

    def nowhere(f, says):
        reach(f, 5)
        put(f.dir, A, run(A[0], 1))
        f.commit()
        (f.dir / ".conductor-cache").chmod(0o555)
        f.dir.chmod(0o555)
        try:
            code, f.said = after(f.dir, A)
            says("a save that can be neither made nor noted is a block that says what to delete", code == 2 and "delete" in f.said)
        finally:
            f.dir.chmod(0o755)
            (f.dir / ".conductor-cache").chmod(0o755)
    if os.geteuid():
        case("no place for the note either", nowhere)

    def session_dir(f, says):
        says("phase 5 is reached", reach(f, 5))
        elsewhere = f.dir.parent / "session"
        elsewhere.mkdir()
        f.vars["SESSION_DIR"] = str(elsewhere)
        says("phase 1 in a session with SESSION_DIR", f.write(A, 1))
        del f.vars["SESSION_DIR"]
        says("counts in one without it", not f.write(A, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
    case("SESSION_DIR in one session", session_dir)

    # phase 6
    for line in ("3 STANDARD dev 2 -", "3 STANDARD dev 2 0123456789abcdef0123"):
        def phase_6(f, says, line=line):
            on_record(f, line)
            says("phase 6 is asked for", not f.write(A, 7, every) and "post_deployment" in f.said and "OPTIONAL PHASE SKIPPED" not in f.said)
            says("the way out works", "write its state once in phase 5" in f.said and f.write(A, 5, every[:4]) and f.write(A, 7, every)
                 and "OPTIONAL PHASE SKIPPED" in f.said)
        case(f"phase 6 over the record {line!r}", phase_6)

    def updated_in_6(f, says):
        put(f.dir, ".conductor-cache/conductor_last_phase", "6 STANDARD dev 5 -\n")
        says("a step back to 5 first", f.write(A, 5, every[:4]))
        says("does not hide it", not f.write(A, 7, every) and "post_deployment" in f.said)
    case("an older version's record of phase 6", updated_in_6)

    # an older conductor-dev beside the kernel
    def honest(f, says):
        says("a STANDARD run goes on", reach(f, 5))
        says("and passes over phase 6", f.write(A, 7, every))
        says("a MINOR run, too", all([f.write(A, n, tier="MINOR", workflow_id="m") for n in (1, 2, 3, 4, 5, 7)]))
    case("an honest run beside an older copy", honest, ("first", "second"))

    def beside_older(f, says):
        done = run("x", 4, every[:3], **no_review)
        gone = {k: v for k, v in done.items() if k not in ("workflow_id", "current_phase", "tier", "domain")}
        for what, more in (("a lower tier", {"tier": "MINOR"}), ("another domain", {"domain": "soc"})):
            for record in ("deleted", "3 STANDARD de", "3 STAND"):
                says("phase 3 is reached", f.write(A, 1) and f.write(A, 3, every[:2]))
                for path in records(f):
                    path.unlink() if record == "deleted" else path.write_text(record + "\n")
                for n in ("first", "second"):
                    says(f"{what} over a record {record}: {n} try", not f.write(A, 4, **{**gone, **more}))
        says("phase 6 is reached", f.write(A, 6, every))
        shutil.rmtree(f.dir / ".conductor-cache")
        for n in ("first", "second"):
            says(f"phase 6 in a clone: {n} try", not f.write(A, 7, every) and "post_deployment" in f.said)
    case("nothing passes beside an older copy", beside_older, ("first", "second"))

    # writes at the same time
    def overtaken(f, says):
        """While phase 5 is judged, a later write puts the run back to phase 1 and is judged first."""
        reach(f, 4)
        tools = f.dir.parent / "bin"
        tools.mkdir()
        late = f.dir.parent / "late.json"
        late.write_text(json.dumps(run(A[0], 1)))
        shim = tools / "git"
        shim.write_text(f"""#!/bin/sh
PATH={f.vars["PATH"]!r}; export PATH
if mkdir "{tools}/once" 2>/dev/null; then
  cp "{late}" "{f.dir / A}"
  printf '%s' '{event(f.dir / A)}' | bash "{HOOK}" > /dev/null 2>&1
fi
exec git "$@"
""")
        shim.chmod(0o755)
        put(f.dir, A, run(A[0], 5, every[:4]))
        f.commit()
        done = subprocess.run(["bash", str(HOOK)], input=event(f.dir / A), env={**f.vars, "PATH": f"{tools}:{f.vars['PATH']}"},
                              capture_output=True, text=True, cwd=f.dir)
        f.said = done.stdout + done.stderr
        says("the later write came in between", (tools / "once").is_dir())
        says("the earlier one does not take its place on record", not f.write(A, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
    case("a later write overtakes", overtaken)

    def at_once(f, says):
        reach(f, 2)
        for passed, want in ((every[:1], 2), (every[:2], 0)):
            put(f.dir, A, run(A[0], 3, passed))
            f.commit()
            with ThreadPoolExecutor(6) as pool:
                codes = [c for c, _ in pool.map(lambda _: after(f.dir, A), range(6))]
            says(f"six hooks on one write agree on {want}", codes == [want] * 6)
        says("and leave one whole record and nothing else", [len(p.read_text().split()) for p in records(f)] == [6]
             and not list((f.dir / ".conductor-cache").glob(".phase.*")))
    case("one write judged by several hooks", at_once)


def test_every_exit():
    """A write that passes ends in exactly one of: its phase is on record; or the hook says that it is not, and the marker
    keeps the older record from counting. Else it is refused with a message."""
    every, marker = (1, 2, 3, 4, 5), ".conductor-phase-not-saved"
    sink = {"enabled": True, "transport": "substrate", "events_to_emit": ["phase_transition"]}

    def case(name, steps):
        def one_case(label=f"exits: {name}"):
            with tempfile.TemporaryDirectory() as t:
                f = Folder(t, CONDUCTOR_AUDIT_SUBSTRATE_CONFIG=str(Path(t) / "none.json"))  # never the operator's own
                (f.dir / ".gitignore").write_text(".conductor-cache\n")
                steps(f, lambda what, ok: check(f"{label}: {what}", ok, f.said))
        later(one_case)

    def on_record(f):
        try:
            return (f.dir / ".conductor-cache/conductor_run_phase").read_text().split()
        except OSError:
            return []

    def in_phase(f, phase):
        f.found(f"{phase} STANDARD dev {phase - 1} - {token(A[0])}")

    def shim(f, tool, text):
        """`tool` in front of the real one; the text runs first, with the real tools."""
        tools = f.dir.parent / "bin"
        tools.mkdir(exist_ok=True)
        (tools / tool).write_text(f"#!/bin/sh\nPATH={f.vars['PATH']!r}; export PATH\n{text}\nexec {tool} \"$@\"\n")
        (tools / tool).chmod(0o755)
        return {**f.vars, "PATH": f"{tools}:{f.vars['PATH']}"}

    def hook(f, env=None, given=None):
        done = subprocess.run(["bash", str(HOOK)], input=given or event(f.dir / A), env=env or f.vars, capture_output=True, text=True, cwd=f.dir)
        f.said = f"exit {done.returncode}: {done.stdout}{done.stderr}"
        return done

    # the hook's own audit events rewrite the state
    def audited(f, says):
        in_phase(f, 5)
        says("the step back is saved", f.write(A, 1, audit_sink=sink) and on_record(f)[:1] == ["1"])
        says("the sink wrote into the state", "last_error" in (f.dir / A).read_text())
        says("the next is no rollback", not f.write(A, 3, audit_sink=sink) and "post_ciso" in f.said)
    case("an audit sink that writes into the state", audited)

    def soc(f, says):
        more = {"domain": "soc", "audit_sink": sink}
        for n in (1, 2, 3, 4):
            gates = {"workflow_initiator": "conductor-dev:conduct", **{g: "pass" for p in every[:n - 1] for g in GATES[p]}}
            says(f"phase {n} passes and is saved", f.write(A, n, every[:n - 1], verification_status=gates, **more)
                 and "MISMATCH" in f.said and on_record(f)[:3] == [str(n), "STANDARD", "soc"])
    case("a soc run started by conduct", soc)

    def slow_sink(f, says):
        """The sink answers after the time that Claude Code gives the hook: the phase is saved before."""
        in_phase(f, 5)
        put(f.dir, A, run(A[0], 1, audit_sink=sink))
        f.commit()
        env = shim(f, "python3", f'case "$*" in *phase_rollback*) cp "{f.dir}/.conductor-cache/conductor_run_phase" "{f.dir.parent}/then" ;; esac')
        hook(f, env)
        says("before the event is sent", (f.dir.parent / "then").read_text().startswith("1 "))
    case("a slow audit sink", slow_sink)

    def hung_sink(f, says):
        """Claude Code stops a hook at its time limit, and a stopped hook refuses nothing."""
        in_phase(f, 3)
        put(f.dir, ".conductor-cache/conductor_run_phase", f"3 STANDARD soc 2 - {token(A[0])}\n")
        put(f.dir, A, run(A[0], 4, domain="soc", audit_sink=sink))
        f.commit()
        env, start = shim(f, "python3", 'case "$*" in *gate_shed*) sleep 14 ;; esac'), time.monotonic()
        says("the refusal comes in time", hook(f, env).returncode == 2 and "post_implementation" in f.said and time.monotonic() - start < 9)
    case("a hung audit sink", hung_sink)

    # something else changes the state meanwhile
    def meanwhile(to, before):
        def steps(f, says):
            in_phase(f, before)
            put(f.dir, A, run(A[0], 1))
            put(f.dir.parent, "late.json", to)
            f.commit()
            says("it passes", hook(f, shim(f, "mv", f'mv "$@"; cp "{f.dir.parent}/late.json" "{f.dir / A}"; exit 0')).returncode == 0)
        return steps

    def after_the_save(f, says):
        meanwhile(run(A[0], 3), 5)(f, says)
        says("and says that the state changed", "changed" in f.said and (f.dir / marker).is_file())
        says("no gate is passed over", not f.write(A, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
        says("with its gates it goes on", f.write(A, 3, every[:2]) and not (f.dir / marker).exists())
    case("another phase written during the save", after_the_save)

    def before_the_save(f, says):
        in_phase(f, 5)
        put(f.dir, A, run(A[0], 1))
        put(f.dir.parent, "late.json", run(A[0], 3))
        f.commit()
        env = shim(f, "jq", f"""case "$*" in *workflow_initiator*) cp "{f.dir.parent}/late.json" "{f.dir / A}" ;; esac""")
        says("it passes and says that the state changed", hook(f, env).returncode == 0 and "changed" in f.said and (f.dir / marker).is_file())
        says("nothing of the other write is on record", on_record(f)[:1] == ["5"])
        says("no gate is passed over", not f.write(A, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
        says("nor does the design gate read it", recorded_phase(f) is None)
    case("another phase written before the save", before_the_save)

    def recorded_phase(f):
        put(f.dir, ".conductor-phase-not-saved", "")
        (f.dir / ".conductor-cache").mkdir(exist_ok=True)
        in_phase(f, 5)
        code = ("import importlib.util, sys, json, pathlib\n"
                f"s = importlib.util.spec_from_file_location('record_run', {str(ROOT / 'scripts/record-run.py')!r})\n"
                "m = importlib.util.module_from_spec(s); sys.modules['record_run'] = m; s.loader.exec_module(m)\n"
                f"p = pathlib.Path({str(f.dir)!r}); print(m._phase_on_record(p, json.loads((p / 'conductor-state.json').read_text())))")
        out = subprocess.run([sys.executable, "-c", code], env=f.vars, capture_output=True, text=True).stdout.strip()
        return None if out == "None" else out

    def formatted(f, says):
        in_phase(f, 5)
        put(f.dir, A, run(A[0], 1))
        f.commit()
        env = shim(f, "jq", f"""case "$*" in *workflow_initiator*) printf '\n\n' >> "{f.dir / A}" ;; esac""")
        says("the phase is saved", hook(f, env).returncode == 0 and on_record(f)[:1] == ["1"] and "changed" not in f.said
             and not (f.dir / marker).exists())
    case("a formatter during the check", formatted)

    # the folder of the record is away
    def link_away(f, says):
        there = f.dir.parent / "volume"
        there.mkdir()
        (f.dir / ".conductor-cache").symlink_to(there)
        in_phase(f, 5)
        there.rename(f.dir.parent / "gone")
        says("the step back passes, is reported and marked", f.write(A, 1) and "could not be saved" in f.said and (f.dir / marker).is_file())
        (f.dir.parent / "gone").rename(there)
        says("back again the old phase does not count", not f.write(A, 3) and "post_ciso" in f.said and "ROLLBACK" not in f.said)
        says("with its gates it goes on", f.write(A, 3, every[:2]) and not (f.dir / marker).exists())
    case("a linked folder that goes away", link_away)

    def link_away_no_marker(f, says):
        there = f.dir.parent / "volume"
        there.mkdir()
        (f.dir / ".conductor-cache").symlink_to(there)
        in_phase(f, 5)
        there.rename(f.dir.parent / "gone")
        put(f.dir, A, run(A[0], 1))
        f.commit()
        f.dir.chmod(0o555)
        try:
            says("is a block that names the folder", hook(f).returncode == 2 and ".conductor-cache" in f.said and "delete" in f.said)
        finally:
            f.dir.chmod(0o755)
    if os.geteuid():
        case("a linked folder away and no place for the marker", link_away_no_marker)

    def nothing_on_record(f, says):
        put(f.dir, A, run(A[0], 1))
        f.commit()
        f.dir.chmod(0o555)
        try:
            says("passes and says so", hook(f).returncode == 0 and "could not be saved" in f.said)
        finally:
            f.dir.chmod(0o755)
    if os.geteuid():
        case("no record, and no place for one", nothing_on_record)

    def marker_folder(f, says):
        in_phase(f, 3)
        (f.dir / marker).mkdir()
        says("the hook says that it is a folder", f.write(A, 4, every[:3]) and "is a folder" in f.said)
    case("a folder in the place of the marker", marker_folder)

    # a state that jq cannot read
    def unread(text, want, *words, name=A, given=None):
        def steps(f, says):
            in_phase(f, 1)
            (f.dir / name).write_text(text)
            f.commit()
            done = hook(f, given=given and given(f) or event(f.dir / name))
            says(f"exit {want} and says {words}", done.returncode == want and all(w in f.said for w in words))
            says("the record stays", on_record(f)[:1] == ["1"])
        return steps
    jump = json.dumps(run(A[0], 7, notes="@@"))
    for label, half in (("half an emoji", '"\\ud83d"'), ("half an emoji before text", '"\\ud83dabc"'), ("a deep nesting", "[" * 900 + "]" * 900),
                        ("a deeper nesting", "[" * 300000 + "]" * 300000)):
        text = jump.replace('"@@"', half)
        # how deep jq reads depends on its build: Apple's stops at 256 levels, 1.7 on Linux reads 900 and the gates are judged
        read = subprocess.run(["jq", "-e", "."], input=text, capture_output=True, text=True).returncode == 0
        case(f"a state with {label}", unread(text, 2, *(["post_ciso"] if read and "nesting" in label else ["jq", "surrogate", "phase gates"])))
    case("a half-written state", unread(jump[:60], 0, "phase gates were NOT checked"))
    case("another tool's file with half an emoji", unread('{"notes": "\\ud83d"}', 0, "phase gates were NOT checked", name=B))
    case("an empty state", unread("", 0, "NOT ENFORCED"))
    case("half an emoji in the hook's input", unread(jump, 2, "post_ciso", given=lambda f: '{"tool_input": {"file_path": %s, "content": "\\ud83d"}}'
                                                     % json.dumps(str(f.dir / A))))
    case("an input that cannot be read", unread(jump, 2, "NOT checked", given=lambda f: '{"tool_input": {"file_path": %s, "con' % json.dumps(str(f.dir / A))))

    # a tool that fails, as on an overloaded machine: once at its call number n, or from that call on
    def failing(tool):
        def steps(f, says):
            count = f.dir.parent / "count"

            def fails(at):
                count.write_text("")
                test = {"once": f"-eq {at[1]}", "on": f"-ge {at[1]}"}[at[0]]
                return shim(f, tool, f'echo x >> "{count}"; [ "$(wc -l < "{count}")" {test} ] && exit 1')
            shutil.rmtree(f.dir / ".conductor-cache", ignore_errors=True)
            in_phase(f, 5)
            put(f.dir, A, run(A[0], 1))
            f.commit()
            hook(f, fails(("once", 0)))
            calls = [(how, n) for n in range(1, len(count.read_text().split()) + 1) for how in ("once", "on")]
            wrong = []
            for at in calls:
                (f.dir / marker).unlink(missing_ok=True)
                in_phase(f, 5)
                put(f.dir, A, run(A[0], 1))
                f.commit()
                done, line, marked = hook(f, fails(at)), on_record(f), (f.dir / marker).is_file()
                said = f.said
                saved = line[:3] + line[5:] == ["1", "STANDARD", "dev", token(A[0])] and not marked
                if not (done.returncode == 2 and len(done.stderr) > 30 or done.returncode == 0 and (saved or marked and "judged from phase 1" in said)):
                    wrong.append((at, "step back", said, line, marked))
                elif done.returncode == 0 and f.write(A, 3):
                    wrong.append((at, "then phase 3", said, f.said))
                # forward without gates
                (f.dir / marker).unlink(missing_ok=True)
                in_phase(f, 2)
                put(f.dir, A, run(A[0], 3))
                f.commit()
                done = hook(f, fails(at))
                if done.returncode != 2 or len(done.stderr) <= 30:
                    wrong.append((at, "2 to 3 without gates", f.said))
            f.said = f"{len(wrong)} of {2 * len(calls)}: {wrong[:3]}"
            says(f"every exit says what happened ({len(calls)} failures)", not wrong)
        return steps
    for tool in ("jq", "cat", "tr", "grep", "cut", "sed", "basename", "dirname", "stat", "head", "shasum", "sha256sum", "mktemp", "mv", "rm",
                 "chmod", "mkdir", "python3"):
        if shutil.which(tool):
            case(f"{tool} fails", failing(tool))

    def entered(f, says):
        count = f.dir.parent / "count"
        gate = run(A[0], 7, (1, 2, 3, 4, 5))
        gate["verification_status"]["post_deployment"] = "failed"
        for sign, state in (("the list of phases", run(A[0], 7, (1, 2, 3, 4, 5), phases_completed=[6])), ("its gate", gate)):
            passed = []
            for n in range(0, 60):
                in_phase(f, 5)
                put(f.dir, A, state)
                f.commit()
                count.write_text("")
                done = hook(f, shim(f, "jq", f'echo x >> "{count}"; [ "$(wc -l < "{count}")" -eq {n} ] && exit 1'))
                if done.returncode != 2:
                    passed.append((n, f.said))
                if n > len(count.read_text().split()):
                    break
            f.said = f"{len(passed)} of {n}: {passed[:2]}"
            says(f"{sign} shows phase 6, and its gate is asked for every time", n > 5 and not passed)
    case("jq fails once on the way past phase 6", entered)

    def no_git(f, says):
        in_phase(f, 1)
        put(f.dir, A, run(A[0], 2, (1,)))
        put(f.dir, "work.txt", "not committed")
        env = shim(f, "git", 'case "$*" in *status*) exit 1 ;; esac')
        says("the hook says that it is not checked", hook(f, env).returncode == 0 and "NOT CHECKED" in f.said and "committed" in f.said)
        in_phase(f, 1)
        put(f.dir, "work.txt", "changed")
        says("with git it blocks", hook(f).returncode == 2 and "uncommitted" in f.said)
    case("git status fails", no_git)

    def git_gone(f, says):
        in_phase(f, 1)
        sub = f.dir / "project"
        put(f.dir, A, run(A[0], 2, (1,)))
        for d in (f.dir, sub):
            d.mkdir(exist_ok=True)
            put(d, A, run(A[0], 2, (1,)))
            put(d, "work.txt", "not committed")
            done = subprocess.run(["bash", str(HOOK)], input=event(d / A), env=shim(f, "git", "exit 1"), capture_output=True, text=True, cwd=d)
            f.said = f"exit {done.returncode}: {done.stdout}{done.stderr}"
            says(f"in {d.name} the hook says that it is not checked", done.returncode == 0 and "whether everything is committed" in f.said)
    case("git fails altogether", git_gone)

    # bash 3.2 puts a here-string into a temporary file. It takes another folder when TMPDIR cannot be written, so the failure is
    # made with a limit: no process of the hook can write a byte into a file. Its answers go through pipes.
    def no_temp_file(record, state, want, *words):
        def steps(f, says):
            for shell in ("/bin/bash", shutil.which("bash")):
                (f.dir / marker).unlink(missing_ok=True)
                put(f.dir, ".conductor-cache/conductor_run_phase", f"{record} {token(A[0])}\n")
                put(f.dir, A, state)
                f.commit()
                done = subprocess.run(["/bin/bash", "-c", 'trap "" XFSZ; ulimit -f 0; exec "$0" "$1"', shell, str(HOOK)], input=event(f.dir / A),
                                      env=f.vars, capture_output=True, text=True, cwd=f.dir)
                f.said = f"exit {done.returncode}: {done.stdout}{done.stderr}"
                says(f"{shell}: exit {want} and names {words}", done.returncode == want and all(w in f.said for w in words))
        return steps
    case("no temporary file, 1 to 7 without gates", no_temp_file("1 STANDARD dev - -", run(A[0], 7), 2, "post_ciso", "adversarial_review"))
    case("no temporary file, a MINOR run", no_temp_file("1 MINOR dev - -", run(A[0], 3, tier="MINOR"), 0, "ADVISORY", "post_ciso", "spec_alignment"))
    case("no temporary file, a soc run", no_temp_file("3 STANDARD soc 2 -", run(A[0], 4, (1, 2, 3), domain="soc"), 0, "GATES SHED", "hardening"))
    case("no temporary file, past phase 6", no_temp_file("5 STANDARD dev 4 -", run(A[0], 7, (1, 2, 3, 4, 5)), 0, "OPTIONAL PHASE SKIPPED"))

    # other ways to the state file
    def named(name, make, want, *words):
        def steps(f, says):
            in_phase(f, 1)
            put(f.dir, A, run(A[0], 7))
            path = make(f)
            f.commit()
            if path is None:
                return
            done = hook(f, given=event(path))
            says(f"exit {want} {words}", done.returncode == want and all(w in f.said for w in words) and (want or not f.said[8:].strip()))
        case(name, steps)

    def other_case(f):
        path = f.dir / "Conductor-State.json"
        return path if path.exists() else None  # a disk that tells the two apart

    def link(to, at="link.json"):
        def make(f):
            (f.dir / at).parent.mkdir(exist_ok=True)
            (f.dir / at).symlink_to(to(f) if callable(to) else to)
            return f.dir / at
        return make

    def chain(f):
        link(A, "b.json")(f)
        return link("b.json")(f)

    def hard(f):
        os.link(f.dir / A, f.dir / "other.json")
        return f.dir / "other.json"

    def behind(f):
        (f.dir / A).rename(f.dir / "real.json")
        (f.dir / A).symlink_to("real.json")
        return f.dir / "real.json"

    def unrelated(name):
        def make(f):
            put(f.dir, name, run(A[0], 7))
            return f.dir / name
        return make
    named("the name in capitals", other_case, 2, "post_ciso")
    named("a link to the state", link(A), 2, "post_ciso")
    named("a full link to the state", link(lambda f: f.dir / A), 2, "post_ciso")
    named("a link in another folder", link("../" + A, "sub/link.json"), 2, "post_ciso")
    named("a link to a link", chain, 2, "post_ciso")
    named("a second name of the same file", hard, 2, "post_ciso")
    named("the file behind the link", behind, 2, "post_ciso")
    named("a file with a similar name", unrelated("my-" + A), 0)
    named("the name in capitals in a folder without a state", lambda f: ((f.dir / "sub").mkdir(), put(f.dir / "sub", "Other-State.json", run(A[0], 7)),
                                                                        f.dir / "sub/Other-State.json")[2], 0)
    named("a link to another file", lambda f: (unrelated("data.json")(f), link("data.json")(f))[1], 0)
    named("a link to itself", link("link.json"), 0)

    def readlink_fails(f, says):
        in_phase(f, 1)
        put(f.dir, A, run(A[0], 7))
        path = link("../" + A, "sub/link.json")(f)
        says("the hook says so", hook(f, shim(f, "readlink", "exit 1"), event(path)).returncode == 0 and "NOT checked" in f.said and "link" in f.said)
    case("a link that cannot be read", readlink_fails)

    # numbers that no phase has: the answer comes at once, and nothing goes on counting
    def out_of_range(number, **more):
        def steps(f, says):
            in_phase(f, 1)
            put(f.dir, A, json.dumps({**run(A[0], 1, **more), "current_phase": {"number": "@@"}}).replace('"@@"', number))
            f.commit()
            start = time.monotonic()
            child = subprocess.Popen(["bash", str(HOOK)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=f.vars, text=True,
                                     cwd=f.dir, start_new_session=True)
            try:
                out, err = child.communicate(event(f.dir / A), timeout=8)
                f.said = f"exit {child.returncode}: {out}{err}"
            except subprocess.TimeoutExpired:
                child.kill()  # as Claude Code does
                f.said = "stopped after 8 seconds"
            left = subprocess.run(["ps", "-A", "-o", "pgid=,pid=,command="], capture_output=True, text=True).stdout.splitlines()
            left = [line for line in left if line.split()[0] == str(child.pid) and "<defunct>" not in line and "(bash)" not in line]
            if left:
                os.killpg(child.pid, 9)
            took = time.monotonic() - start
            said = f.said
            says("is refused with the range", child.returncode == 2 and "from 0 to 8" in said)
            f.said = f"{said}; {took:.1f} s; {left}"
            says("nothing goes on by itself", not left)
            says("the record stays", on_record(f)[:1] == ["1"])
        return steps
    for number in ("1000000000000", '"1000000000000"', "18446744073709551617", '"18446744073709551617"', "9", "99", "1e30", "-1", '"' + "9" * 5000 + '"',
                   '"3.' + "0" * 5000 + '1"'):
        case(f"phase number {number[:24]} ({len(number)})", out_of_range(number))
    case("phase number 1000000000000 of a MINOR run", out_of_range("1000000000000", tier="MINOR"))

    def damaged_number(f, says):
        put(f.dir, ".conductor-cache/conductor_run_phase", f"18446744073709551623 STANDARD dev 6 - {token(A[0])}\n")
        says("counts as no record", not f.write(A, 7) and "judged from phase 1" in f.said)
    case("a record with a number that no phase has", damaged_number)
    for number in ("0", '"03"', "3.0", '" 3 "', "8", "7.5"):
        def allowed(f, says, number=number):
            in_phase(f, 8 if number in ("8", "7.5") else 3)
            put(f.dir, A, json.dumps({**run(A[0], 1), "current_phase": {"number": "@@"}}).replace('"@@"', number))
            f.commit()
            says("passes", hook(f).returncode == 0 and "NOT ENFORCED" not in f.said)
        case(f"phase number {number}", allowed)

    def no_schema(f, says):
        in_phase(f, 1)
        put(f.dir, A, run(A[0], 1))
        f.commit()
        says("the hook says so", hook(f, shim(f, "python3", 'case "$*" in *"import json, sys"*validate*) exit 1 ;; "-c import jsonschema") exit 0 ;; '
                                              '"- "*) exit 1 ;; esac')).returncode == 0 and "NOT CHECKED against the schema" in f.said)
    case("the schema check fails", no_schema)

    def no_field_check(f, says):
        in_phase(f, 1)
        put(f.dir, A, run(A[0], 1))
        f.commit()
        env = shim(f, "python3", 'case "$*" in *"import jsonschema"*) exit 1 ;; esac')
        shim(f, "jq", 'case "$*" in *completed_tasks*) exit 1 ;; esac')
        says("the hook says so", hook(f, env).returncode == 0 and "NOT CHECKED whether required fields" in f.said)
    case("the check of the fields fails", no_field_check)

    def no_initiator(f, says):
        put(f.dir, ".conductor-cache/conductor_run_phase", f"3 STANDARD soc 2 - {token(A[0])}\n")
        put(f.dir, A, run(A[0], 3, domain="soc"))
        f.commit()
        says("the hook says so", hook(f, shim(f, "jq", 'case "$*" in *workflow_initiator*) exit 1 ;; esac')).returncode == 0
             and "NOT CHECKED whether a dev workflow" in f.said)
    case("the initiator cannot be read", no_initiator)

    def long_number(f, says):
        unread(json.dumps(run(A[0], 7, notes="@@", n="##")).replace('"@@"', '"\\ud83d"').replace('"##"', "1" * 5000), 2, "surrogate")(f, says)
    case("half an emoji beside a very long number", long_number)

    def alert_lost(f, says):
        in_phase(f, 5)
        put(f.dir, A, run(A[0], 1, audit_sink=sink))
        f.commit()
        env = shim(f, "python3", 'case "$*" in *audit_emitter*) echo "audit_emitter: ALERT: lost" >&2; exit 0 ;; esac')
        says("it is shown", hook(f, env).returncode == 0 and "AUDIT EVENTS AT RISK: lost" in f.said)
        in_phase(f, 5)
        shim(f, "sed", "exit 1")
        says("or that there was one", hook(f, env).returncode == 0 and "AUDIT EVENTS AT RISK" in f.said)
    case("an alert whose text cannot be read", alert_lost)

    def block_waits(f, says):
        """A slow sleep makes 50 rounds longer than 5 seconds."""
        put(f.dir, ".conductor-cache/conductor_run_phase", f"3 STANDARD soc 2 - {token(A[0])}\n")
        put(f.dir, A, run(A[0], 4, domain="soc", audit_sink=sink))
        f.commit()
        env = shim(f, "python3", 'case "$*" in *gate_shed*) sleep 14 ;; esac')
        shim(f, "sleep", 'if [ "$1" = 0.1 ]; then sleep 0.4; exit 0; fi')
        start = time.monotonic()
        done, took = hook(f, env), 0
        took = time.monotonic() - start
        f.said += f" {took:.1f} s"
        says("at most five seconds, and the time of the check", done.returncode == 2 and took < 9.5)
    case("a block on a slow machine", block_waits)

    def large(f, says):
        in_phase(f, 1)
        put(f.dir, A, run(A[0], 7))
        f.commit()
        given = json.dumps({"tool_input": {"file_path": str(f.dir / A), "content": "x" * 10_000_000}})
        start = time.monotonic()
        says("is judged", hook(f, given=given).returncode == 2 and "post_ciso" in f.said)
        f.said = f"{time.monotonic() - start:.1f} s"
        says("without cat, too", hook(f, shim(f, "cat", "exit 1"), event(f.dir / A)).returncode == 2 and "post_ciso" in f.said)
    case("10 MB of input", large)


def test_token():
    """The recorder names a run as the phase hook does, and takes no cut record for a phase."""
    spec = importlib.util.spec_from_file_location("record_run", ROOT / "scripts" / "record-run.py")
    recorder = importlib.util.module_from_spec(spec)
    sys.modules["record_run"] = recorder
    spec.loader.exec_module(recorder)
    day, other = "2026-12-23T00:00:00Z", "2026-12-24T00:00:00Z"
    states = [{"workflow_id": "w"}, {"initiated_at": day}, {"session_started_at": day}, {"workflow_id": "w", "initiated_at": day},
              {"workflow_id": "w", "session_started_at": day}, {"workflow_id": "w", "session_started_at": other},
              {"workflow_id": "w", "initiated_at": day, "session_started_at": other},
              {"workflow_id": "w", "initiated_at": " ", "session_started_at": other},
              {"workflow_id": "w", "initiated_at": 5}, {"workflow_id": "", "initiated_at": day},
              {"workflow_id": "\u00e9 \n", "initiated_at": day}, {"workflow_id": "\x1c"}, {"workflow_id": "\u00a0"}, {"workflow_id": "\x0b"},
              {"workflow_id": "\udc00"}, {"workflow_id": "a\udfffb", "initiated_at": day}, {}]
    with tempfile.TemporaryDirectory() as tmp:
        f, seen = Folder(tmp), []
        for st in states:
            put(f.dir, A, {**run("x", 1), "workflow_id": None, **st})
            f.commit()
            after(f.dir, A)
            line = (f.dir / ".conductor-cache/conductor_run_phase").read_text().split()
            hook, own = (line[5] if len(line) > 5 else ""), recorder._run_token(st)
            check(f"token: {st}: both write the same", hook == own, (hook, own))
            seen.append(own)
        check("token: another session_started_at is another run", seen[4] != seen[5], seen)
        for record, status in ((f"3 STANDARD dev 2 - {seen[3]}", "older"), ("3 STANDARD dev 2 -", "judge"),
                               ("3 STANDARD de", "judge"), ("3", "judge"),
                               (f"3 JUNK dev 2 - {seen[3]}", "judge"), (f"3 STANDARD ? 2 - {seen[3]}", "judge"), ("3 JUNK ? 2 -", "judge"), (f"3 STANDARD dev 2 - {token('another')}", "judge")):
            put(f.dir, ".conductor-cache/conductor_run_phase", record + "\n")
            got = recorder.design_scope(f.dir, A, {**run("w", 3), **states[3]})[0]
            check(f"token: record {record[:20]!r}: the design gate says {status}", got == status, got)
            if len(record.split()) < 6:  # an older version's record names no run
                (f.dir / ".conductor-cache/conductor_run_phase").unlink()
                put(f.dir, ".conductor-cache/conductor_last_phase", record + "\n")
                status = "older" if record == "3 STANDARD dev 2 -" else status
                got = recorder.design_scope(f.dir, A, {**run("w", 3), **states[3]})[0]
                check(f"token: an older version's record {record!r}: the design gate says {status}", got == status, got)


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
    groups = {"test_table": test_table}  # each puts its cases into JOBS
    for test in (test_early_exits, test_words, test_before_the_write, test_left_behind, test_token, test_not_checked):
        groups[test.__name__] = lambda test=test: later(test)
    groups["test_doubt"] = test_doubt
    groups["test_every_exit"] = test_every_exit
    for side in (None, "first", "second"):
        groups[f"orders-{side}"] = lambda side=side: orders(side)
    beside = ["orders-first", "orders-second"]
    parts = {"beside": beside, "alone": [name for name in groups if name not in beside]}
    wanted = [name for arg in sys.argv[1:] for name in parts.get(arg, [arg])] or list(groups)
    if set(wanted) - set(groups):
        sys.exit(f"no such part: {sorted(set(wanted) - set(groups))}; there are {', '.join([*parts, *groups])}")
    with tempfile.TemporaryDirectory() as tmp:
        if os.environ.get("PEER_HOOK"):
            PEER = Path(os.environ["PEER_HOOK"])
        else:  # an older copy: it does not know the rule and keeps the phase record all the same
            older = Path(tmp) / "hooks" / "scripts"
            shutil.copytree(HOOK.parent, older)
            shutil.copytree(ROOT / "schemas", Path(tmp) / "schemas")
            PEER = older / HOOK.name
            text = HOOK.read_text()
            for new, old in (('_one_run "$FILE_PATH"', ":"), ('if [ -n "$CURR_PHASE" ] && [ -n "$DOUBT" ]; then', "if false; then"),
                             ("${CACHE_DIR}/conductor_run_phase", "${CACHE_DIR}/conductor_last_phase"), ("_pp _w _r 2>", "_pp _w 2>"),
                             ('RUN="$(_run_token "$STATE_FILE")"', 'RUN=""'), ('"$(_run_token "$1")"', '""')):
                if text.count(new) != 1:
                    sys.exit(f"the stand-in for an older copy cannot be made: {new!r}")
                text = text.replace(new, old)
            PEER.write_text(text)
        for name in wanted:
            groups[name]()
        with ThreadPoolExecutor(int(os.environ.get("TEST_WORKERS") or min(4, os.cpu_count() or 1))) as pool:
            for (work, args), done in [(job, pool.submit(job[0], *job[1])) for job in JOBS]:
                if done.exception():
                    check(f"{work.__name__} {args[:2]} ran to its end", False, repr(done.exception()))
    print(f"\n{base.COUNT[0] - len(base.FAILURES)}/{base.COUNT[0]} passed")
    sys.exit(1 if base.FAILURES else 0)
