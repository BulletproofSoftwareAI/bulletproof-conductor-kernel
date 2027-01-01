#!/usr/bin/env python3
"""test-review-budget.py - review rounds are capped, external validations are time-boxed.

What the 2026-12-11 PRD-to-delivery run showed: review loops had no cap, and one Gemini
validation held the run for 595 s although Gemini had answered in about 45 s. The cases below pin
the behaviour of scripts/review-budget.py:

  1. A reviewer that never approves ends after the phase's cap, with the findings recorded as
     open items and the cap hit in the audit trail; the gate never says REVISE again.
  2. A validator that hangs ends at its budget; its descendants are killed too.
  3. A validator that answers but leaves a child holding its output does not hold the caller.
  4. A security-critical blocker at the cap stops the run, with the reason.
  5. A non-critical blocker at the cap is carried forward and the phase continues.
  6. Caps come from lib/budget-defaults.yaml and the CONDUCTOR_* environment variables; an
     invalid value is an error, never a silent default.
  7. The audit emitter turns every new cap hit into a review_cap_hit / review_cap_stop event.
  8. Rule D1: at the cap ANY open CRITICAL stops the run, however the finding spells or marks
     it, and also when an earlier round reported it and the cap round left it out unresolved.
  9. A corrupt or unwritable state file is exit 2 (never a traceback, never a reset round
     count); a STOP that cannot be written is still a STOP.
 10. A validator's descendants that left its process group are removed after it exits.
 11. Exit 124 from the runner means a budget hit only; a validator's own 124 becomes 125.
 13. The finding identity field is id_digest, which gitleaks' default rules do not report as a
     secret (0.2.14 wrote id_key: 87 generic-api-key findings refused a release candidate); a
     0.2.14 state holding id_key still loads, resolves and carries by it, and is rewritten.
 14. An unattended run gets one repair round per gate before Phase 3; what is still open then
     blocks the release, not the run, until a closing review of the same gate resolves it.

Every case works on a temp copy of a state file; nothing outside temp dirs is written.
Usage: python3 tests/test-review-budget.py      Exit 0 = all pass.
"""

import contextlib
import fcntl
import hashlib
import importlib.util
import io
import json
import os
import random
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "scripts", "review-budget.py")
DEFAULTS = os.path.join(ROOT, "lib", "budget-defaults.yaml")
EMITTER = os.path.join(ROOT, "hooks", "scripts", "lib", "audit_emitter.py")
PASS = FAIL = 0
TMP = []


def ok(msg):
    global PASS
    PASS += 1
    print(f"ok   {msg}")


def bad(msg, detail=""):
    global FAIL
    FAIL += 1
    print(f"FAIL {msg}")
    if detail:
        print(f"     {detail}")


def check(cond, msg, detail=""):
    (ok if cond else bad)(msg, *([detail] if not cond else []))


def clean_env(**extra):
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("CONDUCTOR_REVIEW_MAX_ROUNDS")
           and k != "CONDUCTOR_VALIDATION_BUDGET_SECONDS"}
    # These cases pin the round mechanics with every severity re-dispatched, the behaviour before
    # the review backlog (P2); tests/test-review-backlog.py covers the backlog default.
    env["CONDUCTOR_REVIEW_BACKLOG_SEVERITIES"] = "none"
    # The emitter must never read the operator's real audit config.
    env["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = os.path.join(tempfile.gettempdir(), "no-such-audit-config.json")
    env.update(extra)
    return env


def project(tier="STANDARD"):
    d = tempfile.mkdtemp(prefix="review-budget-test.")
    TMP.append(d)
    state = os.path.join(d, "conductor-state.json")
    with open(state, "w") as f:
        json.dump({"project_name": "t", "tier": tier,
                   "current_phase": {"number": 2, "name": "Architecture"}}, f, indent=2)
    return d, state


def findings_file(d, findings, name="f.json"):
    p = os.path.join(d, name)
    with open(p, "w") as f:
        json.dump(findings, f)
    return p


def rb(args, env=None, timeout=60):
    r = subprocess.run([sys.executable, SCRIPT] + args, stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, env=env or clean_env(), timeout=timeout)
    return r.returncode, r.stdout.decode(), r.stderr.decode()


def state_of(path):
    with open(path) as f:
        return json.load(f)


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie still answers kill(0); ps tells us whether it is really running.
    r = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE)
    return bool(r.stdout.strip()) and not r.stdout.decode().strip().startswith("Z")


# 1. A reviewer that never approves ------------------------------------------------------
d, state = project()
ff = findings_file(d, [{"id": "MEDIUM-1", "severity": "MEDIUM", "category": "design",
                        "title": "spec omits the error table"}])
decisions = []
for _ in range(10):  # far more than any cap: the loop must end by itself
    rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "post_architect",
                       "--reviewer", "conductor-kernel:critic", "--findings", ff])
    decisions.append((rc, out.splitlines()[0] if out else err.strip()))
    if rc != 10:
        break
check([x[1] for x in decisions] == ["REVIEW-BUDGET: REVISE", "REVIEW-BUDGET: CARRY_FORWARD"],
      "never-approving reviewer: REVISE once, then CARRY_FORWARD at the phase-2 cap of 2",
      repr(decisions))
check(decisions[-1][0] == 11, "carry-forward exits 11", repr(decisions))
s = state_of(state)["review_budget"]
gate = s["gates"]["2:post_architect"]
check(gate["rounds_used"] == 2 and gate["status"] == "carried_forward" and gate["max_rounds"] == 2,
      "gate records 2 of 2 rounds used, carried_forward", json.dumps(gate))
check([i["id"] for i in s["open_items"]] == ["MEDIUM-1"] and s["open_items"][0]["status"] == "open",
      "the unresolved finding is an open item", json.dumps(s["open_items"]))
check(len(s["cap_hits"]) == 1 and s["cap_hits"][0]["kind"] == "review_rounds"
      and s["cap_hits"][0]["action"] == "carry_forward" and s["cap_hits"][0]["limit"] == 2,
      "the cap hit is in the audit trail (review_budget.cap_hits)", json.dumps(s["cap_hits"]))
rc, out, _ = rb(["round", "--state", state, "--phase", "2", "--gate", "post_architect",
                 "--reviewer", "conductor-kernel:critic", "--findings", ff])
check(rc == 11 and out.startswith("REVIEW-BUDGET: CARRY_FORWARD") and "already reached its cap" in out,
      "a capped gate never returns REVISE again", f"rc={rc} out={out}")
s = state_of(state)["review_budget"]
check(s["gates"]["2:post_architect"]["rounds_used"] == 2
      and s["gates"]["2:post_architect"]["over_cap_attempts"] == 1 and len(s["cap_hits"]) == 1,
      "an over-cap attempt is counted, not run as a round", json.dumps(s["gates"]))
rc, out, _ = rb(["report", "--state", state])
check(rc == 0 and "| MEDIUM-1 | MEDIUM | design | 2 | post_architect | open |" in out,
      "report lists the open item for the final report", out)

# 1a. A later review that reaches a carried-forward gate is still read. A new security-critical
#     finding there stops the run; it is never dropped.
ff_low = findings_file(d, [{"id": "LOW-2", "severity": "LOW", "title": "naming"}], "low.json")
rc, out, _ = rb(["round", "--state", state, "--phase", "2", "--gate", "post_architect",
                 "--reviewer", "conductor-kernel:critic", "--findings", ff_low])
s = state_of(state)["review_budget"]
check(rc == 11 and [i["id"] for i in s["open_items"]] == ["MEDIUM-1", "LOW-2"] and len(s["cap_hits"]) == 2
      and s["stopped"] is None,
      "a new finding after the cap is carried forward as an open item, with a cap hit",
      f"rc={rc} {json.dumps(s['open_items'])}")
ff_crit = findings_file(d, [{"id": "CRIT-SQLI", "severity": "CRITICAL", "category": "injection",
                             "title": "SQL built from request input"}], "crit.json")
rc, out, _ = rb(["round", "--state", state, "--phase", "2", "--gate", "post_architect",
                 "--reviewer", "conductor-kernel:ciso", "--findings", ff_crit])
s = state_of(state)["review_budget"]
check(rc == 20 and out.startswith("REVIEW-BUDGET: STOP") and s["stopped"]
      and s["stopped"]["finding_ids"] == ["CRIT-SQLI"]
      and any(i["id"] == "CRIT-SQLI" and i["status"] == "blocks_run" for i in s["open_items"])
      and s["cap_hits"][-1]["action"] == "stop",
      "a security-critical finding after the cap stops the run and is recorded",
      f"rc={rc} out={out} {json.dumps(s['stopped'])}")

# 1a'. Reviewer ids repeat ("HIGH-1"). A new security-critical finding that reuses the id of an
#      open item at a carried-forward gate is still a new finding and stops the run.
d, state = project()
one = clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS="1")
ff_perf = findings_file(d, [{"id": "HIGH-1", "severity": "HIGH", "category": "performance",
                             "title": "N+1 query"}], "perf.json")
rc, _, _ = rb(["round", "--state", state, "--phase", "3", "--gate", "post_implementation",
               "--reviewer", "conductor-kernel:critic", "--findings", ff_perf], env=one)
ff_same_id = findings_file(d, [{"id": "HIGH-1", "severity": "CRITICAL", "category": "injection",
                                "security": True, "title": "SQL built from request input"}], "sqli.json")
rc2, out2, _ = rb(["round", "--state", state, "--phase", "3", "--gate", "post_implementation",
                   "--reviewer", "conductor-kernel:ciso", "--findings", ff_same_id], env=one)
s = state_of(state)["review_budget"]
check(rc == 11 and rc2 == 20 and s["stopped"] and s["stopped"]["finding_ids"] == ["HIGH-1"]
      and [(i["id"], i["severity"]) for i in s["open_items"]] == [("HIGH-1", "HIGH"), ("HIGH-1", "CRITICAL")],
      "a critical finding reusing an open item's id after the cap stops the run and is recorded",
      f"rc={rc} rc2={rc2} out={out2} {json.dumps(s['open_items'])}")
rc3, out3, _ = rb(["round", "--state", state, "--phase", "3", "--gate", "other",
                   "--reviewer", "conductor-kernel:critic", "--findings", ff_perf], env=one)
check(rc3 == 20, "after a stop every gate answers STOP", f"rc={rc3} {out3}")

# 1b. Approval passes; the implementation phase allows three rounds.
d, state = project()
empty = findings_file(d, [], "empty.json")
rc, out, _ = rb(["round", "--state", state, "--phase", "2", "--gate", "post_qa",
                 "--reviewer", "conductor-kernel:critic", "--findings", empty])
check(rc == 0 and out.startswith("REVIEW-BUDGET: PASS"), "no blocking finding -> PASS (exit 0)", out)
ff = findings_file(d, {"findings": [{"id": "B1", "severity": "LOW", "title": "naming"}]})
codes = []
for _ in range(10):
    rc, out, _ = rb(["round", "--state", state, "--phase", "3", "--gate", "post_implementation",
                     "--reviewer", "conductor-kernel:critic", "--findings", ff])
    codes.append(rc)
    if rc != 10:
        break
check(codes == [10, 10, 11], "phase 3 default cap is 3 rounds", repr(codes))

# 1c. A gate entry written without a history list (an older or hand-edited state) still works.
d, state = project()
st = state_of(state)
st["review_budget"] = {"gates": {"2:g": {"phase": "2", "gate": "g", "rounds_used": 0, "status": "open"}},
                       "open_items": [], "cap_hits": [], "stopped": None}
with open(state, "w") as f:
    json.dump(st, f)
ff = findings_file(d, [{"id": "F-1", "severity": "MEDIUM", "title": "x"}])
rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g",
                   "--reviewer", "conductor-kernel:critic", "--findings", ff])
g = state_of(state)["review_budget"]["gates"]["2:g"]
check(rc == 10 and len(g.get("history", [])) == 1,
      "a gate without a history list is recorded, not a crash", f"rc={rc} err={err}")

# 2. A validator that hangs ends at its budget ---------------------------------------------
d, state = project()
pidfile = os.path.join(d, "grandchild.pid")
hang = os.path.join(d, "hang.sh")
with open(hang, "w") as f:
    f.write("#!/bin/sh\nsleep 300 &\necho $! > \"$1\"\necho 'partial'\nsleep 300\n")
os.chmod(hang, 0o700)
t0 = time.monotonic()
rc, out, err = rb(["run", "--state", state, "--phase", "2", "--gate", "post_architect",
                   "--label", "gemini-validator", "--budget", "2", "--", hang, pidfile], timeout=60)
elapsed = time.monotonic() - t0
check(rc == 124, "hung validator exits 124", f"rc={rc} out={out} err={err}")
check(elapsed < 2 + 3 + 3, f"hung validator ends at its 2 s budget (took {elapsed:.1f} s)")
check("VERDICT: ERROR" in out and "VALIDATION-STATUS: TIMEOUT" in out
      and "BUDGET: validation exceeded its wall-clock budget of 2 s" in out,
      "timeout prints a VERDICT: ERROR block and the budget line", out)
check("partial" in out, "the validator's own output is passed through", out)
check("REVIEW-BUDGET: CARRY_FORWARD" in out, "STANDARD tier carries a validation timeout forward", out)
time.sleep(0.5)
gc = int(open(pidfile).read().strip())
check(not alive(gc), "the hung validator's background child is killed too", f"pid {gc} still alive")
s = state_of(state)["review_budget"]
hits = [h for h in s["cap_hits"] if h["kind"] == "validation_time"]
check(len(hits) == 1 and hits[0]["limit"] == 2 and hits[0]["action"] == "carry_forward",
      "the validation timeout is a recorded cap hit", json.dumps(s["cap_hits"]))
check(any(i["category"] == "validation" and i["status"] == "open" for i in s["open_items"]),
      "the missing verdict is an open item for the final report", json.dumps(s["open_items"]))
check(s["stopped"] is None, "a STANDARD validation timeout does not stop the run")

# 2b. Budget from the environment; MAJOR tier stops on a validation timeout.
d, state = project(tier="MAJOR")
t0 = time.monotonic()
rc, out, _ = rb(["run", "--state", state, "--phase", "3", "--gate", "post_implementation",
                 "--label", "gemini-validator", "--", "sleep", "300"],
                env=clean_env(CONDUCTOR_VALIDATION_BUDGET_SECONDS="1"))
elapsed = time.monotonic() - t0
check(rc == 124 and elapsed < 1 + 3 + 3, f"CONDUCTOR_VALIDATION_BUDGET_SECONDS=1 ends the call ({elapsed:.1f} s)", out)
s = state_of(state)["review_budget"]
check("REVIEW-BUDGET: STOP" in out and s["stopped"] and "MAJOR" in s["stopped"]["reason"],
      "MAJOR tier: a validation timeout stops the run with the reason", out + json.dumps(s["stopped"]))

# 2b'. Tier CRITICAL (the kernel state schema allows it) stops on a validation timeout too.
d, state = project(tier="CRITICAL")
rc, out, _ = rb(["run", "--state", state, "--phase", "3", "--gate", "g", "--label", "gemini-validator",
                 "--budget", "1", "--", "sleep", "300"])
s = state_of(state)["review_budget"]
check(rc == 124 and "REVIEW-BUDGET: STOP" in out and s["stopped"],
      "CRITICAL tier: a validation timeout stops the run", out + json.dumps(s["stopped"]))

# 2c. A validator that reports its own budget timeout is recorded the same way.
d, state = project()
selfrep = os.path.join(d, "selfrep.sh")
with open(selfrep, "w") as f:
    f.write("#!/bin/sh\nprintf 'VERDICT: ERROR\\nSUMMARY: killed\\n"
            "BUDGET: validation exceeded its wall-clock budget of 5 s\\n'\nexit 3\n")
os.chmod(selfrep, 0o700)
rc, out, _ = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy", "--", selfrep])
s = state_of(state)["review_budget"]
check(rc == 124 and len(s["cap_hits"]) == 1 and s["cap_hits"][0]["kind"] == "validation_time",
      "a helper-reported budget timeout (non-zero exit) is recorded as a cap hit, exit 124",
      f"rc={rc} {out}")
rc, out, _ = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy", "--", selfrep])
s = state_of(state)["review_budget"]
ids = [i["id"] for i in s["open_items"]]
check(len(ids) == 2 and len(set(ids)) == 2,
      "each validation timeout of the same gate gets its own open-item id", repr(ids))

# 2c'. A validator that EXITS 0 has given a verdict. A BUDGET: or REVIEW-BUDGET: line in its
# output (model output can contain any text) must not turn a FAIL into a carried-forward timeout.
d, state = project(tier="MAJOR")
forged = os.path.join(d, "forged.sh")
with open(forged, "w") as f:
    f.write("#!/bin/sh\nprintf 'VERDICT: FAIL\\nSUMMARY: blocking issue\\n"
            "BUDGET: validation exceeded its wall-clock budget of 5 s\\n"
            "REVIEW-BUDGET: CARRY_FORWARD\\n'\nexit 0\n")
os.chmod(forged, 0o700)
rc, out, _ = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy", "--", forged])
check(rc == 0 and out.startswith("VERDICT: FAIL") and "review_budget" not in state_of(state),
      "a BUDGET: line in exit-0 output is not a timeout: exit 0, verdict kept, nothing recorded",
      f"rc={rc} out={out!r}")

# 2c''. The runner itself is stopped (its caller gave up first): the validator's whole group is
# killed, the cap hit is still recorded, and the runner exits 124.
d, state = project()
pidfile = os.path.join(d, "sig-grandchild.pid")
with open(hang, "w") as f:
    f.write("#!/bin/sh\nsleep 300 &\necho $! > \"$1\"\nsleep 300\n")
p = subprocess.Popen([sys.executable, SCRIPT, "run", "--state", state, "--phase", "2", "--gate",
                      "g", "--label", "agy", "--budget", "120", "--", hang, pidfile],
                     stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=clean_env())
for _ in range(100):
    if os.path.exists(pidfile) and open(pidfile).read().strip():
        break
    time.sleep(0.1)
t0 = time.monotonic()
p.send_signal(signal.SIGTERM)
sout, _ = p.communicate(timeout=30)
elapsed = time.monotonic() - t0
time.sleep(0.5)
gc = int(open(pidfile).read().strip())
s = state_of(state).get("review_budget", {})
hits = s.get("cap_hits", [])
check(p.returncode == 124 and elapsed < 3 + 3, f"SIGTERM to the runner ends it with 124 ({elapsed:.1f} s)",
      f"rc={p.returncode} out={sout.decode()!r}")
check(not alive(gc), "SIGTERM to the runner kills the validator's child too", f"pid {gc} still alive")
check(len(hits) == 1 and hits[0].get("interrupted_by_signal") == signal.SIGTERM
      and "stopped by signal" in hits[0]["reason"],
      "SIGTERM to the runner still records the cap hit", json.dumps(hits))

# 2c'''. The same, with the signal in the gap between the validator's start and the wait for it: the runner
# is held there (its first Popen returns only when the validator runs and the signal has been sent).
# "both": the validator is stopped too, as when a caller ends the whole process tree.
gap = """
import os, runpy, signal, subprocess, sys, time
real = subprocess.Popen
which = sys.argv.pop(1)
def held(cmd, *args, **kwargs):
    subprocess.Popen = real
    proc = real(cmd, *args, **kwargs)
    while not (os.path.exists(cmd[-1]) and open(cmd[-1]).read().strip()):
        time.sleep(0.05)
    os.kill(os.getpid(), getattr(signal, which.replace("both", "SIGTERM")))
    if which == "both":
        os.kill(proc.pid, signal.SIGTERM)
        os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
    return proc
subprocess.Popen = held
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
for which in ("SIGTERM", "SIGINT", "SIGHUP", "both"):
    d, state = project()
    pidfile = os.path.join(d, "gap-grandchild.pid")
    p = subprocess.run([sys.executable, "-c", gap, which, SCRIPT, "run", "--state", state, "--phase", "2", "--gate",
                        "g", "--label", "agy", "--budget", "120", "--", hang, pidfile],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, env=clean_env())
    time.sleep(0.5)
    gc = int(open(pidfile).read().strip())
    hits = state_of(state).get("review_budget", {}).get("cap_hits", [])
    sent = getattr(signal, which.replace("both", "SIGTERM"))
    survived = alive(gc)
    check(p.returncode == 124 and not survived and [h.get("interrupted_by_signal") for h in hits] == [sent],
          f"a signal right after the validator's start: exit 124, validator gone, cap hit recorded ({which})",
          f"rc={p.returncode} pid {gc} alive={survived} hits={json.dumps(hits)} err={p.stderr.decode()[-300:]!r}")
    if survived:
        os.killpg(os.getpgid(gc), signal.SIGKILL)

# 2c4. A signal after the validator's end, before the cap hit is written: sent when the runner takes the
# state's lock.
late = """
import fcntl, os, runpy, signal, sys
real = fcntl.flock
def held(*args):
    fcntl.flock = real
    os.kill(os.getpid(), signal.SIGTERM)
    return real(*args)
fcntl.flock = held
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
for how, cmd in (("runner_budget", ["sleep", "300"]), ("validator_report", [selfrep])):
    d, state = project()
    p = subprocess.run([sys.executable, "-c", late, SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g",
                        "--label", "agy", "--budget", "1", "--", *cmd],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, env=clean_env())
    hits = state_of(state).get("review_budget", {}).get("cap_hits", [])
    check(p.returncode == 124 and [h.get("detected_by") for h in hits] == [how],
          f"SIGTERM before the cap hit is written does not lose it ({how})",
          f"rc={p.returncode} hits={json.dumps(hits)} err={p.stderr.decode()[-300:]!r}")

# 2c5. The caller is gone and nobody reads the output: the cap hit is recorded all the same.
d, state = project()
nobody, closed = os.pipe()
os.close(nobody)
subprocess.run([sys.executable, SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy",
                "--budget", "1", "--", "sh", "-c", "echo x >&2; sleep 300"],
               stdout=closed, stderr=closed, timeout=30, env=clean_env())
os.close(closed)
hits = state_of(state).get("review_budget", {}).get("cap_hits", [])
check(len(hits) == 1, "output that nobody reads does not lose the cap hit", json.dumps(hits))

# 2c5a. The exit code says what happened, whichever output the caller has closed, and the other one is still written.
for gone in (("stdout",), ("stderr",), ("stdout", "stderr")):
    d, state = project()
    nobody, closed = os.pipe()
    os.close(nobody)
    p = subprocess.run([sys.executable, SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy",
                        "--budget", "1", "--", "sh", "-c", "echo x; echo y >&2; sleep 300"], timeout=30, env=clean_env(),
                       **{name: closed if name in gone else subprocess.PIPE for name in ("stdout", "stderr")})
    os.close(closed)
    check(p.returncode == 124 and (p.stdout is None or b"REVIEW-BUDGET: CARRY_FORWARD" in p.stdout)
          and (p.stderr is None or b"y\n" in p.stderr and b"Traceback" not in p.stderr),
          f"a closed {' and '.join(gone)} does not replace the exit code of a budget hit", f"rc={p.returncode} out={p.stdout!r} err={p.stderr!r}")
for gone in (">&-", "2>&-", ">&- 2>&-"):  # started without the stream: Python has None for it
    d, state = project()
    p = subprocess.run(["sh", "-c", f'"$@" {gone}', "sh", sys.executable, SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g",
                        "--label", "agy", "--budget", "1", "--", "sh", "-c", "echo x; echo y >&2; sleep 300"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30, env=clean_env())
    hits = state_of(state).get("review_budget", {}).get("cap_hits", [])
    check(p.returncode == 124 and len(hits) == 1 and (gone[0] == ">" or b"REVIEW-BUDGET: CARRY_FORWARD" in p.stdout)
          and ("2>" in gone or b"y\n" in p.stderr and b"Traceback" not in p.stderr),
          f"nor does a runner started with {gone}", f"rc={p.returncode} hits={len(hits)} out={p.stdout!r} err={p.stderr!r}")

# 2c5b. The caller keeps the output open but stops reading it: the cap hit is recorded, and a stop signal ends the runner.
d, state = project()
p = subprocess.Popen([sys.executable, SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy",
                      "--budget", "1", "--", "sh", "-c", "head -c 1000000 /dev/zero; sleep 300"], stdout=subprocess.PIPE, env=clean_env())
for _ in range(100):
    hits = state_of(state).get("review_budget", {}).get("cap_hits", [])
    if hits:
        break
    time.sleep(0.1)
time.sleep(0.5)
p.send_signal(signal.SIGTERM)
try:
    rc = p.wait(timeout=90)  # the audit step may still run (60 s at most), then the reader has 10 s
except subprocess.TimeoutExpired:
    p.kill()
    rc = "still running"
p.stdout.close()
check(len(hits) == 1 and rc in (-signal.SIGTERM, -signal.SIGALRM), "a reader that has stopped does not hold up the cap hit", f"rc={rc} hits={json.dumps(hits)}")

def wait_for(path, seconds=60):
    end = time.monotonic() + seconds
    while not os.path.exists(path) and time.monotonic() < end:
        time.sleep(0.05)
    return os.path.exists(path)


# 2c5c. A stop signal that the runner only noted (while the validator ran, or just before its handlers go) still ends it
# when the reader has stopped, and a caller that reads gets the whole result.
noted = """
import os, runpy, signal, sys
done = []
def send_before(name, args):
    real = getattr(signal, name)
    def held(*given):
        if given[:len(args)] == args and not done:
            done.append(1)
            os.kill(os.getpid(), signal.SIGTERM)
        return real(*given)
    setattr(signal, name, held)
if sys.argv[1] == "noted":
    send_before("pthread_sigmask", (signal.SIG_BLOCK,))
send_before("signal", (signal.SIGTERM, signal.SIG_DFL))
sys.argv = sys.argv[2:]
runpy.run_path(sys.argv[0], run_name="__main__")
"""
for when, before, tail in (("while the validator runs", [], "sleep 300"), ("before its handlers go", ["-c", noted, "noted"], "sleep 300"),
                           ("after an answer", ["-c", noted, "noted"], "exit 0")):
    for reads in (False, True):
        d, state = project()
        p = subprocess.Popen([sys.executable, *before, SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g", "--label",
                              "agy", "--budget", "3", "--", "sh", "-c", f"head -c 1000000 /dev/zero; : > '{d}/runs'; {tail}"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=clean_env())
        if not before:
            wait_for(os.path.join(d, "runs"))
            p.send_signal(signal.SIGTERM)
        try:
            out = p.communicate(timeout=60)[0] if reads else b""
            rc = p.wait(timeout=60)
        except subprocess.TimeoutExpired:
            p.kill()
            rc = p.wait() and "still running"
        p.stdout.close()
        hits = state_of(state).get("review_budget", {}).get("cap_hits", [])
        hit = tail != "exit 0"
        check(len(hits) == hit and (rc == (124 if hit else 0) and len(out) >= 1000000 if reads else rc == -signal.SIGALRM),
              f"a stop signal noted {when}: {'a reader gets the result' if reads else 'a stopped reader does not hold the runner'}",
              f"rc={rc} hits={len(hits)} out={len(out)}")

# 2c5d. Without any signal: a reader that has stopped holds the runner for a limited time only, and never the state's lock.
patched = """
import importlib.util, json, sys
spec = importlib.util.spec_from_file_location("review_budget", sys.argv[1])
m = importlib.util.module_from_spec(spec)
spec.loader.exec_module(m)
m.EMITTER = sys.argv[2]
if hasattr(m, "READ_SECONDS"):
    m.READ_SECONDS.update(json.loads(sys.argv[3]))
sys.argv = sys.argv[1:2] + sys.argv[4:]
sys.exit(m.main())
"""
d, state = project()
loud = os.path.join(d, "emitter.py")
with open(loud, "w") as f:
    f.write("import sys\nsys.stderr.write('note ' * 200000)\n")
p = subprocess.Popen([sys.executable, "-c", patched, SCRIPT, loud, '{"hit": 6}', "run", "--state", state, "--phase", "2", "--gate", "g",
                      "--label", "agy", "--budget", "1", "--", "sleep", "300"],
                     stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, env=clean_env())
p.stderr.read(1)  # the audit emitter's notes have begun, and nobody reads on
locks = [os.path.join(top, n) for top, _, names in os.walk(d) for n in names if n == "review-budget.lock"]
free = bool(locks)
for name in locks:
    with open(name) as f:
        try:
            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            free = False
running = p.poll() is None
try:
    rc = p.wait(timeout=60)
except subprocess.TimeoutExpired:
    p.kill()
    rc = p.wait() and "still running"
p.stderr.close()
hits = state_of(state).get("review_budget", {}).get("cap_hits", [])
check(running and free and rc == -signal.SIGALRM and len(hits) == 1,
      "a reader that has stopped holds the runner for a limited time, and not the state's lock",
      f"running={running} locks={locks} free={free} rc={rc} hits={len(hits)}")

# 2c5g. A signal that falls while the handlers go is not dropped: it ends the runner at once.
for tail, hits_due in (("sleep 300", 1), ("exit 0", 0)):
    d, state = project()
    p = subprocess.Popen([sys.executable, "-c", noted, "going", SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g",
                          "--label", "agy", "--budget", "2", "--", "sh", "-c", f"head -c 1000000 /dev/zero; {tail}"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=clean_env())
    try:
        rc = p.wait(timeout=60)
    except subprocess.TimeoutExpired:
        p.kill()
        rc = p.wait() and "still running"
    p.stdout.close()
    hits = state_of(state).get("review_budget", {}).get("cap_hits", [])
    check(rc == -signal.SIGTERM and len(hits) == hits_due, f"a stop signal while the handlers go ends the runner ({tail})",
          f"rc={rc} hits={len(hits)}")

# 2c5h. An alarm that the caller has set holds after an answer too.
alarmed = "import os, signal, sys; signal.alarm(6); os.execv(sys.executable, [sys.executable] + sys.argv[1:])"
d, state = project()
p = subprocess.Popen([sys.executable, "-c", alarmed, SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g", "--label",
                      "agy", "--", "sh", "-c", "head -c 1000000 /dev/zero"], stdout=subprocess.PIPE, env=clean_env())
try:
    rc = p.wait(timeout=60)
except subprocess.TimeoutExpired:
    p.kill()
    rc = p.wait() and "still running"
p.stdout.close()
check(rc == -signal.SIGALRM, "the caller's own alarm still ends the runner", f"rc={rc}")

# 2c5i. A stop signal that the caller has blocked stays blocked: only the caller's alarm ends the runner here.
blocking = "import signal; signal.pthread_sigmask(signal.SIG_BLOCK, [signal.SIGTERM]); " + alarmed
d, state = project()
p = subprocess.Popen([sys.executable, "-c", blocking, SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g", "--label",
                      "agy", "--", "sh", "-c", "head -c 1000000 /dev/zero"], stdout=subprocess.PIPE, env=clean_env())
p.stdout.read(1)  # the handlers have been given back, and nobody reads on
p.send_signal(signal.SIGTERM)
try:
    rc = p.wait(timeout=60)
except subprocess.TimeoutExpired:
    p.kill()
    rc = p.wait() and "still running"
p.stdout.close()
check(rc == -signal.SIGALRM, "a stop signal the caller has blocked stays blocked", f"rc={rc}")

# 2c5e. A stop signal while the audit step runs: the state stays locked until that step has ended, and a caller that reads
# gets the whole result, however long the step took.
for when in ("while the validator runs", "during the audit step"):
    d, state = project()
    slow = os.path.join(d, "emitter.py")
    with open(slow, "w") as f:
        f.write(f"import time\nopen({d + '/audits'!r}, 'w').close()\ntime.sleep(9)\nopen({d + '/audited'!r}, 'w').close()\n")
    p = subprocess.Popen([sys.executable, "-c", patched, SCRIPT, slow, '{"stopped": 6, "hit": 6}', "run", "--state", state,
                          "--phase", "2", "--gate", "g", "--label", "agy", "--budget", "3", "--", "sh", "-c",
                          f"echo partial; : > '{d}/runs'; sleep 300"],
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=clean_env())
    wait_for(os.path.join(d, "runs" if when.startswith("while") else "audits"))
    p.send_signal(signal.SIGTERM)
    wait_for(os.path.join(d, "audits"))
    with open(os.path.join(d, ".conductor-cache", "review-budget.lock")) as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        ended = os.path.exists(os.path.join(d, "audited"))
    out = p.communicate(timeout=60)[0].decode()
    check(ended and p.returncode == 124 and "partial" in out and "REVIEW-BUDGET: CARRY_FORWARD" in out,
          f"a stop signal {when}: the audit step ends under the lock and the caller gets the result",
          f"ended={ended} rc={p.returncode} out={out[-200:]!r}")

# 2c5f. A caller that reads slowly but steadily gets everything: the limit is for a pause, not for the whole output.
d, state = project()
quiet = os.path.join(d, "emitter.py")
open(quiet, "w").close()
p = subprocess.Popen([sys.executable, "-c", patched, SCRIPT, quiet, '{"stopped": 6, "hit": 6}', "run", "--state", state,
                      "--phase", "2", "--gate", "g", "--label", "agy", "--budget", "1", "--", "sh", "-c",
                      "head -c 600000 /dev/zero; sleep 300"],
                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=clean_env())
out = b""
while True:
    piece = os.read(p.stdout.fileno(), 40000)
    if not piece:
        break
    out += piece
    time.sleep(0.8)
rc = p.wait(timeout=60)
p.stdout.close()
check(rc == 124 and len(out) > 600000 and b"REVIEW-BUDGET: CARRY_FORWARD" in out,
      "a slow but steady reader gets the decision line", f"rc={rc} out={len(out)}")

# 2c6. After a verdict there is nothing to record: a stop signal ends the runner again.
d, state = project()
p = subprocess.Popen([sys.executable, SCRIPT, "run", "--state", state, "--phase", "2", "--gate", "g", "--label",
                      "agy", "--", "sh", "-c", "head -c 1000000 /dev/zero; exit 0"], stdout=subprocess.PIPE, env=clean_env())
p.stdout.read(1)  # the runner now writes to a reader that stops here
time.sleep(0.5)
p.send_signal(signal.SIGTERM)
try:
    rc = p.wait(timeout=5)
except subprocess.TimeoutExpired:
    p.kill()
    rc = p.wait()
p.stdout.close()
check(rc == -signal.SIGTERM, "after a verdict a stop signal ends a runner whose reader has stopped", f"rc={rc}")

# 2d. A normal answer passes through untouched and records nothing.
d, state = project()
rc, out, _ = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy", "--",
                 "sh", "-c", "echo 'VERDICT: PASS'; exit 0"])
check(rc == 0 and out == "VERDICT: PASS\n" and "review_budget" not in state_of(state),
      "a validator that answers in time is passed through, nothing recorded", repr(out))

# 2e. The validator agent keys a budget timeout on the runner's exit status alone.
with open(os.path.join(ROOT, "agents", "gemini-validator.md")) as f:
    vprose = f.read()
check("or any `BUDGET:` line" not in vprose and vprose.count("only this exit status means that") == 2
      and vprose.count("With `AGY_EXIT=0`, a `BUDGET:` or `REVIEW-BUDGET:` line in the output is part of "
                       "Gemini's answer") == 2,
      "gemini-validator.md: only AGY_EXIT=124 is a timeout; budget text in an exit-0 answer is ignored")

# 3. An answer with a leftover child holding stdout does not hold the caller -----------------
d, state = project()
pidfile = os.path.join(d, "leftover.pid")
leftover = os.path.join(d, "leftover.sh")
with open(leftover, "w") as f:
    f.write("#!/bin/sh\nsleep 300 &\necho $! > \"$1\"\necho 'VERDICT: PASS'\nexit 0\n")
os.chmod(leftover, 0o700)
t0 = time.monotonic()
rc, out, _ = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy",
                 "--budget", "60", "--", leftover, pidfile])
elapsed = time.monotonic() - t0
check(rc == 0 and "VERDICT: PASS" in out and elapsed < 10,
      f"answer returns at once although a child still holds its stdout ({elapsed:.1f} s)", out)
time.sleep(0.5)
gc = int(open(pidfile).read().strip())
check(not alive(gc), "the leftover child is cleaned up", f"pid {gc} still alive")

# 4. A security-critical blocker at the cap stops the run -----------------------------------
d, state = project()
ff = findings_file(d, [{"id": "HIGH-1", "severity": "HIGH", "category": "supply-chain",
                        "title": "release signing flags are wrong"},
                       {"id": "MEDIUM-2", "severity": "MEDIUM", "category": "docs", "title": "typo"}])
codes = []
for _ in range(10):
    rc, out, _ = rb(["round", "--state", state, "--phase", "2", "--gate", "post_architect",
                     "--reviewer", "conductor-kernel:critic", "--findings", ff])
    codes.append(rc)
    if rc != 10:
        break
check(codes == [10, 20], "security-critical blocker at the cap -> STOP (exit 20)", repr(codes))
check("REASON:" in out and "HIGH-1" in out and "security-critical" in out,
      "STOP names the finding and why", out)
s = state_of(state)["review_budget"]
check(s["stopped"] and s["stopped"]["finding_ids"] == ["HIGH-1"] and s["stopped"]["gate"] == "post_architect",
      "review_budget.stopped records the reason and the finding", json.dumps(s["stopped"]))
check({i["id"]: i["status"] for i in s["open_items"]} == {"HIGH-1": "blocks_run", "MEDIUM-2": "open"},
      "both blockers are recorded; only the critical one blocks the run", json.dumps(s["open_items"]))
check(s["cap_hits"][-1]["action"] == "stop", "the stop is in the audit trail", json.dumps(s["cap_hits"]))
other = findings_file(d, [], "none.json")
rc, out, _ = rb(["round", "--state", state, "--phase", "3", "--gate", "post_ciso_code",
                 "--reviewer", "conductor-kernel:ciso", "--findings", other])
check(rc == 20 and "was stopped" in out, "after a stop, every later round answers STOP", out)

# 4b. Security criticality: by source, by flag, by unknown severity.
for desc, finding, reviewer, want in [
        ("a HIGH finding from the CISO", {"id": "C1", "severity": "HIGH", "title": "x"}, "conductor-kernel:ciso", 20),
        ("security: true at CRITICAL", {"id": "C2", "severity": "CRITICAL", "security": True}, "conductor-kernel:critic", 20),
        ("a missing severity on a security finding counts as CRITICAL", {"id": "C3", "category": "authz"}, "conductor-kernel:critic", 20),
        ("a MEDIUM security finding is not critical", {"id": "C4", "severity": "MEDIUM", "category": "security"}, "conductor-kernel:critic", 11),
        ("a HIGH non-security finding is not critical", {"id": "C5", "severity": "HIGH", "category": "performance"}, "conductor-kernel:critic", 11),
        ("a CRITICAL non-security finding stops the run (D1)", {"id": "C6", "severity": "CRITICAL", "category": "correctness"}, "conductor-kernel:critic", 20),
        ("a CRITICAL finding with no category stops the run", {"id": "C7", "severity": "CRITICAL", "title": "data loss"}, "conductor-kernel:critic", 20)]:
    d, state = project()
    ff = findings_file(d, [finding])
    env = clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS="1")
    rc, out, _ = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", reviewer,
                     "--findings", ff], env=env)
    check(rc == want, f"{desc} -> exit {want}", f"rc={rc} out={out}")

# 5. A non-critical blocker at the cap is carried forward and the phase continues -------------
d, state = project()
ff = findings_file(d, [{"id": "MEDIUM-3", "severity": "MEDIUM", "category": "security", "title": "x"}])
env = clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS="1")
rc, out, _ = rb(["round", "--state", state, "--phase", "2", "--gate", "post_architect",
                 "--reviewer", "conductor-kernel:critic", "--findings", ff], env=env)
s = state_of(state)["review_budget"]
check(rc == 11 and s["stopped"] is None and s["open_items"][0]["id"] == "MEDIUM-3",
      "non-critical blocker at the cap -> CARRY_FORWARD, run not stopped", out)
rc, out, _ = rb(["round", "--state", state, "--phase", "2", "--gate", "post_qa",
                 "--reviewer", "conductor-kernel:critic", "--findings", findings_file(d, [], "e.json")], env=env)
check(rc == 0, "the next gate in the phase still runs", out)

# 6. Configuration --------------------------------------------------------------------------
spec = importlib.util.spec_from_file_location("review_budget", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
with open(DEFAULTS) as f:
    shipped = mod.parse_simple_yaml(f.read())["review_budget"]
check(shipped == mod.BUILTIN, "built-in fallback equals the shipped lib/budget-defaults.yaml",
      f"{shipped} != {mod.BUILTIN}")
rc, out, _ = rb(["config", "--json"])
cfg = json.loads(out)["config"]
check(cfg["max_review_rounds"] == 2 and cfg["validation_budget_seconds"] == 300
      and cfg["max_review_rounds_by_phase"].get("3") == 3,
      "defaults: 2 rounds, 3 in phase 3, 300 s per validation", out)
rc, out, _ = rb(["config", "--json"], env=clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS="4",
                                                    CONDUCTOR_REVIEW_MAX_ROUNDS_P2_5="6",
                                                    CONDUCTOR_VALIDATION_BUDGET_SECONDS="90"))
j = json.loads(out)
check(j["config"]["max_review_rounds"] == 4 and j["config"]["max_review_rounds_by_phase"] == {"2.5": 6}
      and j["config"]["validation_budget_seconds"] == 90
      and j["sources"]["validation_budget_seconds"] == "env CONDUCTOR_VALIDATION_BUDGET_SECONDS",
      "env overrides: global rounds, per-phase rounds (P2_5 -> 2.5), budget", out)
d, state = project()
ff = findings_file(d, [{"id": "X", "severity": "LOW"}])
codes = []
for _ in range(10):
    rc, out, _ = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                     "--findings", ff], env=clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS_P2="4"))
    codes.append(rc)
    if rc != 10:
        break
check(codes == [10, 10, 10, 11], "CONDUCTOR_REVIEW_MAX_ROUNDS_P2=4 gives phase 2 four rounds", repr(codes))
for var, val in [("CONDUCTOR_REVIEW_MAX_ROUNDS", "0"), ("CONDUCTOR_REVIEW_MAX_ROUNDS", "two"),
                 ("CONDUCTOR_VALIDATION_BUDGET_SECONDS", "99999"), ("CONDUCTOR_REVIEW_MAX_ROUNDS_P3", "-1")]:
    rc, out, err = rb(["config"], env=clean_env(**{var: val}))
    check(rc == 2 and var in err, f"invalid {var}={val} is an error (exit 2), not a default", err)
for text, what in [("review_budget:\n  max_review_rounds: [1, 2\n", "unclosed list"),
                   ("review_budget:\n\tmax_review_rounds: 2\n", "tab indent"),
                   ("review_budget:\n  - 1\n", "block list")]:
    try:
        mod.parse_simple_yaml(text)
        bad(f"budget-defaults parser rejects {what}")
    except mod.UsageError:
        ok(f"budget-defaults parser rejects {what}")
_saved_defaults = mod.DEFAULTS_FILE
try:
    for listed, what in [("[]", "an empty list"), ('[" CRITICAL"]', "a padded CRITICAL"),
                         ("[HIGH]", "a list without CRITICAL"), ("[critical, high]", "lower case")]:
        with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tf:
            tf.write(f"review_budget:\n  stop_severities: {listed}\n")
        mod.DEFAULTS_FILE = tf.name
        cfg, _ = mod.load_config()
        check("CRITICAL" in cfg["stop_severities"],
              f"stop_severities set to {what} still stops on CRITICAL (rule D1 floor)",
              repr(cfg["stop_severities"]))
        os.unlink(tf.name)
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False) as tf:
        tf.write("review_budget:\n  stop_severities: [CRITICAL, SEVERE]\n")
    mod.DEFAULTS_FILE = tf.name
    try:
        mod.load_config()
        bad("an unknown severity name in stop_severities is a config error")
    except mod.UsageError:
        ok("an unknown severity name in stop_severities is a config error")
    os.unlink(tf.name)
finally:
    mod.DEFAULTS_FILE = _saved_defaults
d, state = project()
rc, _, err = rb(["round", "--state", state, "--phase", "two", "--gate", "g", "--reviewer", "r",
                 "--findings", findings_file(d, [])])
check(rc == 2 and "--phase" in err, "a bad --phase is a usage error", err)
rc, _, err = rb(["round", "--state", os.path.join(d, "missing.json"), "--phase", "2", "--gate", "g",
                 "--reviewer", "r", "--findings", findings_file(d, [])])
check(rc == 2 and "not found" in err, "a missing state file is an error, not a silent pass", err)

# 7. Audit emitter: every new cap hit becomes an event ---------------------------------------
spec = importlib.util.spec_from_file_location("audit_emitter", EMITTER)
em = importlib.util.module_from_spec(spec)
spec.loader.exec_module(em)
hit = {"at": "2026-12-11T00:00:00Z", "kind": "review_rounds", "phase": "2", "gate": "post_architect",
       "limit": 2, "used": 2, "action": "carry_forward", "finding_ids": ["M1"], "reason": "r"}
stop = dict(hit, action="stop", finding_ids=["H1"])
prior = {"project_name": "t", "review_budget": {"cap_hits": [hit]}}
current = {"project_name": "t", "review_budget": {"cap_hits": [hit, stop]}}
evs = [e for e in em.detect_events(prior, current) if e["event_type"].startswith("review_cap")]
check([e["event_type"] for e in evs] == ["review_cap_stop"] and evs[0]["payload"]["finding_ids"] == ["H1"],
      "emitter: only the NEW cap hit is an event, and a stop is review_cap_stop", json.dumps(evs))
evs = [e for e in em.detect_events({}, prior) if e["event_type"].startswith("review_cap")]
check([e["event_type"] for e in evs] == ["review_cap_hit"], "emitter: a carry-forward is review_cap_hit")
check(em.SEVERITY_BY_EVENT.get("review_cap_stop") == "error"
      and em.SEVERITY_BY_EVENT.get("review_cap_hit") == "warning",
      "emitter: cap stops are severity error, cap hits warning")

# 8. Rule D1: at the cap ANY open CRITICAL stops the run --------------------------------------
def two_rounds(round1, round2, reviewer1="conductor-kernel:critic",
               reviewer2="conductor-kernel:critic", cap="2"):
    """Round 1 then round 2 of one gate; return round 2's (rc, out, err, review_budget)."""
    d, state = project()
    env = clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS=cap)
    rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", reviewer1,
        "--findings", findings_file(d, round1, "r1.json")], env=env)
    rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", reviewer2,
                       "--findings", findings_file(d, round2, "r2.json")], env=env)
    return rc, out, err, state_of(state).get("review_budget", {}), state


# 8a. Severity spelling: whitespace, case, aliases; an unrecognised value is CRITICAL, never HIGH.
for raw in ["CRITICAL ", " CRITICAL", "CRITICAL\n", "\tcritical\n", "CRIT", "cr\u00edtical", "sev-9", 7]:
    f = [{"id": "F1", "severity": raw, "category": "correctness", "title": "x"}]
    rc, out, err, s, _ = two_rounds(f, f)
    item = (s.get("open_items") or [{}])[0]
    check(rc == 20 and out.startswith("REVIEW-BUDGET: STOP") and item.get("severity") == "CRITICAL"
          and item.get("severity_raw") == str(raw),
          f"D1: severity {raw!r} at the cap -> STOP, stored CRITICAL, raw value kept",
          f"rc={rc} out={out} item={json.dumps(item)}")
for raw, want in [("med", "MEDIUM"), (" Low\n", "LOW"), ("Informational", "INFO")]:
    f = [{"id": "F1", "severity": raw, "category": "docs"}]
    rc, out, err, s, _ = two_rounds(f, f)
    item = (s.get("open_items") or [{}])[0]
    check(rc == 11 and item.get("severity") == want and item.get("severity_raw") == raw,
          f"severity {raw!r} is {want} (alias / whitespace / case), carried forward", f"rc={rc} {json.dumps(item)}")
rc, out, err, s, state = two_rounds([{"id": "F1", "title": "no severity"}], [{"id": "F1", "title": "no severity"}])
check(rc == 20 and s["open_items"][0]["severity"] == "CRITICAL" and s["open_items"][0]["severity_raw"] is None,
      "a missing severity on a non-security finding counts as CRITICAL at the cap (fail-safe)", f"rc={rc} {out}")
f = [{"id": "F1", "severity": "CRIT", "category": "correctness"}]
rc, out, err, s, state = two_rounds(f, f)
rc, rep, _ = rb(["report", "--state", state])
check("| F1 | CRITICAL (reported as 'CRIT') | correctness |" in rep,
      "the report shows the normalised severity and the value as reported", rep)

# 8b. Every key in any case; two spellings of one key in one object refuse the file (section 12).
for f, desc in [([{"id": "F1", "Severity": "CRITICAL"}], '"Severity"'),
                ([{"id": "F1", "SEVERITY": " critical "}], '"SEVERITY"')]:
    rc, out, err, s, _ = two_rounds(f, f)
    check(rc == 20, f"D1: key {desc} at the cap -> STOP", f"rc={rc} out={out}")
f = [{"id": "F1", "severity": "LOW", "Severity": "CRITICAL"}]
rc, out, err, s, _ = two_rounds(f, f)
check(rc == 2 and out == "" and "'Severity'" in err and "Traceback" not in err,
      '"severity": LOW + "Severity": CRITICAL in one finding -> exit 2, the key named', f"rc={rc} out={out} err={err}")
for f, desc in [([{"id": "F1", "severity": "HIGH", "Security": True, "category": "logic"}], '"Security": true'),
                ([{"id": "F1", "severity": "HIGH", "Category": "security"}], '"Category": "security"')]:
    rc, out, err, s, _ = two_rounds(f, f)
    check(rc == 20, f"a single {desc} on a HIGH at the cap is security-critical -> STOP", f"rc={rc} out={out}")
rc, out, err, s, _ = two_rounds([], [{"id": "F2", "severity": "MEDIUM", "Blocking": False}])
check(rc == 0, 'a MEDIUM with "Blocking": false is not a blocker (PASS)', f"rc={rc} out={out}")

# 8c. A CRITICAL marked "blocking": false is still blocking; a MEDIUM one is still left out.
f = [{"id": "F1", "severity": "CRITICAL", "blocking": False, "title": "data loss"}]
rc, out, err, s, _ = two_rounds(f, f)
check(rc == 20 and s["open_items"][0].get("reported_non_blocking") is True,
      "D1: a CRITICAL with blocking:false at the cap -> STOP, recorded as reported non-blocking",
      f"rc={rc} out={out}")
f = [{"id": "F2", "severity": "MEDIUM", "blocking": False}]
rc, out, err, s, _ = two_rounds([], f)
check(rc == 0, "a MEDIUM with blocking:false is not a blocker (PASS)", f"rc={rc} out={out}")

# 8d. A CRITICAL from an earlier round that the cap round leaves out unresolved still stops.
crit = [{"id": "F1", "severity": "CRITICAL", "category": "correctness", "title": "data loss"}]
med = [{"id": "F2", "severity": "MEDIUM", "category": "docs"}]
rc, out, err, s, _ = two_rounds(crit, med)
check(rc == 20 and "F1" in s["stopped"]["finding_ids"] and "not marked resolved" in out,
      "D1: CRITICAL in round 1, left out of the cap round -> STOP naming it", f"rc={rc} out={out}")
rc, out, err, s, _ = two_rounds(crit, [])
check(rc == 20 and s["stopped"]["finding_ids"] == ["F1"],
      "D1: CRITICAL in round 1, empty cap round without resolving it -> STOP, not PASS", f"rc={rc} out={out}")
rc, out, err, s, _ = two_rounds(crit, {"findings": med, "resolved": ["F1"]})
g = s["gates"]["2:g"]
f1 = [e for e in g.get("findings", []) if e["id"] == "F1"]
check(rc == 11 and f1 and f1[0]["resolved"] is True and f1[0]["resolved_round"] == 2
      and f1[0]["severity"] == "CRITICAL" and s["stopped"] is None,
      "a CRITICAL listed under \"resolved\" is closed in the gate's finding history; the rest carries forward",
      f"rc={rc} out={out} {json.dumps(g)}")
rc, out, err, s, _ = two_rounds(crit, {"findings": [], "resolved": ["F1"]})
check(rc == 0, "resolved CRITICAL and nothing new -> PASS", f"rc={rc} out={out}")
rc, out, err, s, _ = two_rounds(crit, [], cap="3")
check(rc == 10 and '"resolved"' in out,
      "before the cap an unresolved earlier CRITICAL keeps the gate open (REVISE, not PASS)", f"rc={rc} out={out}")
rc, out, err, s, _ = two_rounds([{"id": "H1", "severity": "HIGH", "title": "authz bypass"}], [],
                                reviewer1="conductor-kernel:ciso")
check(rc == 20 and s["stopped"]["finding_ids"] == ["H1"],
      "a security-critical HIGH from round 1, left out of the cap round unresolved -> STOP", f"rc={rc} out={out}")
rc, out, err, s, _ = two_rounds(crit, {"findings": [], "resolved": "F1"})
check(rc == 2 and "resolved" in err, "a 'resolved' that is not a list of ids is a usage error", err)

# 9. Corrupt or unwritable state ------------------------------------------------------------
crit_file_rows = [{"id": "F1", "severity": "CRITICAL"}]
for desc, block in [("gates is a list", {"gates": []}),
                    ("review_budget is a string", "oops"),
                    ("rounds_used is not a number", {"gates": {"2:g": {"rounds_used": "x", "status": "open"}}}),
                    ("a gate entry is not an object", {"gates": {"2:g": "corrupt"}}),
                    ("an open item is not an object", {"open_items": [1]}),
                    ("stopped is a string", {"stopped": "yes"})]:
    d, state = project()
    st = state_of(state)
    st["review_budget"] = block
    with open(state, "w") as f:
        json.dump(st, f)
    with open(state, "rb") as f:
        before = f.read()
    rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                       "--findings", findings_file(d, crit_file_rows)])
    with open(state, "rb") as f:
        after = f.read()
    check(rc == 2 and "Traceback" not in err and "review_budget" in err and out == "" and before == after,
          f"corrupt state ({desc}) -> exit 2, nothing written, never reset", f"rc={rc} out={out!r} err={err}")


def read_only_dir_works(d):
    """True when chmod really makes d unwritable (not when running as root)."""
    probe = os.path.join(d, ".probe")
    try:
        open(probe, "w").close()
        os.unlink(probe)
        return False
    except OSError:
        return True


d, state = project()
os.chmod(d, 0o500)
ro = read_only_dir_works(d)
os.chmod(d, 0o700)
if not ro:
    ok("read-only state cases skipped: this user can write to a read-only directory (root)")
else:
    crit_ff = findings_file(d, crit_file_rows, "crit.json")
    os.chmod(d, 0o500)
    rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                       "--findings", crit_ff], env=clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS="1"))
    os.chmod(d, 0o700)
    check(rc == 20 and out.startswith("REVIEW-BUDGET: STOP") and "NOT recorded" in err and "Traceback" not in err,
          "read-only state dir, CRITICAL at the cap -> still STOP (exit 20), stderr says it was not recorded",
          f"rc={rc} out={out!r} err={err}")
    d, state = project()
    crit_ff = findings_file(d, crit_file_rows, "crit.json")
    med_ff = findings_file(d, [{"id": "M", "severity": "MEDIUM"}], "med.json")
    rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r", "--findings", crit_ff])
    os.chmod(d, 0o500)
    rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                       "--findings", crit_ff])
    rc2, out2, err2 = rb(["round", "--state", state, "--phase", "2", "--gate", "h", "--reviewer", "r",
                          "--findings", med_ff])
    os.chmod(d, 0o700)
    check(rc == 20 and out.startswith("REVIEW-BUDGET: STOP") and "NOT recorded" in err,
          "read-only state dir after round 1 (lock exists), CRITICAL at the cap -> STOP (exit 20)",
          f"rc={rc} out={out!r} err={err}")
    check(rc2 == 2 and out2 == "" and "NOT recorded" in err2 and "Traceback" not in err2,
          "read-only state dir, a REVISE that cannot be written -> exit 2, no decision line", f"rc={rc2} out={out2!r} err={err2}")
    # MAJOR: the STOP survives (last line). STANDARD: exit 2, ending with a VERDICT: ERROR block.
    for tier, want_rc, want, at in [("MAJOR", 124, "REVIEW-BUDGET: STOP", -1), ("STANDARD", 2, "VERDICT: ERROR", -2)]:
        d, state = project(tier=tier)
        os.chmod(d, 0o500)
        rc, out, err = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy",
                           "--budget", "1", "--", "sleep", "30"])
        os.chmod(d, 0o700)
        check(rc == want_rc and out.rstrip().splitlines()[at] == want and "NOT recorded" in err
              and "Traceback" not in err,
              f"read-only state dir, {tier} validation timeout -> exit {want_rc}, ends with {want}",
              f"rc={rc} out={out!r} err={err}")

d, state = project()
st = state_of(state)
st["review_budget"] = {"gates": []}
with open(state, "w") as f:
    json.dump(st, f)
marker = os.path.join(d, "validator-ran")
rc, out, err = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy", "--",
                   "sh", "-c", f"touch '{marker}'; echo 'VERDICT: PASS'"])
check(rc == 2 and not os.path.exists(marker) and "Traceback" not in err,
      "run with a corrupt review_budget block -> exit 2 before the validator runs", f"rc={rc} err={err}")

# 10. Descendants that left the validator's process group are removed --------------------------
escape = os.path.join(TMP[0], "escape.py")
with open(escape, "w") as f:
    f.write("import os, sys, time\n"
            "pidfile, mode = sys.argv[1], sys.argv[2]\n"
            "if os.fork() == 0:\n"
            "    os.setsid()\n"
            "    if os.fork() == 0:\n"
            "        with open(pidfile, 'w') as p:\n"
            "            p.write(str(os.getpid()))\n"
            "        os.execv(sys.executable, [sys.executable, '-c', 'import time; time.sleep(300)'])\n"
            "    os._exit(0)\n"
            "for _ in range(50):\n"
            "    if os.path.exists(pidfile) and open(pidfile).read().strip():\n"
            "        break\n"
            "    time.sleep(0.1)\n"
            "if mode == 'hang':\n"
            "    time.sleep(300)\n"
            "print('VERDICT: PASS')\n")
for mode, want_rc in [("exit", 0), ("hang", 124)]:
    d, state = project()
    pidfile = os.path.join(d, f"escaped-{mode}.pid")
    t0 = time.monotonic()
    rc, out, err = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy",
                       "--budget", "3", "--", sys.executable, escape, pidfile, mode])
    elapsed = time.monotonic() - t0
    time.sleep(0.5)
    gc = int(open(pidfile).read().strip())
    survived = alive(gc)
    if survived:
        os.kill(gc, signal.SIGKILL)
    check(rc == want_rc and elapsed < 3 + 3 + 3 and not survived,
          f"validator {mode}s: a setsid'd, orphaned descendant is killed too ({elapsed:.1f} s)",
          f"rc={rc} pid {gc} alive={survived} err={err}")

# 11. Exit 124 from the runner means a budget hit only ----------------------------------------
d, state = project(tier="MAJOR")
rc, out, err = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy", "--",
                   "sh", "-c", "echo 'VERDICT: ERROR'; echo 'REVIEW-BUDGET: STOP'; exit 124"])
check(rc == 125 and "review_budget" not in state_of(state) and "125" in err,
      "a validator that exits 124 on its own -> runner exits 125, nothing recorded", f"rc={rc} out={out!r} err={err}")
d, state = project()
rc, out, _ = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy",
                 "--budget", "1", "--", "sleep", "30"])
rc2, out2, _ = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy", "--", selfrep])
hits = state_of(state)["review_budget"]["cap_hits"]
check(rc == 124 and rc2 == 124 and [h.get("detected_by") for h in hits] == ["runner_budget", "validator_report"],
      "every budget hit records who detected it (runner_budget, validator_report)", json.dumps(hits))

# Docs say what the code does.
with open(os.path.join(ROOT, "schemas", "workflow-state.schema.json")) as f:
    schema_text = json.load(f)["properties"]["review_budget"]["description"]
check("MAJOR- or CRITICAL-tier validation timeout" in schema_text,
      "schema: a MAJOR- or CRITICAL-tier validation timeout stops the run", schema_text)
check(vprose.count("`AGY_EXIT=125`") == 2,
      "gemini-validator.md: both modes say what exit 125 (the validator's own 124) means")

# 12. Duplicate keys, tiers, off-schema state, long ids, signal exits ----------------------------
def raw_rounds(text1, text2, cap="2"):
    """Like two_rounds, with the findings files written as raw JSON text (duplicate keys)."""
    d, state = project()
    env = clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS=cap)
    paths = []
    for n, text in enumerate((text1, text2), 1):
        paths.append(os.path.join(d, f"raw{n}.json"))
        with open(paths[-1], "w") as f:
            f.write(text)
    rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "conductor-kernel:critic",
        "--findings", paths[0]], env=env)
    rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g",
                       "--reviewer", "conductor-kernel:critic", "--findings", paths[1]], env=env)
    return rc, out, err, state_of(state).get("review_budget", {})


# A key given twice in one object, at any depth, exactly or in another letter case, refuses the
# whole file: exit 2, the key named, nothing recorded, no round consumed (D2-1: merging duplicates
# let a CRITICAL hidden in a duplicate slip past).
crit_text = '[{"id": "F1", "severity": "CRITICAL"}]'
for desc, text, key in [
        ('exact "severity" (CRITICAL, then LOW)',
         '[{"id": "F1", "severity": "CRITICAL", "severity": "LOW", "title": "sqli"}]', "'severity'"),
        ('"blocking" (true, then false)', '[{"id": "F1", "severity": "HIGH", "blocking": true, "blocking": false}]',
         "'blocking'"),
        ('"security" (true, then false)', '[{"id": "F1", "severity": "HIGH", "security": true, "security": false}]',
         "'security'"),
        ('"id" with different values', '[{"id": "F1", "id": "F2", "severity": "LOW"}]', "'id'"),
        ('"resolved" (top level)', '{"findings": [], "resolved": [], "resolved": ["F1"]}', "'resolved'"),
        ('"findings" (top level)', '{"findings": [{"id": "F1", "severity": "CRITICAL"}], "findings": []}', "'findings'"),
        ('"category" with the same value', '[{"id": "F1", "severity": "LOW", "category": "x", "category": "x"}]',
         "'category'"),
        ('reproA: "findings" twice, values equal under last-key-wins, CRITICAL hidden in the first',
         '{"findings":[{"id":"F1","severity":"CRITICAL","severity":"LOW","title":"sqli"}],'
         '"findings":[{"id":"F1","severity":"LOW","title":"sqli"}]}', "'findings'"),
        ('a case variant ("Findings" beside "findings")',
         '{"findings": [{"id": "F1", "severity": "CRITICAL"}], "Findings": []}', "'Findings'"),
        ('a case variant ("ID" beside "id")', '[{"id": "F1", "ID": "F1", "severity": "LOW"}]', "'ID'"),
        ('a duplicate nested inside a finding', '[{"id": "F1", "severity": "LOW", "meta": {"a": 1, "a": 1}}]',
         "$[0]['meta']")]:
    rc, out, err, s = raw_rounds(text, text)
    check(rc == 2 and out == "" and key in err and "repeats key" in err and "Traceback" not in err
          and s.get("gates", {}).get("2:g", {}).get("rounds_used", 0) == 0 and not s.get("open_items"),
          f"a findings file with {desc} -> exit 2 naming the key, nothing recorded",
          f"rc={rc} out={out!r} err={err} state={json.dumps(s)}")
# t_dup case B (cap 1): the security HIGH hidden in the first "findings" value must not PASS.
d, state = project()
ff = os.path.join(d, "dupB.json")
with open(ff, "w") as f:
    f.write('{"findings":[{"id":"S1","severity":"HIGH","category":"security","blocking":true,"blocking":false}],'
            '"findings":[{"id":"S1","severity":"HIGH","category":"security","blocking":false}]}')
rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "conductor-kernel:critic",
                   "--findings", ff], env=clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS="1"))
check(rc == 2 and out == "" and "'findings'" in err and "review_budget" not in state_of(state),
      "t_dup B: a security HIGH hidden in the first of two \"findings\" values -> exit 2 (never PASS)",
      f"rc={rc} out={out!r} err={err}")
# An exit 2 is the same on every call: the round is neither consumed nor frozen, and once the file
# is fixed the next call is round 1.
d, state = project()
with open(ff, "w") as f:
    f.write('[{"id": "F1", "severity": "LOW", "severity": "CRITICAL"}]')
rcs = [rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r", "--findings", ff])[0]
       for _ in range(3)]
rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                   "--findings", findings_file(d, [{"id": "F1", "severity": "CRITICAL"}])])
check(rcs == [2, 2, 2] and rc == 10 and state_of(state)["review_budget"]["gates"]["2:g"]["rounds_used"] == 1,
      "a refused file is refused on every call and burns no round; the fixed file is round 1",
      f"rcs={rcs} rc={rc} out={out}")
# A lone surrogate in an id or title: exit 2 with a clear message, nothing recorded, no round consumed.
for where, f in [("an id", [{"id": "F\ud800", "severity": "LOW"}]),
                 ("a title", [{"id": "F1", "severity": "LOW", "title": "x\ud800"}]),
                 ("a long id", [{"id": "A" * 130 + "\ud800", "severity": "CRITICAL"}])]:
    d, state = project()
    rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                       "--findings", findings_file(d, f)])
    check(rc == 2 and out == "" and "not valid Unicode" in err and "review_budget" not in state_of(state)
          and "Traceback" not in err,
          f"a lone surrogate in {where} -> exit 2 'not valid Unicode', nothing recorded", f"rc={rc} out={out!r} err={err}")

# Tier: stripped and case-folded; not a string or unknown -> CRITICAL (strictest), never a traceback.
for tier_value, desc in [(5, "a number"), (["MAJOR"], "a list"), ("bogus", "an unknown name"),
                         ("MAJOR ", '"MAJOR " (trailing space)'), (" critical\n", '" critical\\n"')]:
    d, state = project()
    st = state_of(state)
    st["tier"] = tier_value
    with open(state, "w") as f:
        json.dump(st, f)
    rc, out, err = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy",
                       "--budget", "1", "--", "sleep", "30"])
    s = state_of(state).get("review_budget", {})
    check(rc == 124 and out.rstrip().splitlines()[-1] == "REVIEW-BUDGET: STOP" and "Traceback" not in err
          and s.get("stopped") and len(s.get("cap_hits", [])) == 1,
          f"run, state tier {desc}: the timeout is recorded and stops the run", f"rc={rc} out={out!r} err={err}")

# Off-schema state is a state error, never a silent pass or reset.
for desc, block in [("stopped is {}", {"stopped": {}}),
                    ("stopped has no reason", {"stopped": {"at": "2026-12-01T00:00:00Z", "gate": "x"}}),
                    ("a gate has no rounds_used", {"gates": {"2:g": {"phase": "2", "gate": "g", "status": "open"}}}),
                    ("a gate has no status", {"gates": {"2:g": {"phase": "2", "gate": "g", "rounds_used": 1}}}),
                    ('a gate finding has resolved: "false"',
                     {"gates": {"2:g": {"phase": "2", "gate": "g", "rounds_used": 1, "status": "open",
                                        "findings": [{"id": "F1", "severity": "CRITICAL", "stop_level": True,
                                                      "round": 1, "resolved": "false"}]}}})]:
    d, state = project()
    st = state_of(state)
    st["review_budget"] = block
    with open(state, "w") as f:
        json.dump(st, f)
    with open(state, "rb") as f:
        before = f.read()
    rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                       "--findings", findings_file(d, [])])
    with open(state, "rb") as f:
        after = f.read()
    check(rc == 2 and out == "" and before == after and "Traceback" not in err,
          f"off-schema state ({desc}) -> exit 2, nothing written", f"rc={rc} out={out!r} err={err}")
d, state = project()
with open(state, "w") as f:
    f.write('{"tier": "STANDARD", "x": ' + "[" * 100000 + "]" * 100000 + "}")
rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                   "--findings", findings_file(d, [])])
check(rc == 2 and out == "" and "Traceback" not in err and "nested too deeply" in err,
      "a deeply nested state file -> exit 2, not a RecursionError", err[-300:])
deep = os.path.join(d, "deep.json")
with open(deep, "w") as f:
    f.write("[" * 100000 + "]" * 100000)
d2, state2 = project()
rc, out, err = rb(["round", "--state", state2, "--phase", "2", "--gate", "g", "--reviewer", "r", "--findings", deep])
check(rc == 2 and "Traceback" not in err, "a deeply nested findings file -> exit 2", err[-300:])

# Long ids keep their identity: resolving one never resolves another with the same prefix.
long1, long2 = "A" * 120 + "1", "A" * 120 + "2"
rc, out, err, s, _ = two_rounds([{"id": long1, "severity": "CRITICAL"}, {"id": long2, "severity": "CRITICAL"}],
                                {"findings": [], "resolved": [long1]})
ids = [e["id"] for e in s["gates"]["2:g"]["findings"]]
check(rc == 20 and len(set(ids)) == 2 and all(len(i) <= 120 for i in ids)
      and [e["resolved"] for e in s["gates"]["2:g"]["findings"]] == [True, False],
      "two CRITICALs whose ids share 120 characters stay two findings; resolving one leaves the other open",
      f"rc={rc} out={out} ids={ids}")
# Identity is the full id: a crafted 120-character id equal to a long id's display form resolves nothing.
long_id = "B" * 200
display = long_id[:103] + "#" + hashlib.sha256(long_id.encode("utf-8")).hexdigest()[:16]
rc, out, err, s, _ = two_rounds([{"id": long_id, "severity": "CRITICAL"}], {"findings": [], "resolved": [display]})
check(len(display) == 120 and rc == 20 and s["gates"]["2:g"]["findings"][0]["id"] == display
      and s["gates"]["2:g"]["findings"][0]["resolved"] is False,
      "resolving a crafted id equal to a long id's display form leaves the long CRITICAL open -> STOP",
      f"rc={rc} out={out}")

# A validator killed by a signal (not by the runner) exits 128 + N, never 256 - N.
d, state = project()
rc, out, err = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "agy", "--",
                   "sh", "-c", "kill -9 $$"])
check(rc == 128 + 9 and "signal 9" in err and "review_budget" not in state_of(state),
      "a validator killed by SIGKILL (not by the runner) -> exit 137, nothing recorded", f"rc={rc} err={err}")
check(vprose.count("128+N") >= 2, "gemini-validator.md: both modes say what 128+N means")

# 13. The identity field is not a secret-scanner hit; 0.2.14's id_key still works ---------------
# gitleaks' default generic-api-key rule (config/gitleaks.toml upstream, embedded in the binary):
# a name containing one of these keywords, an assignment, then a 10+ character token. A SHA-256
# hex value has entropy about 3.9, over the rule's 3.5, so the name alone decides the match.
GL_KEYWORDS = ("access", "api", "auth", "key", "credential", "creds", "passwd", "password",
               "secret", "token")
GL_GENERIC_RULE = re.compile(
    r"""(?i)[\w.-]{0,50}?(?:access|auth|(?-i:[Aa]pi|API)|credential|creds|key|passw(?:or)?d|secret|token)"""
    r"""(?:[ \t\w.-]{0,20})[\s'"]{0,3}(?:=|>|:{1,3}=|\|\||:|=>|\?=|,)[\x60'"\s=]{0,5}"""
    r"""([\w.=-]{10,150}|[a-z0-9][a-z0-9+/]{11,}={0,3})(?:[\x60'"\s;]|\\[nr]|$)""")


def generic_rule_hits(text):
    """Lines of text the generic-api-key rule's keyword filter and regex both match."""
    return [line for line in text.splitlines()
            if any(k in line.lower() for k in GL_KEYWORDS) and GL_GENERIC_RULE.search(line)]


def sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# A state with gate findings, carried findings and open items: rounds on two gates at cap 2,
# the second gate reached once more after it was carried forward.
d13, state13 = project()
env13 = clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS="2")
r1 = [{"id": f"HIGH-{i}", "severity": "HIGH", "category": "correctness"} for i in range(1, 6)]
r1 += [{"id": "C" * 200, "severity": "CRITICAL", "category": "security"}]
for n, fs in enumerate((r1[:5], r1[:5], r1[:3], r1[:5], r1), 1):
    rb(["round", "--state", state13, "--phase", "4", "--gate", "g1" if n <= 2 else "g2", "--reviewer", "r",
        "--findings", findings_file(d13, fs, f"r{n}.json")], env=env13)
with open(state13, encoding="utf-8") as f:
    text13 = f.read()
blk = json.loads(text13)["review_budget"]
entries = [e for g in blk["gates"].values() for e in g.get("findings", [])] + blk["open_items"]
check(len(entries) >= 10 and len(blk["open_items"]) >= 5
      and all(len(e.get("id_digest", "")) == 64 for e in entries) and '"id_key"' not in text13,
      "every recorded finding (gate history and open items) carries a 64-hex id_digest; no id_key is written",
      f"{len(entries)} entries, {len(blk['open_items'])} open items")
check(generic_rule_hits(text13) == [],
      "gitleaks generic-api-key rule (reproduced): 0 matches on a generated state file",
      "\n".join(generic_rule_hits(text13))[:600])
legacy13 = text13.replace('"id_digest"', '"id_key"')
n_digest = text13.count('"id_digest"')
check(n_digest > 0 and len(generic_rule_hits(legacy13)) == n_digest,
      "control: the same state with 0.2.14's id_key matches the reproduced rule on every entry",
      f"{len(generic_rule_hits(legacy13))} of {n_digest}")

GITLEAKS = shutil.which("gitleaks")
if GITLEAKS is None:
    print("skip gitleaks is not installed: the real-binary scan of a generated state is skipped "
          "(the reproduced rule above still ran)")
else:
    def gitleaks_scan(text):
        scan = tempfile.mkdtemp(prefix="review-budget-gitleaks.")
        TMP.append(scan)
        src = os.path.join(scan, "src")
        os.mkdir(src)
        with open(os.path.join(src, "conductor-state.json"), "w", encoding="utf-8") as f:
            f.write(text)
        report = os.path.join(scan, "report.json")
        r = subprocess.run([GITLEAKS, "dir", src, "--no-banner", "--redact", "--report-format", "json",
                            "--report-path", report], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=120)
        try:
            with open(report, encoding="utf-8") as f:
                found = json.load(f)
        except (OSError, ValueError):
            found = None
        return r.returncode, found, r.stderr.decode("utf-8", "replace")[-400:]
    rc, found, err = gitleaks_scan(text13)
    check(rc == 0 and found == [], "gitleaks (real binary, default rules): 0 findings on a generated state file",
          f"rc={rc} findings={json.dumps(found)[:600]} err={err}")
    rc, found, err = gitleaks_scan(legacy13)
    check(rc == 1 and found and len(found) == n_digest and {x.get("RuleID") for x in found} == {"generic-api-key"},
          "control: gitleaks reports every 0.2.14 id_key in the same state as generic-api-key",
          f"rc={rc} findings={len(found or [])} of {n_digest} err={err}")

# A 0.2.14 state (id_key, never id_digest) still loads and works. The ids are over 120
# characters, so the display id differs from the full id: only reading id_key finds the finding.
long_c, long_h = "K" * 130 + "-critical", "K" * 130 + "-high"


def legacy_state_after_round1(round1):
    d, state = project()
    env = clean_env(CONDUCTOR_REVIEW_MAX_ROUNDS="2")
    rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
        "--findings", findings_file(d, round1, "r1.json")], env=env)
    with open(state, encoding="utf-8") as f:
        text = f.read()
    with open(state, "w", encoding="utf-8") as f:
        f.write(text.replace('"id_digest"', '"id_key"'))
    return d, state, env


d, state, env = legacy_state_after_round1([{"id": long_c, "severity": "CRITICAL"}])
pre = state_of(state)["review_budget"]["gates"]["2:g"]["findings"][0]
check(pre.get("id_key") == sha(long_c) and "id_digest" not in pre and pre["id"] != long_c,
      "legacy fixture: a 0.2.14 entry with id_key only, display id shortened", json.dumps(pre)[:300])
rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                   "--findings", findings_file(d, {"findings": [], "resolved": [long_c]}, "r2.json")], env=env)
post = state_of(state)["review_budget"]["gates"]["2:g"]["findings"][0]
check(rc == 0 and out.startswith("REVIEW-BUDGET: PASS") and post.get("resolved") is True,
      "0.2.14 state: resolving the full id finds the entry by its id_key -> PASS", f"rc={rc} out={out} err={err}")
check(post.get("id_digest") == sha(long_c) and "id_key" not in post,
      "0.2.14 state: the entry is rewritten with id_digest (same value) and no id_key", json.dumps(post)[:300])

d, state, env = legacy_state_after_round1([{"id": long_h, "severity": "CRITICAL"}])
rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                   "--findings", findings_file(d, [], "r2.json")], env=env)
s13 = state_of(state)["review_budget"]
items = s13.get("open_items") or []
check(rc == 20 and len(items) == 1 and items[0].get("id_digest") == sha(long_h) and "id_key" not in items[0]
      and '"id_key"' not in json.dumps(s13),
      "0.2.14 state: an unresolved CRITICAL carried by its id_key stops the run at the cap; open item has id_digest",
      f"rc={rc} out={out} items={json.dumps(items)[:300]}")

d, state, env = legacy_state_after_round1([{"id": "F1", "severity": "HIGH"}])
st = state_of(state)
st["review_budget"]["gates"]["2:g"]["findings"][0]["id_digest"] = sha("something else")
with open(state, "w", encoding="utf-8") as f:
    json.dump(st, f)
with open(state, "rb") as f:
    before = f.read()
rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                   "--findings", findings_file(d, [], "r2.json")], env=env)
with open(state, "rb") as f:
    after = f.read()
check(rc == 2 and out == "" and before == after and "differ" in err,
      "an entry whose id_digest and id_key differ is a state error (exit 2), nothing written", f"rc={rc} err={err}")
for bad_value in (7, None):
    d, state, env = legacy_state_after_round1([{"id": "F1", "severity": "HIGH"}])
    st = state_of(state)
    st["review_budget"]["gates"]["2:g"]["findings"][0]["id_key"] = bad_value
    with open(state, "w", encoding="utf-8") as f:
        json.dump(st, f)
    rc, out, err = rb(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "r",
                       "--findings", findings_file(d, [], "r2.json")], env=env)
    check(rc == 2 and "id_key is not a string" in err, f"a legacy id_key of {bad_value!r} -> exit 2", f"rc={rc} err={err}")

with open(os.path.join(ROOT, "schemas", "workflow-state.schema.json"), encoding="utf-8") as f:
    wss = json.load(f)["properties"]["review_budget"]["properties"]
for where, props in (("gates.*.findings", wss["gates"]["additionalProperties"]["properties"]["findings"]["items"]["properties"]),
                     ("open_items", wss["open_items"]["items"]["properties"])):
    check(props.get("id_digest", {}).get("type") == "string"
          and "Deprecated" in props.get("id_key", {}).get("description", ""),
          f"schema: {where} defines id_digest and marks id_key deprecated")

# 14. One repair round, must-fixes and the closing review (0.5.0) ---------------------------
# These cases call the script's main() in this process: the table and the generated sequences need
# hundreds of rounds. The audit emitter is replaced by a counter.
spec = importlib.util.spec_from_file_location("review_budget_in_process", SCRIPT)
RBM = importlib.util.module_from_spec(spec)
spec.loader.exec_module(RBM)
EMITTED = []
RBM.run_emitter = lambda path, *a, **k: EMITTED.append(path)
S1 = {"id": "S1", "severity": "HIGH", "category": "security", "title": "token in the log"}
S2 = {"id": "S2", "severity": "HIGH", "category": "auth", "title": "no owner check"}
H1 = {"id": "H1", "severity": "HIGH", "category": "design", "title": "no error table"}
C1 = {"id": "C1", "severity": "CRITICAL", "category": "design", "title": "loses data"}
WORDS = {0: "PASS", 2: "REFUSED", 10: "REVISE", 11: "CARRY_FORWARD", 20: "STOP"}


def edit(path, change):
    st = state_of(path)
    change(st)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(st, f)


def moved(path, phase=None, mode=None):
    def change(st):
        if phase is not None:
            st["current_phase"] = {"number": phase}
        if mode is not None:
            st["run_mode"] = {"mode": mode}
    edit(path, change)


def started(phase=2, mode="unattended"):
    path = project()[1]
    moved(path, phase, mode)
    return path


def call(args, **env):
    """(exit code, stdout, stderr) of main(args), run in this process."""
    out, err, kept = io.StringIO(), io.StringIO(), dict(os.environ)
    os.environ.clear()
    os.environ.update({k: v for k, v in clean_env(**env).items() if k != "CONDUCTOR_UNATTENDED" or k in env})
    try:
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                rc = RBM.main(args)
            except SystemExit as e:
                rc = e.code
    finally:
        os.environ.clear()
        os.environ.update(kept)
    return rc, out.getvalue(), err.getvalue()


def review(path, findings=(), resolved=(), phase="2", gate="post_architect", closing=False, who="critic", **env):
    ff = findings_file(os.path.dirname(path), {"findings": list(findings), "resolved": list(resolved)})
    return call(["round", "--state", path, "--phase", phase, "--gate", gate, "--reviewer", f"conductor-kernel:{who}",
                 "--findings", ff] + (["--closing"] if closing else [])
                + (["--verdict", "DRIFT"] if gate == "spec_alignment" else []), **env)


def word(result):
    """The decision; REFUSED only when no decision line was printed."""
    rc, out, _ = result
    first = out.splitlines()[0] if out else "REVIEW-BUDGET: REFUSED"
    return WORDS.get(rc) if first == f"REVIEW-BUDGET: {WORDS.get(rc)}" else f"?{rc} {first}"


def budget(path):
    return state_of(path).get("review_budget") or {}


def items(path, gate="post_architect"):
    return {i["id"]: i["status"] for i in budget(path).get("open_items", []) if i["gate"] == gate}


def actions(path):
    return [h["action"] for h in budget(path).get("cap_hits", [])]


def refused(result, path, before, msg, needle=""):
    with open(path, "rb") as f:
        same = f.read() == before
    check(word(result) == "REFUSED" and same and needle in result[2], msg + " is refused, nothing written",
          f"{word(result)} same={same} err={result[2]}")


def raw(path):
    with open(path, "rb") as f:
        return f.read()


def must_fix(findings=(S1,), gate="post_architect", path=None, phase=3):
    """A run with a must-fix at the gate: three reviews that report it, then the given phase."""
    path = path or started()
    moved(path, 2, "unattended")
    for _ in range(3):
        review(path, findings, gate=gate)
    moved(path, phase)
    return path


# The run that ended without an app on 0.4.0
state = started()
got = [word(review(state, [S1]))]
EMITTED.clear()
r = review(state, [S1])
got.append(word(r))
check(got == ["REVISE", "REVISE"] and "ROUNDS-LEFT: 1" in r[1], "repair: an unattended run gets one repair round", got)
check(items(state) == {"S1": "blocks_run"} and not budget(state).get("stopped") and actions(state) == ["repair_round"],
      "repair: granted, the finding blocks the release at once and the run is not stopped", budget(state))
check(len(EMITTED) == 1, "repair: the grant reaches the audit emitter", EMITTED)
g = budget(state).get("gates", {}).get("2:post_architect", {})
check(g.get("repair_round") == 2 and g.get("max_rounds") == 3 and g.get("status") == "repaired",
      "repair: the gate records it and its cap is one higher", g)
r = review(state, [S1])
check(word(r) == "CARRY_FORWARD" and not budget(state).get("stopped") and items(state) == {"S1": "blocks_run"}
      and actions(state) == ["repair_round", "must_fix"], "repair: still open, the run goes on and the item blocks", r)
check("OPTIONS: accept_open_items, stop_run" in r[1], "must-fix: no extra round is offered", r[1])
check(len(budget(state).get("open_items", [])) == 1, "must-fix: the third review updates the item, it adds none")

for resolved, findings, want, status, msg in (
        (["S1"], [], "PASS", {"S1": "resolved"}, "a confirmed fix closes the gate"),
        ([], [], "CARRY_FORWARD", {"S1": "blocks_run"}, "a review that leaves it out closes nothing"),
        (["S1"], [H1], "CARRY_FORWARD", {"S1": "resolved", "H1": "open"}, "an ordinary HIGH left is carried on"),
        (["S1"], [S2], "CARRY_FORWARD", {"S1": "resolved", "S2": "blocks_run"}, "a new one is a must-fix")):
    state = started()
    review(state, [S1])
    review(state, [S1])
    r = review(state, findings, resolved)
    check(word(r) == want and items(state) == status, f"third review: {msg}", f"{r} {items(state)}")
    i = budget(state).get("open_items", [{}])[0]
    if resolved:
        e = budget(state)["gates"]["2:post_architect"]["findings"][0]
        check(i.get("resolved_round") == e.get("resolved_round") == 3, f"third review: item and history agree ({msg})", i)
state = started()
review(state, [S1])
review(state, [S1])
r = review(state, [S1], ["S1"])
check(word(r) == "CARRY_FORWARD" and [i["status"] for i in budget(state)["open_items"]].count("blocks_run") == 1,
      "third review: resolved and reported in one file stays open", budget(state).get("open_items"))

# The table: only an unattended gate below Phase 3 with a stop-level finding that is not CRITICAL is repaired
wrong = []
for finding, level in ((C1, "CRITICAL"), (S1, "stop"), (H1, "plain"), (None, "none")):
    for mode in ("attended", "unattended"):
        for phase in (1, 2, 2.5, 3, 4):
            for gate in ("post_architect", "post_ciso") + (("spec_alignment",) if phase == 2 else ()):
                state = started(phase, mode)
                cap = 2 if phase < 3 else 3
                got = [word(review(state, [finding] if finding else [], phase=str(phase), gate=gate)) for _ in range(cap + 1)]
                repaired = level == "stop" and mode == "unattended" and phase < 3
                want = {"CRITICAL": ["STOP", "STOP"], "plain": ["CARRY_FORWARD"] * 2, "none": ["PASS"] * 2,
                        "stop": ["STOP", "STOP"]}[level]
                if repaired:
                    want = ["REVISE", "STOP" if gate == "spec_alignment" else "CARRY_FORWARD"]
                if got[cap - 1:] != want or ("repair_round" in actions(state)) != repaired:
                    wrong.append((level, mode, phase, gate, got))
check(not wrong, "table: severity x mode x phase x gate, 88 cases", wrong[:4])
state = started(2, "attended")
got = [word(review(state, [S1], CONDUCTOR_UNATTENDED="1")) for _ in range(3)]
check(got == ["REVISE", "REVISE", "CARRY_FORWARD"], "table: CONDUCTOR_UNATTENDED=1 is an unattended run", got)

# CRITICAL at every point after the grant
for name, before_it, closing in (("third review", 2, False), ("ordinary review after it", 3, False),
                                 ("first closing review", 3, True)):
    for worst in (C1, {"id": "C2", "title": "no severity given"}):
        state = started()
        for _ in range(before_it):
            review(state, [S1])
        moved(state, 3 if closing else 2)
        r = review(state, [S1, worst], closing=closing)
        check(word(r) == "STOP" and (budget(state).get("stopped") or {}).get("reason"), f"CRITICAL: {name}: STOP", r)
state = must_fix()
got = [word(review(state, [S1], closing=True)), word(review(state, [C1], ["S1"], closing=True))]
check(got == ["REVISE", "STOP"], "CRITICAL: second closing review: STOP", got)
state = started()
review(state, [S1])
check(word(review(state, [S1, C1])) == "STOP" and "repair_round" not in actions(state), "CRITICAL: beside a HIGH: no repair")

# Kept in the state
wrong = []
for modes in (("unattended", "attended", "attended"), ("unattended", "attended", "unattended")):
    state = started()
    review(state, [S1])
    got = [word(review(state, [S1]))]
    for step, mode in enumerate(modes):
        moved(state, 3 if step else None, mode)
        got.append(word(review(state, [S1], closing=step > 0)))
    if got != ["REVISE", "CARRY_FORWARD", "REVISE", "CARRY_FORWARD"]:
        wrong.append((modes, got))
check(not wrong, "mode: a change of the run mode after the grant changes no decision", wrong)
state = started()
review(state, [S1])
review(state, [S1])
got = word(review(state, [S1], CONDUCTOR_REVIEW_MAX_ROUNDS="9"))
check(got == "CARRY_FORWARD", "mode: a higher cap set later adds no round to a repaired gate", got)

# Where the phase comes from
for number, msg in ((3, "in Phase 3"), (None, "without a phase"), ("later", "with a phase that is no number")):
    state = started()
    edit(state, lambda st: st.update(current_phase={"number": number} if number else {}))
    got = [word(review(state, [S1])) for _ in range(2)]
    check(got == ["REVISE", "STOP"], f"phase: --phase 2 with the state {msg}: no repair round", got)
state = started(2)
got = [word(review(state, [S1], phase="3")) for _ in range(3)]
check(got == ["REVISE", "REVISE", "STOP"], "phase: --phase 3 with the state in Phase 2: no repair round", got)

# One repair round per gate name in a run, however the phase is written
wrong = []
for phase in ("2.0", "02", "1", "2.5"):
    for count in (2, 3):  # right after the grant, and with the must-fix
        state = started()
        for _ in range(count):
            review(state, [S1])
        got = [word(review(state, [S1], phase=phase)) for _ in range(2)]
        if got != ["REVISE", "STOP"] or actions(state).count("repair_round") != 1:
            wrong.append((phase, count, got))
check(not wrong, "phase: another phase or spelling gets the same gate no second repair round", wrong)

# Only a domain whose release a gate judges: dev, which an absent domain is
wrong = []
for domain, want in (("dev", "REVISE"), (" Dev ", "REVISE"), ("", "REVISE"), (None, "REVISE"), ("soc", "STOP"),
                     (" SOC", "STOP"), ("clue", "STOP"), ("clue-soc", "STOP"), ("devops", "STOP"), (5, "STOP")):
    state = started()
    edit(state, lambda st: st.update(domain=domain))
    got = [word(review(state, [S1])) for _ in range(2)]
    if got != ["REVISE", want]:
        wrong.append((domain, got))
check(not wrong, "domain: a known other domain or an unknown one gets no repair round", wrong)

# A severity the operator listed in stop_severities
d = tempfile.mkdtemp(prefix="review-budget-test.")
TMP.append(d)
with open(DEFAULTS, encoding="utf-8") as f:
    text = f.read()
strict = os.path.join(d, "budget-defaults.yaml")
with open(strict, "w", encoding="utf-8") as f:
    f.write(text.replace("  stop_severities: [CRITICAL]", "  stop_severities: [CRITICAL, HIGH]"))
for name, lax in (("from the start", 0), ("after the grant", 2), ("after the must-fix", 3)):
    state = started()
    for _ in range(lax):
        review(state, [S1])
    RBM.DEFAULTS_FILE = strict
    got = [word(review(state, [S1])) for _ in range(1 if lax else 2)]
    RBM.DEFAULTS_FILE = DEFAULTS
    check(got[-1] == "STOP", f"stop_severities: HIGH listed there {name} stops the run", got)

# A gate that was carried forward or passed at its cap, then a stop-level finding
state = started()
review(state, [H1])
got = [word(review(state, [H1])), word(review(state, [S1]))]
check(got == ["CARRY_FORWARD", "REVISE"] and items(state) == {"H1": "reopened", "S1": "blocks_run"},
      "carried gate: a new stop-level finding gets the repair round, the other item is reviewed with it",
      f"{got} {items(state)}")
r = review(state, [], ["S1"])
check(word(r) == "CARRY_FORWARD" and items(state) == {"H1": "open", "S1": "resolved"},
      "carried gate: an item the third review does not resolve stays open", f"{r} {items(state)}")
state = started()
got = [word(review(state, f, r)) for f, r in (([], []), ([], []), ([S1], []), ([], ["S1"]), ([S1], []))]
check(got == ["PASS", "PASS", "REVISE", "PASS", "CARRY_FORWARD"] and actions(state).count("repair_round") == 1,
      "passed gate: one repair round, never a second", got)

# A validation that timed out at a repaired gate leaves an open item no review reported
for resolved, want, msg in (["S1"], "PASS", "passes"), ([], "CARRY_FORWARD", "with an open must-fix does not"):
    state = started()
    review(state, [S1])
    review(state, [S1])
    review(state, [], resolved)
    out = rb(["run", "--state", state, "--phase", "2", "--gate", "post_architect", "--label", "slow", "--budget", "1",
              "--", sys.executable, "-c", "import time; time.sleep(30)"])
    r = review(state)
    check([i["status"] for i in budget(state)["open_items"]][1:] == ["open"] and word(r) == want
          and ("ESCALATE" in r[1]) == (want != "PASS"),
          f"repaired gate: an empty review after a timed-out validation {msg}", f"{out} {r}")

# An ordinary round, or an extra round, on a gate with a must-fix
state = must_fix(phase=2)
before = raw(state)
refused(review(state, [], ["S1"]), state, before, "must-fix: resolved by an ordinary round", "--closing")
got = [word(review(state, f)) for f in ([S1], [], [S2], [dict(S1, category="design")])]
check(got == ["CARRY_FORWARD"] * 4 and items(state) == {"S1": "blocks_run", "S2": "blocks_run"}
      and not budget(state).get("stopped"), "must-fix: an ordinary round closes nothing and stops nothing", got)
moved(state, mode="attended")
review(state, [S1])
esc = (budget(state).get("escalations") or [{}])[-1]
answer = ["answer", "--state", state, "--escalation", str(esc.get("id")), "--operator-verbatim", "one more",
          "--question", "q?", "--decision"]
refused(call(answer + ["authorize_extra_round"]), state, raw(state), "must-fix: an extra round", "does not offer")
edit(state, lambda st: st["review_budget"]["escalations"][-1]["options"].append("authorize_extra_round"))
refused(call(answer + ["authorize_extra_round"]), state, raw(state), "must-fix: an extra round written into the options",
        "repair round")
check(call(answer + ["accept_open_items"])[0] == 0 and items(state).get("S1") == "blocks_run",
      "must-fix: the operator's acceptance does not lift the block", items(state))

# The closing review
for findings, resolved, want, status, msg in (
        ([], ["S1"], "PASS", {"S1": "resolved"}, "resolved: closed"),
        ([S1], [], "REVISE", {"S1": "blocks_run"}, "reported again: open"),
        ([], [], "REVISE", {"S1": "blocks_run"}, "neither: open"),
        ([], ["s1", "S1 ", "2:post_architect:S1"], "REVISE", {"S1": "blocks_run"}, "another spelling of the id: open"),
        ([S2], ["S1"], "REVISE", {"S1": "resolved", "S2": "blocks_run"}, "a new HIGH is a must-fix"),
        ([H1], ["S1"], "REVISE", {"S1": "resolved", "H1": "blocks_run"}, "a new HIGH outside security too")):
    state = must_fix()
    r = review(state, findings, resolved, closing=True)
    check(word(r) == want and items(state) == status, f"closing: {msg}", f"{r} {items(state)}")
    if want == "REVISE":
        check("ROUNDS-LEFT: 1" in r[1], f"closing: one review is left ({msg})", r[1])
        r = review(state, [], closing=True)
        check(word(r) == "CARRY_FORWARD" and "blocks_run" in items(state).values()
              and "no closing review is left" in r[1] and "release stays refused" in r[1] and "until" not in r[1],
              f"closing: still open after the last one ({msg})", f"{r} {items(state)}")
        refused(review(state, [], ["S1", "S2", "H1"], closing=True), state, raw(state), f"closing: a third review ({msg})", "2")
state = must_fix()
r = review(state, [S1], ["S1"], closing=True)
check(word(r) == "REVISE" and "blocks_run" in [i["status"] for i in budget(state)["open_items"]],
      "closing: resolved and reported in one file stays open", r)
r = review(state, [], ["S1"], closing=True)
check(word(r) == "PASS" and set(i["status"] for i in budget(state)["open_items"]) == {"resolved"},
      "closing: the second review closes it", r)
refused(review(state, [], closing=True), state, raw(state), "closing: a gate whose must-fixes are all closed", "must-fix")

state = must_fix([H1, S1])
r = review(state, [H1], ["S1"], closing=True)
check(word(r) == "PASS" and items(state) == {"H1": "open", "S1": "resolved"},
      "closing: an ordinary item carried on before does not become a must-fix", f"{r} {items(state)}")
state = must_fix()
got = [word(review(state, [H1], ["S1"], closing=True)), word(review(state, [], ["H1"], closing=True))]
r = review(state, [H1, dict(H1, id="H2", title="another one")])
check(got == ["REVISE", "PASS"] and items(state) == {"S1": "resolved", "H1": "blocks_run", "H2": "open"},
      "closing: a must-fix that was closed and is reported again, by an ordinary review too, is a must-fix again", f"{got} {r} {items(state)}")
NO_BACKLOG = {"CONDUCTOR_REVIEW_BACKLOG_SEVERITIES": "none"}
M1 = dict(H1, id="M1", severity="MEDIUM")
state = started()
for _ in range(3):
    review(state, [S1, M1], **NO_BACKLOG)
moved(state, 3)
r = review(state, [dict(M1, severity="HIGH")], ["S1"], closing=True, **NO_BACKLOG)
got = [(i["id"], i["severity"], i["status"]) for i in budget(state)["open_items"]]
check(word(r) == "REVISE" and ("M1", "HIGH", "blocks_run") in got,
      "closing: an open MEDIUM raised to HIGH is a must-fix", f"{r} {got}")
state = must_fix()
edit(state, lambda st: st["review_budget"]["gates"]["2:post_architect"]["findings"][0].update(resolved=True))
own_check, RBM.check_budget_block = RBM.check_budget_block, lambda *a: None
r = review(state, [], closing=True)
RBM.check_budget_block = own_check
check(word(r) != "PASS" and items(state) == {"S1": "blocks_run"},
      "closing: never PASS with an open must-fix, whatever the history says", f"{r} {items(state)}")
state = must_fix()
must_fix(gate="post_ciso", path=state)
r = review(state, [], ["S1"], gate="post_ciso", closing=True)
check(word(r) == "PASS" and items(state) == {"S1": "blocks_run"} and items(state, "post_ciso") == {"S1": "resolved"},
      "closing: the same id at another gate stays open", budget(state).get("open_items"))
refused(review(state, [], ["S1"], gate="post_qa", closing=True), state, raw(state), "closing: a gate without a must-fix", "must-fix")
moved(state, 2)
refused(review(state, [], ["S1"], closing=True), state, raw(state), "closing: the state in Phase 2", "Phase 3")
state = started()
review(state, [S1])
review(state, [S1])
moved(state, 3)
refused(review(state, [], ["S1"], closing=True), state, raw(state), "closing: the repair round not reviewed yet", "repair round")

state = started()
for gate in ("g1", "g2", "g3", "g4"):
    must_fix(gate=gate, path=state)
got = [word(review(state, [S1], gate=gate, closing=True)) for gate in ("g1", "g1", "g2", "g2", "g3", "g4")]
check(got == ["REVISE", "CARRY_FORWARD", "REVISE", "CARRY_FORWARD", "REVISE", "CARRY_FORWARD"],
      "closing: six reviews per run; the sixth promises no other", got)
refused(review(state, [], ["S1"], gate="g3", closing=True), state, raw(state), "closing: the seventh review of the run", "6")

state = must_fix()
d = os.path.dirname(state)
review(state, [S1], closing=True)
for args in (["init", "-q"], ["-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "x"]):
    subprocess.run(["git", "-C", d] + args, check=True, stdout=subprocess.DEVNULL)
head = subprocess.run(["git", "-C", d, "rev-parse", "HEAD"], check=True, stdout=subprocess.PIPE).stdout.decode().strip()
review(state, [], ["S1"], closing=True)
got = [h.get("commit") for h in budget(state)["gates"]["2:post_architect"]["history"] if h.get("closing")]
check(got == [None, head], "closing: the history holds the reviewed commit, or null outside a git repository", got)

# What a reader of the state needs without working it out from times: was the item a must-fix, and which review closed it


def facts(path, gate="post_architect"):
    """(id, severity, status, was a must-fix, number of the history entry that closed it) of each open item."""
    return [(i["id"], i["severity"], i["status"], i.get("was_must_fix"), i.get("closed_by_entry"))
            for i in budget(path).get("open_items", []) if i["gate"] == gate]


def entry_of(path, number, gate="post_architect"):
    return budget(path)["gates"][f"2:{gate}"]["history"][number - 1]


state = started()
for _ in range(2):
    review(state, [S1, H1])
check(facts(state) == [("S1", "HIGH", "blocks_run", True, None)], "facts: the repair round marks its must-fix", facts(state))
review(state, [H1], ["S1"])
check(facts(state) == [("S1", "HIGH", "resolved", True, 3), ("H1", "HIGH", "open", None, None)],
      "facts: closed by the review of the repair round; an ordinary finding has no mark", facts(state))
state = must_fix()
review(state, [S1])
review(state, [S2], ["S1"], closing=True)
check(facts(state) == [("S1", "HIGH", "resolved", True, 5), ("S2", "HIGH", "blocks_run", True, None)]
      and entry_of(state, 5).get("closing") == 1, "facts: closed by a closing review after an ordinary one; its new HIGH is marked", facts(state))
review(state, [], ["S2"], closing=True)
check(facts(state)[1] == ("S2", "HIGH", "resolved", True, 6), "facts: the next closing review has the next number", facts(state))
D2 = dict(S2, category="design")
state = started()
for findings, resolved in (([S1], []), ([S1, D2], []), ([S2], ["S1", "S2"])):
    review(state, findings, resolved)
moved(state, 4)
review(state, [], ["S2"], closing=True)
check(facts(state) == [("S1", "HIGH", "resolved", True, 3), ("S2", "HIGH", "resolved", True, 4)],
      "facts: a design finding that comes back as a security finding is closed by the closing review", facts(state))
state = started()
for findings, resolved in (([S1], []), ([S1, D2], []), ([D2], ["S1", "S2"])):
    review(state, findings, resolved)
check(facts(state)[1] == ("S2", "HIGH", "open", None, None), "facts: still a design finding: no mark", facts(state))
moved(state, 4)
review(state, [S2])
check(facts(state)[1] == ("S2", "HIGH", "blocks_run", True, None), "facts: an ordinary review that makes it a must-fix marks it", facts(state))
review(state, [], ["S2"], closing=True)
check(facts(state)[1] == ("S2", "HIGH", "resolved", True, 5), "facts: and the closing review closes it", facts(state))
state = started(mode="attended")
review(state, [H1])
review(state, [H1])
review(state, [H1])
esc = budget(state)["escalations"][-1]["id"]
r = call(["answer", "--state", state, "--escalation", esc, "--operator-verbatim", "one more", "--question", "q?",
          "--decision", "authorize_extra_round"])
got = word(review(state, [], ["H1"]))
check(r[0] == 0 and got == "PASS" and facts(state) == [("H1", "HIGH", "resolved", None, 4)]
      and entry_of(state, 4).get("resolved") == ["H1"], "facts: the operator's extra round, after a review past the cap", f"{r} {got} {facts(state)}")
state = started()
for _ in range(2):
    review(state, [dict(H1, was_must_fix=True, closed_by_entry=1)])
check(facts(state) == [("H1", "HIGH", "open", None, None)], "facts: a reviewer cannot set them", facts(state))
state = started()
edit(state, lambda st: st.update(tier="MAJOR"))
rc = rb(["run", "--state", state, "--phase", "2", "--gate", "post_architect", "--label", "agy", "--budget", "1", "--", "sleep", "20"])[0]
check(rc == 124 and [f[2:] for f in facts(state)] == [("blocks_run", None, None)] and budget(state).get("stopped"),
      "facts: a timed-out validation that stops the run is no must-fix", f"{rc} {facts(state)}")

# The run steps back to 0.4.0, which knows no must-fix: it refuses the state and writes nothing
OLD = "0e51b9c67e"
OLD_ROOT = tempfile.mkdtemp(prefix="review-budget-test.")
TMP.append(OLD_ROOT)
tar = subprocess.run(["git", "-C", ROOT, "archive", OLD, "scripts", "lib", "hooks", "schemas"], stdout=subprocess.PIPE,
                     stderr=subprocess.PIPE)
if tar.returncode and not os.environ.get("CI"):
    print("SKIP step back: this checkout does not hold the commit of 0.4.0")
else:
    check(tar.returncode == 0, "step back: the commit of 0.4.0 is there (CI: fetch-depth 0)", tar.stderr)
    subprocess.run(["tar", "-xf", "-", "-C", OLD_ROOT], input=tar.stdout, check=False)

    def old_round(path, findings=(), resolved=()):
        ff = findings_file(os.path.dirname(path), {"findings": list(findings), "resolved": list(resolved)})
        r = subprocess.run([sys.executable, os.path.join(OLD_ROOT, "scripts", "review-budget.py"), "round", "--state", path,
                            "--phase", "2", "--gate", "post_architect", "--reviewer", "critic", "--findings", ff],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=clean_env())
        return r.returncode, r.stdout.decode(), r.stderr.decode()

    state = started()
    review(state, [S1])
    check(word(old_round(state, [], ["S1"])) == "PASS", "step back: 0.4.0 goes on with a state without a repair round")
    for count, closed, msg in ((2, False, "after the grant"), (3, False, "with a must-fix"), (3, True, "with a closed one")):
        state = started()
        for _ in range(count):
            review(state, [S1])
        if closed:
            moved(state, 3)
            review(state, [], ["S1"], closing=True)
        refused(old_round(state, [], ["S1"]), state, raw(state), f"step back: a 0.4.0 round {msg}", "status is not one of")
    state = started()
    for findings in ([S1], [S1], [S1, C1]):
        review(state, findings)
    r = old_round(state, [], ["S1", "C1"])
    check(word(r) == "STOP" and budget(state).get("stopped") and set(items(state).values()) == {"blocks_run"},
          "step back: 0.4.0 keeps a run stopped that stopped after its repair round", f"{r} {items(state)}")
    state = started()
    for findings, gate in (([S1], "post_architect"), ([S1], "post_architect"), ([C1], "post_ciso"), ([C1], "post_ciso")):
        review(state, findings, gate=gate)
    check(budget(state)["stopped"]["gate"] == "post_ciso" and budget(state)["gates"]["2:post_architect"]["status"] == "repaired",
          "step back: another gate stopped the run after the repair round", budget(state).get("stopped"))
    refused(old_round(state, [], ["S1"]), state, raw(state), "step back: a 0.4.0 round after another gate's stop",
            "status is not one of")

# A state that was edited


def drop_hits(*names):
    return lambda b: b.update(cap_hits=[h for h in b["cap_hits"] if h["action"] not in names])


def on_gate(**values):
    return lambda b: b["gates"]["2:post_architect"].update(values)


for msg, change in (
        ("a repair round without its cap hit", drop_hits("repair_round")),
        ("a must-fix without any cap hit", drop_hits("repair_round", "must_fix")),
        ("a must-fix no cap hit names", lambda b: b["open_items"][0].update(id="S9")),
        ("a cap hit without its must-fix", lambda b: b.update(open_items=[])),
        ("a must-fix set to open", lambda b: b["open_items"][0].update(status="open")),
        ("a cap hit without its repair round", lambda b: b["gates"]["2:post_architect"].pop("repair_round", None)),
        ("a must-fix without a repair round", lambda b: (b["gates"]["2:post_architect"].pop("repair_round", None),
                                                          drop_hits("repair_round")(b))),
        ("a must-fix its history calls resolved", lambda b: b["gates"]["2:post_architect"]["findings"][0].update(
            resolved=True, resolved_round=3)),
        ("a must-fix its history does not have", on_gate(findings=[])),
        ("a repaired gate with a status 0.4.0 knows", on_gate(status="carried_forward")),
        ("a repaired status without a repair round", lambda b: b["gates"].update({"2:g": {
            "rounds_used": 1, "status": "repaired"}})),
        ("a second repair round of the gate at another phase", lambda b: (
            b["gates"].update({"1:post_architect": {"rounds_used": 2, "status": "repaired", "repair_round": 2}}),
            b["cap_hits"].append({"phase": "1", "gate": "post_architect", "action": "repair_round", "used": 2,
                                  "finding_ids": []}))),
        ("a repair round at another round", on_gate(repair_round=1)),
        ("a repair round that is no number", on_gate(repair_round="2")),
        ("a repair round given twice", lambda b: b["cap_hits"].append(dict(b["cap_hits"][0]))),
        *((f"a closing entry given as {v!r}", lambda b, v=v: b["open_items"][0].update(closed_by_entry=v))
          for v in (0, -1, 5, "1", 1.0, True, None)),
        *((f"a must-fix entry given as {v!r}", lambda b, v=v: b["open_items"][0].update(must_fix_entry=v)) for v in (0, -1, 9, "1", None)),
        *((f"a must-fix mark given as {v!r}", lambda b, v=v: b["open_items"][0].update(was_must_fix=v))
          for v in (False, 1, "true", None)),
        ("a closing count below the history", on_gate(closing_rounds=0)),
        ("a closing count above the history", on_gate(closing_rounds=2)),
        ("a closing count that is no number", on_gate(closing_rounds="1")),
        ("a closing entry taken out of the history", lambda b: b["gates"]["2:post_architect"]["history"].pop())):
    state = must_fix()
    review(state, [S1], closing=True)
    check(word(review(state, [S1])) == "CARRY_FORWARD", f"edited: {msg}: allowed before the edit")
    edit(state, lambda st: st["review_budget"]["gates"]["2:post_architect"]["history"].pop())  # that ordinary review
    edit(state, lambda st: change(st["review_budget"]))
    refused(review(state, [S1]), state, raw(state), f"edited: {msg}")

# A state of 0.4.0, or of an earlier build of 0.5.0, has neither fact and is no error
state = must_fix()
review(state, [S2], ["S1"], closing=True)
edit(state, lambda st: [i.pop(k, None) for i in st["review_budget"]["open_items"] for k in ("was_must_fix", "closed_by_entry")])
check(word(review(state, [], ["S2"], closing=True)) == "PASS" and facts(state) == [
    ("S1", "HIGH", "resolved", None, None), ("S2", "HIGH", "resolved", None, 5)], "facts: a state without them is read as before", facts(state))

# A must-fix the gate's findings already had as resolved: a review past the cap confirmed it, which closes no item.
def unheld(path):
    """Must-fixes of a run that goes on without an unresolved stop-level entry in their gate's findings."""
    b = budget(path)
    return [] if b.get("stopped") else [
        i["id"] for i in b.get("open_items", []) if i["status"] == "blocks_run" and not any(
            e["id_digest"] == i["id_digest"] and e["severity"] == i["severity"] and not e["resolved"] and e["stop_level"]
            for e in b["gates"][f"{i['phase']}:{i['gate']}"]["findings"])]


state = started()
said = [word(review(state, found, done, who=who)) for who, found, done in (
    ("critic", [D2], []), ("critic", [D2], []), ("critic", [], ["S2"]), ("ciso", [S1], []), ("ciso", [], ["S1"]))]
check(said == ["REVISE", "CARRY_FORWARD", "CARRY_FORWARD", "REVISE", "CARRY_FORWARD"]
      and facts(state) == [("S2", "HIGH", "blocks_run", True, None), ("S1", "HIGH", "resolved", True, 5)],
      "held: the review of the repair round makes a carried finding a must-fix", (said, facts(state)))
check(unheld(state) == [], "held: the gate's findings hold it as unresolved again", budget(state)["gates"])
r = review(state, [], ["S1"], who="ciso")
check(word(r) == "CARRY_FORWARD", "held: the next ordinary review is recorded", r)
before = raw(state)
r = review(state, [], ["S2"], who="ciso")
refused(r, state, before, "held: an ordinary review that calls it resolved", "only a closing review closes a must-fix (S2)")
moved(state, 4)
r = review(state, [], [], closing=True, who="ciso")
check(word(r) == "REVISE" and items(state)["S2"] == "blocks_run", "held: a closing review that does not name it leaves it open", r)
r = review(state, [], ["S1", "S2"], closing=True, who="ciso")
b = budget(state)
check(word(r) == "PASS" and set(items(state).values()) == {"resolved"} and b["stopped"] is None
      and all(e["resolved"] for e in b["gates"]["2:post_architect"]["findings"]),
      "held: a closing review closes it, and nothing is left that holds back the release", (r, b.get("open_items")))
# A run resumed unattended: a review that does not name the carried design finding makes it a must-fix. The next one
# reports it as design again, or not at all: it stays a must-fix until a closing review resolves it.
for says, found in (("reported as design again", [D2]), ("not named", [])):
    state = started(mode="attended")
    said = [word(review(state, [D2])) for _ in range(2)]
    said.append(call(["answer", "--state", state, "--escalation", budget(state)["escalations"][-1]["id"], "--operator-verbatim", "one more",
                      "--question", "q?", "--decision", "authorize_extra_round"])[0])
    moved(state, mode="unattended")
    said.append(word(review(state, who="ciso")))
    check(said == ["REVISE", "CARRY_FORWARD", 0, "REVISE"] and items(state) == {"S2": "blocks_run"} and unheld(state) == [],
          f"kept: the gate's findings hold the new must-fix at stop level ({says})", (said, budget(state)))
    weak = raw(state)
    r = review(state, found)
    check(word(r) == "CARRY_FORWARD" and items(state) == {"S2": "blocks_run"} and unheld(state) == [], f"kept: {says}", (r, facts(state)))
    r = review(state, found)
    check(word(r) == "CARRY_FORWARD" and items(state) == {"S2": "blocks_run"}, f"kept: {says}, past the cap", (r, facts(state)))
    moved(state, 4)
    r = review(state, [], ["S2"], closing=True, who="ciso")
    check(word(r) == "PASS" and items(state) == {"S2": "resolved"} and all(
        e["resolved"] for e in budget(state)["gates"]["2:post_architect"]["findings"]), f"kept: the closing review closes it ({says})", r)
    # The state as an earlier build wrote it, with the entry below stop level.
    with open(state, "wb") as f:
        f.write(weak)
    edit(state, lambda st: st["review_budget"]["gates"]["2:post_architect"]["findings"][0].update(stop_level=False))
    r = review(state, found)
    check(word(r) == "CARRY_FORWARD" and items(state) == {"S2": "blocks_run"} and unheld(state) == [],
          f"kept: also when the state has the entry below stop level ({says})", (r, facts(state)))
    # The review itself lowers no must-fix, whatever the findings say.
    edit(state, lambda st: st["review_budget"]["gates"]["2:post_architect"]["findings"][0].update(stop_level=False))
    hold, RBM._hold_must_fixes = getattr(RBM, "_hold_must_fixes", None), lambda *a: None
    review(state, [D2])
    RBM._hold_must_fixes = hold
    check(items(state) == {"S2": "blocks_run"}, f"kept: a new report never lowers a must-fix ({says})", facts(state))
# Two reviewers with fixed seeds, attended and unattended by turns, with the operator's answers. After every call: the
# script reads its own state, a must-fix changes only to resolved by a review that may close it, no PASS while one is open.
broken, repairs, closed, answers = [], 0, 0, set()
for seed in range(200):
    rnd = random.Random(1000 + seed)
    state = started(mode=rnd.choice(("unattended", "attended")))
    for step in range(16):
        if step == 9:
            moved(state, 4)
        if rnd.random() < 0.25:
            moved(state, mode=rnd.choice(("attended", "unattended")))
        old = budget(state)
        pending = [e for e in old.get("escalations", []) if e["status"] == "pending"]
        gate, closing, done = rnd.choice(("post_architect", "post_architect", "post_architect", "post_ciso")), False, []
        if pending and rnd.random() < 0.4:
            decision = rnd.choice(("authorize_extra_round",) * 6 + ("accept_open_items",) * 3 + ("stop_run",))
            r = call(["answer", "--state", state, "--escalation", pending[-1]["id"], "--operator-verbatim", f"words {step}", "--question", "q?",
                      "--decision", decision])
            answers |= {decision} if r[0] == 0 else set()
        else:
            who, closing = rnd.choice(("critic", "critic", "critic", "ciso")), step >= 9 and rnd.random() < 0.6
            found = [dict(f, category="security" if who == "ciso" else "design") for f in (S1, S2, H1)
                     if rnd.random() < (0.35 if step < 9 else 0.1)]
            done = [i for i in ("S1", "S2", "H1") if rnd.random() < 0.4]
            r = review(state, found, done, gate=gate, who=who, closing=closing)
            closed += word(r) == "PASS" and closing
        new, why = budget(state), []
        try:
            RBM.check_budget_block(state_of(state), state)
        except RBM.UsageError as e:
            why.append(str(e)[-150:])
        used = [b.get("gates", {}).get(f"2:{gate}", {}).get("rounds_used", 0) for b in (old, new)]
        for was, now_ in zip(old.get("open_items", []), new.get("open_items", [])):
            if was["status"] == "blocks_run" != now_["status"] and not (
                    now_["status"] == "resolved" and was["gate"] == gate and was["id"] in done and (closing or used[1] > used[0])):
                why.append(f"{was['id']}: from blocks_run to {now_['status']}")
        if "REVIEW-BUDGET: PASS" in r[1] and "blocks_run" in items(state, gate).values():
            why.append("PASS with an open must-fix")
        if unheld(state):
            why.append(f"not held at stop level: {unheld(state)}")
        if why:
            broken.append((seed, step, why))
            break
        if new.get("stopped"):
            break
    repairs += any("repair_round" in g for g in budget(state).get("gates", {}).values())
check(not broken, "held: 200 generated runs with two reviewers keep every must-fix and never write a state the script refuses",
      (len(broken), broken[:4]))
check(repairs > 20 and closed > 5 and len(answers) == 3, "held: they reach repair rounds, closing reviews and every answer", (repairs, closed, answers))

# Generated sequences with fixed seeds
broken, seen_words = [], set()
for seed in range(60):
    rnd = random.Random(seed)
    state = started()
    for step in range(16):
        if rnd.random() < 0.15:
            moved(state, mode=rnd.choice(("attended", "unattended")))
        if step == 9:
            moved(state, 3)
        gate = rnd.choice(("post_architect", "post_architect", "post_ciso", "spec_alignment" if seed % 3 == 0 else "post_ciso"))
        findings = [f for f, p in ((S1, .45), (S2, .2), (H1, .2), (C1, .02)) if rnd.random() < p]
        findings = [dict(f, category=rnd.choice((f["category"], f["category"], "design"))) for f in findings]
        resolved = [i for i in ("S1", "S2", "H1", "C1") if rnd.random() < 0.3]
        closing = rnd.random() < (0.6 if step >= 9 else 0.05)
        old, before = budget(state), raw(state)
        r = review(state, findings, resolved, gate=gate, closing=closing)
        new, said = budget(state), word(r)
        seen_words.add(("closing " if closing else "") + said)
        why = []
        try:
            RBM.check_budget_block(state_of(state), state)
        except RBM.UsageError as e:
            why.append(f"own check: {e}")
        if said not in WORDS.values() or (said == "REFUSED" and raw(state) != before):
            why.append("no decision, or a refusal that wrote")
        for was, now_ in zip(old.get("open_items", []), new.get("open_items", [])):
            if was["status"] == "blocks_run" and now_["status"] != "blocks_run" and not (
                    now_["status"] == "resolved" and was["gate"] == gate and was["id"] in resolved):
                why.append(f"{was['gate']}:{was['id']} closed without its gate")
            if was["status"] == "blocks_run" and now_["status"] == "resolved" and not closing \
                    and new["gates"][f"2:{gate}"]["rounds_used"] == old["gates"][f"2:{gate}"]["rounds_used"]:
                why.append(f"{was['id']} closed by an ordinary round")
        for n, i in enumerate(new.get("open_items", [])):
            was = old["open_items"][n] if n < len(old.get("open_items", [])) else {}
            if i.get("was_must_fix") != (True if was.get("was_must_fix") or i["status"] == "blocks_run" and not new.get("stopped") else None) \
                    and not new.get("stopped"):
                why.append(f"{i['id']}: wrong must-fix mark")
            want = was.get("closed_by_entry")
            if i["status"] == "resolved" and was.get("status") != "resolved":
                want = len(new["gates"][f"2:{gate}"]["history"])
                if i["id"] not in new["gates"][f"2:{gate}"]["history"][-1].get("resolved", []):
                    why.append(f"{i['id']}: closed by a review that does not list it")
            if i.get("closed_by_entry") != want:
                why.append(f"{i['id']}: closed by entry {i.get('closed_by_entry')}, not {want}")
        if len(new.get("open_items", [])) < len(old.get("open_items", [])):
            why.append("an open item is gone")
        blocking = [i for i in new.get("open_items", []) if i["gate"] == gate and i["status"] == "blocks_run"]
        if said == "PASS" and blocking:
            why.append("PASS with a must-fix")
        if any(i["severity"] == "CRITICAL" for i in new.get("open_items", [])) != (
                bool(new.get("stopped")) and "C1" in new["stopped"]["finding_ids"]):
            why.append("a CRITICAL open item without a stop")
        if new.get("stopped") and not new["stopped"]["reason"]:
            why.append("stopped without a reason")
        granted = [h["gate"] for h in new.get("cap_hits", []) if h["action"] == "repair_round"]
        counts = [g.get("closing_rounds", 0) for g in new.get("gates", {}).values()]
        if len(granted) != len(set(granted)) or max(counts, default=0) > 2 or sum(counts) > 6:
            why.append(f"too many rounds: {granted} {counts}")
        if why:
            broken.append((seed, step, gate, said, why))
            break
        if new.get("stopped"):
            break
check(not broken, "sequences: 60 generated runs keep every rule after every step", broken[:3])
missing = {"PASS", "REVISE", "CARRY_FORWARD", "STOP", "REFUSED", "closing PASS", "closing REVISE", "closing CARRY_FORWARD",
           "closing REFUSED"} - seen_words
check(not missing, "sequences: they reach every decision", missing)

# The reviewer that raised a must-fix closes it (docs/UNATTENDED.md)
state = must_fix()
before = raw(state)
r = review(state, [], ["S1"], closing=True, who="ciso")
refused(r, state, before, "closer: another reviewer", "S1 (raised by conductor-kernel:critic)")
check("resumes the run" in r[2] and "no closing review is used up" in r[2], "closer: the refusal says what a person can do", r[2])
refused(review(state, [S1], closing=True, who="ciso"), state, before, "closer: another reviewer that closes nothing")
ff = findings_file(os.path.dirname(state), {"findings": [], "resolved": ["S1"]})
r = call(["round", "--state", state, "--phase", "2", "--gate", "post_architect", "--reviewer", "Critic", "--findings", ff, "--closing"])
check(word(r) == "PASS" and items(state) == {"S1": "resolved"}, "closer: the same agent without its plugin's name", r)
# Two reviewers with one must-fix each: neither closes the other's, and carrying a finding is not raising it
state = started()
for found, who in (([S1], "critic"), ([S1], "critic"), ([S2], "ciso")):
    review(state, found, who=who)
moved(state, 4)
check(items(state) == {"S1": "blocks_run", "S2": "blocks_run"}, "closer: two reviewers, one must-fix each", facts(state))
before = raw(state)
refused(review(state, [], ["S1", "S2"], closing=True, who="ciso"), state, before, "closer: one's review that lists the other's too",
        "S1 (raised by conductor-kernel:critic)")
got = [word(review(state, [], ["S2"], closing=True, who="ciso")), word(review(state, [], ["S1"], closing=True))]
check(got == ["REVISE", "PASS"] and set(items(state).values()) == {"resolved"}, "closer: each closes its own", (got, facts(state)))
# Two reviewers that both reported it: either closes it
for who in ("critic", "ciso"):
    state = started()
    for by in ("critic", "ciso", "critic"):
        review(state, [S1], who=by)
    moved(state, 3)
    check(word(review(state, [], ["S1"], closing=True, who=who)) == "PASS", f"closer: reported by both, closed by {who}")
# Each raiser has its own closing reviews at the gate: none can close another's must-fix. The run's limit holds.
S3 = dict(S1, id="S3")


def three_raisers():
    state = started()
    for found, who in (([S1], "critic"), ([S2], "ciso"), ([S3], "qa-reviewer")):
        review(state, found, who=who)
    moved(state, 4)
    return state


state = three_raisers()
check(items(state) == {"S1": "blocks_run", "S2": "blocks_run", "S3": "blocks_run"}, "raisers: three must-fixes", facts(state))
got = [word(review(state, [], [i], closing=True, who=who)) for i, who in (("S1", "critic"), ("S2", "ciso"), ("S3", "qa-reviewer"))]
check(got == ["REVISE", "REVISE", "PASS"] and set(items(state).values()) == {"resolved"}, "raisers: three close their own", (got, facts(state)))
state = three_raisers()
got = [word(review(state, [S1], closing=True)) for _ in range(2)]
before = raw(state)
r = review(state, [], ["S1"], closing=True)
refused(r, state, before, "raisers: a third closing review by one of them", "no closing review by conductor-kernel:critic is left")
got += [word(review(state, found, done, closing=True, who=who)) for found, done, who in (
    ([S2], [], "ciso"), ([], ["S2"], "ciso"), ([S3], [], "qa-reviewer"), ([], ["S3"], "qa-reviewer"))]
check(got[:5] == ["REVISE"] * 5 and got[5] == "CARRY_FORWARD" and budget(state)["gates"]["2:post_architect"]["closing_rounds"] == 6
      and items(state) == {"S1": "blocks_run", "S2": "resolved", "S3": "resolved"}, "raisers: the others keep their two", (got, facts(state)))
# A reviewer that reports the id after it became a must-fix has not raised it, in whichever review
for closing in (False, True):
    state = three_raisers() if closing else must_fix()
    check(word(review(state, [S1], closing=closing, who="ciso")) in ("CARRY_FORWARD", "REVISE"), "later: the report itself is recorded")
    before = raw(state)
    refused(review(state, [], ["S1"], closing=True, who="ciso"), state, before,
            f"later: closing it after reporting it in {'a closing' if closing else 'an ordinary'} review", "raised by conductor-kernel:critic")
    check(word(review(state, [], ["S1"], closing=True)) in ("PASS", "REVISE") and items(state)["S1"] == "resolved", "later: its raiser closes it")
# A state of 0.5.0 does not hold since when: the next review of the gate records it
state = must_fix()
edit(state, lambda st: st["review_budget"]["open_items"][0].pop("must_fix_entry", None))
review(state, [S1], who="ciso")
refused(review(state, [], ["S1"], closing=True, who="ciso"), state, raw(state), "later: also in a state that did not hold it", "raised by")

# A state whose history does not name the reviewer: the item does. When neither does, nobody can be asked for.
for gone, want in ((False, "REFUSED"), (True, "PASS")):
    state = must_fix()
    edit(state, lambda st: [h.pop("reviewer") for h in st["review_budget"]["gates"]["2:post_architect"]["history"]]
         + ([st["review_budget"]["open_items"][0].pop("reviewer")] if gone else []))
    got = word(review(state, [], ["S1"], closing=True, who="ciso"))
    check(got == want, f"closer: no reviewer in the history{' nor in the item' if gone else ''}: {want}", got)

# A finding that comes back after it was closed is a new must-fix, and one of two items with its id cannot be taken out
state = must_fix()
got = [word(review(state, [], ["S1"], closing=True)), word(review(state, [S1]))]
check(got == ["PASS", "CARRY_FORWARD"] and [f[2] for f in facts(state)] == ["resolved", "blocks_run"],
      "back: a closed finding that comes back blocks the release again", (got, facts(state)))
kept = raw(state)
for msg, change in (("deleted", lambda b: b["open_items"].pop()), ("set to resolved", lambda b: b["open_items"][1].update(status="resolved")),
                    ("set to open", lambda b: b["open_items"][1].update(status="open"))):
    with open(state, "wb") as f:
        f.write(kept)
    edit(state, lambda st: change(st["review_budget"]))
    refused(review(state, [], closing=True), state, raw(state), f"back: the open one of two items with one id {msg}", "S1")
with open(state, "wb") as f:
    f.write(kept)
got = [word(review(state, [], ["S1"], closing=True)), word(review(state, [S1]))]
check(got == ["PASS", "CARRY_FORWARD"] and items(state) == {"S1": "blocks_run"}, "back: after the second closing review too", got)
refused(review(state, [], ["S1"], closing=True), state, raw(state), "back: then no closing review is left", "release")

# A must-fix that comes back as CRITICAL stops the run, and is named once
state = must_fix(phase=2)
r = review(state, [dict(S1, severity="CRITICAL")])
b = budget(state)
out = call(["report", "--state", state])[1]
check(word(r) == "STOP" and b["stopped"]["finding_ids"] == ["S1"] == b["cap_hits"][-1]["finding_ids"] == b["escalations"][-1]["finding_ids"],
      "once: the stop, its cap hit and its escalation name the finding once", (r, b["stopped"]))
check(r[1].count("S1 (") == 1 and "S1 (CRITICAL" in r[1] and "1 residual finding(s): S1)" in r[1], "once: with its highest severity", r[1])
check(out.count("| S1 |") == 1 and "| S1 | CRITICAL |" in out, "once: the report lists it once", out)
check([(f[1], f[2]) for f in facts(state)] == [("HIGH", "blocks_run"), ("CRITICAL", "blocks_run")], "once: the state keeps both records", facts(state))

# The whole block is gone, but other records of the run show that it had review rounds
PLANNED = [{"phase": 1, "name": "Requirements", "started_at": "2026-12-20T09:00:00Z", "completed_at": "2026-12-20T10:00:00Z"},
           {"phase": 2, "name": "Design", "started_at": "2026-12-20T10:00:00Z", "completed_at": "2026-12-20T11:00:00Z"}]
RED = {"rules": {"SEC-1": {"workflow": "wf-1", "findings": ["2:post_architect:S1"]}}}


def without_block(history=(), red=None, left=None, **values):
    """A run with a must-fix whose review_budget was taken out (or replaced by `left`)."""
    path = must_fix()

    def change(st):
        st.pop("review_budget")
        st.update({"workflow_id": "wf-1", "tier": "STANDARD", "phase_history": list(history)}, **values)
        if left is not None:
            st["review_budget"] = left
    edit(path, change)
    if red is not None:
        os.makedirs(os.path.join(os.path.dirname(path), ".conductor", "runs"))
        with open(os.path.join(os.path.dirname(path), ".conductor", "runs", "design-red.json"), "w", encoding="utf-8") as f:
            f.write(red if isinstance(red, str) else json.dumps(red))
    return path


for msg, state in (("by the phase history", without_block(PLANNED)), ("by a design record", without_block(red=RED)),
                   ("with an empty block left", without_block(PLANNED, left={})),
                   ("with only the gates gone", without_block(PLANNED, left={"open_items": [], "gates": {}})),
                   ("with the phase as text", without_block([dict(PLANNED[1], phase="2")]))):
    before = raw(state)
    refused(call(["backlog", "check", "--state", state]), state, before, f"gone: backlog check, shown {msg}", "review_budget")
    r = review(state, [], phase="3", gate="post_qa")
    refused(r, state, before, f"gone: a round, shown {msg}", "earlier copy of the state file")
    check(("--phase 2 --gate" in r[2]) == (msg != "by a design record"), f"gone: the way out is named when it is open, shown {msg}", r[2])
    r = call(["report", "--state", state])
    check(r[0] == 0 and "None: no review gate" not in r[1] and "review rounds are missing" in r[1], f"gone: the report says so, shown {msg}", r)
    r = json.loads(call(["report", "--state", state, "--format", "json"])[1])
    check("review_budget" in r.get("missing", ""), f"gone: the JSON report too, shown {msg}", r)
for msg, state in (("a run before its first review", without_block(PLANNED[:1])), ("no phase history", without_block()),
                   ("a tier that need not have reviews", without_block(PLANNED, tier="MINOR")),
                   ("another domain", without_block(PLANNED, domain="soc")),
                   ("a design record of another run", without_block(red={"rules": {"R": {"workflow": "wf-0", "findings": ["2:g:S1"]}}})),
                   ("a design record without findings", without_block(red={"rules": {"R": {"workflow": "wf-1", "findings": []}}})),
                   ("a phase history that is no list", without_block(phase_history="x"))):
    got = [call(["backlog", "check", "--state", state])[0], word(review(state, []))]
    check(got == [0, "PASS"], f"gone: {msg} is no sign of review rounds", got)
# Phase 2 was completed but its reviews were never recorded: recording one now is the way out
for msg, state in (("a run raised from MINOR", without_block(PLANNED, tier_reclassified=True, tier_reclassification_history=[
                        {"from_tier": "MINOR", "to_tier": "STANDARD"}])),
                   ("a run without a working review budget", without_block(PLANNED, left={})),
                   ("in Phase 4, reviewed as Phase 2.5", without_block(PLANNED, current_phase={"number": 4}))):
    phase = "2.5" if "2.5" in msg else "2"
    refused(review(state, [], phase="4", gate="post_qa"), state, raw(state), f"late: {msg}: another phase's round comes later")
    got = [word(review(state, [H1], phase=phase)), word(review(state, [], ["H1"], phase=phase)),
           word(review(state, [], phase="4", gate="post_qa")), call(["backlog", "check", "--state", state])[0]]
    check(got == ["REVISE", "PASS", "PASS", 0], f"late: {msg}: the Phase 2 review is recorded and the run goes on", got)
    check("review rounds are missing" not in call(["report", "--state", state])[1], f"late: {msg}: the report is whole again")
state = without_block(PLANNED, red=RED)
refused(review(state, []), state, raw(state), "late: a Phase 2 round when a design record names a finding", "names the review finding 2:post_architect:S1")
# A state without an id and start time cannot say whose record it is
for red in ({"rules": {"SEC-1": {"workflow": "", "findings": ["2:g:S1"]}}}, "not json"):
    state = without_block(red=red, workflow_id=None)
    edit(state, lambda st: [st.pop(k, None) for k in ("initiated_at", "session_started_at", "started_at", "created_at")])
    got = [call(["backlog", "check", "--state", state])[0], word(review(state, []))]
    check(got == [0, "PASS"], "gone: a design record says nothing about a run without an identity", got)
state = without_block(red="not json")
refused(call(["backlog", "check", "--state", state]), state, raw(state), "gone: a design record that cannot be read", "design-red.json")


def printed(text):
    """The commands of these scripts that a message prints, each between backticks."""
    return re.findall(r"`(python3 [^`]*)`", text)


def run_printed(command, folder, findings=()):
    """Run a printed command in a shell, in another folder than the project, with its placeholders filled in."""
    ff = findings_file(folder, {"findings": list(findings), "resolved": []})
    for name, value in (("<gate>", "post_architect"), ("<agent>", "conductor-kernel:critic"), ("<file>", shlex.quote(ff))):
        command = command.replace(name, value)
    r = subprocess.run(command, shell=True, cwd=ROOT, capture_output=True, text=True, timeout=60, env=clean_env())
    return r.returncode, r.stdout, r.stderr


# The command a refusal prints runs as it stands, also for a project whose path has a space
for source in ("the refused round", "the refused backlog check", "the report", "the JSON report"):
    old = without_block(PLANNED, current_phase={"number": 4})
    folder = os.path.join(os.path.dirname(old), "my project")
    os.mkdir(folder)
    state = shutil.move(old, os.path.join(folder, "conductor-state.json"))
    text = {"the refused round": lambda: review(state, [], phase="4", gate="post_qa")[2],
            "the refused backlog check": lambda: call(["backlog", "check", "--state", state])[2],
            "the report": lambda: call(["report", "--state", state])[1],
            "the JSON report": lambda: json.loads(call(["report", "--state", state, "--format", "json"])[1])["missing"]}[source]()
    cmds = printed(text)
    r = run_printed(cmds[0], folder) if len(cmds) == 1 else ("no command", text)
    check(r[0] == 0 and "REVIEW-BUDGET: PASS" in r[1] and call(["backlog", "check", "--state", state])[0] == 0,
          f"command: the one of {source} runs and the run goes on", r)
    check(0 < text.find("earlier copy of the state file") < text.find("--phase 2 --gate") and "Only if no review" in text,
          f"command: {source} names the earlier copy first, a new round only for a run that never recorded one", text)
# A finding named before the first review: the way out is named only while it is open
for phase, open_ in ((2, True), (3, False), (4, False)):
    state = without_block(red=RED, current_phase={"number": phase})
    text = call(["backlog", "check", "--state", state])[2]
    check(("another id" in text and any(" design " in c and c.endswith("--red") for c in printed(text))) == open_
          and "earlier copy of the state file" in text and "--phase 2 --gate" not in text,
          f"way out: a finding named too early, {'named' if open_ else 'not named'} in Phase {phase}", text)
# Other records of the run that held a review: no fresh round, whatever the phase history says
ROUND = {"gates": {"3:security_impl": {"rounds_used": 1, "status": "stopped"}}, "stopped": {"reason": "S1 (CRITICAL)"}}
CAP = {"kind": "review_rounds", "phase": "3", "gate": "security_impl", "action": "carry_forward", "finding_ids": ["S1"]}


def snapshot(path, kept):
    os.makedirs(os.path.join(os.path.dirname(path), ".conductor-cache"), exist_ok=True)
    with open(os.path.join(os.path.dirname(path), ".conductor-cache", "prior_state.json"), "w", encoding="utf-8") as f:
        f.write(kept if isinstance(kept, str) else json.dumps(kept))
    return path


for msg, state in (("the audit copy of its state", snapshot(without_block(PLANNED), {"workflow_id": "wf-1", "review_budget": ROUND})),
                   ("that copy, without a phase history", snapshot(without_block(), {"workflow_id": "wf-1", "review_budget": ROUND})),
                   ("a cap hit left in the block", without_block(PLANNED, left={"cap_hits": [CAP]})),
                   ("a cap hit, without a phase history", without_block(left={"cap_hits": [CAP]})),
                   ("a carried finding left in the block", without_block(PLANNED, left={"open_items": [
                       {"id": "S1", "phase": "3", "gate": "security_impl", "status": "open"}]}))):
    r = review(state, [])
    refused(r, state, raw(state), f"proof: a fresh Phase 2 round against {msg}", "earlier copy of the state file")
    check("--phase 2 --gate" not in r[2], f"proof: no fresh round is offered against {msg}", r[2])
for msg, state in (("the audit copy of another run", snapshot(without_block(), {"workflow_id": "wf-0", "review_budget": ROUND})),
                   ("an audit copy without a review", snapshot(without_block(), {"workflow_id": "wf-1"})),
                   ("an unreadable audit copy", snapshot(without_block(), "not json")),
                   ("a validation that ran out of time", without_block(left={
                       "open_items": [{"id": "V-1", "phase": "2", "gate": "g", "status": "open"}],
                       "cap_hits": [{"kind": "validation_time", "phase": "2", "gate": "g", "action": "carry_forward", "finding_ids": ["V-1"]}]}))):
    r = review(state, [])
    check(word(r) == "PASS", f"proof: {msg} is none", r)
state = must_fix()
edit(state, lambda st: st["review_budget"].pop("gates"))
r = review(state, [])
refused(r, state, raw(state), "proof: a must-fix left without its gate", "earlier copy of the state file")
state = started(phase=3)
got = [word(review(state, [dict(S1, severity="CRITICAL")], phase="3", gate="security_impl")) for _ in range(3)]
check("STOP" in got, "proof: control, the CRITICAL stopped the run", got)
edit(state, lambda st: (st["review_budget"].pop("gates"), st["review_budget"].update(stopped=None)))
r2 = review(state, [])
refused(r2, state, raw(state), "proof: a CRITICAL that stopped the run, its stop taken out", "earlier copy of the state file")
# The tier is read as record-run.py reads it: a missing or unknown one is not a reason to look away
spec = importlib.util.spec_from_file_location("record_run_tier", os.path.join(ROOT, "scripts", "record-run.py"))
RR = importlib.util.module_from_spec(spec)
spec.loader.exec_module(RR)
for values in ({"tier": "standard"}, {"tier": None}, {"tier": "HUGE"}, {"tier": 3}, {"tier": "STANDARD\n"}, {"tier": "MINOR\n"},
               {"tier": "TRIVIAL"}, {"tier": "minor"}, {"tier": None, "governance": {"conductor_tier": "MINOR"}},
               {"tier": False, "governance": {"conductor_tier": "MAJOR"}}, {"tier": "", "governance": {"conductor_tier": "MINOR"}},
               {"tier": None, "governance": "MINOR"}):
    state = without_block(PLANNED, **values)
    reviewed = RR._tier_of(state_of(state)) in RR.BLOCKING_TIERS
    r = call(["backlog", "check", "--state", state])
    check(r[0] == (2 if reviewed else 0), f"tier: {values} is judged as the design gate judges it", (reviewed, r))
state = without_block(PLANNED)
edit(state, lambda st: st.pop("tier"))
refused(call(["backlog", "check", "--state", state]), state, raw(state), "tier: a state without one", "phase history")
# review_budget: null
state = without_block(PLANNED[:1])
edit(state, lambda st: st.update(review_budget=None))
r = review(state, [])
refused(r, state, raw(state), "null: before the first review", "take the key review_budget out of the state file")
check("earlier copy" not in r[2], "null: before the first review no earlier copy is asked for", r[2])
edit(state, lambda st: st.pop("review_budget"))
check(word(review(state, [])) == "PASS", "null: the advice helps before the first review")
state = without_block(PLANNED)
edit(state, lambda st: st.update(review_budget=None))
r = review(state, [])
refused(r, state, raw(state), "null: after the reviews", "earlier copy of the state file")
check(0 < r[2].find("earlier copy") < r[2].find("take the key review_budget out of the state file") < r[2].find("--phase 2 --gate"),
      "null: after the reviews the earlier copy comes first", r[2])
edit(state, lambda st: st.pop("review_budget"))
cmds = printed(r[2])
r = run_printed(cmds[0], os.path.dirname(state)) if cmds else ("no command", r[2])
check(r[0] == 0, "null: then the printed command runs", r)

# The mark beside the state file: .conductor/runs/review-rounds.json -----------------------
MARKED = {"workflow_id": "wf-1", "initiated_at": "2026-12-20T09:00:00Z"}
CRIT = dict(S1, severity="CRITICAL")


def mark_file(path):
    return os.path.join(os.path.dirname(path), ".conductor", "runs", "review-rounds.json")


def marked(path):
    """The review budget that the mark holds; None without a readable mark."""
    try:
        return state_of(mark_file(path)).get("review_budget")
    except (OSError, ValueError):
        return None


def items_of(block):
    return [(i.get("id"), i.get("status")) for i in block["open_items"]]


def named_run(phase=2, mode="unattended", **values):
    path = started(phase, mode)
    edit(path, lambda st: st.update({**MARKED, **values}))
    return path


def stopped_run():
    path = named_run()
    got = [word(review(path, [CRIT])) for _ in range(2)]
    assert got[-1] == "STOP", got
    return path


def drop(*keys, **values):
    def change(st):
        for k in keys:
            st.pop(k, None)
        st.update(values)
    return change


def older(rounds):
    """Put the state back to the one after `rounds` rounds of a gate."""
    def change(st):
        g = st["review_budget"]["gates"]["2:post_architect"]
        g.update(rounds_used=rounds, history=g["history"][:rounds], status="open")
        st["review_budget"].update(stopped=None, cap_hits=[], escalations=[], open_items=[])
    return change


def back(path, text, msg, decision):
    """The command a refusal prints puts the block back; the run then is where it was."""
    kept, cmds = marked(path), [c for c in printed(text) if " restore " in c]
    r = run_printed(cmds[0], os.path.dirname(path)) if cmds else ("no command", text)
    check(r[0] == 0 and kept is not None and budget(path) == kept, f"{msg}: the printed command puts the rounds back", r)
    r = review(path, [])
    check(word(r) == decision, f"{msg}: then the run is where it was ({decision})", r)


for msg, change in (("the block is gone, Phase 2 completed", drop("review_budget", phase_history=PLANNED)),
                    ("the block is gone, no phase history", drop("review_budget")),
                    ("the block is gone, tier MINOR", drop("review_budget", tier="MINOR")),
                    ("the block is gone, another domain", drop("review_budget", domain="soc")),
                    ("the block and the workflow id are gone", drop("review_budget", "workflow_id")),
                    ("an empty block", drop(review_budget={})), ("null", drop(review_budget=None)),
                    ("the stop is null", lambda st: st["review_budget"].update(stopped=None)),
                    ("the stop is taken out", lambda st: st["review_budget"].pop("stopped")),
                    ("an older copy with one round", older(1))):
    state = stopped_run()
    edit(state, change)
    before = raw(state)
    r = review(state, [])
    refused(r, state, before, f"mark: a round after a CRITICAL stop, {msg}", "review-rounds.json")
    refused(call(["backlog", "check", "--state", state]), state, before, f"mark: backlog check, {msg}", "review-rounds.json")
    out = call(["report", "--state", state])
    check(out[0] == 0 and "review rounds are missing" in out[1], f"mark: the report says so, {msg}", out)
    back(state, r[2], f"mark: {msg}", "STOP")

# Fewer rounds without a stop, and the other commands that write
state = named_run()
review(state, [H1])
first = raw(state)
review(state, [H1])
with open(state, "wb") as f:
    f.write(first)
r = review(state, [])
refused(r, state, first, "mark: an older copy of a run that is not stopped", "review-rounds.json")
back(state, r[2], "mark: an older copy of a run that is not stopped", "CARRY_FORWARD")
state = named_run(mode="attended")
review(state, [H1, {"id": "L1", "severity": "LOW", "title": "typo"}], CONDUCTOR_REVIEW_BACKLOG_SEVERITIES="LOW")
review(state, [H1])
esc = budget(state)["escalations"][-1]["id"]
pending = raw(state)
ANSWER = ["answer", "--state", state, "--escalation", esc, "--question", "What now?", "--decision"]
r = call(ANSWER + ["stop_run", "--operator-verbatim", "stop it"])
check(r[0] == 0 and marked(state) == budget(state) and budget(state)["stopped"], "mark: a person's stop reaches the mark", r)
with open(state, "wb") as f:
    f.write(pending)
for msg, args in (("an answer", ANSWER + ["accept_open_items", "--operator-verbatim", "go on"]),
                  ("closing a backlog item", ["backlog", "close", "--state", state, "--id", "BL-1", "--resolution", "fixed", "--evidence", "abc"]),
                  ("a validation", ["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "v", "--", "touch",
                                    os.path.join(os.path.dirname(state), "started")])):
    refused(call(args), state, pending, f"mark: {msg} on a copy from before the stop", "review-rounds.json")
check(not os.path.exists(os.path.join(os.path.dirname(state), "started")), "mark: that validator is not started")
state = named_run()
review(state, [H1])
edit(state, drop("review_budget"))
before = raw(state)
r = call(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "v", "--budget", "1", "--", "sleep", "5"])
check(r[0] == 2 and raw(state) == before, "mark: a validation of a run whose rounds are lost records nothing", r)
state = named_run(tier="CRITICAL")
r = call(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", "critic", "--findings",
          findings_file(os.path.dirname(state), {"findings": []})])
r = rb(["run", "--state", state, "--phase", "2", "--gate", "g", "--label", "v", "--budget", "1", "--", "sleep", "5"])
check(r[0] == 124 and "STOP" in r[1] and (marked(state) or {}).get("stopped"), "mark: the stop of a validation reaches the mark", r)
edit(state, drop("review_budget"))
refused(review(state, []), state, raw(state), "mark: that stop taken out", "review-rounds.json")

# What an ordinary run does keeps the mark in step, and none of it is refused
state, steps = named_run(), []
for kind, args in (("round 1", dict(findings=[S1])), ("the repair round is given", dict(findings=[S1])),
                   ("the finding becomes a must-fix", dict(findings=[S1])), ("a closing review that fails", dict(findings=[S1], closing=True)),
                   ("a closing review that confirms the fix", dict(resolved=["S1"], closing=True))):
    if args.get("closing"):
        moved(state, 4)
    r = review(state, **args)
    check(word(r) not in ("REFUSED", "STOP") and marked(state) == budget(state)
          and call(["backlog", "check", "--state", state])[0] == 0, f"mark: in step after {kind}", r)
check(items(state) == {"S1": "resolved"}, "mark: control, the must-fix is closed", items(state))
state = named_run(mode="attended")
for _ in range(2):
    review(state, [H1])
r = call(["answer", "--state", state, "--escalation", "ESC-1", "--decision", "authorize_extra_round", "--question", "What now?",
          "--operator-verbatim", "one more round"])
check(r[0] == 0 and marked(state) == budget(state), "mark: in step after a person allows a round", r)
r = review(state, [], ["H1"])
check(word(r) == "PASS" and marked(state) == budget(state), "mark: and after that round", r)
state = named_run()
review(state, [{"id": "L1", "severity": "LOW", "title": "typo"}], CONDUCTOR_REVIEW_BACKLOG_SEVERITIES="LOW")
r = call(["backlog", "close", "--state", state, "--id", "BL-1", "--resolution", "fixed", "--evidence", "abc"])
check(r[0] == 0 and marked(state) == budget(state), "mark: in step after a backlog item is closed", r)

# Runs that must stay open
state = named_run(tier="MINOR", phase_history=PLANNED)
check(call(["backlog", "check", "--state", state])[0] == 0, "mark: a MINOR run has none and is not refused")
edit(state, drop(tier="STANDARD"))
check(word(review(state, [])) == "PASS", "mark: raised to STANDARD, its Phase 2 review is recorded")
for msg, values in (("a new id and start time", {"workflow_id": "wf-2", "initiated_at": "2026-12-21T09:00:00Z"}),
                    ("a new id", {"workflow_id": "wf-2"}), ("a new start time and the project's id", {"initiated_at": "2026-12-21T09:00:00Z"})):
    state = stopped_run()
    edit(state, drop("review_budget", **values))
    r = review(state, [])
    check(word(r) == "PASS" and marked(state) == budget(state), f"mark: a new run in the same project, {msg}", r)
state = named_run(phase=3)
review(state, [H1], phase="3", gate="g")
if os.path.exists(mark_file(state)):
    os.unlink(mark_file(state))
r = review(state, [H1], phase="3", gate="g")
check(word(r) == "REVISE" and marked(state) == budget(state), "mark: a run started without one goes on and gets it", r)
state = stopped_run()
if os.path.exists(mark_file(state)):
    os.unlink(mark_file(state))
check(word(review(state, [])) == "STOP" and marked(state) == budget(state), "mark: a run stopped without one gets it at the next round")
state = named_run(session_started_at="2026-12-20T09:00:00Z")
review(state, [H1])
edit(state, drop(session_started_at="2026-12-22T09:00:00Z", run_mode={"mode": "attended"}))
r = review(state, [], ["H1"])
check(word(r) == "PASS", "mark: a resumed run goes on", r)
edit(state, drop("review_budget"))
refused(review(state, []), state, raw(state), "mark: a resumed run that lost its rounds", "review-rounds.json")
state = named_run(phase=3)
ff = findings_file(os.path.dirname(state), {"findings": [H1]})
procs = [subprocess.Popen([sys.executable, SCRIPT, "round", "--state", state, "--phase", "3", "--gate", "g", "--reviewer", "critic",
                           "--findings", ff], stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=clean_env()) for _ in range(5)]
got = [(x.communicate(timeout=120)[1].decode(), x.returncode) for x in procs]
check(all(rc in (10, 11) and not err for err, rc in got) and marked(state) == budget(state), "mark: parallel rounds keep it in step", got)
state = started()
review(state, [H1])
check(not os.path.exists(mark_file(state)), "mark: a state without id and start time gets none")
state = named_run()
subprocess.run(["git", "init", "-q", os.path.dirname(state)], check=True)
review(state, [H1])
r = subprocess.run(["git", "-C", os.path.dirname(state), "status", "--porcelain", "-uall"], capture_output=True, text=True)
check(os.path.exists(mark_file(state)) and ".conductor/" not in r.stdout, "mark: git does not see it", r.stdout)

# A mark that cannot be read or written
for msg, spoil in (("no JSON", "not json"), ("nested too deeply", "[" * 200000), ("another form", '{"format": 1}'),
                   ("a review budget of another form", json.dumps({"run": MARKED, "review_budget": []})),
                   *((name, json.dumps({"run": {**MARKED, **run} if run != {} else {}, "review_budget": block})) for name, run, block in (
                       ("no name of a run", {}, {"gates": {}}), ("an id that is a number", {"workflow_id": 5}, {"gates": {}}),
                       ("an id that is empty", {"workflow_id": ""}, {"gates": {}}), ("a start time that is a list", {"initiated_at": []}, {"gates": {}}),
                       ("an empty review budget", MARKED, {}), ("gates that are a list", MARKED, {"gates": []}),
                       ("a gate that is text", MARKED, {"gates": {"2:g": "x"}}),
                       ("a gate without its rounds", MARKED, {"gates": {"2:g": {"status": "open"}}}),
                       ("a stop without a reason", MARKED, {"gates": {}, "stopped": {}}),
                       ("open items that are text", MARKED, {"gates": {}, "open_items": "x"}),
                       ("a severity that is a list", MARKED, {"gates": {}, "open_items": [{"id": "A", "severity": []}]})))):
    state = named_run()
    review(state, [H1])
    os.makedirs(os.path.dirname(mark_file(state)), exist_ok=True)
    with open(mark_file(state), "w", encoding="utf-8") as f:
        f.write(spoil)
    edit(state, drop("review_budget"))
    r = review(state, [])
    refused(r, state, raw(state), f"mark: unreadable ({msg}) and no rounds in the state", "review-rounds.json")
    check("delete" in r[2] and "Traceback" not in r[2], f"mark: unreadable ({msg}), the way out is named", r[2])
    os.unlink(mark_file(state))
    check(word(review(state, [])) == "PASS", f"mark: unreadable ({msg}), and it works")
    with open(mark_file(state), "w", encoding="utf-8") as f:
        f.write(spoil)
    r = review(state, [H1])
    check(word(r) in ("REVISE", "CARRY_FORWARD") and "review-rounds.json" in r[2] and marked(state) == budget(state),
          f"mark: unreadable ({msg}), a state with rounds goes on, says so and writes it anew", r)
if os.geteuid() != 0:
    state = named_run()
    review(state, [H1])
    runs = os.path.dirname(mark_file(state))
    os.makedirs(runs, exist_ok=True)
    kept = marked(state)
    os.chmod(runs, 0o500)
    r = review(state, [H1])
    check(word(r) == "CARRY_FORWARD" and "WARNING" in r[2] and "review-rounds.json" in r[2] and marked(state) == kept,
          "mark: a read-only runs folder: the round counts and the missing mark is said", r)
    r = review(state, [], phase="4", gate="post_qa")
    check(word(r) == "PASS" and "WARNING" in r[2], "mark: a mark left behind does not refuse the run", r)
    os.chmod(runs, 0o700)
    edit(state, lambda st: st["review_budget"]["gates"].update({"2:post_architect": "x"}))
    r = call(["restore", "--state", state])
    check(r[0] == 2 and "holds more" in r[2], "restore: a mark that was left behind never replaces later rounds", r)
state = named_run()
other = tempfile.mkdtemp(prefix="review-budget-test.")
TMP.append(other)
os.symlink(other, os.path.join(os.path.dirname(state), ".conductor"))
r = review(state, [H1])
check(word(r) == "REVISE" and "WARNING" in r[2] and os.listdir(other) == [], "mark: nothing is written through a linked folder", r)

# A mark of another run says nothing here, whatever it holds
for msg, run, block in (("whole", {"workflow_id": "wf-9"}, {"gates": {}}), ("damaged", {"workflow_id": "wf-9"}, {}),
                        ("only a start time of its own", {"initiated_at": "2026-12-01T00:00:00Z"}, {"gates": {}})):
    state = named_run()
    os.makedirs(os.path.dirname(mark_file(state)))
    with open(mark_file(state), "w", encoding="utf-8") as f:
        json.dump({"run": {**MARKED, **run}, "review_budget": block}, f)
    r = review(state, [])
    check(word(r) == "PASS" and "review-rounds.json" not in r[2] and marked(state) == budget(state), f"mark: of another run ({msg})", r)

# An open item of a validation that ran out of time goes with the block too
LATE = ["run", "--phase", "2", "--gate", "g", "--label", "v", "--budget", "1", "--", "sleep", "5"]
for msg, rounds, change in (("the block is gone", 0, drop("review_budget")), ("the block is gone, after a round", 1, drop("review_budget")),
                            ("the open items are gone", 1, lambda st: st["review_budget"].update(open_items=[], cap_hits=[])),
                            ("one of two is gone", 1, lambda st: [st["review_budget"][k].pop() for k in ("open_items", "cap_hits")])):
    state = named_run(tier="STANDARD")
    for _ in range(rounds):
        review(state, [])
    for _ in range(2 if "two" in msg else 1):
        r = rb(LATE[:1] + ["--state", state] + LATE[1:])
    held = len(budget(state)["open_items"])
    check(r[0] == 124 and "STOP" not in r[1] and held and marked(state) == budget(state), f"item: control, {msg}", r)
    edit(state, change)
    before = raw(state)
    r = review(state, [])
    refused(r, state, before, f"item: {msg}", "review-rounds.json")
    back(state, r[2], f"item: {msg}", "PASS")
    check(len(budget(state)["open_items"]) == held, f"item: {msg}: it is open again", budget(state))
state = named_run()
for _ in range(3):
    review(state, [S1])
with open(mark_file(state), "rb") as f:
    behind = f.read()
moved(state, 4)
review(state, resolved=["S1"], closing=True, findings=[])
with open(mark_file(state), "wb") as f:
    f.write(behind)
r = call(["backlog", "check", "--state", state])
check(r[0] == 0 and items(state) == {"S1": "resolved"} and items_of(marked(state)) != items_of(budget(state)),
      "item: one that was closed since the mark is not missed", r)

# Damage that gave a traceback, and a report that made a folder
for wrong in ({}, []):
    state = named_run()
    for _ in range(3):
        review(state, [S1])
    edit(state, lambda st: st["review_budget"]["open_items"][0].update(severity=wrong))
    refused(rb(["backlog", "check", "--state", state]), state, raw(state), f"severity: an open item with {wrong!r}", "open_items entry 1")
    edit(state, lambda st: st["review_budget"].update(stopped={"reason": "x"}))
    r = rb(["report", "--state", state])
    check(r[0] == 0 and "Traceback" not in r[2], f"severity: the report of an open item with {wrong!r}", r)
nowhere = os.path.join(os.path.dirname(state), "nowhere")
for args in (["report"], ["backlog", "check"], ["restore"]):
    r = call(args + ["--state", os.path.join(nowhere, "conductor-state.json")])
    check(r[0] == 2 and "Traceback" not in r[2] and not os.path.exists(nowhere), f"folder: {args[0]} does not make a missing one", r)

# The process ends between the two writes (or before, or after them)
REPLACE = os.replace


def broken(where, action, error=SystemExit):
    """Run `action`; the process ends (or a write fails) when the named file is about to be put in place."""
    def put_in_place(src, dst, **kw):
        if os.path.basename(dst) == where:
            raise error("crash")
        return REPLACE(src, dst, **kw)
    os.replace = put_in_place
    try:
        return action()
    finally:
        os.replace = REPLACE


for where in ("conductor-state.json", "review-rounds.json"):
    for msg, prior, found, again in (("an ordinary round", 0, H1, ("REVISE",)), ("the round at the cap", 1, H1, ("CARRY_FORWARD",)),
                                     ("the round that stops the run", 1, CRIT, ("STOP",))):
        state = named_run()
        for _ in range(prior):
            review(state, [found])
        r = broken(where, lambda: review(state, [found]))
        check(r[0] == "crash" and not r[1], f"crash: control, {msg} broke off at {where}", r)
        written = where != "conductor-state.json"
        used = budget(state).get("gates", {}).get("2:post_architect", {}).get("rounds_used", 0)
        check(used == prior + written, f"crash: {msg}, {where}: control, what the state holds", used)
        check(call(["backlog", "check", "--state", state])[0] == 0, f"crash: {msg}, {where}: the run is not refused")
        want = again if not written else {"REVISE": ("CARRY_FORWARD",)}.get(again[0], again)
        r = review(state, [found])
        check(word(r) in want and marked(state) == budget(state), f"crash: {msg}, {where}: the next round decides, the mark is in step", r)
        if found is CRIT:
            edit(state, drop("review_budget"))
            refused(review(state, []), state, raw(state), f"crash: {msg}, {where}: the stop holds without the block", "review-rounds.json")
state = named_run()
review(state, [CRIT])
r = broken("conductor-state.json", lambda: review(state, [CRIT]), OSError)
check(word(r) == "STOP" and not budget(state).get("stopped"), "unwritten: control, a stop the state could not take", r)
r = review(state, [])
refused(r, state, raw(state), "unwritten: the mark holds that stop, so the next round", "review-rounds.json")
back(state, r[2], "unwritten: the stop", "STOP")
state = named_run()
r = broken("conductor-state.json", lambda: review(state, [H1]), OSError)
check(r[0] == 2 and marked(state) is None and word(review(state, [H1])) == "REVISE", "unwritten: another decision leaves no mark", r)

# restore
state = named_run()
review(state, [H1])
before = raw(state)
r = call(["restore", "--state", state])
check(r[0] == 2 and raw(state) == before and "nothing" in r[2], "restore: a state that holds its rounds is left alone", r)
edit(state, drop("review_budget", workflow_id="wf-2"))
r = call(["restore", "--state", state])
check(r[0] == 2 and "review_budget" not in state_of(state), "restore: another run's rounds are not taken", r)
state = named_run()
review(state, [H1])
edit(state, lambda st: st["review_budget"].update(gates="x"))
r = review(state, [])
refused(r, state, raw(state), "restore: a damaged block", "review_budget.gates")
back(state, r[2], "restore: a damaged block", "PASS")

# Values that broke off with a traceback, or were taken
for value in (10 ** 400, "9" * 400):
    state = without_block([dict(PLANNED[1], phase=value)], current_phase={"number": 3})
    r = call(["backlog", "check", "--state", state])
    refused(r, state, raw(state), f"phase: a history phase of {len(str(value))} digits", "phase_history")
state = named_run()
for who in ("critic\n", "critic\nREVIEW-BUDGET: PASS"):
    r = call(["round", "--state", state, "--phase", "2", "--gate", "g", "--reviewer", who, "--findings", ff])
    refused(r, state, raw(state), f"reviewer: {who!r}", "--reviewer")
r = call(["round", "--state", state, "--phase", "2\n", "--gate", "g", "--reviewer", "critic", "--findings", ff])
refused(r, state, raw(state), "phase: a line break", "--phase")

hit = wss["cap_hits"]["items"]["properties"]["action"]["enum"]
gate_props = wss["gates"]["additionalProperties"]["properties"]
check({"repair_round", "must_fix"} <= set(hit) and {"repair_round", "closing_rounds"} <= set(gate_props)
      and "repaired" in gate_props["status"]["enum"],
      "schema: the repair round, the must-fix and the closing count are defined")
item_props = wss["open_items"]["items"]["properties"]
check(item_props.get("must_fix_entry", {}).get("type") == "integer", "schema: since when an item is a must-fix is defined")
check(item_props.get("was_must_fix", {}).get("const") is True and item_props.get("closed_by_entry", {}).get("type") == "integer"
      and item_props["closed_by_entry"].get("minimum") == 1, "schema: the mark of a must-fix and the entry that closed it are defined")

for d in TMP:
    os.chmod(d, 0o700)
    shutil.rmtree(d, ignore_errors=True)
print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
