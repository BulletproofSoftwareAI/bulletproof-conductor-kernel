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
          Spec alignment: `--verdict ALIGNED|DRIFT|AMBIGUOUS` is the reviewer's own word and is kept
          in the history entry, which the phase hook asks for before it lets ALIGNED open Phase 3.
          It is required at this gate, which belongs to --phase 2. ALIGNED is refused (exit 2, nothing
          recorded) while a finding of MEDIUM or higher, or at stop level, new, earlier or in the
          backlog, is not listed under "resolved". The decision does not matter for it.
          Design review (process version 2 only): `--phase 2 --gate design_review --sections
          requirements,security,architecture,alignment`, and --findings is the critic's report itself:
          a heading for each of the four sections, one ```json block with the findings, each with its
          `section`, and one line "ALIGNMENT: ALIGNED|MISALIGNED|AMBIGUOUS" (--verdict, if given, must
          say the same). A missing, unknown or double section is refused. ALIGNED means no alignment
          finding above LOW, MISALIGNED that there is one; a report that contradicts itself is refused.
          An open finding that comes back with a lower severity needs a "downgrade_reason" and then
          counts at the new one. AMBIGUOUS without an alignment finding is recorded as the MEDIUM
          alignment finding DR-AMBIGUOUS. PASS, which needs ALIGNED, writes spec_alignment,
          post_architect and post_extraction, and their round to the gate's source_round (never
          post_ciso, which keeps its own review in Phase 1, as in version 1); a
          later round that does not pass takes them back. There are two rounds at most: no repair round,
          no authorized extra round and no review past the cap. An alignment or stop-level finding still
          open after the second stops the run, any other is carried forward. The second round must name
          all that `recheck` prints.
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
          Repair round: at the cap of a gate below Phase 3 (--phase and the state's
          current_phase.number), an unattended run gets one more round for stop-level findings, once
          per gate name and run, in the domain dev only (or none given): REVISE. Not for a CRITICAL
          or a severity in stop_severities: those stop the run.
          The findings are "blocks_run" items from that moment (must-fixes: they block the release,
          not the run). Still open after the repair round: CARRY_FORWARD, or STOP at the gate
          spec_alignment. Once given, all this holds in either run mode.
          Closing review: `round ... --closing`, from Phase 3 on, only for a gate with a must-fix
          whose repair round was reviewed, and only by a reviewer that raised the must-fix (any
          other is refused, exit 2, and uses up no closing review). Only an id it lists under
          "resolved" closes a must-fix;
          an ordinary round that lists one is refused (exit 2). At most max_closing_rounds_per_gate
          and max_closing_rounds_per_run. PASS: all closed. REVISE: fix and run the next one.
          CARRY_FORWARD: none is left, the release stays blocked. A new HIGH is a must-fix, a
          CRITICAL is a STOP. The history entry holds the commit that was checked out.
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
          Apart from those two, a gate that has reached its cap never returns REVISE again. A later review of a
          carried-forward gate still has its findings read: new ones become open items (another
          cap hit), and a new stop-level one stops the run.

  recheck Print what the next round of the gate design_review must name: the ids still open, and the
          rules of .conductor/design.json and the design files changed since its last round.
            review-budget.py recheck --gate design_review [--state conductor-state.json]
          Exit 0, also when nothing is left to name; 2 before the first round. Writes nothing to the state.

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
          SIGHUP, it kills the validator's group, records the cap hit and exits 124 as well. The
          output follows only after the cap hit is recorded and audited, and a caller that stops
          reading it cannot hold the runner: after a pause of 60 s, or 10 s if a stop signal came
          before, it ends by SIGALRM. Keep the budget below any limit the caller puts on the runner
          (Claude Code's Bash tool stops a foreground command after at most 600 s; the 300 s
          default fits inside it).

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

  restore Put back the review rounds that the state lost, from the mark beside it.
            review-budget.py restore --state conductor-state.json
          Every command that writes the review budget also writes .conductor/runs/review-rounds.json:
          the run's id and start time and a copy of review_budget. When the state holds less than
          the mark of the same run (no gates, fewer rounds, a stop taken out), every other command
          refuses it with exit 2 and names this one. A stopped run stays stopped.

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
             entry of the wrong shape, an unresolved must-fix without its open item), or it holds no
             gate although the phase history or a recorded design test shows that the run had
             reviews (`backlog check` refuses that too), or a decision other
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
import contextlib
import fcntl
import hashlib
import json
import os
import re
import shlex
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
    "max_closing_rounds_per_gate": 2,
    "max_closing_rounds_per_run": 6,
    "backlog_severities": ["MEDIUM", "LOW", "INFO"],
}
# P2: severities that always re-dispatch; no configuration can send them to the backlog.
NEVER_BACKLOG = ("CRITICAL", "HIGH")
BACKLOG_STATUSES = ("open", "fixed", "accepted")
BACKLOG_RESOLUTIONS = ("fixed", "accepted")

ROUNDS_RANGE = (1, 20)
EXTRA_ROUNDS_RANGE = (0, 5)
CLOSING_ROUNDS_RANGE = (0, 20)
BUDGET_RANGE = (1, 3600)
KILL_GRACE_SECONDS = 3
SEVERITIES = ("CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO")
SEVERITY_ALIASES = {"crit": "CRITICAL", "med": "MEDIUM", "informational": "INFO"}
# "repaired": a gate that had its repair round, for the rest of the run unless it stops. 0.4.0 refuses the
# status, so a run that steps back to it stops there instead of closing a must-fix in an ordinary round.
GATE_STATUSES = ("open", "passed", "carried_forward", "stopped", "repaired")
ESCALATION_STATUSES = ("pending", "answered", "superseded")
MUST_FIX_ACTIONS = ("repair_round", "must_fix")  # cap hits that name a must-fix: it blocks the release, not the run
ANSWERS = ("accept_open_items", "authorize_extra_round", "stop_run")
VERDICTS = ("ALIGNED", "DRIFT", "AMBIGUOUS")  # the spec-alignment reviewer's, the one verdict kept with its round
DRIFTS = ("CRITICAL", "HIGH", "MEDIUM")  # a spec-alignment finding this severe is DRIFT, never ALIGNED with a backlog
DESIGN_REVIEW = "design_review"  # process version 2: one review of the whole design, which writes DESIGN_GATES
DESIGN_KEY = "2:design_review"
DESIGN_SECTIONS = ("requirements", "security", "architecture", "alignment")
DESIGN_GATES = ("post_extraction", "post_architect", "spec_alignment")  # not post_ciso: it has its own review
DESIGN_WORDS = ("ALIGNED", "MISALIGNED", "AMBIGUOUS")
DESIGN_MAX_ROUNDS = 2
AMBIGUOUS_ID = "DR-AMBIGUOUS"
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

EXIT = {"PASS": 0, "REVISE": 10, "CARRY_FORWARD": 11, "STOP": 20}


class UsageError(Exception):
    pass


STOP_SIGNALS = (signal.SIGTERM, signal.SIGINT, signal.SIGHUP)
NOTED = []  # stop signals `run` has caught and not acted on yet
READ_SECONDS = {"stopped": 10, "hit": 60}  # how long a caller of `run` may pause in reading the result
PAUSE = []  # the limit that holds now, if any


def stop_signals_act(seconds=None):
    """From here on a stop signal ends this process at once. One that was only noted so far, or `seconds`, limits how long
    the caller may pause in reading: then SIGALRM ends the process, also while Python itself shuts down."""
    before = signal.pthread_sigmask(signal.SIG_BLOCK, STOP_SIGNALS)  # none falls between the two kinds of handler
    for s in STOP_SIGNALS:
        signal.signal(s, signal.SIG_DFL)
    PAUSE[:] = [READ_SECONDS["stopped"]] if NOTED else [seconds] if seconds is not None else []
    if PAUSE:  # without a limit of its own, an alarm the caller has set stays
        signal.signal(signal.SIGALRM, signal.SIG_DFL)
        signal.setitimer(signal.ITIMER_REAL, *PAUSE)
    signal.pthread_sigmask(signal.SIG_SETMASK, before)


def pass_on(stream, text):
    """Write in small pieces; each one the caller takes starts the limit again."""
    if stream is None:  # the runner was started without it
        return
    for i in range(0, len(text), 4096):
        stream.write(text[i:i + 4096])
        stream.flush()
        if PAUSE:
            signal.setitimer(signal.ITIMER_REAL, *PAUSE)


def tell(stream, *lines):
    """Print for a caller that may be gone: then the rest goes nowhere, and the exit code stays what it is."""
    if stream is None:
        return
    try:
        for line in lines:
            print(line, file=stream)
        stream.flush()
    except OSError:
        nowhere = os.open(os.devnull, os.O_WRONLY)
        os.dup2(nowhere, stream.fileno())  # else Python writes what is left at its end, and exits with 120
        os.close(nowhere)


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
    for key in ("max_closing_rounds_per_gate", "max_closing_rounds_per_run"):
        _int_in(cfg[key], CLOSING_ROUNDS_RANGE, f"review_budget.{key}")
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
    given, plus one), so a configuration change never adds rounds to an authorized gate. A
    repair round works the same way, and is always the last one."""
    if gate_name == DESIGN_REVIEW:  # no repair round and no extra round
        return min(rounds_cap(cfg, phase), DESIGN_MAX_ROUNDS)
    repair = rb["gates"][f"{phase}:{gate_name}"].get("repair_round")
    if repair:
        return repair + 1
    auths = [z for z in rb.get("authorizations", [])
             if z.get("phase") == phase and z.get("gate") == gate_name]
    return auths[-1]["max_rounds"] if auths else rounds_cap(cfg, phase)


def _one_line(text):
    """Protocol output is one line per field: a character that is not printable in
    reviewer-supplied text (a finding id, say), such as a control character or a Unicode line or
    paragraph separator, is shown as '?', so it cannot forge a line of its own."""
    return "".join(c if c.isprintable() else "?" for c in str(text))


# ---------------------------------------------------------------- state

def _lock(state_path):
    cache = os.path.join(os.path.dirname(os.path.abspath(state_path)), ".conductor-cache")
    with contextlib.suppress(FileExistsError):
        os.mkdir(cache)  # not makedirs: the folder of a state file that is not there stays away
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


def _check_block(state, state_path):
    """Raise UsageError unless review_budget is absent or the shape this script writes.

    A corrupt block is a state error (exit 2), never repaired here: replacing a gate entry or
    the block would hand a capped gate fresh review rounds."""
    if "review_budget" not in state:
        return
    rb = state["review_budget"]
    where = f"{state_path}: review_budget"
    if not isinstance(rb, dict):
        raise UsageError(f"{where} is {'null' if rb is None else 'not a JSON object'}")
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
        _check_digest_fields(entry, f"{where}.open_items entry {n}")
        if entry.get("was_must_fix", True) is not True:
            raise UsageError(f"{where}.open_items entry {n}: was_must_fix is not true: {entry['was_must_fix']!r}")
        if not isinstance(entry.get("severity"), (str, type(None))):
            raise UsageError(f"{where}.open_items entry {n}: severity is not a string: {entry['severity']!r}")
        for k in [k for k in ("must_fix_entry", "closed_by_entry") if k in entry]:
            g = rb.get("gates", {}).get(f"{entry.get('phase')}:{entry.get('gate')}")
            history = g.get("history") if isinstance(g, dict) else None
            by = entry[k]
            if not _is_count(by) or not 1 <= by <= (len(history) if isinstance(history, list) else 0):
                raise UsageError(f"{where}.open_items entry {n}: {k} is not the number of an entry in "
                                 f"the history of its gate: {by!r}")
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
    named = set()
    for h in rb.get("cap_hits", []):
        if h.get("action") in MUST_FIX_ACTIONS:
            k = f"{h.get('phase')}:{h.get('gate')}"
            g = rb.get("gates", {}).get(k)
            if not isinstance(g, dict) or "repair_round" not in g or not isinstance(h.get("finding_ids"), list):
                raise UsageError(f"{where}.cap_hits record a must-fix at gate {k}, which has no repair round")
            named |= {f"{k}:{i}" for i in h["finding_ids"]}
    items = [(f"{i.get('phase')}:{i.get('gate')}:{i.get('id')}", i.get("status")) for i in rb.get("open_items", [])]
    lost = named - {k for k, status in items if status in ("blocks_run", "resolved")}
    if not rb.get("stopped"):
        lost |= {k for k, status in items if status == "blocks_run"} - named
    if lost:
        raise UsageError(f"{where}: must-fix {min(lost)} is not in both open_items and the cap hit that records it")
    repaired = [k.partition(":")[2] for k, g in rb.get("gates", {}).items() if isinstance(g, dict) and "repair_round" in g]
    if len(repaired) != len(set(repaired)):
        raise UsageError(f"{where}.gates give one gate a repair round at two phases: {', '.join(sorted(repaired))}")
    for k in auth_count:
        if k not in rb.get("gates", {}):
            raise UsageError(f"{where}.authorizations name gate {k}, which has no record")
    for name, g in rb.get("gates", {}).items():
        if not isinstance(g, dict):
            raise UsageError(f"{where}.gates[{name!r}] is not a JSON object")
        for k in ("rounds_used", "status"):
            if k not in g:
                # A missing count would restart the gate at round 1 (a silent reset).
                raise UsageError(f"{where}.gates[{name!r}] has no {k}")
        for k in ("rounds_used", "over_cap_attempts", "extra_rounds", "repair_round", "closing_rounds"):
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
        hits = [h for h in rb.get("cap_hits", []) if f"{h.get('phase')}:{h.get('gate')}" == name]
        granted = [h.get("used") for h in hits if h.get("action") == "repair_round"]
        if granted != ([g["repair_round"]] if "repair_round" in g else []):
            raise UsageError(f"{where}.gates[{name!r}].repair_round ({g.get('repair_round')!r}) does not match its "
                             f"repair_round cap hit(s) (at round {granted})")
        closing = [h["closing"] for h in g.get("history", []) if isinstance(h, dict) and "closing" in h]
        if closing != list(range(1, int(g.get("closing_rounds") or 0) + 1)):
            raise UsageError(f"{where}.gates[{name!r}].closing_rounds ({g.get('closing_rounds', 0)!r}) does not match "
                             f"the closing reviews in its history ({closing})")
        if int(g.get("extra_rounds") or 0) != auth_count.get(name, 0):
            # The counter is a cache of the recorded authorizations; a counter without its
            # records (or records without the counter) would let a state edit buy rounds.
            raise UsageError(f"{where}.gates[{name!r}].extra_rounds ({g.get('extra_rounds', 0)!r}) "
                             f"does not match its {auth_count.get(name, 0)} recorded authorization(s)")
        if g["status"] not in GATE_STATUSES:
            raise UsageError(f"{where}.gates[{name!r}].status is not one of {GATE_STATUSES}: {g['status']!r}")
        if g["status"] != "stopped" and ("repair_round" in g) != (g["status"] == "repaired"):
            raise UsageError(f"{where}.gates[{name!r}].status {g['status']!r} does not match its repair_round "
                             f"({g.get('repair_round')!r})")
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
        if name.partition(":")[2] == DESIGN_REVIEW:
            _check_design_gate(name, g, f"{where}.gates[{name!r}]")
        unresolved = [(e["id"], e["severity"]) for e in g.get("findings", []) if not e.get("resolved")]
        for i in [] if rb.get("stopped") else rb.get("open_items", []):
            if (f"{i.get('phase')}:{i.get('gate')}" == name and i.get("status") == "blocks_run"
                    and (i.get("id"), i.get("severity")) not in unresolved):
                # The release gate believes the history: it would skip this open must-fix.
                raise UsageError(f"{where}: must-fix {name}:{i.get('id')} is open, but the gate's findings do not "
                                 f"hold it as unresolved")
        held = {(_key_of(i), i.get("severity")) for i in rb.get("open_items", [])
                if f"{i.get('phase')}:{i.get('gate')}" == name and i.get("status") == "blocks_run"}
        for e in g.get("findings", []) if "repair_round" in g and not rb.get("stopped") else []:
            # The other way round: an id can have a second, closed item, so the id alone hides that the open one is gone.
            if e.get("stop_level") and not e.get("resolved") and (_key_of(e), e["severity"]) not in held:
                raise UsageError(f"{where}: the gate's findings hold {name}:{e['id']} as unresolved at stop level, but "
                                 f"open_items has no open must-fix for it")


def _check_design_gate(name, g, where):
    """Raise UsageError unless a design_review gate holds what its rounds write: the phase hook opens three gates on it."""
    history, source = g.get("history", []), g.get("source_round")
    if name != DESIGN_KEY:
        raise UsageError(f"{where}: the design review belongs to phase 2")
    if len(history) > DESIGN_MAX_ROUNDS or int(g.get("rounds_used") or 0) > DESIGN_MAX_ROUNDS or g.get("extra_rounds") \
            or "repair_round" in g:
        raise UsageError(f"{where} has more than {DESIGN_MAX_ROUNDS} rounds, or a repair or extra round: a design review has none")
    for n, h in enumerate(history, 1):
        if not (isinstance(h, dict) and h.get("verdict") in ("PASS", "FAIL") and h.get("alignment") in DESIGN_WORDS
                and h.get("sections") == list(DESIGN_SECTIONS) and _is_count(h.get("round"))):
            raise UsageError(f"{where}.history entry {n} lacks its round, verdict, alignment or four sections")
        if h["verdict"] == "PASS" and h["alignment"] != "ALIGNED":
            raise UsageError(f"{where}.history entry {n} is PASS without ALIGNED")
    passed = bool(history) and history[-1]["verdict"] == "PASS"
    if source != ({k: history[-1]["round"] for k in DESIGN_GATES} if passed else None):
        raise UsageError(f"{where}.source_round does not match the last round of its history")
    if any(e.get("section") not in DESIGN_SECTIONS for e in g.get("findings", [])):
        raise UsageError(f"{where}.findings has an entry without one of the four sections")
    reviewed = g.get("reviewed", None if history else [])
    if not isinstance(reviewed, list) or not all(
            isinstance(r, dict) and isinstance(r.get("sha256"), str) and isinstance(r.get("rule", r.get("file")), str)
            for r in reviewed):
        raise UsageError(f"{where}.reviewed is not the list of what the last round read")


PUT_BACK = ("put review_budget back from an earlier copy of the state file (git history, for example) and never write "
            "one by hand; without such a copy, start a new run (docs/UNATTENDED.md)")
NULL_OUT = "take the key review_budget out of the state file"


def _command(script, args):
    """A kernel command as a message prints it: it runs as it stands, from any folder."""
    return f"`python3 {shlex.quote(os.path.join(os.path.dirname(os.path.abspath(__file__)), script))} {args}`"


def _reviewed_tier(state):
    """Whether Phase 2 ends with reviews in the state's tier, read as record-run.py reads it (_tier_of): `tier`, else
    governance.conductor_tier; an unknown or absent one counts as MAJOR."""
    tier = state.get("tier")
    if (tier is None or tier is False) and isinstance(state.get("governance"), dict):
        tier = state["governance"].get("conductor_tier")
    return not (isinstance(tier, str) and tier.replace("\x00", "").rstrip("\n") in ("MINOR", "TRIVIAL"))


RUN_KEYS = ("workflow_id", "initiated_at", "session_started_at", "started_at", "created_at")


def _run_names(state):
    return [state[k] for k in RUN_KEYS if isinstance(state.get(k), str) and state[k]]  # as record-run.py names a run


# The mark: what the state held of the review budget when a command last wrote it
MARK = ".conductor/runs/review-rounds.json"


def _read_mark(project, state):
    """(the review budget the mark holds, None), (None, why it cannot be read), or (None, None): no mark of this run.

    It is this run's when workflow_id and initiated_at agree, as far as both name them; when they share neither, the
    first other name decides. So a new run that keeps the project's workflow_id is another one. A mark of this run is
    held to the shape the state is held to: a damaged one must not read as a run without reviews."""
    try:
        with open(os.path.join(project, MARK), encoding="utf-8") as f:
            mark = json.load(f)
    except FileNotFoundError:
        return None, None
    except (OSError, ValueError, RecursionError) as e:
        return None, type(e).__name__
    run, block = (mark.get("run"), mark.get("review_budget")) if isinstance(mark, dict) else (None, None)
    named = [k for k in RUN_KEYS if k in run] if isinstance(run, dict) else []
    if not named or not all(isinstance(run[k], str) and run[k] for k in named):
        return None, "it names no run"
    shared = [k for k in named if isinstance(state.get(k), str) and state[k]]
    same = [k for k in shared if k in RUN_KEYS[:2]] or shared[:1]
    if not same or any(run[k] != state[k] for k in same):
        return None, None
    try:
        _check_block({"review_budget": block}, MARK)
    except (UsageError, TypeError) as e:
        return None, str(e)
    return (block, None) if "gates" in block else (None, "its review_budget has no gates")


def design_review_passed(state, project):
    """Whether the last recorded design review of this run passed. The mark is asked, never the state; _check_block lets a
    source_round stand there only after PASS with ALIGNED and all four sections."""
    block = _read_mark(project, state)[0] or {}
    return "source_round" in (block.get("gates") or {}).get(DESIGN_KEY, {})


def _write_mark(state_path, state):
    """Write the mark of the state's run, if it has a name; return what the caller must say, or None."""
    names, block = {k: state[k] for k in RUN_KEYS if isinstance(state.get(k), str) and state[k]}, state.get("review_budget")
    if not names or not isinstance(block, dict):
        return None
    project = os.path.dirname(os.path.abspath(state_path))
    path = os.path.join(project, MARK)
    runs = os.path.dirname(path)
    unread = _read_mark(project, state)[1]
    try:
        if os.path.islink(runs) or os.path.islink(os.path.dirname(runs)):
            raise OSError("the folder is or sits under a symbolic link")
        os.makedirs(runs, exist_ok=True)
        if not os.path.isfile(os.path.join(runs, ".gitignore")):  # as record-run.py does: evidence, not code
            with open(os.path.join(runs, ".gitignore"), "w", encoding="utf-8") as f:
                f.write("# recorded runs (scripts/record-run.py): evidence, not code\n*\n")
        _write_json(path, {"format": "bulletproof.review-rounds.v1", "written_at": now(), "run": names,
                           "review_budget": block}, state_path)
    except (OSError, ValueError, RecursionError) as e:
        return _one_line(f"review-budget: WARNING: {MARK} was not written: {e}. The state holds the rounds and the run goes "
                         "on, but if the state file loses them later, that may not be noticed: make the folder writable") + "\n"
    return f"review-budget: WARNING: {MARK} could not be read ({unread}) and was written anew\n" if unread else None


def _more(a, b):
    """What the review budget `a` holds of a run's reviews and `b` does not, or None."""
    def count(block, key):
        gates = block.get("gates") if isinstance(block.get("gates"), dict) else {}
        g = gates.get(key) if isinstance(gates.get(key), dict) else {}
        used, history = g.get("rounds_used"), g.get("history")
        return used if type(used) is int else 0, len(history) if isinstance(history, list) else 0
    if a.get("stopped") and not b.get("stopped"):
        s = a["stopped"] if isinstance(a["stopped"], dict) else {}
        return f"the stop of the run at the review gate {s.get('phase')}:{s.get('gate')}"
    for key in a["gates"] if isinstance(a.get("gates"), dict) else []:
        has, left = count(a, key), count(b, key)
        if has[0] > left[0] or has[1] > left[1]:
            return f"more reviews of the gate {key}"
    # An item that is closed stays in the list, so one that is not there was lost; its status may differ
    held, left = ([(f"{i.get('phase')}:{i.get('gate')}", _key_of(i), i.get("id")) for i in block.get("open_items") or []
                   if isinstance(i, dict)] if isinstance(block.get("open_items"), list) else [] for block in (a, b))
    for item in held:
        if held.count(item) > left.count(item):
            return f"the open item {item[2]} of the gate {item[0]}"
    return None


def _marked_loss(state, project):
    """What the mark shows that the state lost, or None. An unreadable mark counts only against a state without
    rounds: one that has them goes on, and its next round writes the mark anew."""
    rb = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
    block, unread = _read_mark(project, state)
    if unread and not rb.get("gates"):
        return (f"{MARK}, which can show some, cannot be read ({unread}). Make it readable; only if it is damaged and no "
                "review of this run was recorded yet, delete it")
    lost = _more(block, rb) if block and not rb.get("stopped") else None
    return f"{MARK}, written with each round of this run, holds {lost}" if lost else None


def _restore(state_path):
    return "run " + _command("review-budget.py", f"restore --state {shlex.quote(os.path.abspath(state_path))}")


def _left_of_reviews(rb):
    """The gate that a part of the block without its gates still names; a validation that ran out of time is no review."""
    part = {k: [e for e in rb.get(k) or [] if isinstance(e, dict)] if isinstance(rb.get(k) or [], list) else []
            for k in ("cap_hits", "escalations", "backlog", "open_items")}
    timed = [h for h in part["cap_hits"] if h.get("kind") == "validation_time"]
    ids = [i for h in timed if isinstance(h.get("finding_ids"), list) for i in h["finding_ids"]]
    stop = rb.get("stopped") if not any(h.get("action") == "stop" for h in timed) else None
    left = [*[h for h in part["cap_hits"] if h not in timed], *part["escalations"], *part["backlog"],
            *[i for i in part["open_items"] if i.get("id") not in ids], *([stop] if isinstance(stop, dict) else [])]
    return f"{left[0].get('phase')}:{left[0].get('gate')}" if left else None


def _audit_copy_has_rounds(project, run):
    """Whether the audit emitter's copy of an earlier state is of this run and holds review rounds."""
    try:
        with open(os.path.join(project, ".conductor-cache", "prior_state.json"), encoding="utf-8") as f:
            kept = json.load(f)
    except (OSError, ValueError, RecursionError):
        return False  # it is there only with an audit sink, and backs nothing
    rb = kept.get("review_budget") if isinstance(kept, dict) else None
    return isinstance(rb, dict) and bool(rb.get("gates")) and _run_names(kept)[:1] != [] and _run_names(kept)[0] in run


def lost_rounds(state, project):
    """(what shows that the run had review rounds although its review_budget holds no gate, the way out besides an
    earlier copy: "review", "finding" or ""); (None, "") when nothing does.

    A run before its first review has no block either, so the block cannot say that it was taken out. Other records
    can: what is left of the block, the audit emitter's copy of an earlier state, a recorded design test of this run
    that names a finding, and the phase history (Phase 2 was completed, in the domain dev and a tier with reviews).
    The history comes last, because it alone also fits a run whose reviews were never recorded. A state without an id
    and start time cannot tell its files from an older run's, so there they say nothing. These records catch mistakes,
    not a forged state. record-run.py asks through lost_message. The mark (MARK) comes first ("mark"): it also shows
    fewer rounds and a stop that was taken out."""
    marked = _marked_loss(state, project)
    if marked:
        return marked, "mark"
    rb = state.get("review_budget")
    rb = rb if isinstance(rb, dict) else {}
    if rb.get("gates"):
        return None, ""
    left = _left_of_reviews(rb)
    if left:
        return f"what is left of it names the review gate {left}", ""
    run = _run_names(state)
    if run and _audit_copy_has_rounds(project, run):
        return ".conductor-cache/prior_state.json, the audit copy of an earlier state of this run, holds some", ""
    try:
        record = {}
        if run:
            with open(os.path.join(project, ".conductor", "runs", "design-red.json"), encoding="utf-8") as f:
                record = json.load(f)
    except FileNotFoundError:
        record = {}
    except (OSError, ValueError, RecursionError):
        return ".conductor/runs/design-red.json, which can show one, cannot be read", ""
    rules = record.get("rules") if isinstance(record, dict) else None
    for r in rules.values() if isinstance(rules, dict) else []:
        if isinstance(r, dict) and r.get("workflow") in run and isinstance(r.get("findings"), list) and r["findings"]:
            return f"a recorded design test names the review finding {r['findings'][0]}", "finding"
    domain, history = state.get("domain"), state.get("phase_history")
    if _reviewed_tier(state) and (domain is None or str(domain).strip().lower() in ("", "dev")):
        for h in history if isinstance(history, list) else []:
            if not isinstance(h, dict) or not h.get("completed_at") or not PHASE_RE.match(str(h.get("phase"))):
                continue
            number = float(str(h["phase"]))
            if number == float("inf"):
                raise UsageError("phase_history names a phase that is too large to be one: correct it in the state file")
            if 2 <= number < 3:
                return "the phase history says that Phase 2, which ends with reviews, was completed", "review"
    return None, ""


def lost_message(state, state_path, phase):
    """What lost_rounds finds, with the way out of it; None when nothing is lost. An earlier copy comes first: the
    other ways are for a run that lost nothing. `phase` is the one the run is in, None when it names none."""
    path = os.path.abspath(state_path)
    why, way = lost_rounds(state, os.path.dirname(path))
    if not why:
        return None
    if way == "mark":
        fix = (f": {_restore(path)} to put review_budget back as it was. A stopped run stays stopped; a new run needs an id "
               "or start time (workflow_id, initiated_at) of its own") if "cannot be read" not in why else ""
        return f"review_budget lacks what the run recorded: {why}{fix}"
    other = ""
    if way == "review":
        other = (". Only if no review of this run was ever recorded (a run raised to a higher tier, or one without a "
                 f"working review budget): {NULL_OUT + ', ' if state.get('review_budget', {}) is None else ''}have a "
                 "reviewer review the Phase 2 design now and record it with " + _command(
                     "review-budget.py", f"round --state {shlex.quote(path)} --phase 2 --gate <gate> --reviewer <agent> "
                                         "--findings <file>"))
    elif way == "finding" and (phase or 0) < 3:
        other = (". Only if no review was recorded yet and the rule named the finding too early: give the rule another "
                 "id, take the finding out of its `findings` and, still in Phase 2, run " + _command(
                     "record-run.py", f"design --project {shlex.quote(os.path.dirname(path))} --red"))
    return f"review_budget holds no review round, but {why}: {PUT_BACK}{other}"


def check_budget_block(state, state_path):
    """_check_block, and what to do about the damage it finds; also refuses a state that holds less than its mark."""
    project = os.path.dirname(os.path.abspath(state_path))
    try:
        _check_block(state, state_path)
    except UsageError as e:
        if state["review_budget"] is not None:
            marked = _read_mark(project, state)[0] is not None
            raise UsageError(f"{e}: {_restore(state_path) + f' to take it from {MARK}; if that is refused, ' if marked else ''}{PUT_BACK}")
        raise UsageError(f"{e}: " + (lost_message(state, state_path, _state_phase(state)) or
                                     f"no review of this run is recorded yet: {NULL_OUT}, the first review round "
                                     "writes it"))
    if _marked_loss(state, project):
        raise UsageError(f"{state_path}: nothing is recorded: {lost_message(state, state_path, None)}")


def _check_lost_rounds(state, state_path, phase=None):
    """Raise UsageError when the review rounds were taken out of the state: it would read as a run without
    findings, and its gates would get fresh rounds. A round of Phase 2 (`phase`) may be recorded when only the
    phase history shows the loss: the review that is missing may never have been recorded."""
    if (phase is not None and 2 <= float(phase) < 3
            and lost_rounds(state, os.path.dirname(os.path.abspath(state_path)))[1] == "review"):
        return
    why = lost_message(state, state_path, _state_phase(state))
    if why:
        raise UsageError(f"{state_path}: nothing is recorded: {why}")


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


def try_save(state_path, state, lock_error, stop=False, say=lambda text: sys.stderr.write(text)):
    """Write the state, then its mark; return None, or why the state could not be written.

    In this order a process that ends in between leaves a mark that is behind, which refuses nothing: the state holds
    the round or the stop, and the next write brings the mark in step. A `stop` that the state could not take is
    kept in the mark, so that the run does not go on; any other decision is not."""
    if lock_error is not None:
        return f"cannot take the state lock: {lock_error}"
    error = None
    try:
        save_state(state_path, state)
    except RecursionError:
        error = "the state is nested too deeply to write back"
    except (OSError, ValueError) as e:
        error = str(e)
    unmarked = _write_mark(state_path, state) if error is None or stop else None
    if unmarked:
        say(unmarked)
    return error


def try_lock(state_path):
    """Return (fd, None), or (None, error) when the lock cannot be taken (read-only directory)."""
    try:
        return _lock(state_path), None
    except OSError as e:
        return None, e


def save_state(state_path, state):
    state["last_updated"] = now()
    _write_json(state_path, state, state_path)


def _write_json(path, value, like):
    """Put `value` in place of the file at once, with the permissions of the file `like`."""
    d = os.path.dirname(os.path.abspath(path))
    try:
        mode = os.stat(like).st_mode & 0o777
    except OSError:
        mode = 0o600
    fd, tmp = tempfile.mkstemp(prefix=".conductor-state.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, indent=2, ensure_ascii=False)
            f.write("\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def run_emitter(state_path, say=lambda text: sys.stderr.write(text)):
    """Hand the new cap hits to the audit emitter now: a write from this script is not an
    Edit/Write tool call, so the PostToolUse hook does not see it. Fail-open, like the emitter."""
    if not os.path.isfile(EMITTER):
        return
    try:
        r = subprocess.run([sys.executable, EMITTER, state_path], stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        if r.stderr:
            say(r.stderr.decode("utf-8", "replace"))
    except (OSError, subprocess.SubprocessError) as e:
        say(f"review-budget: audit emitter not run: {e}\n")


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
        "max_closing_rounds_per_gate": cfg["max_closing_rounds_per_gate"],
        "max_closing_rounds_per_run": cfg["max_closing_rounds_per_run"],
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


def load_findings(path, gate, round_no, stop_severities, id_label=None, text=None):
    """Return (findings, resolved_keys) from a findings file, or from the findings `text` of a design review."""
    try:
        if text is None:
            with open(path, encoding="utf-8") as f:
                data = json.load(f, object_pairs_hook=_Pairs)
        else:
            data = json.loads(text, object_pairs_hook=_Pairs)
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
        if non_blocking and sev not in stop_severities and text is None:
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
        if text is not None:
            item["section"] = _get(f, "section")
            why = _get(f, "downgrade_reason")
            if isinstance(why, str) and why.strip():
                item["downgrade_reason"] = why.strip()[:300]
            if item["section"] not in DESIGN_SECTIONS:
                raise UsageError(f"finding {item['id']} names no section or an unknown one ({item['section']!r}): each "
                                 f"finding carries exactly one of {', '.join(DESIGN_SECTIONS)}")
        if raw != sev:
            item["severity_raw"] = None if raw is None else str(raw)[:60]
        if non_blocking:
            item["reported_non_blocking"] = True
        out.append(item)
    return out, [(_id_digest(r), _finding_id(r)) for r in resolved]


def _describe(f):
    """'ID (SEVERITY category ...)' for a reason line, with the severity as reported."""
    what = f"{f['severity']} {f.get('category') or f.get('source') or 'security'}"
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
    if finding.get("carried_from_round") is not None or finding.get("must_fix"):
        return True
    if finding.get("section") == "alignment" and finding["severity"] in DRIFTS:
        return True
    return finding["severity"] in cfg["stop_severities"] or is_security_critical(finding, cfg, reviewer)


def is_security_critical(finding, cfg, reviewer):
    if finding["severity"] not in cfg["security_stop_severities"]:
        return False
    if finding["security"] or finding.get("section") == "security" or finding["category"].lower() in cfg["security_categories"]:
        return True
    for who in (finding["source"], reviewer):
        short = who.lower().rsplit(":", 1)[-1]
        if short in cfg["security_sources"]:
            return True
    return False


# ---------------------------------------------------------------- design review (process version 2)

HEADING_RE = re.compile(r"(?:#{1,6}\s+|\*\*)(?:section\s+(?P<number>\d+)\s*[:.)\u2013\u2014-]\s*)?(?P<name>[^*#:(\u2013\u2014]*?)"
                        r"\s*(?:[*#:(\u2013\u2014].*)?", re.I)


# A line that gives an alignment answer in any form: in a list, a quote, bold, another case, a space before the colon. A
# sentence such as "Alignment: aligned with the request in L-1" gives none; "misaligned" and "not aligned" always do.
ANSWER_RE = re.compile(r"(?:[\s>*+_`#~\u2022-]|\d+[.)]|\[[ xX]\])*(?i:alignment)(?:\s+(?i:verdict|answer|result))?[\s*_`~]*"
                       r"[:\uff1a=\u2013\u2014-][\s*_`~\"']*(?:(?:ALIGNED|AMBIGUOUS)\b|(?i:misaligned|not\s+aligned)\b|"
                       r"(?i:aligned|ambiguous)\b(?![\s*_`~\"']*\w))")


def read_design_report(path):
    """(the prose, the findings JSON, the alignment word) of the critic's report, or UsageError.

    Fenced blocks are left out of the prose: a quoted block answers nothing."""
    try:
        with open(path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except (OSError, ValueError) as e:
        raise UsageError(f"report unreadable: {path}: {e}")
    prose, blocks, fence = [], [], None
    for line in lines:
        mark = re.match(r"\s{0,3}(`{3,}|~{3,})\s*(.*)", line)
        if fence is None and mark:
            fence = (mark[1], mark[2].strip().lower(), [])
        elif fence is None:
            prose.append(line.strip())
        elif mark and mark[1].startswith(fence[0]) and not mark[2].strip():
            blocks.append(fence[1:])
            fence = None
        else:
            fence[2].append(line)
    if fence is not None:
        raise UsageError("the report has a code block that does not end")
    found = []
    for line in prose:
        m = HEADING_RE.fullmatch(line)
        if m and line.startswith("**") and not m["number"]:
            continue  # bold text, such as the alignment line: a bold heading has the word Section and its number
        name = m["name"].strip().lower() if m else ""
        if name in DESIGN_SECTIONS:
            found.append(name)
        elif m and m["number"]:
            raise UsageError(f"the report has an unknown section: {line!r}. The four are {', '.join(DESIGN_SECTIONS)}")
    for name in DESIGN_SECTIONS:
        if found.count(name) != 1:
            raise UsageError(f"the report has {'no' if name not in found else 'more than one'} section {name}: each of "
                             f"{', '.join(DESIGN_SECTIONS)} has one heading, such as \"#### Section 2: security\", also "
                             "without a finding")
    data = ["\n".join(body) for kind, body in blocks if kind == "json"]
    if len(data) != 1:
        raise UsageError(f"the report has {len(data)} ```json blocks; its findings stand in exactly one")
    said = [line.strip("*`_ ") for line in prose if line.strip("*`_ ").startswith("ALIGNMENT:") or ANSWER_RE.match(line)]
    words = [x[len("ALIGNMENT:"):].strip("*`_ .") for x in said if x.startswith("ALIGNMENT:")]
    if len(said) != 1 or len(words) != 1 or words[0] not in DESIGN_WORDS:
        raise UsageError(f"the report needs exactly one line \"ALIGNMENT: {'|'.join(DESIGN_WORDS)}\" with one of the words, "
                         f"and has {said}")
    return "\n".join(prose), data[0], words[0]


def _design_sections(value):
    """Raise UsageError unless --sections names each of the four sections once."""
    given = [x.strip() for x in (value or "").split(",")]
    if sorted(given) != sorted(DESIGN_SECTIONS):
        raise UsageError(f"--gate {DESIGN_REVIEW} needs --sections {','.join(DESIGN_SECTIONS)}, each once; got {value!r}")


def _as_the_hook(state_path, state):
    """Why the check before a Write of the state file would refuse `state`, or None.

    A shell write passes no hook, so this asks the hook's own script (process version and its pin, one run per folder,
    a readable phase) with the text that would be written."""
    payload = {"tool_name": "Write", "tool_input": {"file_path": os.path.abspath(state_path), "content": json.dumps(state)}}
    try:
        r = subprocess.run([sys.executable, "-I", os.path.join(HERE, "record-run.py"), "hook", "--pre"],
                           input=json.dumps(payload).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
        said = json.loads(r.stdout.decode() or "{}")
    except (OSError, ValueError, subprocess.SubprocessError) as e:
        return f"the check of the state file did not run: {type(e).__name__}"
    if r.returncode != 0:
        return f"the check of the state file failed with exit {r.returncode}"
    out = said.get("hookSpecificOutput") or {}
    if out.get("permissionDecision") == "deny":
        return str(out.get("permissionDecisionReason"))
    note = str(said.get("systemMessage") or "")
    return note if "NOT CHECKED" in note else None  # the hook lets such a write pass; here it is no check


def _check_design_run(state, state_path):
    """Raise UsageError unless the run may have a design review: process version 2, named, and a state the hook takes."""
    version = state.get("process_version")
    if type(version) is not int or version != 2:
        raise UsageError(f"the gate {DESIGN_REVIEW} is only for a run with process_version 2 (this one has "
                         f"{'none, which is 1' if version is None else repr(version)}); use the review gates of version 1")
    if os.path.basename(state_path) not in ("conductor-state.json", "workflow-state.json"):
        raise UsageError(f"the gate {DESIGN_REVIEW} needs conductor-state.json or workflow-state.json: the phase hook reads no other")
    if not _run_names(state):
        raise UsageError("the state names no run (workflow_id, initiated_at), so the phase hook could not match the round to it")
    for key in ("verification_status", "spec_alignment"):
        if not isinstance(state.get(key), (dict, type(None))):
            raise UsageError(f"{key} in the state is not a JSON object, so the gates cannot be written there")
    refused = _as_the_hook(state_path, state)
    if refused:
        raise UsageError(f"the state is refused: {refused}")


def _design_now(state, state_path):
    """What a design review reads, as it is now: a digest for each rule and each design file.

    A list with the digest first: secret scanners take a hex value that follows a name such as auth.md for a secret."""
    project = os.path.dirname(os.path.abspath(state_path))

    def read(rel):
        try:
            with open(os.path.join(project, rel), "rb") as f:
                return f.read()
        except OSError as e:
            raise UsageError(f"cannot read {rel}, which the design review reads: {e.strerror or type(e).__name__}")
    sha = lambda data: hashlib.sha256(data).hexdigest()
    design = ".conductor/design.json"
    try:
        data = json.loads(read(design).decode("utf-8"))
        rules = data["rules"]
        rules = {r["id"]: r for r in rules} if isinstance(rules, list) else dict(rules)
        if not all(isinstance(k, str) and k for k in rules) or isinstance(data["rules"], list) and len(rules) != len(data["rules"]):
            raise ValueError("a rule without an id of its own")
    except (ValueError, KeyError, TypeError, RecursionError) as e:
        raise UsageError(f"{design} cannot be read as a design with rules: {type(e).__name__}: {e}")
    line = lambda value: json.dumps(value, sort_keys=True).encode()
    out = [{"sha256": sha(line(r)), "rule": k} for k, r in sorted(rules.items())]
    rest = {k: v for k, v in data.items() if k != "rules"}
    files = ["docs/architecture.md", "docs/security-review.md"]  # one that is missing is refused
    files += ["BRD-tracker.json"] if os.path.lexists(os.path.join(project, "BRD-tracker.json")) else []
    try:
        with open(os.path.join(project, ".conductor", "runs", "design-phase1.json"), encoding="utf-8") as f:
            flows = json.load(f)["workflows"]
        files += [e["source"]["path"] for e in flows.values() if e["workflow"] in _run_names(state)]  # the request
    except (OSError, ValueError, KeyError, TypeError, AttributeError, RecursionError):
        pass  # not checked yet, and the phase hook says so
    for folder, _, names in os.walk(os.path.join(project, "TODO")):
        files += [os.path.relpath(os.path.join(folder, n), project).replace(os.sep, "/") for n in names if n.endswith(".md")]
    return out + [{"sha256": sha(line(rest)), "file": design}] + [
        {"sha256": sha(read(rel)), "file": rel} for rel in sorted(set(files)) if rel != design]


def _to_recheck(gate, project_now):
    """(open findings, [(rule or file, its name, what happened)]) that the next round of the gate must name."""
    left = {}
    for e in gate.get("findings", []):
        if not e.get("resolved"):
            left.setdefault(_key_of(e), e)
    was, is_ = ({("rule" if "rule" in r else "file", r.get("rule", r.get("file"))): r["sha256"] for r in rows}
                for rows in (gate.get("reviewed") or [], project_now))
    changed = [(kind, name, "removed" if (kind, name) not in is_ else "added" if (kind, name) not in was else "changed")
               for kind, name in sorted({*was, *is_}) if was.get((kind, name)) != is_.get((kind, name))]
    return list(left.values()), changed


def _check_all_named(gate, project_now, prose, findings, resolved_keys):
    """Raise UsageError when a later round leaves out something that `recheck` prints."""
    left, changed = _to_recheck(gate, project_now)
    answered = resolved_keys | {f[DIGEST_FIELD] for f in findings}
    text = prose + "\n" + "\n".join(f"{f['title']}\n{f['source']}" for f in findings)
    out = [e["id"] for e in left if _key_of(e) not in answered]
    out += [name for _, name, _ in changed
            if not re.search(rf"(?<![\w-])(?<!\w/){re.escape(name)}(?![\w/-]|\.\w)", text)]
    if out:
        raise UsageError(f"the round leaves out {', '.join(out)}: a later round reports each open id or lists it under "
                         "\"resolved\", and names each changed rule and file in its text, outside code blocks. `recheck --gate "
                         f"{DESIGN_REVIEW}` prints them all")
    for f in findings:
        for e in left:
            if _key_of(e) == f[DIGEST_FIELD] and e["section"] != f["section"]:
                raise UsageError(f"finding {f['id']} moved from section {e['section']} to {f['section']}: an open finding keeps "
                                 "its id and its section")


def _downgrades(gate, findings):
    """The open findings that this round rates lower than before, each with its reason; UsageError for one without."""
    rank, out = {s: n for n, s in enumerate(SEVERITIES)}, []
    for f in _once(findings):
        was = min((e["severity"] for e in gate.get("findings", []) if not e.get("resolved") and _key_of(e) == f[DIGEST_FIELD]),
                  key=rank.get, default=f["severity"])
        if rank[f["severity"]] <= rank[was]:
            continue
        if not f.get("downgrade_reason"):
            raise UsageError(f"finding {f['id']} is open as {was} and now reported as {f['severity']}: a lower severity needs "
                             "its reason in the finding, as \"downgrade_reason\"")
        out.append({"id": f["id"], DIGEST_FIELD: f[DIGEST_FIELD], "from": was, "to": f["severity"],
                    "reason": f["downgrade_reason"]})
    return out


def _write_design_gates(state, gate, entry, alignment):
    """Write the gates of the contract on PASS; take back those that an earlier PASS wrote on anything else."""
    if entry["verdict"] != "PASS" and "source_round" not in gate:
        return
    passed = entry["verdict"] == "PASS"
    status = state["verification_status"] = state.get("verification_status") or {}
    for k in DESIGN_GATES[:-1]:
        status[k] = "pass" if passed else "fail"
    state["spec_alignment"] = dict(state.get("spec_alignment") or {}, verdict=alignment, checked_at=entry["at"])
    gate.pop("source_round", None)
    if passed:
        gate["source_round"] = {k: entry["round"] for k in DESIGN_GATES}


def cmd_recheck(a):
    """Print what the next round of the design review must name."""
    if a.gate != DESIGN_REVIEW:
        raise UsageError(f"recheck is only for --gate {DESIGN_REVIEW}")
    fd, _ = try_lock(a.state)  # as `backlog check`
    try:
        state = load_state(a.state)
    finally:
        if fd is not None:
            os.close(fd)
    _check_design_run(state, a.state)
    check_budget_block(state, a.state)
    _check_lost_rounds(state, a.state)
    gate = ((state.get("review_budget") or {}).get("gates") or {}).get(DESIGN_KEY) or {}
    if not gate.get("history"):
        raise UsageError(f"gate {DESIGN_KEY} has no round yet: the first one is a full review")
    left, changed = _to_recheck(gate, _design_now(state, a.state))
    print(f"RECHECK: {len(left)} open finding(s), {len(changed)} changed rule(s) and file(s) since round {gate['rounds_used']}")
    for e in left:
        print(_one_line(f"OPEN: {e['id']} ({e['severity']}, section {e['section']}) {e.get('title') or ''}".rstrip()))
    for kind, name, what in changed:
        print(_one_line(f"{kind.upper()}: {name} ({what})"))
    return 0


# ---------------------------------------------------------------- round

def _section(entry):
    """A finding's section, which only those of a design review have."""
    return {"section": entry["section"]} if "section" in entry else {}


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
                            **_section(e), "carried_from_round": first})
    open_entries = {(_key_of(e), e["severity"]): e for e in seen if not e.get("resolved")}
    for f in findings:
        stop_level = stops_run(f, cfg, reviewer)
        e = open_entries.get((f[DIGEST_FIELD], f["severity"]))
        if e is not None:
            e["stop_level"] = bool(e.get("stop_level")) or stop_level
            continue
        e = {"id": f["id"], DIGEST_FIELD: f[DIGEST_FIELD], "severity": f["severity"], "category": f["category"],
             "title": f["title"], "source": f["source"], "security": f["security"],
             "stop_level": stop_level, "round": round_no, "resolved": False, **_section(f)}
        seen.append(e)
        open_entries[(f[DIGEST_FIELD], f["severity"])] = e
    return carried


def _once(findings):
    """Each finding once, with its highest severity: one that comes back as CRITICAL is recorded beside its older entry."""
    worst, rank = {}, {s: n for n, s in enumerate(SEVERITIES)}
    for f in findings:
        k = _key_of(f)
        if k not in worst or rank.get(str(f.get("severity")), 0) < rank.get(str(worst[k].get("severity")), 0):
            worst[k] = f
    return list(worst.values())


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
        _check_lost_rounds(state, a.state)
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


def _state_phase(state):
    """current_phase.number as a number; None when it is missing or not readable as one."""
    phase = state.get("current_phase")
    phase = str(phase.get("number") if isinstance(phase, dict) else phase).strip()
    return float(phase) if PHASE_RE.match(phase) else None


def _must_fixes(rb, a):
    """The gate's must-fixes: open items that block the release while the run goes on."""
    return [i for i in rb["open_items"] if i.get("phase") == a.phase and i.get("gate") == a.gate
            and i.get("status") == "blocks_run"]


def _hold_must_fixes(gate, must_fixes, round_no):
    """The one place that keeps the gate's findings in step with its must-fixes: each has an unresolved
    entry at stop level there. It can be missing (a review past the cap listed the finding as resolved,
    which closes no item) or below stop level (a design finding that became a must-fix because another
    reviewer's round carried it). Called before a review is judged and before the state is written. It also
    marks how long the history was when the item became a must-fix: later entries raise nothing (_raised_by)."""
    held = {}
    for e in gate.get("findings", []):
        if not e.get("resolved"):
            held.setdefault((_key_of(e), e["severity"]), []).append(e)
    for i in must_fixes:
        if gate.get("history"):
            i.setdefault("must_fix_entry", len(gate["history"]))
        for e in held.get((_key_of(i), i["severity"]), []):
            e["stop_level"] = True
        if (_key_of(i), i["severity"]) not in held:
            gate["findings"].append({"id": i["id"], DIGEST_FIELD: _key_of(i), "severity": i["severity"],
                                     "category": str(i.get("category") or ""), "title": str(i.get("title") or ""),
                                     "source": str(i.get("source") or ""), "security": i.get("security") is True,
                                     "stop_level": True, "round": round_no, "resolved": False, **_section(i)})


def _repair_due(state, rb, a):
    """One repair round per gate name and run, in an unattended run, before any code: the gate's own
    phase and the state's are both below 3. Only in the domain dev (or none, which means dev): the
    kernel's gates are off for soc, clue and clue-soc, so nothing would hold back a must-fix there. An
    unknown name gets none to be safe, although the gates treat it as dev."""
    phase, domain = _state_phase(state), state.get("domain")
    return (_unattended(state) and a.gate != DESIGN_REVIEW
            and (domain is None or (isinstance(domain, str) and domain.strip().lower() in ("", "dev")))
            and not any("repair_round" in g for k, g in rb["gates"].items() if k.partition(":")[2] == a.gate)
            and float(a.phase) < 3 and phase is not None and phase < 3)


def _closing_left(cfg, rb, gate, reviewer=None):
    """Closing reviews still allowed at this gate: the run's limit, and the gate's for each reviewer that raised one
    of its open must-fixes, since none can close another's. For `reviewer`, or for the raiser with the most left.
    When a must-fix does not say who raised it, anybody may close it, so all closing reviews count together."""
    who = [_raised_by(gate, i) for i in rb["open_items"] if i.get("status") == "blocks_run"
           and i.get("phase") == gate.get("phase") and i.get("gate") == gate.get("gate")]
    raisers = {_short_name(w) for names in who for w in names}
    used = int(gate.get("closing_rounds") or 0)
    if who and all(who):
        by = [_short_name(str(h.get("reviewer"))) for h in gate.get("history") or [] if isinstance(h, dict) and "closing" in h]
        if reviewer is not None:
            raisers &= {_short_name(reviewer)}
        used = min((by.count(w) for w in raisers), default=used)
    return min(cfg["max_closing_rounds_per_gate"] - used,
               cfg["max_closing_rounds_per_run"]
               - sum(int(g.get("closing_rounds") or 0) for g in rb["gates"].values()))


def _until_closed(cfg, rb, gate):
    """What an open must-fix waits for."""
    return ("the release stays blocked until a closing review (round --closing, from Phase 3 on) confirms the fix"
            if _closing_left(cfg, rb, gate) > 0 else "no closing review is left, so the release stays refused")


def _short_name(reviewer):
    """An agent's name without its plugin's: conductor-kernel:critic and critic are the same reviewer."""
    return reviewer.strip().lower().rsplit(":", 1)[-1]


def _raised_by(gate, item):
    """Who raised a must-fix: every reviewer of the gate whose round blocked on its id up to the entry that made it
    a must-fix, not one whose round only carried it on or reported it later. The item's own reviewer
    when the history names none; empty when neither does."""
    count = lambda h, k: h[k].count(item["id"]) if isinstance(h.get(k), list) else 0
    who = [h.get("reviewer") for h in (gate.get("history") or [])[:item.get("must_fix_entry")]
           if isinstance(h, dict) and count(h, "ids") > count(h, "carried")]
    who = [w for w in who if isinstance(w, str)] or [w for w in [item.get("reviewer")] if isinstance(w, str)]
    return list(dict.fromkeys(who))


def _check_closer(gate, a, must_fixes):
    """Raise UsageError unless the reviewer raised one of these must-fixes, or a state does not say who did."""
    raised = [(i["id"], _raised_by(gate, i)) for i in must_fixes]
    if not raised or any(not who or _short_name(a.reviewer) in map(_short_name, who) for _, who in raised):
        return
    raise UsageError(f"--closing: the reviewer that raised a must-fix closes it, and {a.reviewer} did not raise "
                     + ", ".join(f"{i} (raised by {' and '.join(who)})" for i, who in raised)
                     + ". Nothing is recorded and no closing review is used up. Run the closing review with that agent. If it "
                     "is not available, a person installs or enables the plugin that has it and resumes the run; until "
                     "then the must-fix stays open and blocks the release")


def _check_closing(state, cfg, rb, gate, a):
    """Raise UsageError unless this gate may have a closing review now."""
    key = f"{a.phase}:{a.gate}"
    if not _must_fixes(rb, a):
        raise UsageError(f"--closing: gate {key} has no open must-fix")
    if gate["rounds_used"] <= gate["repair_round"]:
        raise UsageError(f"--closing: the repair round of gate {key} has not been reviewed: record that review "
                         f"without --closing first")
    if (_state_phase(state) or 0) < 3:
        raise UsageError("--closing: the closing review reads the code, so the state must be in Phase 3 or later")
    _check_closer(gate, a, _must_fixes(rb, a))
    if _closing_left(cfg, rb, gate, a.reviewer) < 1:
        raise UsageError(f"--closing: no closing review by {a.reviewer} is left for gate {key} (at most "
                         f"{cfg['max_closing_rounds_per_gate']} per gate for each reviewer that raised a must-fix, and "
                         f"{cfg['max_closing_rounds_per_run']} per run); its must-fixes stay open and block the release")


def _head_commit(state_path):
    """The commit checked out in the project, or None (no git, or no commit yet)."""
    try:
        r = subprocess.run(["git", "rev-parse", "--verify", "HEAD"], cwd=os.path.dirname(os.path.abspath(state_path)),
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return r.stdout.decode().strip() if r.returncode == 0 else None


def cmd_round(a):
    cfg, _ = load_config()
    for value, what in ((a.phase, "--phase"), (a.gate, "--gate"), (a.reviewer, "--reviewer")):
        _check_name(value, what)
    design = a.gate == DESIGN_REVIEW
    if a.verdict and a.gate not in ("spec_alignment", DESIGN_REVIEW):
        raise UsageError("--verdict is only for the gate spec_alignment (and design_review)")
    if a.verdict and a.verdict not in (DESIGN_WORDS if design else VERDICTS):
        raise UsageError(f"--verdict {a.verdict} is not a word of the gate {a.gate}")
    if a.sections is not None and not design:
        raise UsageError(f"--sections is only for the gate {DESIGN_REVIEW}")
    if design:
        _design_sections(a.sections)
        if a.phase != "2" or _short_name(a.reviewer) != "critic":
            raise UsageError(f"the gate {DESIGN_REVIEW} is reviewed in --phase 2 by the critic")
    if a.gate == "spec_alignment" and a.phase != "2":
        raise UsageError("the gate spec_alignment belongs to --phase 2; the phase hook looks nowhere else. Nothing is recorded")
    if a.gate == "spec_alignment" and not a.verdict:
        raise UsageError("the gate spec_alignment needs the reviewer's own word: add --verdict ALIGNED, DRIFT or AMBIGUOUS. "
                         "Nothing is recorded")
    fd, lock_error = try_lock(a.state)
    try:
        state = load_state(a.state)
        if design:
            _check_design_run(state, a.state)
        check_budget_block(state, a.state)
        if not state.get("review_budget", {}).get("stopped"):
            _check_lost_rounds(state, a.state, a.phase)
        rb = budget_block(state, cfg)
        if rb["stopped"]:
            s = rb["stopped"]
            print("REVIEW-BUDGET: STOP")
            print("REASON: " + _one_line(f"the run was stopped at {s.get('at')} (phase "
                                         f"{s.get('phase')}, gate {s.get('gate')}): {s.get('reason')}"))
            if lock_error is None and not (_read_mark(os.path.dirname(os.path.abspath(a.state)), state)[0] or {}).get("stopped"):
                sys.stderr.write(_write_mark(a.state, state) or "")  # the write of the stop broke off before it
            return EXIT["STOP"]
        key = f"{a.phase}:{a.gate}"
        gate = rb["gates"].get(key)
        if gate is None:
            gate = {"phase": a.phase, "gate": a.gate, "rounds_used": 0, "status": "open",
                    "history": []}
            rb["gates"][key] = gate
        # P1: the configured cap, or the ceiling of the latest operator authorization
        # (review-budget.py answer ... authorize_extra_round) or of the repair round; nothing
        # else raises it.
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
        was_carried = gate.get("status") == "carried_forward" or ("repair_round" in gate and any(
            i.get("phase") == a.phase and i.get("gate") == a.gate and i.get("status") in ("open", "blocks_run")
            and "round" in i for i in rb["open_items"]))  # an item without a round is a timed-out validation
        over_cap = (gate.get("status") == "carried_forward"
                    or int(gate.get("rounds_used") or 0) >= cap)
        if design and (over_cap or a.closing):
            raise UsageError(f"the gate {DESIGN_REVIEW} has had its last round: there are {DESIGN_MAX_ROUNDS} at most, and no "
                             "repair, extra or closing review follows them. Nothing is recorded")
        if a.closing:
            # Its own counter: like a review past the cap, it is not a round of the gate.
            _check_closing(state, cfg, rb, gate, a)
            gate["closing_rounds"] = int(gate.get("closing_rounds") or 0) + 1
            round_no = gate["rounds_used"]
            id_label = f"{round_no}c{gate['closing_rounds']}"
        elif over_cap:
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
        prose, text, word = read_design_report(a.findings) if design else (None, None, None)
        lowered = []
        findings, resolved = load_findings(a.findings, a.gate, round_no, cfg["stop_severities"], id_label, text)
        if design:
            if a.verdict and a.verdict != word:
                raise UsageError(f"--verdict {a.verdict} is not what the report says: {word}")
            sections = {}
            for f in findings:
                if sections.setdefault(f[DIGEST_FIELD], f["section"]) != f["section"]:
                    raise UsageError(f"finding {f['id']} stands in two sections: each finding carries exactly one")
            reviewed = _design_now(state, a.state)
            if gate["history"]:
                _check_all_named(gate, reviewed, prose, findings, {k for k, _ in resolved})
            lowered = _downgrades(gate, findings)
            if word == "AMBIGUOUS" and not any(f["section"] == "alignment" and f["severity"] in DRIFTS for f in findings):
                findings.append({"id": AMBIGUOUS_ID, DIGEST_FIELD: _id_digest(AMBIGUOUS_ID), "severity": "MEDIUM",
                                 "category": "L-3", "title": "the request can be read in more than one way; the report lists "
                                 "the questions", "source": "", "security": False, "section": "alignment"})
        # One finding per identity (id digest, severity): a file that lists the same finding
        # twice must not make two open items. A stop-level copy wins over a plain one.
        unique = {}
        for f in findings:
            k = (f[DIGEST_FIELD], f["severity"])
            if k not in unique or (stops_run(f, cfg, a.reviewer) and not stops_run(unique[k], cfg, a.reviewer)):
                unique[k] = f
        findings = [f for f in findings if unique.get((f[DIGEST_FIELD], f["severity"])) is f]
        drifts = [f for f in findings if f["severity"] in DRIFTS and (a.gate == "spec_alignment"
                                                                     or f.get("section") == "alignment")]
        # P2: only CRITICAL and HIGH findings (and any stop-level one) go back to the producing
        # agent. MEDIUM, LOW and INFO go to the review backlog, fixed in one batch before the
        # Phase-4 exit; they never cost a re-dispatch. A finding this gate still tracks (an item the
        # operator reopened, or any unresolved finding of an earlier round, at whatever severity)
        # stays with the round: re-reporting it at a lower severity never moves it to the backlog.
        tracked = {_key_of(i) for i in rb["open_items"]
                   if i.get("phase") == a.phase and i.get("gate") == a.gate and i.get("status") in ("open", "reopened", "blocks_run")}
        tracked |= {_key_of(e) for e in gate.get("findings", []) if not e.get("resolved")}
        to_backlog = [f for f in findings if f["severity"] in cfg["backlog_severities"]
                      and not stops_run(f, cfg, a.reviewer)
                      and (f[DIGEST_FIELD] not in tracked or any(f[DIGEST_FIELD] == x[DIGEST_FIELD] for x in lowered))]
        findings = [f for f in findings if not any(f is b for b in to_backlog)]
        backlogged = add_to_backlog(rb, a, round_no, to_backlog)
        resolved_keys = {k for k, _ in resolved}
        # In a design review, a finding rated lower with a reason is open at its new severity only
        resolved_keys |= {x[DIGEST_FIELD] for x in lowered}
        if over_cap and not a.closing:
            unconfirmed = [i["id"] for i in _must_fixes(rb, a) if _key_of(i) in resolved_keys]
            if unconfirmed:
                raise UsageError(f"gate {key}: only a closing review closes a must-fix ({', '.join(unconfirmed)}): "
                                 f"{_until_closed(cfg, rb, gate)}")
        if a.closing:
            for i in _must_fixes(rb, a):
                if _key_of(i) in resolved_keys:
                    _check_closer(gate, a, [i])
            # A new HIGH is a must-fix whatever its category: no later review would catch it. An
            # ordinary item the gate already carries keeps its weight.
            carrying = {(_key_of(i), i.get("severity")) for i in rb["open_items"] if i.get("phase") == a.phase
                        and i.get("gate") == a.gate and i.get("status") == "open"}
            for f in findings:
                if f["severity"] == "HIGH" and (f[DIGEST_FIELD], f["severity"]) not in carrying:
                    f["must_fix"] = True
        # A closed must-fix that is reported again is one again, whichever review reports it.
        closed = {(_key_of(i), i.get("severity")) for i in rb["open_items"] if i.get("phase") == a.phase
                  and i.get("gate") == a.gate and i.get("was_must_fix")}
        for f in findings:
            if (f[DIGEST_FIELD], f["severity"]) in closed:
                f["must_fix"] = True
        _hold_must_fixes(gate, _must_fixes(rb, a), round_no)
        carried = track_findings(gate, findings, resolved_keys, round_no, cfg, a.reviewer)
        if a.gate == "spec_alignment":  # an earlier one counts until a review lists it as resolved, whatever it rates it now
            drifts += [e for e in gate["findings"] if (e["severity"] in DRIFTS or e.get("stop_level")) and not e.get("resolved")]
            for b in rb["backlog"]:
                if b.get("phase") == a.phase and b.get("gate") == a.gate and b.get("severity") in DRIFTS:
                    if b["id"] in backlogged:
                        b.pop("confirmed_round", None)
                    elif _key_of(b) in resolved_keys:
                        b["confirmed_round"] = round_no
                    elif "confirmed_round" not in b:
                        drifts.append(dict(b, id=b.get("finding_id")))
        if design:
            drifts += [e for e in gate["findings"] if e["section"] == "alignment" and not e.get("resolved")
                       and (e["severity"] in DRIFTS or e.get("stop_level"))]
        if drifts and (word if design else a.verdict) == "ALIGNED":
            raise UsageError(f"ALIGNED does not fit {', '.join(_describe(f) for f in _once(drifts))}: a finding of MEDIUM or higher, or at stop level, is "
                             f"{'MISALIGNED' if design else 'DRIFT'}. Record the reviewer's own verdict; an earlier finding it confirms fixed goes under "
                             f"\"resolved\"")
        if design and word == "MISALIGNED" and not drifts:
            raise UsageError("MISALIGNED does not fit: no alignment finding of MEDIUM or higher is open. A missing or "
                             "misread requirement is at least MEDIUM; otherwise the word is ALIGNED")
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
        # A must-fix the third review or a closing review confirms closes the same way.
        closable = reopened + (_must_fixes(rb, a) if a.closing or not over_cap else [])
        if a.closing:
            closable += [i for i in rb["open_items"] if i.get("phase") == a.phase and i.get("gate") == a.gate
                         and i.get("status") == "open" and "round" in i]
        for i in closable:
            if _key_of(i) in resolved_keys:
                i["status"], i["resolved_round"] = "resolved", round_no
                i["closed_by_entry"] = len(gate.get("history") or []) + 1  # the entry this review appends below
        reopened = [i for i in reopened if i["status"] == "reopened"]
        # A reopened item was a blocking finding when the cap carried it forward. The authorized
        # round passes only when the reviewer resolves it; reported or not, it still blocks.
        current = {(f[DIGEST_FIELD], f["severity"]) for f in findings}
        for i in reopened:
            if (_key_of(i), i.get("severity")) not in current:
                findings.append({"id": i["id"], DIGEST_FIELD: _key_of(i), "severity": i.get("severity"),
                                 "category": str(i.get("category") or ""), "title": str(i.get("title") or ""),
                                 "source": str(i.get("source") or ""), "security": i.get("security") is True,
                                 **_section(i), "reopened": True})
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
            **({"verdict": a.verdict} if a.gate == "spec_alignment" else {}),
            **({"closing": gate["closing_rounds"], "commit": _head_commit(a.state)} if a.closing else
               {"over_cap": True, "over_cap_attempt": gate["over_cap_attempts"]} if over_cap else {}),
            **({"resolved": [d for _, d in resolved]} if resolved else {}),
            **({"carried": [f["id"] for f in carried]} if carried else {}),
            **({"backlogged": backlogged} if backlogged else {})))

        escalation = None
        hits_before = len(rb["cap_hits"])
        rounds_left = cap - round_no
        if a.closing and not _must_fixes(rb, a) and not any(stop_level(f) for f in findings):
            gate["status"] = "passed"
            decision = "PASS"
            reason = f"closing review {gate['closing_rounds']} of gate {key}: every must-fix is closed"
            for f in findings:
                rb["open_items"].append(dict(f, phase=a.phase, gate=a.gate, round=round_no, reviewer=a.reviewer,
                                             recorded_at=now(), status="open"))
        elif over_cap and not findings and not was_carried:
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
            escalation = escalate(rb, a, gate, cap, "over_cap_review", decision, outstanding, reason, cfg)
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
            misaligned = [f for f in findings if f.get("section") == "alignment"]  # never carried to a later phase
            critical = [f for f in findings if stop_level(f) or any(f is m for m in misaligned)]
            action = "stop" if critical else "carry_forward"
            if critical and not misaligned and not any(f["severity"] in cfg["stop_severities"] for f in critical):
                if _repair_due(state, rb, a):
                    action = "repair_round"
                elif "repair_round" in gate and a.gate != "spec_alignment":  # Phase 3 needs its ALIGNED verdict
                    action = "must_fix"
            gate["status"] = {"stop": "stopped", "repair_round": "open"}.get(action, "carried_forward")
            by_key = {}
            for i in reopened:
                by_key.setdefault((_key_of(i), i.get("severity")), []).append(i)
            if over_cap or "repair_round" in gate:
                # A review past the cap, or of the repair round, that reports an open item again
                # (now stop-level, say) updates that item instead of adding a second one.
                for i in rb["open_items"]:
                    if (i.get("phase") == a.phase and i.get("gate") == a.gate
                            and i.get("status") in ("open", "blocks_run") and "round" in i):
                        by_key.setdefault((_key_of(i), i.get("severity")), []).append(i)
            for f in critical if action == "repair_round" else findings:
                status = {"status": "blocks_run" if f in critical else "open"}
                if f in critical and action in MUST_FIX_ACTIONS:
                    status["was_must_fix"] = True  # for good; must_fix on a finding holds for this review only
                same = by_key.get((f[DIGEST_FIELD], f["severity"])) or []
                again = same.pop(0) if same else None
                if again is not None:  # a reopened item reported again: the same item, open again
                    again.update({k: v for k, v in f.items() if k not in ("id", DIGEST_FIELD, "reopened", "must_fix")})
                    if again["status"] == "blocks_run":
                        status = {}  # a new report never lowers a must-fix: only a review that resolves it does
                    again.update({**status, "round": round_no, "reviewer": a.reviewer})
                    if again in reopened:
                        reopened.remove(again)
                    continue
                f.pop("must_fix", None)
                rb["open_items"].append(dict(f, phase=a.phase, gate=a.gate, round=round_no,
                                             reviewer=a.reviewer, recorded_at=now(), **status))
            ids = ", ".join(_describe(f) for f in _once(critical))
            if action == "repair_round":
                # The items block the release from here on, also if the run breaks off now. An item
                # the cap carried forward before is reviewed with them, as for an extra round.
                gate["repair_round"] = round_no
                gate["max_rounds"] = round_no + 1
                rounds_left = 1
                for i in rb["open_items"]:
                    if (i.get("phase") == a.phase and i.get("gate") == a.gate and i.get("status") == "open"
                            and "round" in i):
                        i["status"] = "reopened"
                reopened = []
                reason = (f"review cap of {cap} rounds reached at gate {key}; the unattended run gets one repair round "
                          f"for {ids}: fix them and run review round {round_no + 1}")
                decision = "REVISE"
            elif action == "must_fix":
                rounds_left = _closing_left(cfg, rb, gate) if a.closing else 0
                reason = (f"{len(critical)} must-fix finding(s) still open at gate {key}: {ids}; the run goes on; "
                          f"{_until_closed(cfg, rb, gate)}")
                decision = "REVISE" if rounds_left > 0 else "CARRY_FORWARD"
            elif critical:
                reason = (f"review cap of {cap} rounds reached at gate {key} with stop-level (CRITICAL or security-critical"
                          f"{', or alignment' if misaligned else ''}) blocking finding(s): {ids}")
                rb["stopped"] = {"at": now(), "phase": a.phase, "gate": a.gate, "reason": reason,
                                 "finding_ids": [f["id"] for f in _once(critical)]}
                decision = "STOP"
            else:
                reason = (f"review cap of {cap} rounds reached at gate {key}; {len(findings)} "
                          f"blocking finding(s) carried forward as open items for the final report")
                decision = "CARRY_FORWARD"
            if a.closing:
                reason = f"closing review {gate['closing_rounds']}: {reason}"
            elif over_cap:
                reason = f"after the cap (review attempt {gate['over_cap_attempts']} past it): {reason}"
            rb["cap_hits"].append({"at": now(), "kind": "review_rounds", "phase": a.phase,
                                   "gate": a.gate, "reviewer": a.reviewer, "limit": cap,
                                   "used": int(gate.get("rounds_used") or 0), "action": action,
                                   "finding_ids": [f["id"] for f in _once(critical if action in MUST_FIX_ACTIONS
                                                                          else findings)], "reason": reason})
        if "repair_round" in gate and gate["status"] != "stopped":
            gate["status"] = "repaired"
        if not rb["stopped"]:
            _hold_must_fixes(gate, _must_fixes(rb, a), round_no)
        for i in reopened:  # not reached by the cap branch (cannot happen at the cap): keep it open
            i["status"] = "open"
        if decision in ("CARRY_FORWARD", "STOP") and escalation is None:
            residual = [i for i in rb["open_items"] if i.get("phase") == a.phase and i.get("gate") == a.gate
                        and i.get("status") in ("open", "blocks_run") and "round" in i]
            escalation = escalate(rb, a, gate, cap, "over_cap_review" if over_cap else "cap_reached",
                                  decision, residual, reason, cfg)
        refused = None
        if design:
            entry = gate["history"][-1]
            entry.update(verdict="PASS" if decision == "PASS" else "FAIL", alignment=word, sections=list(DESIGN_SECTIONS),
                         **({"downgraded": lowered} if lowered else {}))
            gate["reviewed"] = reviewed
            _write_design_gates(state, gate, entry, word)
            _check_block(state, a.state)
            refused = _as_the_hook(a.state, state)
        write_error = refused or try_save(a.state, state, lock_error, stop=decision == "STOP")
        if not write_error and (decision in ("CARRY_FORWARD", "STOP") or len(rb["cap_hits"]) > hits_before):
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
    if a.gate == "spec_alignment":
        print(f"VERDICT: {a.verdict}" + ("" if a.verdict == "ALIGNED" else "; Phase 3 stays closed until a later review says ALIGNED"))
    if design:
        print(f"ALIGNMENT: {word}")
        print(f"GATES: {', '.join(DESIGN_GATES)} " + (f"written from round {round_no}" if decision == "PASS" else
                                                      "not written: only a PASS writes them"))
    if backlogged:
        print(_one_line(f"BACKLOG: {', '.join(backlogged)} (MEDIUM/LOW/INFO: fix in the batch before the "
                        f"Phase-4 exit; not a reason to re-dispatch)"))
    if decision == "REVISE":
        print(f"ROUNDS-LEFT: {rounds_left}")
    if escalation is not None:
        print(f"ESCALATE: {_one_line(escalation['question'])}")
        print(f"OPTIONS: {', '.join(escalation['options'])}")
        print(f"ESCALATION-ID: {escalation['id']}")
    return EXIT[decision]


def escalate(rb, a, gate, cap, trigger, decision, findings, reason, cfg):
    """P1: a review loop that reaches its cap, or is run again past it, stops looping (the
    caller never gets REVISE) and is escalated to the operator. Record what the operator must
    decide; `review-budget.py answer` records the answer. A new escalation of the same gate
    supersedes an unanswered older one, so only the latest can be answered."""
    ids = [f["id"] for f in _once(findings)]
    shown = ", ".join(ids[:ESCALATION_IDS_SHOWN]) + (
        f" and {len(ids) - ESCALATION_IDS_SHOWN} more" if len(ids) > ESCALATION_IDS_SHOWN else "")
    if decision == "STOP":
        options = ["stop_run"]
        question = (f"Review gate {a.phase}:{a.gate} stopped the run at its cap of {cap} rounds "
                    f"({len(ids)} residual finding(s): {shown}). The run ends; the findings are in "
                    f"the open-items report.")
    else:
        can_extend = a.gate != DESIGN_REVIEW and "repair_round" not in gate and int(gate.get("extra_rounds") or 0) < cfg["max_authorized_extra_rounds"]
        options = [o for o in ANSWERS if can_extend or o != "authorize_extra_round"]
        what = (f"{len(ids)} blocking finding(s) left ({shown})" if ids
                else "no blocking finding left, but a review ran past the cap")
        question = (f"Review gate {a.phase}:{a.gate} is at its cap of {cap} rounds with {what}. "
                    + ("Accept them as open items and continue, authorize exactly one more review "
                       "round, or stop the run?" if can_extend else
                       "No extra round can be authorized for it. Accept them as open items and "
                       "continue, or stop the run?")
                    + (f" For a must-fix among them, {_until_closed(cfg, rb, gate)}."
                       if any(f.get("status") == "blocks_run" for f in findings) else ""))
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
            if gate_name == DESIGN_REVIEW:
                raise UsageError(f"the gate {DESIGN_REVIEW} has {DESIGN_MAX_ROUNDS} rounds at most: no extra round can be authorized")
            if "repair_round" in gate:
                raise UsageError(f"gate {key} had its repair round: no extra round follows it, only a closing "
                                 f"review (round --closing) closes a must-fix")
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
        if not PHASE_RE.fullmatch(value) or value.endswith("\n"):
            raise UsageError(f"--phase must look like 2 or 2.5, got {value!r}")
    elif not NAME_RE.match(value) or value.endswith("\n"):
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
        caught = NOTED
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
    for stream in (sys.stdout, sys.stderr):  # the validator's text was read as UTF-8 and can hold any letter
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    if not hit:  # nothing to record
        stop_signals_act()

    output = [(sys.stdout, stdout if stdout.endswith("\n") or not stdout else stdout + "\n"), (sys.stderr, stderr)]
    if not hit:
        for stream, text in output:
            pass_on(stream, text)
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
    return record_validation_timeout(a, cfg, budget, elapsed, timed_out, interrupted_by, output)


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


def record_validation_timeout(a, cfg, budget, elapsed, timed_out, interrupted_by=None, output=()):
    """Record one validation timeout as an open item and a cap hit; return 124.

    If the state cannot be read or written, a STOP still prints REVIEW-BUDGET: STOP and returns
    124 (with a stderr line); a carry-forward that cannot be recorded returns 2."""

    if interrupted_by is not None:
        detected_by = "runner_signal"
    else:
        detected_by = "runner_budget" if timed_out else "validator_report"
    fd, lock_error = try_lock(a.state)
    state_error = None
    notes = []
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
            state_error = try_save(a.state, state, lock_error, stop=stop, say=notes.append)
        if state_error is None:
            # Under the lock, as in cmd_round. A stop signal waits for it (60 s at most): the step writes the state too.
            run_emitter(a.state, notes.append)
    finally:
        if fd is not None:
            os.close(fd)
    # The hit is recorded. Only now, without the lock, everything that a caller may never read.
    stop_signals_act(READ_SECONDS["hit"])
    for stream, text in [*output, *((sys.stderr, text) for text in notes)]:
        with contextlib.suppress(OSError):  # nobody reads it any more
            pass_on(stream, text)
    tell(sys.stderr)
    if timed_out:
        tell(sys.stdout, "VALIDATION-STATUS: TIMEOUT", "VERDICT: ERROR", f"SUMMARY: {_one_line(reason)}",
             f"BUDGET: validation exceeded its wall-clock budget of {budget} s")
    if state_error is not None and not stop:
        tell(sys.stdout, "VERDICT: ERROR",
             _one_line(f"SUMMARY: {reason}; this budget hit could NOT be recorded in the state file: "
                       f"{state_error}"))
        tell(sys.stderr, f"review-budget: ERROR: state not written ({a.state}): {state_error}; the budget hit "
                         f"was NOT recorded (exit 2)")
        return 2
    tell(sys.stdout, f"REVIEW-BUDGET: {'STOP' if stop else 'CARRY_FORWARD'}")
    if state_error is not None:
        tell(sys.stderr, f"review-budget: ERROR: this STOP was NOT recorded in {a.state}: {state_error}; the "
                         f"run must stop anyway (exit 124 with REVIEW-BUDGET: STOP: STOP wins over a state "
                         f"error)")
    return 124


# ---------------------------------------------------------------- report / config

def cmd_restore(a):
    """Put back the review budget that the mark holds and the state lost."""
    project = os.path.dirname(os.path.abspath(a.state))
    fd, lock_error = try_lock(a.state)
    try:
        if lock_error is not None:
            raise UsageError(f"cannot take the state lock: {lock_error}")
        state = load_state(a.state)
        block, unread = _read_mark(project, state)
        if block is None:
            raise UsageError(f"{MARK} " + (f"cannot be read ({unread})" if unread else "holds no review round of this run")
                             + ": nothing is restored")
        kept = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
        more = _more(kept, block)
        if more:
            raise UsageError(f"nothing is restored: the state holds more than {MARK}: {more}")
        try:
            check_budget_block(state, a.state)
        except UsageError:
            state["review_budget"] = block
        else:
            raise UsageError("nothing is restored: the state has all its review rounds")
        check_budget_block(state, a.state)
        write_error = try_save(a.state, state, None)
    finally:
        if fd is not None:
            os.close(fd)
    if write_error:
        raise UsageError(f"state not written ({a.state}): {write_error}; nothing is restored")
    print("REVIEW-BUDGET: RESTORED")
    print("REASON: review_budget is back as this run last recorded it" + ("; the run is stopped" if block.get("stopped") else ""))
    return 0


def cmd_report(a):
    fd, _ = try_lock(a.state)  # as `backlog check`: a round writes the state and its mark one after the other
    try:
        state = load_state(a.state)
        lost = lost_message(state, a.state, _state_phase(state))
    finally:
        if fd is not None:
            os.close(fd)
    rb = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
    items, hits, stopped = rb.get("open_items") or [], rb.get("cap_hits") or [], rb.get("stopped")
    escalations, auths = rb.get("escalations") or [], rb.get("authorizations") or []
    if a.format == "json":
        print(json.dumps({**({"missing": lost} if lost else {}), "stopped": stopped, "open_items": items, "cap_hits": hits,
                          "escalations": escalations, "authorizations": auths,
                          "backlog": rb.get("backlog") or []}, indent=2))
        return 0
    print("## Open items carried forward by the review budget\n")
    if stopped:
        print(f"**Run stopped** at {stopped.get('at')} (phase {stopped.get('phase')}, gate "
              f"{stopped.get('gate')}): {stopped.get('reason')}\n")
    if lost:
        print(_one_line(f"**The review rounds are missing**: {lost}.") + "\n")
    if not items:
        print("" if lost else "None: no review gate or external validation reached its cap.\n")
    else:
        print("| ID | Severity | Category | Phase | Gate | Status | Finding |")
        print("|---|---|---|---|---|---|---|")
        blocking = {}
        for i in items if stopped else []:
            if i.get("status") == "blocks_run":
                blocking.setdefault((i.get("phase"), i.get("gate")), []).append(i)
        listed = [id(i) for group in blocking.values() for i in _once(group)]
        for i in items:
            if stopped and i.get("status") == "blocks_run" and id(i) not in listed:
                continue  # the same finding is in the list with a higher severity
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


def cmd_config(a):
    cfg, src = load_config()
    if a.json:
        print(json.dumps({"config": cfg, "sources": src}, indent=2))
        return 0
    print(f"defaults file: {DEFAULTS_FILE}")
    for k in ("max_review_rounds", "max_review_rounds_by_phase", "validation_budget_seconds",
              "stop_severities", "security_stop_severities", "security_categories", "security_sources",
              "max_authorized_extra_rounds", "max_closing_rounds_per_gate", "max_closing_rounds_per_run",
              "backlog_severities"):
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
    r.add_argument("--closing", action="store_true")
    r.add_argument("--verdict", choices=tuple(dict.fromkeys(VERDICTS + DESIGN_WORDS)))
    r.add_argument("--sections")
    k = sub.add_parser("recheck")
    k.add_argument("--gate", required=True)
    k.add_argument("--state", default="conductor-state.json")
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
    y = sub.add_parser("restore")
    y.add_argument("--state", required=True)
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
        if a.cmd == "recheck":
            return cmd_recheck(a)
        if a.cmd == "answer":
            return cmd_answer(a)
        if a.cmd == "backlog":
            if a.action == "close" and not a.resolution:
                raise UsageError("backlog close needs --id and --resolution fixed|accepted")
            return cmd_backlog(a)
        if a.cmd == "run":
            return cmd_run(a)
        if a.cmd == "restore":
            return cmd_restore(a)
        if a.cmd == "report":
            return cmd_report(a)
        if a.cmd == "config":
            return cmd_config(a)
        p.print_usage(sys.stderr)
        return 2
    except UsageError as e:
        print(f"review-budget: ERROR: {_one_line(e)}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
