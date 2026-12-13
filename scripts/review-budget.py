#!/usr/bin/env python3
"""review-budget.py - round caps for review loops and wall-clock budgets for external validations.

A conductor review loop is: an agent produces a deliverable, a reviewer (critic, CISO, QA review,
Gemini validator ...) reviews it, the agent fixes the blocking findings, the reviewer reviews
again. Nothing used to bound that loop, and nothing bounded how long one external validation
could take. This script is the bound. The conductor calls it; it decides, records the decision in
conductor-state.json, and the decision is the same every time for the same inputs.

Subcommands

  round   Record one review round of one gate and say what happens next.
            review-budget.py round --state conductor-state.json --phase 2 --gate post_architect \\
                --reviewer conductor-kernel:critic --findings blocking.json
          The findings file is a JSON list (or {"findings": [...]}) of the BLOCKING findings of
          this round: objects with any of id, severity, category, title, source, security.
          An empty list means the reviewer approved.
          First stdout line, and exit status:
            REVIEW-BUDGET: PASS           0   no blocking finding; the gate closes
            REVIEW-BUDGET: REVISE        10   blocking findings, rounds left: fix and review again
            REVIEW-BUDGET: CARRY_FORWARD 11   cap reached; findings recorded as open items that
                                              go into the final report; the phase continues
            REVIEW-BUDGET: STOP          20   cap reached with a stop-level finding: any CRITICAL
                                              finding, or a security-critical one (or the run was
                                              already stopped): the run stops, reason given
          A gate that has reached its cap never returns REVISE again. A later review of a
          carried-forward gate still has its findings read: new ones become open items (another
          cap hit), and a new stop-level one stops the run.

  run     Run one external validation under its wall-clock budget.
            review-budget.py run --state conductor-state.json --phase 2 --gate post_architect \\
                --label gemini:conductor-architect -- bash <kernel>/scripts/agy-print.sh prompt.txt
          The command runs in its own process group with stdin closed and its output in files
          (never a pipe a leftover child could hold open). Its stdout and stderr are passed on.
          At the budget the whole group, and every descendant found before the kill, gets SIGTERM,
          then SIGKILL after a short grace. Leftover descendants are removed after a normal exit
          too. A timeout prints a VERDICT: ERROR block, records a cap hit, and exits 124. The
          command's own report of a budget timeout (a line "BUDGET: validation exceeded its
          wall-clock budget of N s", printed by agy-print.sh and gemini-review.sh) is recorded the
          same way. Tiers MAJOR and CRITICAL stop the run on a validation timeout (an independent
          validation must not disappear silently at the highest tiers); lower tiers carry it
          forward.
          That report is believed only together with a non-zero exit: a validator that exits 0
          gave a verdict, whatever its output says. If the runner itself gets SIGTERM, SIGINT or
          SIGHUP, it kills the validator's group, records the cap hit and exits 124 as well. Keep
          the budget below any limit the caller puts on the runner (Claude Code's Bash tool stops
          a foreground command after at most 600 s; the 300 s default fits inside it).

  report  Print the open items, cap hits and stop reason for the final report.
            review-budget.py report --state conductor-state.json [--format md|json]

  config  Print the effective caps and where each value came from.

Configuration (no new mechanism: the kernel's lib/budget-defaults.yaml holds the defaults, and
environment variables - set in the "env" block of a Claude Code settings.json, like every other
CONDUCTOR_* setting - override them):

  CONDUCTOR_REVIEW_MAX_ROUNDS           review rounds per gate, every phase (1-20)
  CONDUCTOR_REVIEW_MAX_ROUNDS_P<phase>  the same for one phase; "." in the phase becomes "_"
                                        (CONDUCTOR_REVIEW_MAX_ROUNDS_P3, ..._P2_5)
  CONDUCTOR_VALIDATION_BUDGET_SECONDS   wall-clock budget of one external validation (1-3600)

Precedence for a phase: per-phase env, then global env, then the per-phase file value, then the
file's global value. An invalid value is an error (exit 2), never silently replaced by a default.

Audit trail: every decision lands in conductor-state.json under "review_budget" (gates, open_items,
cap_hits, stopped). Every cap hit is appended to review_budget.cap_hits, which the kernel's
audit_emitter.py turns into review_cap_hit / review_cap_stop events; the emitter is run right
after each write so an enabled audit sink receives the event at once.

Exit 2: usage, configuration or state error. Python 3.8+, standard library only.
"""

import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone

HERE = os.path.dirname(os.path.abspath(__file__))
KERNEL_ROOT = os.path.dirname(HERE)
DEFAULTS_FILE = os.path.join(KERNEL_ROOT, "lib", "budget-defaults.yaml")
EMITTER = os.path.join(KERNEL_ROOT, "hooks", "scripts", "lib", "audit_emitter.py")

# Used only when lib/budget-defaults.yaml has no review_budget section (an operator-replaced file
# from before this feature). tests/test-review-budget.py asserts they equal the shipped file.
BUILTIN = {
    "max_review_rounds": 2,
    "max_review_rounds_by_phase": {"3": 3, "3.5": 3, "4": 3},
    "validation_budget_seconds": 300,
    "stop_severities": ["CRITICAL"],
    "security_stop_severities": ["CRITICAL", "HIGH"],
    "security_categories": ["security", "auth", "authn", "authz", "access-control", "crypto",
                            "secrets", "injection", "supply-chain", "privacy"],
    "security_sources": ["ciso", "security", "pentest", "pentest-coordinator", "llm-security",
                         "supply-chain-security", "secrets-lifecycle"],
}

ROUNDS_RANGE = (1, 20)
BUDGET_RANGE = (1, 3600)
KILL_GRACE_SECONDS = 3
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
TIERS = ("TRIVIAL", "MINOR", "STANDARD", "MAJOR", "CRITICAL")
STOP_TIERS_ON_VALIDATION_TIMEOUT = ("MAJOR", "CRITICAL")
PHASE_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}$")
BUDGET_LINE_RE = re.compile(r"^BUDGET: validation exceeded its wall-clock budget of [0-9]+ s$", re.M)

EXIT = {"PASS": 0, "REVISE": 10, "CARRY_FORWARD": 11, "STOP": 20}


class UsageError(Exception):
    pass


class Interrupted(Exception):
    """The runner itself was told to stop (SIGTERM, SIGINT or SIGHUP) while a validation ran."""

    def __init__(self, signum):
        super().__init__(signum)
        self.signum = signum


def _raise_interrupted(signum, _frame):
    raise Interrupted(signum)


def now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ---------------------------------------------------------------- configuration

def _scalar(raw, lineno):
    v = raw.strip()
    if v.startswith("[") and v.endswith("]"):
        inner = v[1:-1].strip()
        return [] if not inner else [_scalar(p, lineno) for p in inner.split(",")]
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    if re.fullmatch(r"-?[0-9]+", v):
        return int(v)
    if re.fullmatch(r"-?[0-9]+\.[0-9]+", v):
        return float(v)
    if v in ("true", "false"):
        return v == "true"
    if not v or v[0] in "[]{}&*!|>%@`" or ": " in v:
        raise UsageError(f"{DEFAULTS_FILE}:{lineno}: unsupported YAML value {v!r}")
    return v


def parse_simple_yaml(text):
    """The YAML subset budget-defaults.yaml uses: nested mappings by two-space indentation,
    scalars, quoted keys and one-line [a, b] lists. Anything else is an error, not a guess."""
    root = {}
    stack = [(-1, root)]
    for lineno, line in enumerate(text.splitlines(), 1):
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        body = re.sub(r"\s+#.*$", "", line.rstrip())
        indent = len(body) - len(body.lstrip(" "))
        if "\t" in body[:indent + 1] or indent % 2:
            raise UsageError(f"{DEFAULTS_FILE}:{lineno}: indent with an even number of spaces")
        m = re.fullmatch(r"\s*(\"[^\"]+\"|'[^']+'|[A-Za-z0-9_.-]+):(?:\s+(.*))?", body)
        if not m:
            raise UsageError(f"{DEFAULTS_FILE}:{lineno}: expected 'key: value', got {body.strip()!r}")
        key = m.group(1).strip("\"'")
        while stack and stack[-1][0] >= indent:
            stack.pop()
        if not stack:
            raise UsageError(f"{DEFAULTS_FILE}:{lineno}: bad indentation")
        parent = stack[-1][1]
        if m.group(2) is None or m.group(2) == "":
            child = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _scalar(m.group(2), lineno)
    return root


def _int_in(value, rng, what):
    if isinstance(value, bool) or not isinstance(value, int) or not rng[0] <= value <= rng[1]:
        raise UsageError(f"{what} must be an integer from {rng[0]} to {rng[1]}, got {value!r}")
    return value


def _env_int(name, rng):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return None
    if not re.fullmatch(r"[0-9]+", raw.strip()):
        raise UsageError(f"{name} must be an integer from {rng[0]} to {rng[1]}, got {raw!r}")
    return _int_in(int(raw.strip()), rng, name)


def load_config():
    """Return (config, sources). Raises UsageError on any invalid value."""
    file_cfg = {}
    if os.path.exists(DEFAULTS_FILE):
        with open(DEFAULTS_FILE, encoding="utf-8") as f:
            parsed = parse_simple_yaml(f.read())
        rb = parsed.get("review_budget")
        if rb is not None and not isinstance(rb, dict):
            raise UsageError(f"{DEFAULTS_FILE}: review_budget must be a mapping")
        file_cfg = rb or {}
    cfg, src = {}, {}
    for key, value in BUILTIN.items():
        if key in file_cfg:
            cfg[key], src[key] = file_cfg[key], DEFAULTS_FILE
        else:
            cfg[key], src[key] = value, "built-in"
    _int_in(cfg["max_review_rounds"], ROUNDS_RANGE, "review_budget.max_review_rounds")
    _int_in(cfg["validation_budget_seconds"], BUDGET_RANGE, "review_budget.validation_budget_seconds")
    if not isinstance(cfg["max_review_rounds_by_phase"], dict):
        raise UsageError("review_budget.max_review_rounds_by_phase must be a mapping")
    cfg["max_review_rounds_by_phase"] = {str(k): v for k, v in cfg["max_review_rounds_by_phase"].items()}
    for phase, v in cfg["max_review_rounds_by_phase"].items():
        if not PHASE_RE.match(phase):
            raise UsageError(f"review_budget.max_review_rounds_by_phase: bad phase {phase!r}")
        _int_in(v, ROUNDS_RANGE, f"review_budget.max_review_rounds_by_phase.{phase}")
    for key in ("stop_severities", "security_stop_severities", "security_categories", "security_sources"):
        if not isinstance(cfg[key], list) or not all(isinstance(x, str) for x in cfg[key]):
            raise UsageError(f"review_budget.{key} must be a list of strings")
    cfg["stop_severities"] = [s.upper() for s in cfg["stop_severities"]]
    cfg["security_stop_severities"] = [s.upper() for s in cfg["security_stop_severities"]]
    cfg["security_categories"] = [s.lower() for s in cfg["security_categories"]]
    cfg["security_sources"] = [s.lower() for s in cfg["security_sources"]]

    env_rounds = _env_int("CONDUCTOR_REVIEW_MAX_ROUNDS", ROUNDS_RANGE)
    if env_rounds is not None:
        cfg["max_review_rounds"], src["max_review_rounds"] = env_rounds, "env CONDUCTOR_REVIEW_MAX_ROUNDS"
        # The operator's global setting outranks the file's per-phase values.
        cfg["max_review_rounds_by_phase"] = {}
        src["max_review_rounds_by_phase"] = "cleared by env CONDUCTOR_REVIEW_MAX_ROUNDS"
    env_budget = _env_int("CONDUCTOR_VALIDATION_BUDGET_SECONDS", BUDGET_RANGE)
    if env_budget is not None:
        cfg["validation_budget_seconds"] = env_budget
        src["validation_budget_seconds"] = "env CONDUCTOR_VALIDATION_BUDGET_SECONDS"
    for name in sorted(os.environ):
        m = re.fullmatch(r"CONDUCTOR_REVIEW_MAX_ROUNDS_P([0-9]+(?:_[0-9]+)?)", name)
        if m:
            phase = m.group(1).replace("_", ".")
            value = _env_int(name, ROUNDS_RANGE)
            if value is not None:
                cfg["max_review_rounds_by_phase"][phase] = value
                src[f"max_review_rounds_by_phase.{phase}"] = f"env {name}"
    return cfg, src


def rounds_cap(cfg, phase):
    return cfg["max_review_rounds_by_phase"].get(phase, cfg["max_review_rounds"])


# ---------------------------------------------------------------- state

def _lock(state_path):
    cache = os.path.join(os.path.dirname(os.path.abspath(state_path)), ".conductor-cache")
    os.makedirs(cache, exist_ok=True)
    fd = os.open(os.path.join(cache, "review-budget.lock"), os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    return fd


def load_state(state_path):
    try:
        with open(state_path, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        raise UsageError(f"state file not found: {state_path}")
    except ValueError as e:
        raise UsageError(f"state file is not valid JSON: {state_path}: {e}")
    if not isinstance(state, dict):
        raise UsageError(f"state file is not a JSON object: {state_path}")
    return state


def save_state(state_path, state):
    state["last_updated"] = now()
    d = os.path.dirname(os.path.abspath(state_path))
    try:
        mode = os.stat(state_path).st_mode & 0o777
    except OSError:
        mode = 0o600
    fd, tmp = tempfile.mkstemp(prefix=".conductor-state.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(state, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, state_path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run_emitter(state_path):
    """Hand the new cap hits to the audit emitter now: a write from this script is not an
    Edit/Write tool call, so the PostToolUse hook does not see it. Fail-open, like the emitter."""
    if not os.path.isfile(EMITTER):
        return
    try:
        r = subprocess.run([sys.executable, EMITTER, state_path], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if r.stderr:
            sys.stderr.write(r.stderr.decode("utf-8", "replace"))
    except (OSError, subprocess.SubprocessError) as e:
        print(f"review-budget: audit emitter not run: {e}", file=sys.stderr)


def budget_block(state, cfg):
    rb = state.get("review_budget")
    if not isinstance(rb, dict):
        rb = {}
        state["review_budget"] = rb
    rb.setdefault("gates", {})
    rb.setdefault("open_items", [])
    rb.setdefault("cap_hits", [])
    rb.setdefault("stopped", None)
    rb["config"] = {
        "max_review_rounds": cfg["max_review_rounds"],
        "max_review_rounds_by_phase": dict(cfg["max_review_rounds_by_phase"]),
        "validation_budget_seconds": cfg["validation_budget_seconds"],
        "stop_severities": list(cfg["stop_severities"]),
        "security_stop_severities": list(cfg["security_stop_severities"]),
    }
    return rb


# ---------------------------------------------------------------- findings

def load_findings(path, gate, round_no):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError) as e:
        raise UsageError(f"findings file unreadable or not JSON: {path}: {e}")
    if isinstance(data, dict):
        data = data.get("findings")
    if not isinstance(data, list):
        raise UsageError("findings must be a JSON list or an object with a 'findings' list")
    out = []
    for i, f in enumerate(data, 1):
        if not isinstance(f, dict):
            raise UsageError(f"finding {i} is not a JSON object")
        if f.get("blocking") is False:
            continue
        sev = str(f.get("severity") or "").upper()
        out.append({
            "id": str(f.get("id") or f"{gate}-r{round_no}-{i}")[:120],
            # An unknown or missing severity is treated as HIGH: a blocker of unknown weight is
            # not allowed to slip under the security-critical bar.
            "severity": sev if sev in SEVERITIES else "HIGH",
            "category": str(f.get("category") or "")[:60],
            "title": str(f.get("title") or f.get("summary") or "")[:300],
            "source": str(f.get("source") or "")[:80],
            "security": f.get("security") is True,
        })
    return out


def stops_run(finding, cfg, reviewer):
    """A blocking finding that stops the run at the cap instead of being carried forward:
    any finding whose severity is in stop_severities (CRITICAL by default, whatever its
    category), or a security-critical one."""
    return finding["severity"] in cfg["stop_severities"] or is_security_critical(finding, cfg, reviewer)


def is_security_critical(finding, cfg, reviewer):
    if finding["severity"] not in cfg["security_stop_severities"]:
        return False
    if finding["security"] or finding["category"].lower() in cfg["security_categories"]:
        return True
    for who in (finding["source"], reviewer):
        short = who.lower().rsplit(":", 1)[-1]
        if short in cfg["security_sources"]:
            return True
    return False


# ---------------------------------------------------------------- round

def cmd_round(a):
    cfg, _ = load_config()
    for value, what in ((a.phase, "--phase"), (a.gate, "--gate"), (a.reviewer, "--reviewer")):
        _check_name(value, what)
    fd = _lock(a.state)
    try:
        state = load_state(a.state)
        rb = budget_block(state, cfg)
        if rb["stopped"]:
            s = rb["stopped"]
            print("REVIEW-BUDGET: STOP")
            print(f"REASON: the run was stopped at {s.get('at')} (phase {s.get('phase')}, gate "
                  f"{s.get('gate')}): {s.get('reason')}")
            return EXIT["STOP"]
        key = f"{a.phase}:{a.gate}"
        gate = rb["gates"].get(key)
        if not isinstance(gate, dict):
            gate = {"phase": a.phase, "gate": a.gate, "rounds_used": 0, "status": "open",
                    "history": []}
            rb["gates"][key] = gate
        gate["max_rounds"] = cap = rounds_cap(cfg, a.phase)
        if gate.get("status") == "stopped":
            gate["over_cap_attempts"] = int(gate.get("over_cap_attempts") or 0) + 1
            save_state(a.state, state)
            print("REVIEW-BUDGET: STOP")
            print(f"REASON: gate {key} already stopped the run at its cap of {cap} review rounds")
            return EXIT["STOP"]

        # A gate that was carried forward gets no more review rounds, but a review that still
        # reaches it (a later work item under the same gate id, say) has its findings read and
        # recorded like a round at the cap: a new stop-level finding still stops the run,
        # and nothing a reviewer reports is dropped.
        over_cap = gate.get("status") == "carried_forward"
        if over_cap:
            gate["over_cap_attempts"] = int(gate.get("over_cap_attempts") or 0) + 1
            round_no = int(gate.get("rounds_used") or 0) + gate["over_cap_attempts"]
        else:
            round_no = int(gate.get("rounds_used") or 0) + 1
            gate["rounds_used"] = round_no
        findings = load_findings(a.findings, a.gate, round_no)
        if over_cap:
            # The same unresolved finding reported again is already an open item. Ids come from
            # reviewers and repeat ("HIGH-1"), so a re-report must match on id, severity and
            # category, and a stop-level finding is never set aside as a re-report.
            known = {(i.get("id"), i.get("severity"), i.get("category")) for i in rb["open_items"]
                     if i.get("phase") == a.phase and i.get("gate") == a.gate}
            findings = [f for f in findings
                        if stops_run(f, cfg, a.reviewer)
                        or (f["id"], f["severity"], f["category"]) not in known]
        gate.setdefault("history", []).append(dict(
            {"round": round_no, "at": now(), "reviewer": a.reviewer, "blocking": len(findings),
             "ids": [f["id"] for f in findings]}, **({"over_cap": True} if over_cap else {})))

        if over_cap and not findings:
            decision = "CARRY_FORWARD"
            reason = (f"gate {key} already reached its cap of {cap} review rounds; no new blocking "
                      f"finding (its earlier findings stay open items)")
        elif not findings:
            gate["status"] = "passed"
            decision, reason = "PASS", f"round {round_no} of {cap}: no blocking finding"
        elif round_no < cap and not over_cap:
            gate["status"] = "open"
            decision = "REVISE"
            reason = (f"round {round_no} of {cap}: {len(findings)} blocking finding(s); fix them "
                      f"and run review round {round_no + 1}")
        else:
            critical = [f for f in findings if stops_run(f, cfg, a.reviewer)]
            action = "stop" if critical else "carry_forward"
            gate["status"] = "stopped" if critical else "carried_forward"
            for f in findings:
                rb["open_items"].append(dict(f, phase=a.phase, gate=a.gate, round=round_no,
                                             reviewer=a.reviewer, recorded_at=now(),
                                             status="blocks_run" if f in critical else "open"))
            if critical:
                ids = ", ".join(f"{f['id']} ({f['severity']} {f['category'] or f['source'] or 'security'})"
                                for f in critical)
                reason = (f"review cap of {cap} rounds reached at gate {key} with stop-level (CRITICAL or security-critical) "
                          f"blocking finding(s): {ids}")
                rb["stopped"] = {"at": now(), "phase": a.phase, "gate": a.gate, "reason": reason,
                                 "finding_ids": [f["id"] for f in critical]}
                decision = "STOP"
            else:
                reason = (f"review cap of {cap} rounds reached at gate {key}; {len(findings)} "
                          f"blocking finding(s) carried forward as open items for the final report")
                decision = "CARRY_FORWARD"
            if over_cap:
                reason = f"after the cap (review attempt {gate['over_cap_attempts']} past it): {reason}"
            rb["cap_hits"].append({"at": now(), "kind": "review_rounds", "phase": a.phase,
                                   "gate": a.gate, "reviewer": a.reviewer, "limit": cap,
                                   "used": int(gate.get("rounds_used") or 0), "action": action,
                                   "finding_ids": [f["id"] for f in findings], "reason": reason})
        save_state(a.state, state)
    finally:
        os.close(fd)
    if decision in ("CARRY_FORWARD", "STOP"):
        run_emitter(a.state)
    print(f"REVIEW-BUDGET: {decision}")
    print(f"REASON: {reason}")
    if decision == "REVISE":
        print(f"ROUNDS-LEFT: {cap - round_no}")
    return EXIT[decision]


def _check_name(value, what):
    if what == "--phase":
        if not PHASE_RE.match(value):
            raise UsageError(f"--phase must look like 2 or 2.5, got {value!r}")
    elif not NAME_RE.match(value):
        raise UsageError(f"{what} has characters outside [A-Za-z0-9_.:@/-] or is too long: {value!r}")


# ---------------------------------------------------------------- run

def _descendants(pid):
    """Every live descendant of pid, found through ps (works on Linux and macOS)."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=10).stdout.decode()
    except (OSError, subprocess.SubprocessError):
        return []
    children = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            children.setdefault(int(parts[1]), []).append(int(parts[0]))
    found, todo = [], [pid]
    while todo:
        for c in children.get(todo.pop(), []):
            if c not in found:
                found.append(c)
                todo.append(c)
    return found


def _signal_all(pgid, pids, sig):
    try:
        os.killpg(pgid, sig)
    except (ProcessLookupError, PermissionError):
        pass
    for p in pids:
        try:
            os.kill(p, sig)
        except (ProcessLookupError, PermissionError):
            pass


def _stop_group(proc):
    """SIGTERM, then SIGKILL after a grace, to proc's process group and every descendant."""
    pids = _descendants(proc.pid)
    _signal_all(proc.pid, [proc.pid] + pids, signal.SIGTERM)
    try:
        proc.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    _signal_all(proc.pid, [proc.pid] + pids + _descendants(proc.pid), signal.SIGKILL)
    proc.wait()


def run_with_budget(cmd, budget, env):
    """Run cmd for at most `budget` seconds.

    Returns (rc, timed_out, elapsed, stdout, stderr, interrupted_by). If the runner itself gets
    SIGTERM, SIGINT or SIGHUP (its caller gave up first), the validator's group is killed the same
    way and interrupted_by is the signal number, so the caller can still record the cap hit.
    """
    with tempfile.TemporaryDirectory(prefix="review-budget-run.") as work:
        out_p, err_p = os.path.join(work, "stdout"), os.path.join(work, "stderr")
        with open(out_p, "wb") as out, open(err_p, "wb") as err:
            start = time.monotonic()
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                        start_new_session=True, env=env)
            except OSError as e:
                raise UsageError(f"cannot start validator {cmd[0]!r}: {e}")
        timed_out = False
        interrupted_by = None
        watched = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
        previous = {s: signal.signal(s, _raise_interrupted) for s in watched}
        try:
            try:
                rc = proc.wait(timeout=budget)
            except subprocess.TimeoutExpired:
                timed_out = True
            except Interrupted as e:
                timed_out, interrupted_by = True, e.signum
            if timed_out:
                # A second signal during the cleanup must not leave the group running.
                for s in watched:
                    signal.signal(s, signal.SIG_IGN)
                _stop_group(proc)
                rc = 124
        finally:
            for s, h in previous.items():
                signal.signal(s, h)
        elapsed = time.monotonic() - start
        # A child the validator left behind (same process group) must not outlive it.
        _signal_all(proc.pid, [], signal.SIGTERM)
        _signal_all(proc.pid, [], signal.SIGKILL)
        with open(out_p, "rb") as f:
            stdout = f.read().decode("utf-8", "replace")
        with open(err_p, "rb") as f:
            stderr = f.read().decode("utf-8", "replace")
    return rc, timed_out, elapsed, stdout, stderr, interrupted_by


def cmd_run(a):
    cfg, _ = load_config()
    for value, what in ((a.phase, "--phase"), (a.gate, "--gate"), (a.label, "--label")):
        _check_name(value, what)
    cmd = list(a.command)
    if cmd and cmd[0] == "--":
        cmd = cmd[1:]
    if not cmd:
        raise UsageError("run needs a validator command after --")
    budget = cfg["validation_budget_seconds"] if a.budget is None else _int_in(a.budget, BUDGET_RANGE, "--budget")
    load_state(a.state)  # fail before running anything if the decision could not be recorded
    env = dict(os.environ)
    # The helpers (agy-print.sh, gemini-review.sh) read the same variable, so their own timeouts
    # line up with this one.
    env["CONDUCTOR_VALIDATION_BUDGET_SECONDS"] = str(budget)
    rc, timed_out, elapsed, stdout, stderr, interrupted_by = run_with_budget(cmd, budget, env)
    sys.stdout.write(stdout)
    if stdout and not stdout.endswith("\n"):
        sys.stdout.write("\n")
    sys.stderr.write(stderr)
    # A helper that hit its own (inner) timeout exits non-zero and says so on a BUDGET: line.
    # The line is only believed together with a failing exit: a validator that exits 0 has
    # given a verdict, and text in its output (which can echo model output) must not be able
    # to turn that verdict into a timeout.
    self_reported = rc != 0 and bool(BUDGET_LINE_RE.search(stdout))
    if not (timed_out or self_reported):
        return rc
    return record_validation_timeout(a, cfg, budget, elapsed, timed_out, interrupted_by)


def record_validation_timeout(a, cfg, budget, elapsed, timed_out, interrupted_by=None):
    """Record one validation timeout as an open item and a cap hit; return 124."""

    fd = _lock(a.state)
    try:
        state = load_state(a.state)
        rb = budget_block(state, cfg)
        tier = (a.tier or state.get("tier") or "").upper()
        stop = tier in STOP_TIERS_ON_VALIDATION_TIMEOUT
        if interrupted_by is not None:
            reason = (f"external validation {a.label} at gate {a.phase}:{a.gate} was stopped by "
                      f"signal {interrupted_by} to the runner after {elapsed:.0f} s, before its "
                      f"wall-clock budget of {budget} s; no independent verdict")
        else:
            how = "killed at" if timed_out else "reported by the validator at"
            reason = (f"external validation {a.label} at gate {a.phase}:{a.gate} exceeded its "
                      f"wall-clock budget of {budget} s ({how} {elapsed:.0f} s); "
                      f"no independent verdict")
        seq = 1 + sum(1 for h in rb["cap_hits"] if h.get("kind") == "validation_time")
        item = {"id": f"VALIDATION-TIMEOUT-{a.label}-{a.phase}-{a.gate}"[:112] + f"-{seq}",
                "severity": "MEDIUM",
                "category": "validation", "title": reason, "source": a.label, "security": False,
                "phase": a.phase, "gate": a.gate, "recorded_at": now(),
                "status": "blocks_run" if stop else "open"}
        rb["open_items"].append(item)
        rb["cap_hits"].append({"at": now(), "kind": "validation_time", "phase": a.phase,
                               "gate": a.gate, "reviewer": a.label, "limit": budget,
                               "used": round(elapsed, 1), "action": "stop" if stop else "carry_forward",
                               "finding_ids": [item["id"]], "reason": reason,
                               **({"interrupted_by_signal": interrupted_by}
                                  if interrupted_by is not None else {})})
        if stop and not rb["stopped"]:
            rb["stopped"] = {"at": now(), "phase": a.phase, "gate": a.gate,
                             "reason": f"{reason}; tier {tier} requires an independent validation",
                             "finding_ids": [item["id"]]}
        save_state(a.state, state)
    finally:
        os.close(fd)
    run_emitter(a.state)
    if timed_out:
        print("VALIDATION-STATUS: TIMEOUT")
        print("VERDICT: ERROR")
        print(f"SUMMARY: {reason}")
        print(f"BUDGET: validation exceeded its wall-clock budget of {budget} s")
    print(f"REVIEW-BUDGET: {'STOP' if stop else 'CARRY_FORWARD'}")
    sys.stdout.flush()
    return 124


# ---------------------------------------------------------------- report / config

def cmd_report(a):
    state = load_state(a.state)
    rb = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
    items, hits, stopped = rb.get("open_items") or [], rb.get("cap_hits") or [], rb.get("stopped")
    if a.format == "json":
        print(json.dumps({"stopped": stopped, "open_items": items, "cap_hits": hits}, indent=2))
        return 0
    print("## Open items carried forward by the review budget\n")
    if stopped:
        print(f"**Run stopped** at {stopped.get('at')} (phase {stopped.get('phase')}, gate "
              f"{stopped.get('gate')}): {stopped.get('reason')}\n")
    if not items:
        print("None: no review gate or external validation reached its cap.\n")
    else:
        print("| ID | Severity | Category | Phase | Gate | Status | Finding |")
        print("|---|---|---|---|---|---|---|")
        for i in items:
            cells = [i.get("id"), i.get("severity"), i.get("category") or "-", i.get("phase"),
                     i.get("gate"), i.get("status"), i.get("title") or "-"]
            print("| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in cells) + " |")
        print()
    print(f"Cap hits recorded: {len(hits)}")
    for h in hits:
        print(f"- {h.get('at')} {h.get('kind')} phase {h.get('phase')} gate {h.get('gate')}: "
              f"limit {h.get('limit')}, used {h.get('used')}, action {h.get('action')}")
    return 0


def cmd_config(a):
    cfg, src = load_config()
    if a.json:
        print(json.dumps({"config": cfg, "sources": src}, indent=2))
        return 0
    print(f"defaults file: {DEFAULTS_FILE}")
    for k in ("max_review_rounds", "max_review_rounds_by_phase", "validation_budget_seconds",
              "stop_severities", "security_stop_severities", "security_categories", "security_sources"):
        print(f"{k}: {json.dumps(cfg[k])}  ({src.get(k)})")
    for k in sorted(s for s in src if s.startswith("max_review_rounds_by_phase.")):
        print(f"{k}: {src[k]}")
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="review-budget.py", description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd")
    r = sub.add_parser("round")
    r.add_argument("--state", required=True)
    r.add_argument("--phase", required=True)
    r.add_argument("--gate", required=True)
    r.add_argument("--reviewer", required=True)
    r.add_argument("--findings", required=True)
    x = sub.add_parser("run")
    x.add_argument("--state", required=True)
    x.add_argument("--phase", required=True)
    x.add_argument("--gate", required=True)
    x.add_argument("--label", required=True)
    x.add_argument("--tier", choices=TIERS + tuple(t.lower() for t in TIERS))
    x.add_argument("--budget", type=int)
    x.add_argument("command", nargs=argparse.REMAINDER)
    o = sub.add_parser("report")
    o.add_argument("--state", required=True)
    o.add_argument("--format", choices=("md", "json"), default="md")
    c = sub.add_parser("config")
    c.add_argument("--json", action="store_true")
    a = p.parse_args(argv)
    try:
        if a.cmd == "round":
            return cmd_round(a)
        if a.cmd == "run":
            return cmd_run(a)
        if a.cmd == "report":
            return cmd_report(a)
        if a.cmd == "config":
            return cmd_config(a)
        p.print_usage(sys.stderr)
        return 2
    except UsageError as e:
        print(f"review-budget: ERROR: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
