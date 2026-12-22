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

Every case works on a temp copy of a state file; nothing outside temp dirs is written.
Usage: python3 tests/test-review-budget.py      Exit 0 = all pass.
"""

import fcntl
import hashlib
import importlib.util
import json
import os
import re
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

for d in TMP:
    os.chmod(d, 0o700)
    shutil.rmtree(d, ignore_errors=True)
print(f"\n{PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
