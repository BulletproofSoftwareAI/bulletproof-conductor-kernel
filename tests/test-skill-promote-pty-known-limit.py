#!/usr/bin/env python3
"""test-skill-promote-pty-known-limit.py — what the skill-promotion approval
prompt does when the "terminal" on stdin is a pseudo-terminal opened by another
process of the same user.

scripts/skill-promote.sh reads APPROVE / REJECT only when stdin is a terminal
(`[[ -t 0 ]]`). That stops a process whose stdin is a pipe or a file, which is
what an agent's shell tool gives it. It does NOT tell a person at a keyboard
from a program: any process running as the same user can open a pseudo-terminal
(pty), start the script with the pty as stdin, and write APPROVE into the other
end. `-t 0` is true, the line is read, and the draft is promoted with a
`skill_promoted` audit event, exactly as if the operator had typed it.

THIS IS A KNOWN, DOCUMENTED LIMIT, NOT A REFUSAL. The cases named "KNOWN LIMIT"
assert the behaviour as it is today, so that the limit is on record with a test
and cannot change unnoticed. A terminal check cannot close it; program plan
item W4-8 replaces the prompt with a reviewed pull request. When that lands,
the KNOWN LIMIT cases are expected to fail and must be rewritten to assert the
refusal.

The script is not modified by this test and is run as shipped. HOME is a
directory under one tempfile.mkdtemp root, as are the working directory and
CONDUCTOR_STATE_PATH; nothing touches the real ~/.claude.

Exit 0 = all pass, 1 = any failure.
"""
import json
import os
import pty
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PROMOTE = ROOT / "scripts" / "skill-promote.sh"
PASS = 0
FAIL = 0
PROMPT = "Operator decision: "
TIMEOUT = 120

SKILL = """---
name: fx-skill
description: Fixture draft for the pseudo-terminal test.
---

# Fixture Skill

## 1. When To Use

Use this when the fixture needs exercising.

## 2. Context

Reads one input file.

## 3. Process

### Step 1: Read

Read the file.

## 4. Output Format

A short plain-text summary.

## 5. Guardrails

- Never write outside the working directory.

## 6. Standalone Mode

Works without any external service.
"""


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name} {detail}")


tmp = Path(tempfile.mkdtemp())


class Case:
    """A scratch HOME holding one draft, _proposed/fx-skill/SKILL.md."""

    def __init__(self, name):
        self.dir = tmp / name
        self.home = self.dir / "home"
        self.skills = self.home / ".claude" / "skills"
        self.draft = self.skills / "_proposed" / "fx-skill" / "SKILL.md"
        self.promoted = self.skills / "fx-skill" / "SKILL.md"
        self.audit = self.dir / ".conductor-cache" / "audit-events.jsonl"
        self.out = self.dir / "output.txt"
        self.draft.parent.mkdir(parents=True)
        self.draft.write_text(SKILL, encoding="utf-8")
        self.env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.home),
            "CONDUCTOR_STATE_PATH": str(self.dir / "conductor-state.json"),
        }

    def events(self):
        if not self.audit.is_file():
            return []
        return [json.loads(line)["event_type"]
                for line in self.audit.read_text(encoding="utf-8").splitlines() if line.strip()]

    def output(self):
        return self.out.read_text(encoding="utf-8", errors="replace") if self.out.is_file() else ""

    def tail(self):
        return "| " + " / ".join(self.output().splitlines()[-3:])

    def run_piped(self, answer):
        """stdin is a pipe that carries the answer: no terminal."""
        with open(self.out, "wb") as out:
            p = subprocess.run(["bash", str(PROMOTE), "fx-skill"], input=answer.encode(),
                               stdout=out, stderr=subprocess.STDOUT, cwd=self.dir,
                               env=self.env, timeout=TIMEOUT)
        return p.returncode

    def run_pty(self, answer):
        """stdin is the slave end of a pty this process opened; the answer is
        written to the master end once the prompt has been printed. Returns
        (exit code, whether the prompt was seen)."""
        master, slave = pty.openpty()
        with open(self.out, "wb") as out:
            p = subprocess.Popen(["bash", str(PROMOTE), "fx-skill"], stdin=slave,
                                 stdout=out, stderr=subprocess.STDOUT, cwd=self.dir,
                                 env=self.env)
        os.close(slave)
        deadline = time.monotonic() + TIMEOUT
        prompted = False
        try:
            while time.monotonic() < deadline and p.poll() is None:
                if PROMPT in self.output():
                    prompted = True
                    os.write(master, answer.encode())
                    break
                time.sleep(0.1)
            try:
                p.wait(timeout=max(1.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        finally:
            os.close(master)
        return p.returncode, prompted


# 1. Control: no terminal. APPROVE on a pipe is refused and nothing moves.
c = Case("pipe-approve")
rc = c.run_piped("APPROVE\n")
rec("control: APPROVE on a pipe (no terminal) is refused, exit 1",
    rc == 1 and "stdin is not a terminal" in c.output(), f"exit={rc} {c.tail()}")
rec("control: APPROVE on a pipe promotes nothing and emits no audit event",
    c.draft.is_file() and not c.promoted.exists() and c.events() == [],
    f"draft={c.draft.is_file()} promoted={c.promoted.exists()} events={c.events()}")

# 2. The known limit: the same user opens a pty and types APPROVE into it.
c = Case("pty-approve")
rc, prompted = c.run_pty("APPROVE\n")
rec("KNOWN LIMIT: the prompt is shown to a same-user pseudo-terminal (stdin counts as a terminal)",
    prompted and "stdin is not a terminal" not in c.output(), f"exit={rc} {c.tail()}")
rec("KNOWN LIMIT: APPROVE written through a same-user pseudo-terminal is accepted, exit 0",
    rc == 0 and "APPROVE was entered at a terminal" in c.output(), f"exit={rc} {c.tail()}")
rec("KNOWN LIMIT: the draft is promoted to skills/fx-skill/ without a person at a keyboard",
    c.promoted.is_file() and not c.draft.exists()
    and c.promoted.read_text(encoding="utf-8") == SKILL,
    f"promoted={c.promoted.exists()} draft={c.draft.exists()}")
rec("KNOWN LIMIT: the audit trail records skill_promoted for that approval",
    c.events() == ["skill_promoted"], f"events={c.events()}")

# 3. REJECT through a pty is accepted the same way (the reason line is read too).
c = Case("pty-reject")
rc, prompted = c.run_pty("REJECT\nwritten by a program\n")
rejected = list((c.skills / "_rejected").glob("fx-skill-*/REJECTION.txt"))
rec("KNOWN LIMIT: REJECT written through a same-user pseudo-terminal archives the draft",
    rc == 0 and prompted and len(rejected) == 1 and not c.draft.exists()
    and not c.promoted.exists() and c.events() == ["skill_promotion_rejected"],
    f"exit={rc} rejected={len(rejected)} events={c.events()} {c.tail()}")

# 4. Control: through a pty, anything but the two literal words changes nothing.
c = Case("pty-other")
rc, prompted = c.run_pty("approve\n")
rec("control: a pseudo-terminal answer that is not the literal APPROVE or REJECT leaves the draft in place",
    rc == 0 and prompted and "Operator did not approve" in c.output() and c.draft.is_file()
    and not c.promoted.exists() and c.events() == [],
    f"exit={rc} events={c.events()} {c.tail()}")

for f in sorted(tmp.rglob("*"), reverse=True):
    f.rmdir() if f.is_dir() and not f.is_symlink() else f.unlink()
tmp.rmdir()
print(f"test-skill-promote-pty-known-limit: {PASS} passed, {FAIL} failed")
sys.exit(0 if FAIL == 0 else 1)
