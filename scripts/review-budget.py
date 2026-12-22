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
          The findings file is a JSON list (or {"findings": [...], "resolved": [...]}) of the
          BLOCKING findings of this round: objects with any of id, severity, category, title,
          source, security. An empty list means the reviewer found nothing blocking.
          Review backlog (P2): a finding whose severity is in backlog_severities (default
          MEDIUM, LOW, INFO) and that is not stop-level goes to review_budget.backlog instead:
          it is not a blocking finding of the round (no REVISE; the round still counts), and a
          "BACKLOG: BL-n, ..." line follows REASON. The same id and severity still open at the
          gate is the same item. A finding the gate still tracks (reopened, carried, or
          unresolved from an earlier round) stays with the round.
          Severity: the key is matched case-insensitively ("Severity", "SEVERITY"); the value is
          stripped of whitespace (newlines included) and case-folded, and the aliases CRIT, MED
          and INFORMATIONAL are accepted. A missing or unrecognised severity counts as CRITICAL
          (fail-safe: a blocker of unknown weight must not slip under the stop bar); the value
          as reported is kept as severity_raw for the report. A finding marked "blocking": false
          is left out unless its severity is a stop severity: a CRITICAL is always blocking.
          Every key (severity, blocking, security, id, category, findings, resolved ...) is read
          case-insensitively: "Security": true and "Category": "security" count. A key given
          more than once in one object, at any depth, exactly or as a case variant ("severity"
          and "Severity"), makes the whole file invalid (JSON allows duplicates and a plain
          parser keeps the last, so a crafted file could hide a CRITICAL): exit 2, a stderr line
          naming the key and where it is, nothing recorded. So does a string that is not valid
          Unicode (a lone surrogate such as \\ud800). An exit 2 consumes no round and changes
          no state; the same file is refused again on every call, so it can neither burn rounds
          nor stand in for a review: the caller must fix the file (or the reviewer) and call
          again, never proceed as if the round had been recorded. An already-recorded STOP is
          still returned first.
          A finding's identity is the SHA-256 of its full id (id_digest in the state; a state
          written by 0.2.14 calls it id_key, which is still read and is rewritten as id_digest
          on the next write, because secret scanners such as gitleaks read a 64-hex value under
          a name containing "key" as an API key); the id shown
          in reports is the id as given, or for an id longer than 120 characters its first 103
          characters, "#" and 16 hex digits of that SHA-256. "resolved" matches full ids only,
          so no id (a crafted 120-character one included) can resolve a different finding.
          Resolution: a finding stays open until a later round of the same gate lists its id
          under "resolved". A stop-level finding (below) from an earlier round of the gate that
          is neither reported again nor listed under "resolved" is still open: it counts in this
          round as if reported again, so a reviewer that reports only new issues cannot make it
          disappear, and the gate cannot PASS while it is open.
          First stdout line, and exit status:
            REVIEW-BUDGET: PASS           0   no blocking finding; the gate closes
            REVIEW-BUDGET: REVISE        10   blocking findings, rounds left: fix and review again
            REVIEW-BUDGET: CARRY_FORWARD 11   cap reached; findings recorded as open items that
                                              go into the final report; the phase continues
            REVIEW-BUDGET: STOP          20   cap reached with a stop-level finding: any CRITICAL
                                              finding, or a security-critical one (or the run was
                                              already stopped): the run stops, reason given
          Rule D1: at the round cap, ANY open CRITICAL finding stops the run.
          An unattended run before the code (phases 0 to 2) with only security-critical findings
          below stop_severities open at the cap gets one repair round per gate instead (REVISE and a
          REPAIR-ROUND line); what is still open then is a must-fix (CARRY_FORWARD and a MUST-FIX
          line) that keeps the release refused. docs/UNATTENDED.md, "Repair, then build on".
          Escalation (P1): a round that ends in CARRY_FORWARD or STOP at the cap, and every
          later review of a carried-forward gate, stops the loop and is escalated: three more
          stdout lines,
            ESCALATE: <the question for the operator>
            OPTIONS: accept_open_items, authorize_extra_round, stop_run   (STOP: stop_run;
                     without authorize_extra_round once the gate's extra rounds are used up)
            ESCALATION-ID: ESC-<n>
          and an entry in review_budget.escalations, "pending" until answered (a newer
          escalation of the same gate supersedes it). The caller asks the operator and records
          the answer with `answer`; an unattended run applies the decision line as it is.
          Control characters in REASON and ESCALATE text are shown as "?", so a finding id
          cannot forge a protocol line.
          A gate that has reached its cap never returns REVISE again. A later review of a
          carried-forward gate still has its findings read: new ones become open items (another
          cap hit), and a new stop-level one stops the run.

  run     Run one external validation under its wall-clock budget.
            review-budget.py run --state conductor-state.json --phase 2 --gate post_architect \\
                --label gemini:conductor-architect -- bash <kernel>/scripts/agy-print.sh prompt.txt
          The command runs in its own process group with stdin closed and its output in files
          (never a pipe a leftover child could hold open). Its stdout and stderr are passed on.
          Its environment carries a per-run marker, REVIEW_BUDGET_RUN_ID, which its descendants
          inherit. At the budget the whole group, every descendant found through ps, and every
          process carrying the marker (a descendant that left the group with setsid, or was
          orphaned, still has it) get SIGTERM, then SIGKILL after a short grace. After a normal
          exit the same sweep removes what the validator left behind. Not found: a descendant
          that both left the group and cleared its environment, or, on macOS, a protected system
          binary that left the group (ps cannot read its environment; Linux reads
          /proc/<pid>/environ). A timeout prints a VERDICT: ERROR block, records a cap hit, and
          exits 124. The
          command's own report of a budget timeout (a line "BUDGET: validation exceeded its
          wall-clock budget of N s", printed by agy-print.sh and gemini-review.sh) is recorded the
          same way. Tiers MAJOR and CRITICAL stop the run on a validation timeout (an independent
          validation must not disappear silently at the highest tiers); lower tiers carry it
          forward. The tier is --tier, else the state's "tier", stripped and case-folded; a state
          tier that is not a string or not a known tier counts as CRITICAL (fail-safe), and no
          tier at all as a lower tier.
          That report is believed only together with a non-zero exit: a validator that exits 0
          gave a verdict, whatever its output says. If the runner itself gets SIGTERM, SIGINT or
          SIGHUP, it kills the validator's group, records the cap hit and exits 124 as well. Keep
          the budget below any limit the caller puts on the runner (Claude Code's Bash tool stops
          a foreground command after at most 600 s; the 300 s default fits inside it).

  answer  Record the operator's answer to one pending escalation, exactly once (P1).
            review-budget.py answer --state conductor-state.json --escalation ESC-3 \\
                --decision authorize_extra_round --operator-verbatim "<the operator's words>" \\
                --question "<the question asked>"
          --decision is one of the escalation's OPTIONS:
            accept_open_items      the findings stay open items; the phase continues.
            authorize_extra_round  only for a carried-forward gate: exactly one more review
                                   round (the gate's cap becomes its rounds used + 1, whatever
                                   the configuration says later), its carried-forward findings
                                   are reopened for that round (resolved only when the round
                                   lists them under "resolved", open items again otherwise).
                                   At most review_budget.max_authorized_extra_rounds per gate.
            stop_run               the run stops (review_budget.stopped), as a STOP at the cap.
          A STOP escalation offers only stop_run: a stopped run is never reopened (rule D1).
          Only the latest pending escalation of a gate can be answered, once; an unattended run
          (state run_mode.mode "unattended", or CONDUCTOR_UNATTENDED=1) records no answer.
          Every answer except an acknowledged STOP is a cap hit (action accept_open_items,
          authorize_extra_round or stop), so the audit emitter reports it. The state file cannot
          authenticate the operator: the answer is an audited record with the operator's own
          words, not proof of who gave them. Prints REVIEW-BUDGET: ANSWERED and exits 0; any
          refusal is exit 2 and records nothing.

  report  Print the open items, escalations, authorizations, cap hits and stop reason for the
          final report.
            review-budget.py report --state conductor-state.json [--format md|json]

  must-fix  List the open must-fix findings; exit 2 when the state and must-fix.json disagree.
            review-budget.py must-fix --state conductor-state.json

  config  Print the effective caps and where each value came from.

  backlog List, check or close the review backlog (P2).
            review-budget.py backlog list  --state conductor-state.json [--json]
            review-budget.py backlog check --state conductor-state.json
            review-budget.py backlog close --state conductor-state.json --id BL-3 \
                --resolution fixed --evidence "<commit>: <how it was verified>"
            review-budget.py backlog close ... --resolution accepted --operator-verbatim "<words>"
          check prints REVIEW-BACKLOG: CLEAR (exit 0) or REVIEW-BACKLOG: OPEN (exit 10) with
          the open ids; the Phase-4 exit waits until it is CLEAR. close refuses (exit 2,
          nothing written) a fixed item without evidence, an accepted one without the
          operator's words or in an unattended run, an unknown id and an item already closed.

Configuration (no new mechanism: the kernel's lib/budget-defaults.yaml holds the defaults, and
environment variables - set in the "env" block of a Claude Code settings.json, like every other
CONDUCTOR_* setting - override them):

  CONDUCTOR_REVIEW_MAX_ROUNDS           review rounds per gate, every phase (1-20)
  CONDUCTOR_REVIEW_MAX_ROUNDS_P<phase>  the same for one phase; "." in the phase becomes "_"
                                        (CONDUCTOR_REVIEW_MAX_ROUNDS_P3, ..._P2_5)
  CONDUCTOR_VALIDATION_BUDGET_SECONDS   wall-clock budget of one external validation (1-3600)
  (file only) max_authorized_extra_rounds  extra rounds the operator may authorize per gate (0-5)
  CONDUCTOR_REVIEW_BACKLOG_SEVERITIES   severities sent to the backlog: a comma list from MEDIUM,
                                        LOW, INFO, or "none" (every finding re-dispatches);
                                        CRITICAL and HIGH are refused

Precedence for a phase: per-phase env, then global env, then the per-phase file value, then the
file's global value. An invalid value is an error (exit 2), never silently replaced by a default.

Audit trail: every decision lands in conductor-state.json under "review_budget" (gates, open_items,
cap_hits, escalations, authorizations, backlog, stopped). Every cap hit is appended to review_budget.cap_hits, which the kernel's
audit_emitter.py turns into review_cap_hit / review_cap_stop events; the emitter is run right
after each write, still under the review-budget lock (it can hold the lock for up to its 60 s
timeout), so an enabled audit sink receives the event at once.

Exit status contract (what the conductor acts on):

  round   0 PASS, 10 REVISE, 11 CARRY_FORWARD, 20 STOP: decided and recorded in the state file.
          20 also when the decision is STOP but the state file cannot be written: STOP wins,
             and a stderr line says the stop was not recorded (a run that must stop is never
             let through by a write error).
          2  usage, configuration or state error: the state file is unreadable, not valid JSON,
             nested too deeply to read, or its review_budget block is not the shape this script
             writes (a block, gate entry, list, flag or count of the wrong type, a gate without
             rounds_used or status, a "stopped" record without a reason; extra_rounds that do not
             match the authorization records, an authorization not bound to its answered
             escalation, an empty "stopped" while an escalation, cap hit or gate records a
             STOP, a round count below its history or its latest authorization; a backlog
             entry of the wrong shape), or a decision other
             than STOP could not be written. Nothing is recorded and no decision line is
             printed; the conductor must not proceed as if the gate passed. A corrupt block is never repaired or reset (a
             reset would give a capped gate fresh rounds).
  answer  0 ANSWERED, recorded; 2 refused (usage or state error, an unknown, answered or
             superseded escalation, an option it does not offer, any answer but stop_run on a
             stopped run, a gate that is
             not carried forward or out of extra rounds, empty operator text, an unattended run)
             or not written: nothing recorded.
  backlog check 0 CLEAR, 10 OPEN; close 0 CLOSED, 2 refused (nothing written); list 0.
  run     the validator's own exit status (0: it answered), except:
          124 a budget hit, and only that: the runner killed the validator at the budget, the
              runner itself was signalled before the validator answered, or the validator reported
              its own budget timeout with a non-zero exit. A stop signal does not end the runner
              before the hit is recorded, also while it waits for the state's lock. The last stdout line is REVIEW-BUDGET: STOP or
              REVIEW-BUDGET: CARRY_FORWARD, and the hit is in review_budget.cap_hits
              (detected_by says which of the three), unless a stderr line says the state could
              not be written, which only a STOP survives.
          125 the validator itself exited 124 without a budget hit (so 124 stays unambiguous).
          128+N the validator was killed by signal N, not by this runner (not a budget hit).
          2   usage or state error, including a carried-forward budget hit that could not be
              recorded (stdout then ends with a VERDICT: ERROR block).
          Overlaps: a validator's own exit 2 or 125 is passed through unchanged, so 2 and 125
          can also come from the validator (agy-print.sh exits 2 on a usage error). That is
          harmless: every one of 2, 125 and 128+N means "no verdict, not a budget hit" and is
          handled as an ERROR; the runner's own 2, 125 and 128+N print a "review-budget:" line
          on stderr saying which case it is.

Python 3.8+, standard library only.
"""

import argparse
import fcntl
import hashlib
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
    "max_authorized_extra_rounds": 1,
    "backlog_severities": ["MEDIUM", "LOW", "INFO"],
}
# P2: severities that always re-dispatch; no configuration can send them to the backlog.
NEVER_BACKLOG = ("CRITICAL", "HIGH")
BACKLOG_STATUSES = ("open", "fixed", "accepted")
BACKLOG_RESOLUTIONS = ("fixed", "accepted")

ROUNDS_RANGE = (1, 20)
EXTRA_ROUNDS_RANGE = (0, 5)
BUDGET_RANGE = (1, 3600)
KILL_GRACE_SECONDS = 3
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
SEVERITY_ALIASES = {"crit": "CRITICAL", "med": "MEDIUM", "informational": "INFO"}
GATE_STATUSES = ("open", "passed", "carried_forward", "stopped")
ESCALATION_STATUSES = ("pending", "answered", "superseded")
ANSWERS = ("accept_open_items", "authorize_extra_round", "stop_run")
RUN_ID_VAR = "REVIEW_BUDGET_RUN_ID"
ID_MAX = 120
# The state field holding a finding's identity (the SHA-256 of its full id). 0.2.14 wrote it as
# "id_key", which gitleaks' default generic-api-key rule reports as a secret (its keywords include
# "key"), so a release scan of conductor-state.json failed on it. LEGACY_DIGEST_FIELD is read,
# never written: each entry that has it is rewritten under DIGEST_FIELD on the next state write.
DIGEST_FIELD = "id_digest"
LEGACY_DIGEST_FIELD = "id_key"
VALIDATOR_OWN_124_EXIT = 125
TIERS = ("TRIVIAL", "MINOR", "STANDARD", "MAJOR", "CRITICAL")
STOP_TIERS_ON_VALIDATION_TIMEOUT = ("MAJOR", "CRITICAL")
PHASE_RE = re.compile(r"^[0-9]+(\.[0-9]+)?$")
NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:@/-]{0,127}$")
BUDGET_LINE_RE = re.compile(r"^BUDGET: validation exceeded its wall-clock budget of [0-9]+ s$", re.M)

CODE_PHASE = 3  # the first phase with code: from here on an open HIGH security finding stops the run at the cap
MUST_FIX_FORMAT = "bulletproof.must-fix.v1"
MUST_FIX_HELP = ("Nothing was recorded or repaired. Put back the one that was changed; if that is not possible, "
                 "a person decides what is still open")
CLOSING_REVIEWS = 2  # reviews of a must-fix after the code began that an unattended run may record per gate
EXIT = {"PASS": 0, "REVISE": 10, "CARRY_FORWARD": 11, "STOP": 20}


class UsageError(Exception):
    pass


STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)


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
    _int_in(cfg["max_authorized_extra_rounds"], EXTRA_ROUNDS_RANGE,
            "review_budget.max_authorized_extra_rounds")
    if not isinstance(cfg["max_review_rounds_by_phase"], dict):
        raise UsageError("review_budget.max_review_rounds_by_phase must be a mapping")
    cfg["max_review_rounds_by_phase"] = {str(k): v for k, v in cfg["max_review_rounds_by_phase"].items()}
    for phase, v in cfg["max_review_rounds_by_phase"].items():
        if not PHASE_RE.match(phase):
            raise UsageError(f"review_budget.max_review_rounds_by_phase: bad phase {phase!r}")
        _int_in(v, ROUNDS_RANGE, f"review_budget.max_review_rounds_by_phase.{phase}")
    for key in ("stop_severities", "security_stop_severities", "security_categories", "security_sources",
                "backlog_severities"):
        if not isinstance(cfg[key], list) or not all(isinstance(x, str) for x in cfg[key]):
            raise UsageError(f"review_budget.{key} must be a list of strings")
    for key in ("stop_severities", "security_stop_severities"):
        names = [s.strip().upper() for s in cfg[key]]
        unknown = [s for s in names if s not in SEVERITIES]
        if unknown:
            raise UsageError(f"review_budget.{key}: unknown severity {unknown[0]!r}; "
                             f"use {', '.join(SEVERITIES)}")
        cfg[key] = names
    # Rule D1 is a floor no configuration can lower: an open CRITICAL at the cap always stops.
    if "CRITICAL" not in cfg["stop_severities"]:
        cfg["stop_severities"] = ["CRITICAL"] + cfg["stop_severities"]
    cfg["security_categories"] = [s.lower() for s in cfg["security_categories"]]
    src_backlog = "review_budget.backlog_severities"
    env_backlog = os.environ.get("CONDUCTOR_REVIEW_BACKLOG_SEVERITIES")
    if env_backlog is not None:
        raw = env_backlog.strip()
        cfg["backlog_severities"] = [] if raw.lower() in ("", "none") else [x for x in raw.split(",") if x.strip()]
        src["backlog_severities"] = src_backlog = "env CONDUCTOR_REVIEW_BACKLOG_SEVERITIES"
    names = [str(x).strip().upper() for x in cfg["backlog_severities"]]
    for n in names:
        if n not in SEVERITIES:
            raise UsageError(f"{src_backlog}: unknown severity {n!r}; use {', '.join(SEVERITIES)}")
        if n in NEVER_BACKLOG:
            raise UsageError(f"{src_backlog}: {n} findings always go back to the producing agent and "
                             f"cannot be sent to the backlog")
    cfg["backlog_severities"] = names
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


def gate_cap(cfg, rb, phase, gate_name):
    """P1: the gate's cap. The configured cap, unless the operator authorized extra rounds for
    this gate: then the ceiling the latest authorization recorded (the rounds used when it was
    given, plus one), so a configuration change never adds rounds to an authorized gate."""
    auths = [z for z in rb.get("authorizations", [])
             if z.get("phase") == phase and z.get("gate") == gate_name]
    cap = auths[-1]["max_rounds"] if auths else rounds_cap(cfg, phase)
    repair = rb["gates"].get(f"{phase}:{gate_name}", {}).get("repair")
    return max(cap, repair["max_rounds"]) if repair else cap


def _one_line(text):
    """Protocol output is one line per field: a character that is not printable in
    reviewer-supplied text (a finding id, say), such as a control character or a Unicode line or
    paragraph separator, is shown as '?', so it cannot forge a line of its own."""
    return "".join(c if c.isprintable() else "?" for c in str(text))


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
    except RecursionError:
        raise UsageError(f"state file is nested too deeply to read: {state_path}")
    except OSError as e:
        raise UsageError(f"state file unreadable: {state_path}: {e}")
    if not isinstance(state, dict):
        raise UsageError(f"state file is not a JSON object: {state_path}")
    return state


def _is_count(v):
    return isinstance(v, int) and not isinstance(v, bool) and v >= 0


def check_budget_block(state, state_path):
    """Raise UsageError unless review_budget is absent or the shape this script writes.

    A corrupt block is a state error (exit 2), never repaired here: replacing a gate entry or
    the block would hand a capped gate fresh review rounds."""
    if "review_budget" not in state:
        return
    rb = state["review_budget"]
    where = f"{state_path}: review_budget"
    if not isinstance(rb, dict):
        raise UsageError(f"{where} is not a JSON object")
    for key, kind, name in (("gates", dict, "object"), ("open_items", list, "list"),
                            ("cap_hits", list, "list"), ("escalations", list, "list"),
                            ("authorizations", list, "list"), ("backlog", list, "list")):
        if key in rb and not isinstance(rb[key], kind):
            raise UsageError(f"{where}.{key} is not a JSON {name}")
    backlog_ids = set()
    for n, b in enumerate(rb.get("backlog", []), 1):
        if not isinstance(b, dict) or not all(isinstance(b.get(k), str)
                                              for k in ("id", "finding_id", DIGEST_FIELD, "phase", "gate", "status")):
            raise UsageError(f"{where}.backlog entry {n} is not an object with string id, finding_id, "
                             f"{DIGEST_FIELD}, phase, gate and status")
        if not re.fullmatch(r"BL-[1-9][0-9]*", b["id"]) or b["id"] in backlog_ids:
            raise UsageError(f"{where}.backlog entry {n}: id {b['id']!r} is malformed or not unique")
        backlog_ids.add(b["id"])
        if b["status"] not in BACKLOG_STATUSES or b.get("severity") not in SEVERITIES:
            raise UsageError(f"{where}.backlog entry {n}: unknown status or severity")
        if b["severity"] in NEVER_BACKLOG:
            raise UsageError(f"{where}.backlog entry {n} is {b['severity']}: CRITICAL and HIGH findings are "
                             f"never backlogged")
        text = lambda k: isinstance(b.get(k), str) and bool(b[k].strip())
        if b["status"] in BACKLOG_RESOLUTIONS and not text("closed_at"):
            raise UsageError(f"{where}.backlog entry {n} is {b['status']} without closed_at")
        if b["status"] == "fixed" and not text("evidence"):
            raise UsageError(f"{where}.backlog entry {n} is fixed without evidence")
        if b["status"] == "accepted" and not text("operator_verbatim"):
            raise UsageError(f"{where}.backlog entry {n} is accepted without the operator's words")
    for key in ("escalations", "authorizations"):
        for n, entry in enumerate(rb.get(key, []), 1):
            if not isinstance(entry, dict):
                raise UsageError(f"{where}.{key} entry {n} is not a JSON object")
            for k in ("id", "phase", "gate"):
                if not isinstance(entry.get(k), str):
                    raise UsageError(f"{where}.{key} entry {n} has no string {k}")
    for n, e in enumerate(rb.get("escalations", []), 1):
        if e.get("status") not in ESCALATION_STATUSES:
            raise UsageError(f"{where}.escalations entry {n}: status is not one of {ESCALATION_STATUSES}")
        if e["status"] == "answered" and e.get("answer") not in ANSWERS:
            raise UsageError(f"{where}.escalations entry {n} is answered without a known answer")
        opts = e.get("options")
        if not (isinstance(opts, list) and opts and all(o in ANSWERS for o in opts)):
            raise UsageError(f"{where}.escalations entry {n}: options is not a list of known answers")
    auth_count, bound = {}, set()
    for n, z in enumerate(rb.get("authorizations", []), 1):
        # One authorization buys exactly one round: its ceiling is the rounds used when it was
        # given plus one. Any other shape is refused, never trusted.
        if not (_is_count(z.get("rounds_used")) and _is_count(z.get("max_rounds"))
                and z["max_rounds"] == z["rounds_used"] + 1
                and z.get("decision") == "authorize_extra_round"
                and all(isinstance(z.get(k), str) and z[k].strip()
                        for k in ("operator_verbatim", "question"))):
            raise UsageError(f"{where}.authorizations entry {n} is not an authorization of one "
                             f"extra round (max_rounds must be rounds_used + 1, with the "
                             f"operator's words and the question)")
        k = f"{z['phase']}:{z['gate']}"
        auth_count[k] = auth_count.get(k, 0) + 1
        # Bound to the escalation it answered: that escalation exists, is this gate's, was
        # answered authorize_extra_round, and was at the same round count; one record each.
        esc = [e for e in rb.get("escalations", []) if e.get("id") == z.get("escalation")]
        if (len(esc) != 1 or esc[0].get("phase") != z["phase"] or esc[0].get("gate") != z["gate"]
                or esc[0].get("status") != "answered" or esc[0].get("answer") != "authorize_extra_round"
                or esc[0].get("rounds_used") != z["rounds_used"] or z.get("escalation") in bound):
            raise UsageError(f"{where}.authorizations entry {n} is not bound to exactly one escalation "
                             f"of its gate answered authorize_extra_round at the same round count")
        if (esc[0].get("operator_verbatim") != z.get("operator_verbatim")
                or esc[0].get("question_asked") != z.get("question")):
            raise UsageError(f"{where}.authorizations entry {n} and escalation {z.get('escalation')} "
                             f"disagree on the operator's words or the question")
        bound.add(z.get("escalation"))
    stopped = rb.get("stopped")
    if stopped is not None and not (isinstance(stopped, dict) and isinstance(stopped.get("reason"), str)
                                    and stopped["reason"].strip()):
        # {} or a record without a reason would read as "not stopped" and let the run go on.
        raise UsageError(f"{where}.stopped is neither null nor a stop record with a reason")
    for key in ("open_items", "cap_hits"):
        for n, entry in enumerate(rb.get(key, []), 1):
            if not isinstance(entry, dict):
                raise UsageError(f"{where}.{key} entry {n} is not a JSON object")
    for n, entry in enumerate(rb.get("open_items", []), 1):
        if entry.get("must_fix") is True and not all(isinstance(entry.get(k), str) for k in ("id", "severity", "phase", "gate")):
            raise UsageError(f"{where}.open_items entry {n} is a must-fix without a string id, severity, phase and gate")
        _check_digest_fields(entry, f"{where}.open_items entry {n}")
    for e in rb.get("escalations", []):
        if e.get("answer") == "authorize_extra_round" and e.get("id") not in bound:
            raise UsageError(f"{where}: escalation {e.get('id')} was answered authorize_extra_round "
                             f"but has no authorization record")
    if not rb.get("stopped") and (
            any(e.get("decision") == "STOP" or e.get("answer") == "stop_run" for e in rb.get("escalations", []))
            or any(isinstance(h, dict) and h.get("action") == "stop" for h in rb.get("cap_hits", []))
            or any(isinstance(g, dict) and g.get("status") == "stopped" for g in rb.get("gates", {}).values())):
        raise UsageError(f"{where}.stopped is empty, but an escalation, a cap hit or a gate records "
                         f"that the run stopped")
    for k in auth_count:
        if k not in rb.get("gates", {}):
            raise UsageError(f"{where}.authorizations name gate {k}, which has no record")
    for e in rb.get("open_items", []) + rb.get("cap_hits", []):
        if (e.get("must_fix") is True or e.get("action") == "repair_round") \
                and f"{e.get('phase')}:{e.get('gate')}" not in rb.get("gates", {}):
            raise UsageError(f"{where} names a must-fix or a repair round of gate {e.get('phase')}:{e.get('gate')}, "
                             f"which has no record")
    for name, g in rb.get("gates", {}).items():
        if not isinstance(g, dict):
            raise UsageError(f"{where}.gates[{name!r}] is not a JSON object")
        for k in ("rounds_used", "status"):
            if k not in g:
                # A missing count would restart the gate at round 1 (a silent reset).
                raise UsageError(f"{where}.gates[{name!r}] has no {k}")
        for k in ("rounds_used", "over_cap_attempts", "extra_rounds"):
            if k in g and not _is_count(g[k]):
                raise UsageError(f"{where}.gates[{name!r}].{k} is not a whole number: {g[k]!r}")
        auths = [z for z in rb.get("authorizations", []) if f"{z['phase']}:{z['gate']}" == name]
        if auths and int(g.get("rounds_used") or 0) < auths[-1]["rounds_used"]:
            # Rounds are never given back: a gate cannot have used fewer rounds than when its
            # latest authorization was recorded (that would let an authorization be re-earned).
            raise UsageError(f"{where}.gates[{name!r}].rounds_used is below the {auths[-1]['rounds_used']} "
                             f"its latest authorization recorded")
        if not isinstance(g.get("history", []), list):
            raise UsageError(f"{where}.gates[{name!r}].history is not a JSON list")
        counted = [h.get("round") for h in g.get("history", []) if isinstance(h, dict)
                   and not h.get("over_cap") and _is_count(h.get("round"))]
        if counted and int(g.get("rounds_used") or 0) < max(counted):
            raise UsageError(f"{where}.gates[{name!r}].rounds_used ({g.get('rounds_used')!r}) is below "
                             f"round {max(counted)} its history records")
        for h in g.get("history", []):
            named = h.get("backlogged") if isinstance(h, dict) else None
            if named is not None and (not isinstance(named, list)
                                      or any(not isinstance(x, str) or x not in backlog_ids for x in named)):
                # A round that backlogged a finding proves the item exists: a state that lost it
                # would let backlog check say CLEAR for a finding nobody fixed.
                raise UsageError(f"{where}.gates[{name!r}].history names backlog item(s) {named!r} "
                                 f"that review_budget.backlog does not hold")
        # A repair round is given once, and leaves its cap hit; must-fix findings only exist after one.
        repair = g.get("repair")
        given = [h for h in rb.get("cap_hits", []) if h.get("action") == "repair_round"
                 and f"{h.get('phase')}:{h.get('gate')}" == name]
        fixes = [i for i in rb.get("open_items", []) if i.get("must_fix") is True
                 and f"{i.get('phase')}:{i.get('gate')}" == name]
        if repair is None and (given or fixes) or repair is not None and not (
                isinstance(repair, dict) and _is_count(repair.get("rounds_used")) and len(given) == 1
                and repair.get("max_rounds") == repair["rounds_used"] + 1 == given[0].get("limit")
                and _is_count(repair.get("closing_reviews")) and int(g["rounds_used"] or 0) >= repair["rounds_used"]):
            raise UsageError(f"{where}.gates[{name!r}].repair does not match the one repair round its cap hits "
                             f"and must-fix items record")
        if int(g.get("extra_rounds") or 0) != auth_count.get(name, 0):
            # The counter is a cache of the recorded authorizations; a counter without its
            # records (or records without the counter) would let a state edit buy rounds.
            raise UsageError(f"{where}.gates[{name!r}].extra_rounds ({g.get('extra_rounds', 0)!r}) "
                             f"does not match its {auth_count.get(name, 0)} recorded authorization(s)")
        if g["status"] not in GATE_STATUSES:
            raise UsageError(f"{where}.gates[{name!r}].status is not one of {GATE_STATUSES}: {g['status']!r}")
        for k in ("history", "findings"):
            if k in g and not isinstance(g[k], list):
                raise UsageError(f"{where}.gates[{name!r}].{k} is not a JSON list")
        for n, e in enumerate(g.get("findings", []), 1):
            if (not isinstance(e, dict) or not isinstance(e.get("id"), str)
                    or e.get("severity") not in SEVERITIES):
                raise UsageError(f"{where}.gates[{name!r}].findings entry {n} is not an object "
                                 f"with a string id and a known severity")
            _check_digest_fields(e, f"{where}.gates[{name!r}].findings entry {n}")
            for k in ("resolved", "stop_level", "security"):
                if k in e and not isinstance(e[k], bool):
                    raise UsageError(f"{where}.gates[{name!r}].findings entry {n}: {k} is not "
                                     f"true or false: {e[k]!r}")
            for k in ("round", "resolved_round"):
                if k in e and not _is_count(e[k]):
                    raise UsageError(f"{where}.gates[{name!r}].findings entry {n}: {k} is not a "
                                     f"whole number: {e[k]!r}")


def _check_digest_fields(entry, where):
    """A recorded finding's identity field (DIGEST_FIELD, or LEGACY_DIGEST_FIELD from a 0.2.14
    state) must be a string, and an entry holding both must hold the same value: two different
    identities for one entry would let a resolved or carried finding be matched by either."""
    for k in (DIGEST_FIELD, LEGACY_DIGEST_FIELD):
        if k in entry and not isinstance(entry[k], str):
            raise UsageError(f"{where}: {k} is not a string")
    if (DIGEST_FIELD in entry and LEGACY_DIGEST_FIELD in entry
            and entry[DIGEST_FIELD] != entry[LEGACY_DIGEST_FIELD]):
        raise UsageError(f"{where}: {DIGEST_FIELD} and {LEGACY_DIGEST_FIELD} differ")


def _migrate_digest_field(entry):
    """Rename a 0.2.14 entry's LEGACY_DIGEST_FIELD to DIGEST_FIELD in place, keeping the value
    (check_budget_block has already refused an entry whose two fields differ)."""
    if LEGACY_DIGEST_FIELD in entry:
        legacy = entry.pop(LEGACY_DIGEST_FIELD)
        entry.setdefault(DIGEST_FIELD, legacy)


# ---------------------------------------------------------------- must-fix findings
#
# An unattended run builds on with a HIGH security finding open (cmd_round). The finding is then kept
# twice, in review_budget.open_items ("must_fix": true) and in .conductor/runs/must-fix.json, which the
# kernel's hook lets no Write or Edit touch. The two are compared before every decision; a difference
# is refused and never repaired, so an edited state alone cannot drop or close a finding.

def before_code(state, phase):
    """The gate and the run are both in a phase before the code (0 to 2); anything unreadable is not."""
    current = state.get("current_phase")
    number = current.get("number") if isinstance(current, dict) else None
    return all(PHASE_RE.match(str(n)) and float(n) < CODE_PHASE for n in (phase, number))


def _workflows(state):
    """The names of this run, as scripts/record-run.py reads them; the first is the one to record."""
    return [v for k in ("workflow_id", "initiated_at", "session_started_at", "started_at", "created_at")
            for v in [state.get(k)] if isinstance(v, str) and v] or [""]


def must_fix_path(state_path):
    return os.path.join(os.path.dirname(os.path.abspath(state_path)), ".conductor", "runs", "must-fix.json")


def full_name(entry):
    return f"{entry['phase']}:{entry['gate']}:{entry['id']}" if "phase" in entry else f"{entry['gate']}:{entry['id']}"


def open_fixes(state, doc):
    """The open findings of must-fix.json: (the name shown and accepted everywhere, the entry, whether it is this run's)."""
    names = _workflows(state)
    return [(full_name(e) if e["workflow"] in names else f"{e['workflow']}:{full_name(e)}", e, e["workflow"] in names)
            for e in doc["findings"] if e.get("closing_review") is None]


def fix_names(state, doc, gate):
    """Every name an open must-fix answers to at `gate`: the digest of that name -> (shown name, own, its entries, one per
    severity). Names are read nowhere else: the shown one, the one with the run in front, and at its own gate this run's
    id alone, as shown and whole."""
    out = {}
    for shown, e, own in open_fixes(state, doc):
        here = own and e["gate"] == gate
        for k in {_id_digest(shown), _id_digest(f"{e['workflow']}:{full_name(e)}"), *([_id_digest(e["id"]), e[DIGEST_FIELD]] if here else [])}:
            out.setdefault(k, (shown, own, []))[2].append(e)
    return out


def read_names(names, gate, early, findings, resolved):
    """What a round says about open must-fix findings: (its other findings, its other resolved ids, the entries it closes,
    the names set aside, the names it lists as resolved that stay open, with the reason). One rule: a round closes a finding
    only at the finding's own gate, when it lists it as resolved and does not report it again, at whatever severity."""
    left, others, closes, aside, reported, stay = [], [], [], [], set(), []
    for f in findings:
        shown, own, entries = names.get(f[DIGEST_FIELD], (None, None, []))
        if entries:
            e = entries[0]
            reported.add(shown)
            if own and e["gate"] == gate:
                f = dict(f, **{"id": e["id"], DIGEST_FIELD: e[DIGEST_FIELD]})
            elif f["severity"] in {e["severity"] for e in entries} and (early or e["gate"] == gate):
                aside.append(shown)
                continue
        left.append(f)
    for k, text in resolved:
        shown, own, entries = names.get(k, (None, None, []))
        if not entries:
            others.append((k, text))
        elif entries[0]["gate"] != gate:
            stay.append(f"{shown} (only a review of gate {entries[0]['gate']} closes it)")
        elif shown in reported:
            stay.append(f"{shown} (reported again in the same round)")
        else:
            closes += [e for e in entries if e not in closes]
            if own:
                others.append((entries[0][DIGEST_FIELD], entries[0]["id"]))
    return left, others, closes, sorted(set(aside)), sorted(set(stay))


def load_must_fix(state_path, state):
    """must-fix.json as this script wrote it. Raises UsageError unless it and the state hold the same
    findings of this run, open or closed alike."""
    path = must_fix_path(state_path)
    try:
        with open(path, encoding="utf-8") as f:
            doc = json.load(f)
    except FileNotFoundError:
        doc = {"format": MUST_FIX_FORMAT, "findings": []}
    except (OSError, ValueError, RecursionError) as e:
        raise UsageError(f"{path} cannot be read: {e}. {MUST_FIX_HELP}")
    entries = doc.get("findings") if isinstance(doc, dict) and doc.get("format") == MUST_FIX_FORMAT else None
    if not isinstance(entries, list) or not all(
            isinstance(e, dict) and all(isinstance(e.get(k), str) for k in ("id", DIGEST_FIELD, "severity", "gate", "workflow"))
            and (e.get("closing_review") is None or isinstance(e["closing_review"], dict)) for e in entries):
        raise UsageError(f"{path} is not a {MUST_FIX_FORMAT} file as review-budget.py writes it. {MUST_FIX_HELP}")
    rb = state.get("review_budget") or {}
    names = _workflows(state)
    kept = [(full_name(e), e[DIGEST_FIELD], e["severity"], e.get("closing_review") is not None)
            for e in entries if e["workflow"] in names]
    held = [(full_name(i), _key_of(i), i.get("severity"), i.get("status") == "resolved")
            for i in rb.get("open_items") or [] if i.get("must_fix") is True]
    if sorted(kept, key=str) != sorted(held, key=str):
        differ = sorted({k[0] for k in set(kept) ^ set(held)}) or sorted({k[0] for k in kept})
        raise UsageError(f"{path} and review_budget in {state_path} disagree on must-fix finding(s) "
                         f"{', '.join(differ)}. {MUST_FIX_HELP}")
    return doc


def note_earlier_runs(state, doc):
    left = sorted(shown for shown, _, own in open_fixes(state, doc) if not own)
    if left:
        print(_one_line(f"review-budget: NOTE: must-fix.json holds open finding(s) of an earlier run in this folder: "
                        f"{', '.join(left)}. This run goes on; its release is refused until a review of the same "
                        f"phase and gate lists each of these names under \"resolved\"."), file=sys.stderr)


def write_must_fix(state_path, doc):
    path = must_fix_path(state_path)
    runs = os.path.dirname(path)
    if os.path.islink(runs) or os.path.islink(os.path.dirname(runs)):
        raise OSError(f"{runs} is or sits under a symbolic link")
    os.makedirs(runs, exist_ok=True)
    ignore = os.path.join(runs, ".gitignore")
    if not os.path.isfile(ignore):
        with open(ignore, "w", encoding="utf-8") as f:
            f.write("# recorded runs (scripts/record-run.py): evidence, not code\n*\n")
    fd, tmp = tempfile.mkstemp(prefix=".must-fix.", suffix=".tmp", dir=runs)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(doc, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def try_save(state_path, state, lock_error):
    """Write the state; return None, or why it could not be written."""
    if lock_error is not None:
        return f"cannot take the state lock: {lock_error}"
    try:
        save_state(state_path, state)
    except RecursionError:
        return "the state is nested too deeply to write back"
    except (OSError, ValueError) as e:
        return str(e)
    return None


def try_lock(state_path):
    """Return (fd, None), or (None, error) when the lock cannot be taken (read-only directory)."""
    try:
        return _lock(state_path), None
    except OSError as e:
        return None, e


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
    rb.setdefault("escalations", [])
    rb.setdefault("authorizations", [])
    rb.setdefault("backlog", [])
    rb.setdefault("stopped", None)
    # Read either identity field name, write only the new one.
    for g in rb["gates"].values():
        for e in g.get("findings", []):
            _migrate_digest_field(e)
    for e in rb["open_items"]:
        _migrate_digest_field(e)
    rb["config"] = {
        "max_review_rounds": cfg["max_review_rounds"],
        "max_review_rounds_by_phase": dict(cfg["max_review_rounds_by_phase"]),
        "validation_budget_seconds": cfg["validation_budget_seconds"],
        "stop_severities": list(cfg["stop_severities"]),
        "security_stop_severities": list(cfg["security_stop_severities"]),
        "max_authorized_extra_rounds": cfg["max_authorized_extra_rounds"],
        "backlog_severities": list(cfg["backlog_severities"]),
    }
    return rb


# ---------------------------------------------------------------- findings

def normalise_severity(raw):
    """Return (severity, recognised). Whitespace (newlines included) is stripped and case is
    folded; CRIT, MED and INFORMATIONAL are aliases. A missing or unrecognised severity is
    CRITICAL: a blocker of unknown weight must not slip under the stop bar (rule D1)."""
    if raw is None:
        return "CRITICAL", False
    text = str(raw).strip().casefold()
    for s in SEVERITIES:
        if text == s.casefold():
            return s, True
    if text in SEVERITY_ALIASES:
        return SEVERITY_ALIASES[text], True
    return "CRITICAL", False


class _Pairs(list):
    """A JSON object from a findings file, kept as its (key, value) pairs so that a key given
    twice is seen (json.load alone keeps only the last value)."""


def _strict_json(value, path):
    """Return value with every object turned into a dict. Fail closed (UsageError, exit 2) on
    any object, at any depth, that has a key more than once, exactly or as a case variant
    ("severity"/"Severity"), and on any string that is not valid Unicode (a lone surrogate)."""
    if isinstance(value, _Pairs):
        out, seen = {}, {}
        for k, v in value:
            _valid_text(k, f"{path} (a key)")
            norm = k.strip().casefold()
            if norm in seen:
                raise UsageError(f"findings file: key {k!r} at {path} repeats key {seen[norm]!r} "
                                 f"(a key may appear only once per object, in any letter case); "
                                 f"the file is refused and nothing is recorded")
            seen[norm] = k
            out[k] = _strict_json(v, f"{path}[{k!r}]")
        return out
    if isinstance(value, list):
        return [_strict_json(v, f"{path}[{i}]") for i, v in enumerate(value)]
    if isinstance(value, str):
        _valid_text(value, path)
    return value


def _valid_text(text, where):
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        raise UsageError(f"findings file: the string at {where} is not valid Unicode (a lone "
                         f"surrogate such as \\ud800); the file is refused and nothing is recorded")


def _get(obj, name, default=None):
    """The value of the one key of obj spelled `name` in any letter case (with surrounding
    whitespace ignored); duplicates were refused by _strict_json."""
    for k, v in obj.items():
        if k.strip().casefold() == name:
            return v
    return default


def _finding_id(raw):
    """The display form of a finding id: up to ID_MAX characters as given, a longer one
    shortened and suffixed with 16 hex digits of its SHA-256. Display only: identity is
    _id_digest."""
    text = str(raw)
    if len(text) <= ID_MAX:
        return text
    digest = hashlib.sha256(text.encode("utf-8", "surrogatepass")).hexdigest()[:16]
    return f"{text[:ID_MAX - 17]}#{digest}"


def _id_digest(raw):
    """A finding's identity: the SHA-256 of the full id. Two ids are the same finding only if
    they are equal in full, so no id (however crafted) can stand for another."""
    return hashlib.sha256(str(raw).encode("utf-8", "surrogatepass")).hexdigest()


_MISSING = object()


def load_findings(path, gate, round_no, stop_severities, id_label=None):
    """Return (findings, resolved_keys) from a findings file."""
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f, object_pairs_hook=_Pairs)
        data = _strict_json(data, "$")
    except (OSError, ValueError) as e:
        raise UsageError(f"findings file unreadable or not JSON: {path}: {e}")
    except RecursionError:
        raise UsageError(f"findings file is nested too deeply to read: {path}")
    resolved = []
    if isinstance(data, dict):
        resolved = _get(data, "resolved", [])
        if not isinstance(resolved, list) or not all(isinstance(r, str) for r in resolved):
            raise UsageError("'resolved' must be a JSON list of finding ids (strings)")
        data = _get(data, "findings")
    if not isinstance(data, list):
        raise UsageError("findings must be a JSON list or an object with a 'findings' list")
    out = []
    for i, f in enumerate(data, 1):
        if not isinstance(f, dict):
            raise UsageError(f"finding {i} is not a JSON object")
        raw = _get(f, "severity", _MISSING)
        sev = normalise_severity(None if raw is _MISSING else raw)[0]
        raw = None if raw is _MISSING else raw
        non_blocking = _get(f, "blocking") is False
        # A CRITICAL (any stop severity) is always blocking, whatever the reviewer marked.
        if non_blocking and sev not in stop_severities:
            continue
        full_id = _get(f, "id") or f"{gate}-r{id_label or round_no}-{i}"
        item = {
            "id": _finding_id(full_id),
            DIGEST_FIELD: _id_digest(full_id),
            "severity": sev,
            "category": str(_get(f, "category") or "")[:60],
            "title": str(_get(f, "title") or _get(f, "summary") or "")[:300],
            "source": str(_get(f, "source") or "")[:80],
            "security": _get(f, "security") is True,
        }
        if raw != sev:
            item["severity_raw"] = None if raw is None else str(raw)[:60]
        if non_blocking:
            item["reported_non_blocking"] = True
        out.append(item)
    return out, [(_id_digest(r), _finding_id(r)) for r in resolved]


def _describe(f):
    """'ID (SEVERITY category ...)' for a reason line, with the severity as reported."""
    what = f"{f['severity']} {f['category'] or f['source'] or 'security'}"
    if "severity_raw" in f:
        what += (", no severity given" if f["severity_raw"] is None
                 else f", reported severity {f['severity_raw']!r}")
    if f.get("carried_from_round") is not None:
        what += f", reported in round {f['carried_from_round']} and not marked resolved"
    return f"{f['id']} ({what})"


def stops_run(finding, cfg, reviewer):
    """A blocking finding that stops the run at the cap instead of being carried forward:
    any finding whose severity is in stop_severities (CRITICAL by default, whatever its
    category), a security-critical one, or a stop-level finding from an earlier round of the
    gate that was never marked resolved."""
    if finding.get("carried_from_round") is not None:
        return True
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

def _key_of(entry):
    """Identity of a recorded finding: its id_digest, its id_key (a 0.2.14 state not yet
    rewritten), or (an entry written before either existed) the SHA-256 of its stored id."""
    return (entry.get(DIGEST_FIELD) or entry.get(LEGACY_DIGEST_FIELD)
            or _id_digest(entry.get("id")))


def track_findings(gate, findings, resolved_keys, round_no, cfg, reviewer):
    """Keep the gate's per-finding history; return the stop-level findings of earlier rounds
    that are still open (never listed under "resolved", not reported again in this round).

    gate["findings"] holds one entry per (id, severity) reported at the gate: the display id,
    id_digest (the SHA-256 of the full id, the identity), the normalised severity, whether it was
    stop-level, the round it was first reported in, and resolved / resolved_round once a later
    round lists its full id under "resolved". Resolving an id resolves every earlier entry with
    that full id; a finding reported in this round stays open."""
    seen = gate.setdefault("findings", [])
    for e in seen:
        if not e.get("resolved") and _key_of(e) in resolved_keys:
            e["resolved"], e["resolved_round"] = True, round_no
    current = {(f[DIGEST_FIELD], f["severity"]) for f in findings}
    carried, carried_keys = [], set()
    for e in seen:
        k = (_key_of(e), e["severity"])
        if e.get("stop_level") and not e.get("resolved") and k not in current and k not in carried_keys:
            carried_keys.add(k)
            first = e.get("round") if _is_count(e.get("round")) else 0
            carried.append({"id": e["id"], DIGEST_FIELD: _key_of(e), "severity": e["severity"],
                            "category": str(e.get("category") or ""), "title": str(e.get("title") or ""),
                            "source": str(e.get("source") or ""), "security": e.get("security") is True,
                            "carried_from_round": first})
    open_entries = {(_key_of(e), e["severity"]): e for e in seen if not e.get("resolved")}
    for f in findings:
        stop_level = stops_run(f, cfg, reviewer)
        e = open_entries.get((f[DIGEST_FIELD], f["severity"]))
        if e is not None:
            e["stop_level"] = bool(e.get("stop_level")) or stop_level
            continue
        e = {"id": f["id"], DIGEST_FIELD: f[DIGEST_FIELD], "severity": f["severity"], "category": f["category"],
             "title": f["title"], "source": f["source"], "security": f["security"],
             "stop_level": stop_level, "round": round_no, "resolved": False}
        seen.append(e)
        open_entries[(f[DIGEST_FIELD], f["severity"])] = e
    return carried


def _stop_even_unwritten(state_path, reason, write_error):
    """Print STOP and return its exit status, also when the state could not be written:
    a run that must stop is never let through by a write error."""
    print("REVIEW-BUDGET: STOP")
    print(f"REASON: {_one_line(reason)}")
    if write_error:
        print(_one_line(f"review-budget: ERROR: this STOP was NOT recorded in {state_path}: {write_error}; "
                        f"the run must stop anyway (exit {EXIT['STOP']}: STOP wins over a state error)"),
              file=sys.stderr)
    return EXIT["STOP"]


def add_to_backlog(rb, a, round_no, findings):
    """P2: record each finding in review_budget.backlog once (the same id and severity still open
    at this gate is the same item, seen again); return the backlog ids of this round's findings."""
    ids = []
    for f in findings:
        same = next((b for b in rb["backlog"] if b.get("phase") == a.phase and b.get("gate") == a.gate
                     and b.get("status") == "open" and _key_of(b) == f[DIGEST_FIELD]
                     and b.get("severity") == f["severity"]), None)
        if same is not None:
            same["last_seen_round"] = round_no
            ids.append(same["id"])
            continue
        taken = [int(b["id"][3:]) for b in rb["backlog"] if re.fullmatch(r"BL-[1-9][0-9]*", str(b.get("id")))]
        item = {"id": f"BL-{max(taken, default=0) + 1}", "finding_id": f["id"], DIGEST_FIELD: f[DIGEST_FIELD],
                "severity": f["severity"], "category": f.get("category") or "", "title": f.get("title") or "",
                "phase": a.phase, "gate": a.gate, "round": round_no, "reviewer": a.reviewer,
                "recorded_at": now(), "status": "open"}
        rb["backlog"].append(item)
        ids.append(item["id"])
    return ids


def cmd_backlog(a):
    """P2: list, close or check the review backlog."""
    if a.action in ("list", "check"):
        # Read under the writer lock, so a round recording its first backlog item is never missed
        # (a read-only directory, where no round can write either, reads without it).
        fd, _ = try_lock(a.state)
        try:
            state = load_state(a.state)
        finally:
            if fd is not None:
                os.close(fd)
        check_budget_block(state, a.state)
        rb = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
        items = rb.get("backlog") or []
        still_open = [b for b in items if b.get("status") == "open"]
        if a.action == "list":
            if a.json:
                print(json.dumps(items, indent=2))
                return 0
            for b in items:
                print(_one_line(f"{b['id']} {b['status']} {b.get('severity')} {b['phase']}:{b['gate']} "
                                f"{b.get('finding_id')} {b.get('title') or ''}".rstrip()))
            print(f"{len(still_open)} open of {len(items)}")
            return 0
        if not still_open:
            print("REVIEW-BACKLOG: CLEAR")
            print(f"REASON: no open backlog item ({len(items)} recorded, all fixed or accepted)")
            return 0
        shown = ", ".join(b["id"] for b in still_open[:ESCALATION_IDS_SHOWN])
        more = f" and {len(still_open) - ESCALATION_IDS_SHOWN} more" if len(still_open) > ESCALATION_IDS_SHOWN else ""
        print("REVIEW-BACKLOG: OPEN")
        print(_one_line(f"REASON: {len(still_open)} open backlog item(s) ({shown}{more}): fix them in one batch "
                        f"(or record an operator acceptance) and close each before the Phase-4 exit"))
        return 10
    # close
    if not re.fullmatch(r"BL-[1-9][0-9]*", a.id or ""):
        raise UsageError(f"--id must look like BL-1, got {a.id!r}")
    if a.resolution == "fixed" and not (a.evidence or "").strip():
        raise UsageError("a fixed backlog item needs --evidence (the fixing commit and how it was verified)")
    if a.resolution == "accepted" and not (a.operator_verbatim or "").strip():
        raise UsageError("an accepted backlog item needs --operator-verbatim (the operator's own words)")
    evidence = _operator_text(a.evidence, "--evidence") if (a.evidence or "").strip() else ""
    verbatim = _operator_text(a.operator_verbatim, "--operator-verbatim") if (a.operator_verbatim or "").strip() else ""
    fd = None
    try:
        try:
            fd = _lock(a.state)
        except OSError as e:
            raise UsageError(f"cannot take the review-budget lock next to {a.state}: {e}; {a.id} was NOT closed")
        state = load_state(a.state)
        check_budget_block(state, a.state)
        if a.resolution == "accepted" and _unattended(state):
            raise UsageError("this is an unattended run: no operator can accept a backlog item; fix it")
        # No config is read here: closing an item needs no budget setting, and the config snapshot
        # in the state stays the one the rounds were recorded under.
        rb = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
        item = next((b for b in rb.get("backlog") or [] if b.get("id") == a.id), None)
        if item is None:
            raise UsageError(f"no backlog item {a.id} in {a.state}")
        if item.get("status") != "open":
            raise UsageError(f"backlog item {a.id} is already {item.get('status')}")
        item.update({"status": a.resolution, "closed_at": now(), "recorded_by": a.recorded_by})
        if evidence:
            item["evidence"] = evidence
        if a.resolution == "accepted":
            item["operator_verbatim"] = verbatim
        write_error = try_save(a.state, state, None)
    finally:
        if fd is not None:
            os.close(fd)
    if write_error:
        raise UsageError(f"state not written ({a.state}): {write_error}; {a.id} was NOT closed")
    print("REVIEW-BACKLOG: CLOSED")
    print(f"REASON: {a.id} {a.resolution}")
    return 0


def cmd_round(a):
    cfg, _ = load_config()
    for value, what in ((a.phase, "--phase"), (a.gate, "--gate"), (a.reviewer, "--reviewer")):
        _check_name(value, what)
    fd, lock_error = try_lock(a.state)
    try:
        state = load_state(a.state)
        check_budget_block(state, a.state)
        rb = budget_block(state, cfg)
        if rb["stopped"]:
            s = rb["stopped"]
            print("REVIEW-BUDGET: STOP")
            print("REASON: " + _one_line(f"the run was stopped at {s.get('at')} (phase "
                                         f"{s.get('phase')}, gate {s.get('gate')}): {s.get('reason')}"))
            return EXIT["STOP"]
        fixes = load_must_fix(a.state, state)
        fixes_before = json.dumps(fixes)
        note_earlier_runs(state, fixes)
        early = before_code(state, a.phase)
        key = f"{a.phase}:{a.gate}"
        gate = rb["gates"].get(key)
        if gate is None:
            gate = {"phase": a.phase, "gate": a.gate, "rounds_used": 0, "status": "open",
                    "history": []}
            rb["gates"][key] = gate
        # P1: the configured cap, or the ceiling of the latest operator authorization
        # (review-budget.py answer ... authorize_extra_round); nothing else raises it.
        gate["max_rounds"] = cap = gate_cap(cfg, rb, a.phase, a.gate)
        if gate.get("status") == "stopped":
            gate["over_cap_attempts"] = int(gate.get("over_cap_attempts") or 0) + 1
            reason = f"gate {key} already stopped the run at its cap of {cap} review rounds"
            return _stop_even_unwritten(a.state, reason, try_save(a.state, state, lock_error))

        # Past the cap: a carried-forward gate, or any gate whose rounds are used up (a gate that
        # passed its last allowed round, say). Such a review (a later work item under the same
        # gate id, say) has its findings read and recorded like a round at the cap, so a new
        # stop-level finding still stops the run and nothing a reviewer reports is dropped, but
        # it never counts as a round: no number of re-reviews runs a gate's count past its ceiling.
        was_carried = gate.get("status") == "carried_forward"
        over_cap = (gate.get("status") == "carried_forward"
                    or int(gate.get("rounds_used") or 0) >= cap)
        if over_cap:
            # Not a round: it keeps the number of the last round and gets its own label, so a
            # round the operator authorizes later never shares a number with it.
            gate["over_cap_attempts"] = int(gate.get("over_cap_attempts") or 0) + 1
            round_no = int(gate.get("rounds_used") or 0)
            id_label = f"{round_no}x{gate['over_cap_attempts']}"
        else:
            round_no = int(gate.get("rounds_used") or 0) + 1
            gate["rounds_used"] = round_no
            # A round bought by an authorization gets its own label for generated finding ids,
            # so it never reuses an id an earlier over-cap review (0.2.15 numbered those as the
            # next round) already recorded.
            id_label = f"{round_no}a" if int(gate.get("extra_rounds") or 0) else None
        findings, resolved = load_findings(a.findings, a.gate, round_no, cfg["stop_severities"], id_label)
        # Before the code, another gate (spec alignment, say) that names an open must-fix reports nothing new: the
        # finding already keeps the release closed. An earlier run's is set aside at its own gate as well.
        findings, resolved, closes, aside, stay = read_names(fix_names(state, fixes, key), key, early, findings, resolved)
        mine = {(e[DIGEST_FIELD], e["severity"]) for _, e, own in open_fixes(state, fixes) if own and e["gate"] == key}
        reviews_left = None
        if mine and not early and _unattended(state):
            reviews_left = CLOSING_REVIEWS - gate["repair"]["closing_reviews"] - 1
            if reviews_left < 0:
                closes = [e for e in closes if (e[DIGEST_FIELD], e["severity"]) not in mine]
                resolved = [r for r in resolved if r[0] not in {k for k, _ in mine}]
                if all((f[DIGEST_FIELD], f["severity"]) in mine for f in findings):
                    print("REVIEW-BUDGET: CARRY_FORWARD")
                    print(f"REASON: gate {_one_line(key)} had its {CLOSING_REVIEWS} reviews of its must-fix finding(s); this "
                          f"one is not recorded, the finding(s) stay open and the release stays refused")
                    print("MUST-FIX-REVIEWS-LEFT: 0")
                    return EXIT["CARRY_FORWARD"]
            else:
                gate["repair"]["closing_reviews"] += 1
        # One finding per identity (id digest, severity): a file that lists the same finding
        # twice must not make two open items. A stop-level copy wins over a plain one.
        unique = {}
        for f in findings:
            k = (f[DIGEST_FIELD], f["severity"])
            if k not in unique or (stops_run(f, cfg, a.reviewer) and not stops_run(unique[k], cfg, a.reviewer)):
                unique[k] = f
        findings = [f for f in findings if unique.get((f[DIGEST_FIELD], f["severity"])) is f]
        # P2: only CRITICAL and HIGH findings (and any stop-level one) go back to the producing
        # agent. MEDIUM, LOW and INFO go to the review backlog, fixed in one batch before the
        # Phase-4 exit; they never cost a re-dispatch. A finding this gate still tracks (an item the
        # operator reopened, or any unresolved finding of an earlier round, at whatever severity)
        # stays with the round: re-reporting it at a lower severity never moves it to the backlog.
        tracked = {_key_of(i) for i in rb["open_items"]
                   if i.get("phase") == a.phase and i.get("gate") == a.gate and i.get("status") in ("open", "reopened", "blocks_run")}
        tracked |= {_key_of(e) for e in gate.get("findings", []) if not e.get("resolved")}
        to_backlog = [f for f in findings if f["severity"] in cfg["backlog_severities"]
                      and not stops_run(f, cfg, a.reviewer) and f[DIGEST_FIELD] not in tracked]
        findings = [f for f in findings if not any(f is b for b in to_backlog)]
        backlogged = add_to_backlog(rb, a, round_no, to_backlog)
        resolved_keys = {k for k, _ in resolved}
        carried = track_findings(gate, findings, resolved_keys, round_no, cfg, a.reviewer)
        for e in closes:
            e["closing_review"] = {"round": round_no, "reviewer": a.reviewer, "at": now(), "workflow": _workflows(state)[0]}
        closed = {(e[DIGEST_FIELD], e["severity"]) for e in closes if e["workflow"] in _workflows(state)}
        for i in rb["open_items"]:
            if (i.get("phase"), i.get("gate")) == (a.phase, a.gate) and i.get("status") != "resolved" and (
                    (_key_of(i), i.get("severity")) in closed if i.get("must_fix") is True else
                    # what the cap before the repair round carried forward closes in that round as well
                    gate.get("repair") and i.get("status") == "open" and "round" in i and _key_of(i) in resolved_keys):
                i["status"], i["resolved_round"] = "resolved", round_no
        # Stop level sticks to a finding until a round resolves it: the same id and severity
        # reported again without its security classification is still stop-level.
        sticky = {(_key_of(e), e.get("severity")) for e in gate.get("findings", [])
                  if e.get("stop_level") and not e.get("resolved")}

        def stop_level(f):
            return stops_run(f, cfg, a.reviewer) or (f[DIGEST_FIELD], f["severity"]) in sticky
        # Items the operator reopened for this extra round: resolved only when the reviewer
        # lists them under "resolved"; otherwise they are open items again (below).
        reopened = [i for i in rb["open_items"] if i.get("phase") == a.phase
                    and i.get("gate") == a.gate and i.get("status") == "reopened"]
        for i in reopened:
            if _key_of(i) in resolved_keys:
                i["status"], i["resolved_round"] = "resolved", round_no
        reopened = [i for i in reopened if i["status"] == "reopened"]
        # A reopened item was a blocking finding when the cap carried it forward. The authorized
        # round passes only when the reviewer resolves it; reported or not, it still blocks.
        current = {(f[DIGEST_FIELD], f["severity"]) for f in findings}
        for i in reopened:
            if (_key_of(i), i.get("severity")) not in current:
                findings.append({"id": i["id"], DIGEST_FIELD: _key_of(i), "severity": i.get("severity"),
                                 "category": str(i.get("category") or ""), "title": str(i.get("title") or ""),
                                 "source": str(i.get("source") or ""), "security": i.get("security") is True,
                                 "reopened": True})
        if over_cap:
            # The same unresolved finding reported again is already an open item. A re-report
            # matches on the finding identity (id digest and severity, as everywhere else in this
            # script), and a stop-level finding is never set aside as a re-report.
            known = {(_key_of(i), i.get("severity")) for i in rb["open_items"]
                     if i.get("phase") == a.phase and i.get("gate") == a.gate
                     and i.get("status") in ("open", "blocks_run")}
            findings = [f for f in findings
                        if stop_level(f) or (f[DIGEST_FIELD], f["severity"]) not in known]
        findings += carried
        gate.setdefault("history", []).append(dict(
            {"round": round_no, "at": now(), "reviewer": a.reviewer, "blocking": len(findings),
             "ids": [f["id"] for f in findings]},
            **({"over_cap": True, "over_cap_attempt": gate["over_cap_attempts"]} if over_cap else {}),
            **({"resolved": [d for _, d in resolved]} if resolved else {}),
            **({"carried": [f["id"] for f in carried]} if carried else {}),
            **({"backlogged": backlogged} if backlogged else {})))

        escalation, repair, must = None, False, []
        if over_cap and not findings and not was_carried:
            # Rounds used up (it passed its last allowed round, or the cap was lowered) but
            # nothing blocking: the gate passes, as 0.2.15 decided, without counting a round.
            gate["status"] = "passed"
            decision = "PASS"
            reason = (f"gate {key} has used its {cap} review round(s); this review found nothing "
                      f"blocking (not counted as a round)")
        elif over_cap and not findings:
            decision = "CARRY_FORWARD"
            reason = (f"gate {key} already reached its cap of {cap} review rounds; no new blocking "
                      f"finding (its earlier findings stay open items)")
            outstanding = [i for i in rb["open_items"] if i.get("phase") == a.phase and i.get("gate") == a.gate
                           and i.get("status") in ("open", "blocks_run") and "round" in i]
            escalation = escalate(rb, a, gate, cap, "over_cap_review", decision, outstanding, reason,
                                  cfg["max_authorized_extra_rounds"])
        elif not findings and gate.get("repair") and any(
                i.get("status") == "open" and "round" in i and (i.get("phase"), i.get("gate")) == (a.phase, a.gate)
                for i in rb["open_items"]):
            # The cap before the repair round carried plain findings forward; they are still open.
            gate["status"] = "carried_forward"
            decision = "CARRY_FORWARD"
            reason = f"repair round {round_no} of {cap}: no new blocking finding; the gate's earlier open items stay open"
        elif not findings:
            gate["status"] = "passed"
            decision, reason = "PASS", f"round {round_no} of {cap}: no blocking finding"
            if backlogged:
                reason += f" ({len(backlogged)} finding(s) to the review backlog)"
        elif round_no < cap and not over_cap:
            gate["status"] = "open"
            decision = "REVISE"
            reason = (f"round {round_no} of {cap}: {len(findings)} blocking finding(s); fix them "
                      f"and run review round {round_no + 1}")
            if carried:
                reason += (f" ({', '.join(_describe(f) for f in carried)}: list a fixed finding's "
                           f"id under \"resolved\" in the next findings file)")
        else:
            critical = [f for f in findings if stop_level(f)]
            # An unattended run before the code builds on with a security-critical finding below the stop
            # severities: one repair round per gate, then a must-fix that keeps the release closed. A
            # must-fix of this gate that is still open later does not stop the run either.
            build_on = early and _unattended(state)
            must = critical if critical and all(
                f["severity"] not in cfg["stop_severities"] and (build_on or (f[DIGEST_FIELD], f["severity"]) in mine)
                for f in critical) else []
            new = [f for f in must if (f[DIGEST_FIELD], f["severity"]) not in mine]
            repair = bool(new) and not gate.get("repair")
            if new:
                fixes["findings"] += [
                    {"id": f["id"], DIGEST_FIELD: f[DIGEST_FIELD], "severity": f["severity"], "title": f["title"],
                     "gate": key, "workflow": _workflows(state)[0], "found_at": now(), "found_round": round_no,
                     "repair_round": round_no + 1 if repair else None, "closing_review": None} for f in new]
                try:
                    write_must_fix(a.state, fixes)
                except (OSError, ValueError) as e:
                    print(_one_line(f"review-budget: ERROR: must-fix.json not written ({e}): the run stops"), file=sys.stderr)
                    fixes, must, repair = json.loads(fixes_before), [], False
            if must:
                critical = []
            action = "stop" if critical else "repair_round" if repair else "carry_forward"
            gate["status"] = "stopped" if critical else "open" if repair else "carried_forward"
            if repair:
                used = int(gate.get("rounds_used") or 0)
                gate["repair"] = {"at": now(), "rounds_used": used, "max_rounds": used + 1, "closing_reviews": 0}
                gate["max_rounds"] = cap = used + 1
            by_key = {}
            for i in reopened:
                by_key.setdefault((_key_of(i), i.get("severity")), []).append(i)
            if over_cap or gate.get("repair"):
                # A review past the cap that reports an open item again (now stop-level, say)
                # updates that item instead of adding a second one.
                for i in rb["open_items"]:
                    if (i.get("phase") == a.phase and i.get("gate") == a.gate
                            and i.get("status") in ("open", "blocks_run") and "round" in i):
                        by_key.setdefault((_key_of(i), i.get("severity")), []).append(i)
            for f in findings:
                status = "blocks_run" if f in critical or f in must else "open"
                f = dict(f, must_fix=True) if f in must else f
                same = by_key.get((f[DIGEST_FIELD], f["severity"])) or []
                again = same.pop(0) if same else None
                if again is not None:  # a reopened item reported again: the same item, open again
                    again.update({k: v for k, v in f.items() if k not in ("id", DIGEST_FIELD, "reopened")})
                    again.update({"status": status, "round": round_no, "reviewer": a.reviewer})
                    if again in reopened:
                        reopened.remove(again)
                    continue
                rb["open_items"].append(dict(f, phase=a.phase, gate=a.gate, round=round_no,
                                             reviewer=a.reviewer, recorded_at=now(), status=status))
            if critical:
                ids = ", ".join(_describe(f) for f in critical)
                reason = (f"review cap of {cap} rounds reached at gate {key} with stop-level (CRITICAL or security-critical) "
                          f"blocking finding(s): {ids}")
                rb["stopped"] = {"at": now(), "phase": a.phase, "gate": a.gate, "reason": reason,
                                 "finding_ids": [f["id"] for f in critical]}
                decision = "STOP"
            elif repair:
                decision = "REVISE"
                reason = (f"gate {key} used its rounds with security finding(s) open: "
                          f"{', '.join(_describe(f) for f in must)}. One repair round for exactly these, then the run goes on")
            elif must:
                decision = "CARRY_FORWARD"
                reason = (f"gate {key} is at its cap with security finding(s) open: {', '.join(_describe(f) for f in must)}. "
                          f"The run goes on; the builder must fix them, and the release stays refused until a review of this "
                          f"gate closes them")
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
        for i in reopened:  # not reached by the cap branch (cannot happen at the cap): keep it open
            i["status"] = "open"
        if decision in ("CARRY_FORWARD", "STOP") and escalation is None:
            residual = [i for i in rb["open_items"] if i.get("phase") == a.phase and i.get("gate") == a.gate
                        and i.get("status") in ("open", "blocks_run") and "round" in i]
            escalation = escalate(rb, a, gate, cap, "over_cap_review" if over_cap else "cap_reached",
                                  decision, residual, reason, cfg["max_authorized_extra_rounds"])
        if json.dumps(fixes) != fixes_before:
            try:
                write_must_fix(a.state, fixes)
            except (OSError, ValueError) as e:
                if decision != "STOP":
                    raise UsageError(f"must-fix.json not written: {e}; round {round_no} of gate {key} was NOT recorded")
        write_error = try_save(a.state, state, lock_error)
        if write_error and json.dumps(fixes) != fixes_before:
            try:
                write_must_fix(a.state, json.loads(fixes_before))  # the state kept its old findings: so does the file
            except OSError as e:
                write_error = f"{write_error}; must-fix.json could not be put back either: {e}"
        if not write_error and decision in ("CARRY_FORWARD", "STOP", "REVISE") and (decision != "REVISE" or repair):
            # Still under the lock: the emitter rewrites the state file, and a round or an
            # answer that ran between our write and its rewrite would otherwise be lost.
            run_emitter(a.state)
    finally:
        if fd is not None:
            os.close(fd)
    if write_error:
        if decision == "STOP":
            return _stop_even_unwritten(a.state, reason, write_error)
        raise UsageError(f"state not written ({a.state}): {write_error}; round {round_no} of gate "
                         f"{key} was NOT recorded and its decision ({decision}) is withheld")
    print(f"REVIEW-BUDGET: {decision}")
    print(f"REASON: {_one_line(reason)}")
    if backlogged:
        print(_one_line(f"BACKLOG: {', '.join(backlogged)} (MEDIUM/LOW/INFO: fix in the batch before the "
                        f"Phase-4 exit; not a reason to re-dispatch)"))
    if decision == "REVISE":
        print(f"ROUNDS-LEFT: {cap - round_no}")
    if must:
        print(_one_line(f"{'REPAIR-ROUND' if repair else 'MUST-FIX'}: {', '.join(f'{key}:' + f['id'] for f in must)}"))
    if reviews_left is not None:
        print(f"MUST-FIX-REVIEWS-LEFT: {max(reviews_left, 0)}")
    if aside:
        print(_one_line(f"STORED: {', '.join(aside)}"))
    if stay:
        print(_one_line(f"STAYS-OPEN: {', '.join(stay)}"))
    if escalation is not None:
        print(f"ESCALATE: {_one_line(escalation['question'])}")
        print(f"OPTIONS: {', '.join(escalation['options'])}")
        print(f"ESCALATION-ID: {escalation['id']}")
    return EXIT[decision]


def escalate(rb, a, gate, cap, trigger, decision, findings, reason, allowance=0):
    """P1: a review loop that reaches its cap, or is run again past it, stops looping (the
    caller never gets REVISE) and is escalated to the operator. Record what the operator must
    decide; `review-budget.py answer` records the answer. A new escalation of the same gate
    supersedes an unanswered older one, so only the latest can be answered."""
    ids = [f["id"] for f in findings]
    shown = ", ".join(ids[:ESCALATION_IDS_SHOWN]) + (
        f" and {len(ids) - ESCALATION_IDS_SHOWN} more" if len(ids) > ESCALATION_IDS_SHOWN else "")
    if decision == "STOP":
        options = ["stop_run"]
        question = (f"Review gate {a.phase}:{a.gate} stopped the run at its cap of {cap} rounds "
                    f"({len(ids)} residual finding(s): {shown}). The run ends; the findings are in "
                    f"the open-items report.")
    else:
        can_extend = int(gate.get("extra_rounds") or 0) < allowance
        options = [o for o in ANSWERS if can_extend or o != "authorize_extra_round"]
        what = (f"{len(ids)} blocking finding(s) left ({shown})" if ids
                else "no blocking finding left, but a review ran past the cap")
        question = (f"Review gate {a.phase}:{a.gate} is at its cap of {cap} rounds with {what}. "
                    + ("Accept them as open items and continue, authorize exactly one more review "
                       "round, or stop the run?" if can_extend else
                       "No extra round can be authorized for it. Accept them as open items and "
                       "continue, or stop the run?"))
    for e in rb["escalations"]:
        if e.get("phase") == a.phase and e.get("gate") == a.gate and e.get("status") == "pending":
            e["status"] = "superseded"
    entry = {"id": f"ESC-{len(rb['escalations']) + 1}", "at": now(), "phase": a.phase,
             "gate": a.gate, "reviewer": a.reviewer, "trigger": trigger, "decision": decision,
             "rounds_used": int(gate.get("rounds_used") or 0), "max_rounds": cap,
             "finding_ids": ids, "question": question, "options": options, "status": "pending"}
    rb["escalations"].append(entry)
    return entry


TEXT_MAX = 2000
ESCALATION_IDS_SHOWN = 5


def _operator_text(value, what):
    """An operator record field: non-empty after stripping, valid Unicode, at most TEXT_MAX."""
    if not isinstance(value, str) or not value.strip():
        raise UsageError(f"{what} is empty: an answer needs the operator's own words and the "
                         f"question that was asked")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise UsageError(f"{what} is not valid Unicode")
    if len(value) > TEXT_MAX:
        raise UsageError(f"{what} is longer than {TEXT_MAX} characters")
    return value.strip()


def _unattended(state):
    mode = state.get("run_mode")
    return (os.environ.get("CONDUCTOR_UNATTENDED") == "1"
            or (isinstance(mode, dict) and mode.get("mode") == "unattended"))


def cmd_answer(a):
    """P1: record the operator's answer to one pending escalation, exactly once.

    accept_open_items  the carried-forward findings stay open items; the phase continues.
    authorize_extra_round  the gate gets exactly one more review round (its cap becomes the
                       rounds used + 1), its carried-forward items are reopened for it.
    stop_run           the run stops (review_budget.stopped), as a STOP at the cap would.
    A STOP escalation accepts only stop_run (rule D1: a stopped run is never reopened). An
    unattended run records no answers. The answer is bound to the escalation id it names, and
    only the latest, still pending escalation of a gate can be answered, so neither a replay
    nor a stale approval buys a round. The state file cannot authenticate the operator: this
    is an audited record of the answer, with the operator's words, not proof of who gave it."""
    cfg, _ = load_config()
    if not re.fullmatch(r"ESC-[1-9][0-9]*", a.escalation or ""):
        raise UsageError("--escalation must be an escalation id such as ESC-3 (the ESCALATION-ID line)")
    verbatim = _operator_text(a.operator_verbatim, "--operator-verbatim")
    question = _operator_text(a.question, "--question")
    fd, lock_error = try_lock(a.state)
    try:
        if lock_error is not None:
            raise UsageError(f"cannot take the state lock: {lock_error}")
        state = load_state(a.state)
        check_budget_block(state, a.state)
        if _unattended(state):
            raise UsageError("an unattended run records no operator answers: the decision line "
                             "stands (docs/UNATTENDED.md, review-cap-escalation)")
        load_must_fix(a.state, state)
        rb = budget_block(state, cfg)
        matches = [e for e in rb["escalations"] if e.get("id") == a.escalation]
        if len(matches) != 1:
            raise UsageError(f"no escalation {a.escalation} in {a.state}" if not matches else
                             f"escalation id {a.escalation} is not unique in {a.state}")
        esc = matches[0]
        if esc.get("status") != "pending":
            raise UsageError(f"escalation {a.escalation} is {esc.get('status')}: only a pending "
                             f"escalation can be answered, and only once")
        if a.decision not in esc.get("options", []):
            raise UsageError(f"escalation {a.escalation} does not offer {a.decision} "
                             f"(options: {', '.join(esc.get('options', []))})")
        phase, gate_name = esc["phase"], esc["gate"]
        key = f"{phase}:{gate_name}"
        gate = rb["gates"].get(key)
        if gate is None:
            raise UsageError(f"escalation {a.escalation} names gate {key}, which has no record")
        latest = [e for e in rb["escalations"] if e.get("phase") == phase and e.get("gate") == gate_name][-1]
        if latest is not esc or esc.get("rounds_used") != int(gate.get("rounds_used") or 0):
            raise UsageError(f"escalation {a.escalation} is not the latest escalation of gate {key} at "
                             f"its current round count: answer the latest one")
        if rb["stopped"] and a.decision != "stop_run":
            raise UsageError(f"the run was stopped ({rb['stopped'].get('reason')}); a STOP is final "
                             f"and no answer reopens it (rule D1)")
        used = int(gate.get("rounds_used") or 0)
        hit = None
        if a.decision == "authorize_extra_round":
            if gate.get("status") != "carried_forward":
                raise UsageError(f"gate {key} is {gate.get('status')}: only a carried-forward gate "
                                 f"can be given an extra review round")
            if any(z.get("operator_verbatim") == verbatim for z in rb["authorizations"]
                   if z.get("phase") == phase and z.get("gate") == gate_name):
                raise UsageError(f"these operator words already authorized a round of gate {key}: "
                                 f"each authorization needs the operator's own answer to this escalation; ask again "
                                 f"and record the operator's new words")
            given = int(gate.get("extra_rounds") or 0)
            if given >= cfg["max_authorized_extra_rounds"]:
                raise UsageError(f"gate {key} already had {given} extra round(s) authorized, the "
                                 f"limit (review_budget.max_authorized_extra_rounds)")
            gate["extra_rounds"] = given + 1
            gate["max_rounds"] = cap = used + 1
            gate["status"] = "open"
            for i in rb["open_items"]:
                # Only findings the round cap carried forward (they have a round and a
                # reviewer); a validation timeout item is not under review again.
                if (i.get("phase") == phase and i.get("gate") == gate_name and i.get("status") == "open"
                        and "round" in i):
                    i["status"] = "reopened"
            rb["authorizations"].append({"id": f"AUTH-{len(rb['authorizations']) + 1}", "at": now(),
                                         "escalation": esc["id"], "phase": phase, "gate": gate_name,
                                         "decision": "authorize_extra_round", "question": question,
                                         "operator_verbatim": verbatim, "recorded_by": a.recorded_by,
                                         "rounds_used": used, "max_rounds": cap})
            reason = (f"operator authorized one extra review round for gate {key}: round "
                      f"{used + 1} of {cap}")
            hit = {"action": "authorize_extra_round", "limit": cap, "finding_ids": []}
        elif a.decision == "stop_run":
            if not rb["stopped"]:
                reason = (f"operator chose stop_run at escalation {esc['id']} (gate {key}, cap "
                          f"{gate.get('max_rounds')} rounds)")
                rb["stopped"] = {"at": now(), "phase": phase, "gate": gate_name, "reason": reason,
                                 "finding_ids": list(esc.get("finding_ids", []))}
                gate["status"] = "stopped"
                hit = {"action": "stop", "limit": int(gate.get("max_rounds") or 1),
                       "finding_ids": list(esc.get("finding_ids", []))}
            else:
                reason = f"operator acknowledged the stop at escalation {esc['id']} (gate {key})"
        else:
            reason = (f"operator accepted the open items of gate {key} at escalation {esc['id']}; "
                      f"the phase continues")
            hit = {"action": "accept_open_items", "limit": int(gate.get("max_rounds") or 1),
                   "finding_ids": list(esc.get("finding_ids", []))}
        esc.update({"status": "answered", "answer": a.decision, "answered_at": now(),
                    "operator_verbatim": verbatim, "question_asked": question,
                    "recorded_by": a.recorded_by})
        if hit is not None:
            rb["cap_hits"].append(dict({"at": now(), "kind": "review_rounds", "phase": phase,
                                        "gate": gate_name, "used": used, "reason": reason}, **hit))
        write_error = try_save(a.state, state, None)
        if not write_error and hit is not None:
            run_emitter(a.state)  # under the lock, as in cmd_round
    finally:
        if fd is not None:
            os.close(fd)
    if write_error:
        raise UsageError(f"state not written ({a.state}): {write_error}; the answer to "
                         f"{a.escalation} was NOT recorded")
    print("REVIEW-BUDGET: ANSWERED")
    print(f"REASON: {_one_line(reason)}")
    return 0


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
        out = subprocess.run(["ps", "-A", "-o", "pid=", "-o", "ppid="], stdout=subprocess.PIPE, start_new_session=True,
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


def _marked_pids(marker):
    """Live processes whose environment holds RUN_ID_VAR=marker: the validator and its
    descendants, also those that left its process group (setsid) or were orphaned. Linux reads
    /proc/<pid>/environ; macOS and the BSDs read `ps -E`, which cannot show the environment of
    protected system binaries."""
    token = f"{RUN_ID_VAR}={marker}"
    me = os.getpid()
    found = []
    if os.path.exists("/proc/self/environ"):
        want = token.encode()
        for name in os.listdir("/proc"):
            if not name.isdigit() or int(name) == me:
                continue
            try:
                with open(f"/proc/{name}/environ", "rb") as f:
                    if want in f.read().split(b"\0"):
                        found.append(int(name))
            except OSError:
                continue
        return found
    try:
        out = subprocess.run(["ps", "-ww", "-A", "-E", "-o", "pid=", "-o", "command="],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, start_new_session=True,
                             timeout=10).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and parts[0].isdigit() and int(parts[0]) != me and token in parts[1].split():
            found.append(int(parts[0]))
    return found


def _alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _group_alive(pgid):
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _sweep_leftovers(proc, marker):
    """After the validator exited: SIGTERM, then SIGKILL after a grace, to what is left of its
    process group and to every process carrying its run marker. No wait when nothing is left."""
    pids = _marked_pids(marker)
    if not pids and not _group_alive(proc.pid):
        return
    _signal_all(proc.pid, pids, signal.SIGTERM)
    deadline = time.monotonic() + KILL_GRACE_SECONDS
    while time.monotonic() < deadline:
        if not _group_alive(proc.pid) and not any(_alive(p) for p in pids):
            return
        time.sleep(0.1)
    _signal_all(proc.pid, pids + _marked_pids(marker), signal.SIGKILL)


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


def _stop_group(proc, marker):
    """SIGTERM, then SIGKILL after a grace, to proc's process group, every descendant and every
    process carrying the run marker."""
    pids = _descendants(proc.pid) + _marked_pids(marker)
    _signal_all(proc.pid, [proc.pid] + pids, signal.SIGTERM)
    try:
        proc.wait(timeout=KILL_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        pass
    _signal_all(proc.pid, [proc.pid] + pids + _descendants(proc.pid) + _marked_pids(marker),
                signal.SIGKILL)
    proc.wait()


def run_with_budget(cmd, budget, env):
    """Run cmd for at most `budget` seconds.

    Returns (rc, timed_out, elapsed, stdout, stderr, interrupted_by). If the runner itself gets
    SIGTERM, SIGINT or SIGHUP (its caller gave up first) before the validator has answered, the
    validator's group is killed the same way and interrupted_by is the signal number, so the caller
    can still record the cap hit. An answer (exit 0) counts, signal or not.
    """
    marker = os.urandom(16).hex()
    env = dict(env, **{RUN_ID_VAR: marker})
    with tempfile.TemporaryDirectory(prefix="review-budget-run.") as work:
        out_p, err_p = os.path.join(work, "stdout"), os.path.join(work, "stderr")
        # Only noted, from before the validator starts until its result is recorded (cmd_run), so that no
        # signal can leave the validator running or lose the cap hit.
        caught = []
        for s in STOP_SIGNALS:
            signal.signal(s, lambda signum, _frame: caught.append(signum))
        with open(out_p, "wb") as out, open(err_p, "wb") as err:
            start = time.monotonic()
            try:
                proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=out, stderr=err,
                                        start_new_session=True, env=env)
            except OSError as e:
                raise UsageError(f"cannot start validator {cmd[0]!r}: {e}")
        while proc.poll() is None and not caught and time.monotonic() - start < budget:
            time.sleep(0.05)
        rc = proc.poll()
        # A validator that failed together with the signal was most likely stopped by the same caller.
        interrupted_by = caught[0] if caught and rc != 0 else None
        timed_out = rc is None or interrupted_by is not None
        if timed_out:
            _stop_group(proc, marker)
            rc = 124
        elapsed = time.monotonic() - start
        # A process the validator left behind (in its group, or carrying its run marker after a
        # setsid) must not outlive it.
        _sweep_leftovers(proc, marker)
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
    # Fail before running anything if the decision could not be recorded.
    check_budget_block(load_state(a.state), a.state)
    env = dict(os.environ)
    # The helpers (agy-print.sh, gemini-review.sh) read the same variable, so their own timeouts
    # line up with this one.
    env["CONDUCTOR_VALIDATION_BUDGET_SECONDS"] = str(budget)
    rc, timed_out, elapsed, stdout, stderr, interrupted_by = run_with_budget(cmd, budget, env)
    # A helper that hit its own (inner) timeout exits non-zero and says so on a BUDGET: line.
    # The line is only believed together with a failing exit: a validator that exits 0 has
    # given a verdict, and text in its output (which can echo model output) must not be able
    # to turn that verdict into a timeout.
    self_reported = rc != 0 and bool(BUDGET_LINE_RE.search(stdout))
    hit = timed_out or self_reported
    if not hit:  # nothing to record: a stop signal may end this process again
        for s in STOP_SIGNALS:
            signal.signal(s, signal.SIG_DFL)

    def pass_on():
        sys.stdout.write(stdout)
        if stdout and not stdout.endswith("\n"):
            sys.stdout.write("\n")
        sys.stderr.write(stderr)

    if not hit:
        pass_on()
        if rc == 124:
            # Exit 124 from this runner means a budget hit and nothing else.
            print(f"review-budget: the validator itself exited 124 without a budget hit; exiting "
                  f"{VALIDATOR_OWN_124_EXIT} so that 124 keeps meaning a budget hit", file=sys.stderr)
            return VALIDATOR_OWN_124_EXIT
        if rc < 0:
            # Killed by a signal that did not come from this runner: report it the way a shell
            # does (128 + signal number), never as the runner's own codes.
            print(f"review-budget: the validator was killed by signal {-rc} (not a budget hit); "
                  f"exiting {128 - rc}", file=sys.stderr)
            return 128 - rc
        return rc
    return record_validation_timeout(a, cfg, budget, elapsed, timed_out, interrupted_by, pass_on)


def effective_tier(cli_tier, state_tier):
    """Return (tier, note). --tier wins; the state's tier is stripped and case-folded like a
    severity. A state tier that is not a string or not a known tier counts as CRITICAL, the
    strictest (fail-safe); no tier at all is "" (lower tiers' rule: carry forward)."""
    if cli_tier:
        return cli_tier.upper(), None
    if state_tier is None or (isinstance(state_tier, str) and not state_tier.strip()):
        return "", None
    if isinstance(state_tier, str):
        text = state_tier.strip().casefold()
        for t in TIERS:
            if text == t.casefold():
                return t, None
    return "CRITICAL", (f"the state's tier {state_tier!r} is not one of {', '.join(TIERS)}; "
                        f"treated as CRITICAL, the strictest")


def record_validation_timeout(a, cfg, budget, elapsed, timed_out, interrupted_by=None, pass_on=lambda: None):
    """Record one validation timeout as an open item and a cap hit; return 124.

    If the state cannot be read or written, a STOP still prints REVIEW-BUDGET: STOP and returns
    124 (with a stderr line); a carry-forward that cannot be recorded returns 2."""

    if interrupted_by is not None:
        detected_by = "runner_signal"
    else:
        detected_by = "runner_budget" if timed_out else "validator_report"
    fd, lock_error = try_lock(a.state)
    state_error = None
    try:
        try:
            state = load_state(a.state)
            check_budget_block(state, a.state)
        except UsageError as e:
            state_error = str(e)
            state = {}  # decide from --tier alone; nothing is written
        rb = budget_block(state, cfg)
        tier, tier_note = effective_tier(a.tier, state.get("tier"))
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
        if tier_note:
            reason += f" ({tier_note})"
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
                               "detected_by": detected_by,
                               **({"interrupted_by_signal": interrupted_by}
                                  if interrupted_by is not None else {})})
        if stop and not rb["stopped"]:
            rb["stopped"] = {"at": now(), "phase": a.phase, "gate": a.gate,
                             "reason": f"{reason}; tier {tier} requires an independent validation",
                             "finding_ids": [item["id"]]}
        if state_error is None:
            state_error = try_save(a.state, state, lock_error)
        if state_error is None:
            run_emitter(a.state)  # under the lock, as in cmd_round
    finally:
        if fd is not None:
            os.close(fd)
    # The hit is recorded: only now the validator's output, which a caller may never read. A stop signal
    # may end this process again.
    for s in STOP_SIGNALS:
        signal.signal(s, signal.SIG_DFL)
    try:
        pass_on()
    except OSError:  # nobody reads it any more
        pass
    if timed_out:
        print("VALIDATION-STATUS: TIMEOUT")
        print("VERDICT: ERROR")
        print(f"SUMMARY: {_one_line(reason)}")
        print(f"BUDGET: validation exceeded its wall-clock budget of {budget} s")
    if state_error is not None and not stop:
        print("VERDICT: ERROR")
        print(_one_line(f"SUMMARY: {reason}; this budget hit could NOT be recorded in the state file: "
                        f"{state_error}"))
        sys.stdout.flush()
        print(f"review-budget: ERROR: state not written ({a.state}): {state_error}; the budget hit "
              f"was NOT recorded (exit 2)", file=sys.stderr)
        return 2
    print(f"REVIEW-BUDGET: {'STOP' if stop else 'CARRY_FORWARD'}")
    sys.stdout.flush()
    if state_error is not None:
        print(f"review-budget: ERROR: this STOP was NOT recorded in {a.state}: {state_error}; the "
              f"run must stop anyway (exit 124 with REVIEW-BUDGET: STOP: STOP wins over a state "
              f"error)", file=sys.stderr)
    return 124


# ---------------------------------------------------------------- report / config

def print_fixes(fixes):
    for shown, e, own in fixes:
        print(_one_line(f"- {shown} ({e['severity']}): {e.get('title') or '-'}" + ("" if own else " (left open by an earlier run)")))


def cmd_report(a):
    state = load_state(a.state)
    rb = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
    items, hits, stopped = rb.get("open_items") or [], rb.get("cap_hits") or [], rb.get("stopped")
    escalations, auths = rb.get("escalations") or [], rb.get("authorizations") or []
    problem = None
    try:
        fixes = open_fixes(state, load_must_fix(a.state, state))
    except UsageError as e:  # then what the state alone says
        problem = str(e)
        fixes = [(full_name(i), i, True) for i in items if isinstance(i, dict) and i.get("must_fix") is True
                 and i.get("status") != "resolved" and all(isinstance(i.get(k), str) for k in ("id", "severity", "phase", "gate"))]
    if a.format == "json":
        print(json.dumps({"must_fix": {"open": [shown for shown, _, _ in fixes], "problem": problem},
                          "stopped": stopped, "open_items": items, "cap_hits": hits,
                          "escalations": escalations, "authorizations": auths,
                          "backlog": rb.get("backlog") or []}, indent=2))
        return 0
    if problem:
        print(f"**NOT RELEASED: the record of must-fix findings is damaged.** {_one_line(problem)}\n")
    if fixes:
        phase = state.get("current_phase")
        phase = phase.get("number") if isinstance(phase, dict) else phase
        print(f"**NOT RELEASED: {len(fixes)} {'/'.join(sorted({str(i.get('severity')) for _, i, _ in fixes}))} security finding(s) "
              f"open.** The run got to phase {_one_line(phase)}; what it built is in this project folder. A review of the "
              f"finding's own gate must close it first.\n")
        print_fixes(fixes)
        print()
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
            sev = i.get("severity")
            if "severity_raw" in i:
                sev = f"{sev} (reported as {i['severity_raw']!r})"
            cells = [i.get("id"), sev, i.get("category") or "-", i.get("phase"),
                     i.get("gate"), i.get("status"), i.get("title") or "-"]
            print("| " + " | ".join(str(c).replace("|", "\\|").replace("\n", " ") for c in cells) + " |")
        print()
    pending = [e for e in escalations if isinstance(e, dict) and e.get("status") == "pending"]
    print(f"Escalations to the operator: {len(escalations)} ({len(pending)} unanswered)")
    for e in escalations:
        if isinstance(e, dict):
            print(f"- {e.get('at')} phase {e.get('phase')} gate {e.get('gate')} ({e.get('trigger')}, "
                  f"{e.get('decision')}): {e.get('status')}"
                  + (f", answer {e.get('answer')}" if e.get("answer") else ""))
    if auths:
        print(f"\nExtra review rounds authorized by the operator: {len(auths)}")
        for z in auths:
            if isinstance(z, dict):
                print(f"- {z.get('at')} phase {z.get('phase')} gate {z.get('gate')}: cap now "
                      f"{z.get('max_rounds')}; operator: {str(z.get('operator_verbatim'))[:200]!r}")
    backlog = rb.get("backlog") or []
    if backlog:
        still_open = [b for b in backlog if isinstance(b, dict) and b.get("status") == "open"]
        print(f"\nReview backlog (MEDIUM/LOW/INFO): {len(backlog)} item(s), {len(still_open)} open")
        for b in backlog:
            if isinstance(b, dict):
                print(_one_line(f"- {b.get('id')} {b.get('status')} {b.get('severity')} phase {b.get('phase')} "
                                f"gate {b.get('gate')}: {str(b.get('title') or b.get('finding_id'))[:200]}"))
    print()
    print(f"Cap hits recorded: {len(hits)}")
    for h in hits:
        print(f"- {h.get('at')} {h.get('kind')} phase {h.get('phase')} gate {h.get('gate')}: "
              f"limit {h.get('limit')}, used {h.get('used')}, action {h.get('action')}")
    return 0


def cmd_must_fix(a):
    state = load_state(a.state)
    check_budget_block(state, a.state)
    fixes = open_fixes(state, load_must_fix(a.state, state))
    print(f"MUST-FIX: {len(fixes) or 'none'}")
    print_fixes(fixes)
    return 0


def cmd_config(a):
    cfg, src = load_config()
    if a.json:
        print(json.dumps({"config": cfg, "sources": src}, indent=2))
        return 0
    print(f"defaults file: {DEFAULTS_FILE}")
    for k in ("max_review_rounds", "max_review_rounds_by_phase", "validation_budget_seconds",
              "stop_severities", "security_stop_severities", "security_categories", "security_sources",
              "max_authorized_extra_rounds", "backlog_severities"):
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
    m = sub.add_parser("must-fix")
    m.add_argument("--state", required=True)
    c = sub.add_parser("config")
    c.add_argument("--json", action="store_true")
    bl = sub.add_parser("backlog")
    bl.add_argument("action", choices=("list", "check", "close"))
    bl.add_argument("--state", required=True)
    bl.add_argument("--json", action="store_true")
    bl.add_argument("--id")
    bl.add_argument("--resolution", choices=BACKLOG_RESOLUTIONS)
    bl.add_argument("--evidence")
    bl.add_argument("--operator-verbatim")
    bl.add_argument("--recorded-by", default="orchestrator")
    z = sub.add_parser("answer")
    z.add_argument("--state", required=True)
    z.add_argument("--escalation", required=True)
    z.add_argument("--decision", required=True, choices=ANSWERS)
    z.add_argument("--operator-verbatim", required=True)
    z.add_argument("--question", required=True)
    z.add_argument("--recorded-by", choices=("orchestrator",), default="orchestrator")
    a = p.parse_args(argv)
    try:
        if a.cmd == "round":
            return cmd_round(a)
        if a.cmd == "answer":
            return cmd_answer(a)
        if a.cmd == "backlog":
            if a.action == "close" and not a.resolution:
                raise UsageError("backlog close needs --id and --resolution fixed|accepted")
            return cmd_backlog(a)
        if a.cmd == "run":
            return cmd_run(a)
        if a.cmd == "report":
            return cmd_report(a)
        if a.cmd == "must-fix":
            return cmd_must_fix(a)
        if a.cmd == "config":
            return cmd_config(a)
        p.print_usage(sys.stderr)
        return 2
    except UsageError as e:
        print(f"review-budget: ERROR: {_one_line(e)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
