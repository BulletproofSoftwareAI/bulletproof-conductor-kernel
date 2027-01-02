#!/usr/bin/env python3
"""test-gate-contract.py — behavioural test suite for post-state-write.sh gate enforcement.

Three halves:

  0. CONTRACT ASSERTIONS (NC-4). The derivation below is itself under test. The
     satisfying maps are derived from gate-contract.json `satisfied_values`
     MODE-AWARE, and the unsatisfied maps are derived as the COMPLEMENT of an
     explicitly declared probe universe — the manifest declares only what does
     satisfy, so the unsatisfied set cannot be read off it. A coverage floor then
     asserts that every class x mode is genuinely discriminated, so a class added
     tomorrow can never yield a green run with zero must-block coverage.

  1. DERIVED MATRIX (R5). Every must-block case is generated from
     schemas/gate-contract.json — iterate manifest gates x tier modes x
     unsatisfied states. Adding a gate to the manifest without wiring it into the
     hook fails this suite automatically; nothing is hand-enumerated. Per NC-16
     every value the manifest declares SATISFYING also drives the live hook, so
     changing a `satisfied_values` string without changing _gate_satisfied()
     fails here rather than passing silently.

  2. SPECIALS. Cases the manifest cannot express: live-regression fixture, tier
     garbage, git ratchet, cache/symlink handling, domain guard, casing, N3
     current_phase shapes, no phase on record, block persistence, non-string gate values.

Usage: python3 tests/test-gate-contract.py [--verbose] [--jobs N]
Exit 0 = all pass.

A bare invocation ALWAYS runs the complete case set. `--jobs` changes only how
many hook subprocesses are in flight at once, never which cases run: there is no
subset mode and no way to opt out of coverage. Measured 2026-09-13: 99.7% of the
wall clock is the ~3038 `post-state-write.sh` subprocesses (mean 207ms each), of
which 2940 are the DERIVED MATRIX — independent cases with no shared state, so
they are run through a thread pool and their results re-serialised into
submission order before anything is reported. See run_cases().
"""

import base64
import atexit
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
HOOK = os.path.join(ROOT, "hooks", "scripts", "post-state-write.sh")


# --- audit sink destination: opt in to the state-file sink for THIS suite ----------------------
# The emitter no longer takes transport/target/auth from conductor-state.json (see
# tests/test-audit-sink-trust.py). The cases below are about what happens AFTER a destination is
# chosen (diffing, queueing, retries, the hook's handling), and they build that destination per
# case in the state file. So this suite points $CONDUCTOR_AUDIT_SUBSTRATE_CONFIG at a private
# operator config that sets "trust_state_sink": true. The operator's real config is never read.
def _trust_state_sink_for_tests():
    import atexit as _atexit
    import shutil as _shutil
    import tempfile as _tempfile

    def under_temp(path):
        real = os.path.realpath(path)
        for root in {os.path.realpath("/tmp"), os.path.realpath("/var/tmp"), "/tmp", "/var/tmp"}:
            if real == root or real.startswith(root.rstrip("/") + "/"):
                return True
        return False

    d = _tempfile.mkdtemp(prefix="sinkcfg-")
    if under_temp(d):               # the emitter refuses a trusted config under /tmp
        _shutil.rmtree(d, ignore_errors=True)
        parent = os.path.join(os.path.expanduser("~"), ".cache", "conductor-kernel-tests")
        os.makedirs(parent, mode=0o700, exist_ok=True)
        os.chmod(parent, 0o700)
        d = _tempfile.mkdtemp(prefix="sinkcfg-", dir=parent)
    os.chmod(d, 0o700)
    _atexit.register(_shutil.rmtree, d, ignore_errors=True)
    cfg = os.path.join(d, "audit-substrate.json")
    with open(cfg, "w") as f:
        f.write('{"trust_state_sink": true}\n')
    os.chmod(cfg, 0o600)
    os.environ["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = cfg


_trust_state_sink_for_tests()
MANIFEST = json.loads(Path(ROOT, "schemas", "gate-contract.json").read_text())

VERBOSE = "--verbose" in sys.argv

# The hook's block exit code. Claude Code treats exit 2 from a PostToolUse hook as
# "show stderr to Claude" and also reads the {"decision":"block"} JSON; any other
# non-zero code is a non-blocking error on older harness versions. The hook prints
# the block JSON on stdout AND the reason on stderr, then exits 2.
BLOCK_RC = 2


def _resolve_jobs(argv):
    """How many hook subprocesses may be in flight at once.

    Precedence: `--jobs N` / `--jobs=N`, then $GATE_TEST_JOBS, then one worker per
    logical CPU. Anything that resolves to 1 — an explicit `--jobs 1`, a
    single-CPU machine, or an unparseable value — runs the suite SERIALLY through
    the same code path this file used before the pool existed, so there is always
    a dependency-free fallback and nothing to install.

    This knob CANNOT change the case set. It is a concurrency limit only.
    """
    raw = None
    for i, a in enumerate(argv):
        if a == "--jobs" and i + 1 < len(argv):
            raw = argv[i + 1]
        elif a.startswith("--jobs="):
            raw = a.split("=", 1)[1]
    if raw is None:
        raw = os.environ.get("GATE_TEST_JOBS")
    if raw is None:
        return os.cpu_count() or 1
    try:
        return max(1, int(raw))
    except (TypeError, ValueError):
        print(f"warning: job count {raw!r} is not an integer; running serially")
        return 1


JOBS = _resolve_jobs(sys.argv[1:])

# Every scratch directory this suite creates, removed on exit. The suite makes a
# temp project per case, so without this a full run leaves 600+ gcx-* directories
# behind in the system temp dir.
_TMPDIRS = []


def mkdtemp(prefix="gcx-"):
    d = tempfile.mkdtemp(prefix=prefix)
    _TMPDIRS.append(d)
    return d


@atexit.register
def _cleanup_tmpdirs():
    for d in _TMPDIRS:
        shutil.rmtree(d, ignore_errors=True)

BLOCKING_TIERS = MANIFEST["tiers"]["blocking"]
ADVISORY_TIERS = MANIFEST["tiers"]["advisory"]
GATES = MANIFEST["gates"]

# --------------------------------------------------------------------------- #
# SATISFACTION MAPS — DERIVED FROM THE MANIFEST (NC-4)
#
# These were four hand-written literals, mode-blind, maintained by hand beside a
# manifest that already declared the same facts. A gate class added to
# `satisfied_values` without a matching literal here did not FAIL the suite, it
# crashed it with a bare KeyError before any case ran; and the obvious repair
# (.get() with a default) makes the suite report ALL PASS with zero must-block
# coverage for the new class. Both failure modes are closed below: the maps are
# derived, and a class the derivation cannot exercise is a named suite failure.
#
# The two structures are NOT the same shape. `satisfied_values[cls]` is a SET PER
# MODE; the old SATISFYING[cls] was a single mode-blind scalar. Assigning one to
# the other reintroduces NC-4 in a new form, so the mode axis is made explicit.
# --------------------------------------------------------------------------- #

# `satisfied_values` entries carry "$comment" keys — filter anything starting with "$".
_SV = {cls: {m: list(v) for m, v in spec.items() if not m.startswith("$")}
       for cls, spec in MANIFEST["satisfied_values"].items()}

for _cls, _modes in _SV.items():
    _missing = [m for m in ("blocking", "advisory") if m not in _modes]
    if _missing:
        raise SystemExit(f"gate-contract.json: satisfied_values['{_cls}'] declares no "
                         f"{'/'.join(_missing)} mode; every class must declare both, "
                         f"because the hook evaluates every gate under both tier modes.")

_undeclared = sorted({g["satisfied"] for g in GATES} - set(_SV))
if _undeclared:
    raise SystemExit(f"gate-contract.json: gates reference satisfaction class(es) "
                     f"{_undeclared} that satisfied_values does not declare; "
                     f"base_state() cannot construct a satisfied value for them.")

# base_state() is mode-blind (it is used for blocking AND advisory tiers), so it
# needs a value satisfying under BOTH modes.
#
# ORDER MATTERS: this block runs BEFORE SATISFYING_MODE. An empty mode set makes
# the intersection empty too, so the named exit below fires first and the reader
# is told WHY; computed the other way round, `sorted([])[0]` raises a bare
# IndexError traceback before any case runs — the same self-concealing shape as
# the KeyError this whole derivation exists to remove.
SATISFYING_BOTH = {}
for cls, modes in _SV.items():
    both = sorted(set(modes["blocking"]) & set(modes["advisory"]))
    if not both:
        raise SystemExit(f"gate-contract.json: satisfied_values['{cls}'] has no value "
                         f"satisfying under both modes; base_state() cannot construct "
                         f"an all-satisfied state for it.")
    SATISFYING_BOTH[cls] = both[0]

# Per-mode representative, for mode-specific cases.
SATISFYING_MODE = {cls: {m: sorted(vals)[0] for m, vals in modes.items()}
                   for cls, modes in _SV.items()}

# Values satisfying in exactly one mode — the CISO C1 'skipped' case, generalised.
MODE_ONLY = {cls: {m: sorted(set(modes[m]) - set(modes[other]))
                   for m, other in (("blocking", "advisory"), ("advisory", "blocking"))}
             for cls, modes in _SV.items()}

# The probe universe. UNSATISFIED cannot be "read off" the manifest — the manifest
# declares only what DOES satisfy — so the universe is declared explicitly here and
# the unsatisfied set is its COMPLEMENT, per class and per mode. A class added to
# the manifest is therefore probed by everything in this list that it does not
# declare satisfying, automatically.
PROBE_UNIVERSE = [
    ("absent", None), ("empty_string", ""),
    ("fail", "fail"), ("pending", "pending"), ("skipped", "skipped"),
    ("pass", "pass"), ("advisory_pass_with_findings", "advisory_pass_with_findings"),
    ("DRIFT", "DRIFT"), ("AMBIGUOUS", "AMBIGUOUS"),
    ("MISALIGNED", "MISALIGNED"), ("PLAN_RECORDED", "PLAN_RECORDED"),  # words of process version 2
    ("ESCALATE", "ESCALATE"), ("CORRECT", "CORRECT"),
    ("in_progress", "in_progress"), ("failed", "failed"),
    ("skipped_unavailable", "skipped_unavailable"),
    ("skipped_operator_override", "skipped_operator_override"),
    ("completed", "completed"), ("ALIGNED", "ALIGNED"), ("PROCEED", "PROCEED"),
    ("GREEN", "GREEN"), ("RED_TRACED", "RED_TRACED"), ("RE_RED", "RE_RED"),
    ("nonstring_object", {"verdict": "pass"}), ("nonstring_array", ["pass"]),
    ("nonstring_bool", True), ("nonstring_int", 1), ("nonstring_zero", 0),
]

# Casing traps are GENERATED from every declared satisfying string, so a class
# added tomorrow gets its casing trap automatically. Recorded per class as well,
# so the coverage floor can demand a trap derived from THIS class's own values
# rather than from some other class's.
#
# sorted() is load-bearing, not tidiness. This loop APPENDS to PROBE_UNIVERSE, so
# whatever order it walks becomes the order of every derived case built from those
# probes. Iterating the set directly took its order from string hashing, which
# CPython randomises per process: measured 2026-09-13, three consecutive runs
# produced three different PROBE_UNIVERSE orders and therefore three differently
# ordered (identical-content) case sequences — 300 lines of positional diff between
# two green runs of the same tree. The case SET never varied, so nothing ever
# failed; the output was simply not diffable, which is what makes a real ordering
# regression invisible in the noise. Sorting pins it.
CASE_TRAPS = {}
for cls, modes in _SV.items():
    traps = set()
    for s in sorted(set(modes["blocking"]) | set(modes["advisory"])):
        for variant in (s.upper(), s.lower(), s.capitalize()):
            if variant != s:
                traps.add(variant)
                if (f"wrong_case_{variant}", variant) not in PROBE_UNIVERSE:
                    PROBE_UNIVERSE.append((f"wrong_case_{variant}", variant))
    CASE_TRAPS[cls] = traps

UNSATISFIED = {
    cls: {m: [(label, val) for (label, val) in PROBE_UNIVERSE
              if not (isinstance(val, str) and val in modes[m])]
          for m in ("blocking", "advisory")}
    for cls, modes in _SV.items()
}

RESULTS = []


# --------------------------------------------------------------------------- #
# state construction
# --------------------------------------------------------------------------- #
def _set_path(state, dotted, value):
    parts = dotted.split(".")
    node = state
    for p in parts[:-1]:
        node = node.setdefault(p, {})
    node[parts[-1]] = value


def own_record(line, state=None):
    """A phase record of base_state()'s run: the fields given, then the tier and domain of `state` (STANDARD and dev
    when it names no valid one: a record without them counts as none), "-" for the others, and the run's id in the sixth."""
    tier, domain = (state or {}).get("tier"), (state or {}).get("domain")
    if tier not in ("TRIVIAL", "MINOR", "STANDARD", "MAJOR", "CRITICAL"):
        tier = "STANDARD"
    domain = re.sub(r"\s", "", domain).lower() if isinstance(domain, str) else ""
    if not re.fullmatch(r"[a-z0-9-]+", domain):
        domain = "dev"
    given = str(line).split()
    fields = (given + ["-", tier, domain, "-", "-"][len(given):])[:5]
    return " ".join([*fields, base64.b64encode(b"2026-08-12T00:00:00Z").decode()]) + "\n"


def base_state(phase, tier, domain=None):
    """A state at `phase` with EVERY gate of EVERY phase satisfied."""
    state = {
        "project_name": "gate-contract-test",
        "initiated_at": "2026-08-12T00:00:00Z",
        "last_updated": "2026-08-12T00:00:00Z",
        "current_phase": {"number": phase, "name": f"phase-{phase}",
                          "started_at": "2026-08-12T00:00:00Z"},
        "current_step": {"number": 1, "name": "step", "status": "in_progress"},
        "task_queue": [],
        "completed_tasks": [],
        "verification_status": {},
        "tier": tier,
    }
    if domain is not None:
        state["domain"] = domain
    for g in GATES:
        _set_path(state, g["state_path"], SATISFYING_BOTH[g["satisfied"]])
    state["review_budget"] = spec_review()
    return state


def spec_review(*rounds):
    """The block review-budget.py writes for these spec_alignment rounds; without one, for the critic's ALIGNED."""
    history = [{"round": n, "at": f"2026-08-12T00:00:0{n}Z", "reviewer": "conductor-kernel:critic", "blocking": 0, "ids": [], **r}
               for n, r in enumerate(rounds or ({"verdict": "ALIGNED"},), 1)]
    return {"gates": {"2:spec_alignment": {"phase": "2", "gate": "spec_alignment", "rounds_used": len(history), "status": "passed",
                                           "history": history}}}


def _apply_probe(state, dotted, value):
    """Apply one probe to `dotted`. The `absent` probe DELETES the key entirely."""
    if value is None:
        parts = dotted.split(".")
        node = state
        for p in parts[:-1]:
            node = node.get(p, {})
        node.pop(parts[-1], None)
    else:
        _set_path(state, dotted, value)


def make_path_farm(exclude):
    """A PATH directory holding symlinks to every tool the hook needs EXCEPT `exclude`.

    Used to prove the hook's behaviour when a required binary is missing, without
    touching the real PATH.
    """
    farm = mkdtemp(prefix="gcx-farm-")
    # head/stat/shasum/sha256sum are here because A2 made the hook need them:
    # _write_identity() digests (mtime_ns, size, sha256-of-first-4KiB). Leaving
    # them out would make this function's own docstring false.
    for name in ("bash", "sh", "python3", "git", "jq", "mkdir", "chmod", "rm", "mv",
                 "cat", "grep", "cut", "tr", "sed", "awk", "dirname", "basename",
                 "mktemp", "printf", "env", "uname", "date", "id",
                 "head", "stat", "shasum", "sha256sum"):
        if name == exclude:
            continue
        src = shutil.which(name)
        if src:
            try:
                os.symlink(src, os.path.join(farm, name))
            except FileExistsError:
                pass
    return farm


def run_hook(state, prev_phase, extra_files=None, workdir=None, keep=False, path=None):
    """Write state + phase cache into a temp project, run the hook, return (rc, stdout)."""
    tmp = workdir or mkdtemp(prefix="gcx-")
    sp = os.path.join(tmp, "conductor-state.json")
    with open(sp, "w") as f:
        json.dump(state, f, indent=2)
    cache = os.path.join(tmp, ".conductor-cache")
    if prev_phase is not None:
        os.makedirs(cache, exist_ok=True)
        with open(os.path.join(cache, "conductor_run_phase"), "w") as f:
            f.write(own_record(prev_phase, state))
    for rel, content in (extra_files or {}).items():
        dst = os.path.join(tmp, rel)
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        with open(dst, "w") as f:
            f.write(content)
    env = dict(os.environ)
    env.pop("SESSION_DIR", None)
    if path is not None:
        env["PATH"] = path
    proc = subprocess.run(
        ["bash", HOOK],
        input=json.dumps({"tool_input": {"file_path": sp}}),
        capture_output=True, text=True, env=env, cwd=tmp, check=False,
    )
    if not keep and not workdir:
        shutil.rmtree(tmp, ignore_errors=True)
    return proc.returncode, proc.stdout, tmp


def check(name, got_rc, got_out, expect):
    """expect: 'block' | 'allow' | 'advise' (allow + a systemMessage)."""
    if expect == "block":
        ok = got_rc == BLOCK_RC and '"decision":"block"' in got_out.replace(" ", "")
    elif expect == "advise":
        ok = got_rc == 0 and "systemMessage" in got_out
    else:
        ok = got_rc == 0 and '"decision"' not in got_out
    RESULTS.append((name, ok, got_rc, got_out.strip()[:200], expect))
    if VERBOSE or not ok:
        print(f"{'ok  ' if ok else 'FAIL'} {name}"
              + ("" if ok else f"\n      expect={expect} rc={got_rc} out={got_out.strip()[:220]}"))
    return ok


# --------------------------------------------------------------------------- #
# PARALLEL CASE RUNNER
#
# Only for cases that are INDEPENDENT: each one gets its own temp project (fresh
# state file, fresh .conductor-cache) and the hook touches nothing outside it, so
# there is no ordering-dependent shared state to race on. The order-DEPENDENT
# cases — specials(), which carries a phase cache forward across writes, drives
# git repositories and asserts what the record holds — are deliberately NOT run
# through here and stay serial.
#
# Two properties this runner must preserve, because a faster suite nobody can
# read or diff is worse than a slow one:
#
#   DETERMINISM. pool.map yields in SUBMISSION order, not completion order, and
#   the zip below pairs each result back with the case that produced it. The
#   RESULTS sequence — and therefore the printed output and the failure list — is
#   byte-identical to the serial run, every run.
#
#   LEGIBLE FAILURES. No worker thread prints. Workers only fetch (rc, stdout);
#   every judgement, every `FAIL <case-id>` line and every RESULTS append happens
#   on the main thread, in order, as the ordered results arrive. Nothing
#   interleaves and nothing is attributed to the wrong case id.
#
# Threads, not processes: 99.7% of the wall clock is spent WAITING on a
# subprocess with the GIL released, the work items carry live dicts that would
# otherwise have to be pickled, and a thread pool cannot orphan a worker holding
# a scratch directory the atexit cleanup knows nothing about.
# --------------------------------------------------------------------------- #
def _run_case(case):
    """Worker body: run one case's hook. Returns (rc, stdout). Never prints.

    A harness-level exception (fd exhaustion, spawn failure) is converted into a
    NAMED failing result rather than being allowed to abort the whole pool — an
    aborted run reports nothing about the other 3000 cases. rc=-1 matches no
    expectation, so the case fails loudly with the error text attached to its own
    case id.
    """
    name, state, prev_phase, _expect = case
    try:
        rc, out, _tmp = run_hook(state, prev_phase)
        return rc, out
    except Exception as exc:                                   # noqa: BLE001
        return -1, f"HARNESS ERROR in {name}: {type(exc).__name__}: {exc}"


def run_cases(cases):
    """Yield (name, expect, rc, out) for each case, IN THE ORDER GIVEN.

    `cases` is an iterable of (name, state, prev_phase, expect).
    """
    cases = list(cases)
    if JOBS <= 1:
        for case in cases:
            rc, out = _run_case(case)
            yield case[0], case[3], rc, out
        return
    with concurrent.futures.ThreadPoolExecutor(max_workers=JOBS) as pool:
        for case, (rc, out) in zip(cases, pool.map(_run_case, cases)):
            yield case[0], case[3], rc, out


# --------------------------------------------------------------------------- #
# 0. CONTRACT ASSERTIONS — the derivation itself is under test
#
# These run no hook. They assert that the DERIVED maps are strong enough to be
# worth running: a class whose complement cannot discriminate it must be a named
# suite FAILURE, never a skip and never a silent pass. Without this floor, the
# derivation degrades exactly the way the hand-written maps did — quietly.
# --------------------------------------------------------------------------- #
def _record(name, ok, detail, expect):
    RESULTS.append((name, ok, "-", str(detail)[:200], expect))
    if VERBOSE or not ok:
        print(f"{'ok  ' if ok else 'FAIL'} {name}" + ("" if ok else f"\n      {detail}"))
    return ok


def contract_assertions():
    # --- Step 3: the coverage floor -----------------------------------------
    for cls in sorted(_SV):
        for mode in ("blocking", "advisory"):
            probes = UNSATISFIED[cls][mode]
            labels = [lbl for lbl, _ in probes]
            values = [val for _, val in probes]

            _record(f"C/floor/{cls}/{mode}/at-least-8-probes", len(probes) >= 8,
                    f"only {len(probes)} unsatisfied probes for {cls}/{mode}; the "
                    f"probe universe cannot discriminate this class", "floor")

            _record(f"C/floor/{cls}/{mode}/carries-absent-probe",
                    ("absent", None) in probes,
                    f"no ('absent', None) probe for {cls}/{mode}; a gate that is "
                    f"simply missing would go unexercised", "floor")

            _record(f"C/floor/{cls}/{mode}/carries-empty-string-probe",
                    ("empty_string", "") in probes,
                    f"no ('empty_string', '') probe for {cls}/{mode}", "floor")

            own_traps = sorted(t for t in CASE_TRAPS[cls] if t in values)
            _record(f"C/floor/{cls}/{mode}/carries-own-wrong-case-variant",
                    bool(own_traps),
                    f"no generated wrong-case variant of {cls}'s own declared "
                    f"satisfying values {sorted(set(_SV[cls]['blocking']) | set(_SV[cls]['advisory']))} "
                    f"survives into the {mode} complement (generated traps: "
                    f"{sorted(CASE_TRAPS[cls])}); a casing bug in this class would "
                    f"not be caught", "floor")

            types = {type(v).__name__ for v in values if v is not None and not isinstance(v, str)}
            _record(f"C/floor/{cls}/{mode}/at-least-3-nonstring-types",
                    len(types) >= 3,
                    f"only {sorted(types)} non-string types probed for {cls}/{mode}; "
                    f"fail-closed behaviour on non-string gate values is unproven",
                    "floor")

            # The labels a run reports must be unique, or a dropped probe hides
            # behind a duplicate name in the summary.
            _record(f"C/floor/{cls}/{mode}/probe-labels-unique",
                    len(labels) == len(set(labels)),
                    f"duplicate probe labels in {cls}/{mode}: "
                    f"{sorted({l for l in labels if labels.count(l) > 1})}", "floor")

    # --- Step 4: the explicit cross-class probes, asserted BY IDENTITY -------
    # Named in CISO condition 4. Asserted against PROBE_UNIVERSE unconditionally,
    # because PROBE_UNIVERSE is where a future edit would drop them; and against
    # the per-class complement for whichever of these classes the manifest
    # declares. The class-level assertion ACTIVATES on its own when the class is
    # added — it is not a skip, and the case name states which branch ran.
    CROSS_CLASS = {
        "verdict_RED_TRACED": [("GREEN", "GREEN"), ("pass", "pass")],
        "verdict_GREEN": [("RED_TRACED", "RED_TRACED")],
    }
    for cls, required in sorted(CROSS_CLASS.items()):
        for probe in required:
            in_universe = probe in PROBE_UNIVERSE
            if cls in _SV:
                for mode in ("blocking", "advisory"):
                    _record(f"C/cross-class/{cls}/{mode}/must-probe-{probe[0]}",
                            probe in UNSATISFIED[cls][mode],
                            f"{probe} is absent from UNSATISFIED['{cls}']['{mode}']: "
                            f"in_universe={in_universe}. A verdict class that is not "
                            f"probed with a neighbouring class's satisfying value has "
                            f"no cross-class coverage.", "cross-class")
            else:
                _record(f"C/cross-class/{cls}/class-not-yet-declared/"
                        f"universe-must-carry-{probe[0]}",
                        in_universe,
                        f"{probe} is absent from PROBE_UNIVERSE. The manifest does not "
                        f"declare '{cls}' yet, so the universe entry is the only thing "
                        f"holding this probe open for the class that will.",
                        "cross-class")

    # --- NC-16: the declared vocabulary must be non-empty and string-typed ---
    # The live-hook half of NC-16 is in derived_matrix() (every declared satisfying
    # value drives a real transition). This half asserts the declaration itself is
    # usable: an empty or non-string mode set would make that loop vacuous.
    for cls in sorted(_SV):
        for mode in ("blocking", "advisory"):
            vals = _SV[cls][mode]
            _record(f"C/vocab/{cls}/{mode}/declares-at-least-one-value",
                    len(vals) >= 1,
                    f"satisfied_values['{cls}']['{mode}'] is empty; the NC-16 "
                    f"live-hook vocabulary loop would assert nothing for it", "vocab")
            _record(f"C/vocab/{cls}/{mode}/all-values-are-strings",
                    all(isinstance(v, str) for v in vals),
                    f"satisfied_values['{cls}']['{mode}'] = {vals} contains a "
                    f"non-string; the hook compares gate status as a string", "vocab")

    # Every gate resolves to a declared class, and its both-modes representative
    # is the value base_state() plants. Recorded so a run states the coupling.
    for g in GATES:
        _record(f"C/vocab/gate-{g['id']}/satisfied-class-is-declared",
                g["satisfied"] in _SV and g["satisfied"] in SATISFYING_BOTH,
                f"gate {g['id']} declares satisfied='{g['satisfied']}', which "
                f"satisfied_values does not declare", "vocab")


# --------------------------------------------------------------------------- #
# 1. DERIVED MATRIX
# --------------------------------------------------------------------------- #
def _derived_cases():
    """Yield every derived-matrix case as (name, state, prev_phase, expect).

    Generation is separated from execution ONLY so the cases can be dispatched
    concurrently; the loop nest, the case names and the emission order are the
    same ones the serial suite used, so the reported sequence is unchanged.
    Nothing here is conditional on the worker count.
    """
    for g in GATES:
        phase = g["phase_exit"]
        # dev-only gates are exercised with the domain ABSENT (fail-closed default)
        domain = None
        for tier in BLOCKING_TIERS:
            # control: everything satisfied -> allow
            st = base_state(phase, tier, domain)
            yield (f"D/control/no-transition/{g['id']}/{tier}",
                   st, phase, "allow")               # no transition

            # Control: a REAL transition into `phase`, every gate satisfied.
            # The source must be a phase that actually has a row in the table,
            # otherwise the control asserts nothing (it used to use 0 for
            # phase-1 gates, and phase 0 has no gates at all).
            st = base_state(phase, tier, domain)
            prev = phase - 1 if phase > 1 else 1
            if prev == phase:                       # phase 1: come in from a jump
                st = base_state(phase + 1, tier, domain)
                prev = phase
            yield (f"D/control/all-satisfied/{g['id']}/{tier}", st, prev, "allow")

            # NC-16: every value the manifest DECLARES satisfying under the
            # blocking mode must actually satisfy the live hook. Changing a
            # satisfied_values string without changing _gate_satisfied() fails
            # here; the manifest's vocabulary stops being decorative.
            for val in _SV[g["satisfied"]]["blocking"]:
                st = base_state(phase + 1, tier, domain)   # moving OFF `phase`
                _set_path(st, g["state_path"], val)
                yield (f"V/{g['id']}@{phase}/{tier}/blocking-satisfying/{val}",
                       st, phase, "allow")

            for label, bad in UNSATISFIED[g["satisfied"]]["blocking"]:
                st = base_state(phase + 1, tier, domain)   # moving OFF `phase`
                _apply_probe(st, g["state_path"], bad)
                yield (f"D/{g['id']}@{phase}/{tier}/{label}", st, phase, "block")

        # advisory tiers never block — but the advisory VOCABULARY differs from the
        # blocking one (CISO C1: 'skipped' satisfies here and only here), so the
        # advisory mode gets the same two halves against its own declared set.
        for tier in ADVISORY_TIERS:
            for val in _SV[g["satisfied"]]["advisory"]:
                st = base_state(phase + 1, tier, domain)
                _set_path(st, g["state_path"], val)
                yield (f"V/{g['id']}@{phase}/{tier}/advisory-satisfying/{val}",
                       st, phase, "allow")

            for label, bad in UNSATISFIED[g["satisfied"]]["advisory"]:
                st = base_state(phase + 1, tier, domain)
                _apply_probe(st, g["state_path"], bad)
                yield (f"D/{g['id']}@{phase}/{tier}/advisory/{label}",
                       st, phase, "advise")

    # --- A6 (CISO C8): the shed, DERIVED from applicability x non-dev domains ---
    # Everything above runs with the domain ABSENT -- the fail-closed default --
    # so the shed itself was only ever asserted by the hand-written S3 specials,
    # which hardcode hardening/adversarial_review at the 3->4 exit. That made the
    # v1 claim "this matrix proves CLUE is unaffected" false: the matrix never set
    # a non-dev domain. Deriving both halves from `applicability` means a gate
    # whose applicability changes, a dev-only gate added at some other phase, or a
    # domain added to known_non_dev_domains is covered without editing this file.
    # `g["applicability"]` is indexed, not .get() -- a gate that omits the key must
    # fail the suite loudly rather than silently drop out of the shed coverage.
    _DEV_SHED = [g for g in GATES if g["applicability"] == "dev_or_absent"]
    _ALWAYS = [g for g in GATES if g["applicability"] == "always"]

    for dom in MANIFEST["known_non_dev_domains"]:
        for tier in BLOCKING_TIERS:
            # Half 1 -- a dev-only gate is SHED on a known non-dev domain: the
            # gate is unsatisfied by every probe its class does not declare
            # satisfying, and the transition is still allowed.
            for g in _DEV_SHED:
                phase = g["phase_exit"]
                for label, bad in UNSATISFIED[g["satisfied"]]["blocking"]:
                    st = base_state(phase + 1, tier, dom)
                    _apply_probe(st, g["state_path"], bad)
                    yield (f"D/shed/{dom}/{g['id']}@{phase}/{tier}/{label}",
                           st, phase, "allow")

            # Half 2 -- EVERY always-applicable gate, at EVERY phase exit, on that
            # same domain, still BLOCKS.
            #
            # D38: this used to range only over always-gates sharing a phase exit
            # with a dev-only gate -- which is phase 3, and only phase 3. That left
            # 11 of the 13 always-gates with NO non-dev-domain coverage at all, and
            # the gap was not theoretical: mutating the hook's shed arm to
            # `hardening|adversarial_review|post_pentest` -- making a SECURITY gate
            # sheddable by declaring "domain": "soc" -- left this suite at
            # 4500 passed / 0 failed / ALL PASS while the hook flipped from
            # exit=1 BLOCK to exit=0 ALLOW on the same input.
            #
            # The scoping error came from reading the shed as a property of a
            # PHASE. It is a property of the DOMAIN: `_gate_applicable` consults
            # `_effective_domain` and nothing else, so every always-gate at every
            # phase must be proved un-sheddable, not just the ones that happen to
            # sit beside a dev-only gate.
            for g in _ALWAYS:
                phase = g["phase_exit"]
                for label, bad in UNSATISFIED[g["satisfied"]]["blocking"]:
                    st = base_state(phase + 1, tier, dom)
                    _apply_probe(st, g["state_path"], bad)
                    yield (f"D/shed-not-blanket/{dom}/{g['id']}@{phase}/{tier}/{label}",
                           st, phase, "block")


def derived_matrix():
    for name, expect, rc, out in run_cases(_derived_cases()):
        check(name, rc, out, expect)


# --------------------------------------------------------------------------- #
# 2. SPECIALS
# --------------------------------------------------------------------------- #
def specials():
    # --- S1 live-regression fixture: the exact REQ-E-01 bypass ---------------
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_pentest"] = "skipped"
    rc, out, _ = run_hook(st, 4)
    check("S1a/live-regression/post_pentest-skipped-no-transition", rc, out, "allow")
    st = base_state(5, "MAJOR")
    st["verification_status"]["post_pentest"] = "skipped"
    rc, out, _ = run_hook(st, 4)
    check("S1b/live-regression/post_pentest-skipped-at-4-exit-BLOCKS", rc, out, "block")

    # CISO C1: "skipped" must block on EVERY verification_status gate id
    for g in [x for x in GATES if x["kind"] == "verification_status"]:
        p = g["phase_exit"]
        st = base_state(p + 1, "MAJOR")
        st["verification_status"][g["id"]] = "skipped"
        rc, out, _ = run_hook(st, p)
        check(f"S1c/C1-skipped-blocks/{g['id']}", rc, out, "block")

    # --- S1d ALIGNED needs the critic's recorded review ----------------------
    phase_1 = {"1:spec_alignment": {**spec_review({"verdict": "ALIGNED", "at": "2026-08-13T00:00:00Z"})["gates"]["2:spec_alignment"], "phase": "1"}}
    for label, review, says in (
            ("no-budget", None, "without a recorded review"), ("no-gate", {"gates": {}}, "without a recorded review"),
            ("no-history", {"gates": {"2:spec_alignment": {"gate": "spec_alignment"}}}, "without a recorded review"),
            ("other-gate", {"gates": {"2:post_architect": {**spec_review()["gates"]["2:spec_alignment"], "gate": "post_architect"}}},
             "without a recorded review"),
            ("malformed", {"gates": [3, {"gate": "spec_alignment", "history": "x"}]}, "without a recorded review"),
            ("architect", spec_review({"verdict": "ALIGNED", "reviewer": "conductor-dev:architect"}), "without a review by the critic"),
            ("no-reviewer", spec_review({"verdict": "ALIGNED", "reviewer": None}), "without a review by the critic"),
            ("last-DRIFT", spec_review({"verdict": "ALIGNED"}, {"verdict": "DRIFT"}), "against the last recorded review"),
            ("last-DRIFT-with-an-earlier-time", spec_review({"verdict": "ALIGNED"}, {"verdict": "DRIFT", "at": "2026-08-11T00:00:00Z"}),
             "against the last recorded review"),
            ("AMBIGUOUS-not-reviewed-again", spec_review({"verdict": "AMBIGUOUS"}), "against the last recorded review"),
            ("null-verdict", spec_review({"verdict": None}), "against the last recorded review"),
            ("older-kernel-no-verdict", spec_review({}), "against the last recorded review"),
            ("only-a-phase-1-round", {"gates": phase_1}, "without a recorded review"),
            ("DRIFT-then-a-phase-1-ALIGNED", {"gates": {**spec_review({"verdict": "DRIFT"})["gates"], **phase_1}}, "against the last recorded review"),
            ("DRIFT-then-ALIGNED", spec_review({"verdict": "DRIFT"}, {"verdict": "ALIGNED"}), None),
            ("DRIFT-then-ALIGNED-with-an-earlier-time", spec_review({"verdict": "DRIFT"}, {"verdict": "ALIGNED", "at": "2026-08-11T00:00:00Z"}), None),
            ("AMBIGUOUS-then-ALIGNED", spec_review({"verdict": "AMBIGUOUS"}, {"verdict": "ALIGNED"}), None),
            ("bare-reviewer-name", spec_review({"verdict": "ALIGNED", "reviewer": "critic"}), None)):
        st = base_state(3, "MAJOR")
        st["review_budget"] = review
        rc, out, _ = run_hook(st, 2)
        check(f"S1d/recorded-review/{label}", rc, out, "block" if says else "allow")
        if says:
            _record(f"S1d/recorded-review/{label}-says-what-to-do", f"ALIGNED {says}" in out and "review-budget.py round" in out and "0.7.2 or later" in out
                    and "conductor-kernel:critic" in out, out[:300], "reason")
    st = base_state(3, "MINOR")
    del st["review_budget"]
    rc, out, _ = run_hook(st, 2)
    check("S1d/recorded-review/MINOR-only-warns", rc, out, "advise")
    st = base_state(4, "MAJOR")  # a run that an older version took past Phase 2 is not asked again
    del st["review_budget"]
    rc, out, _ = run_hook(st, 3)
    check("S1d/recorded-review/past-phase-2-goes-on", rc, out, "allow")

    # --- S2 tier handling ----------------------------------------------------
    for label, tier in [("garbage", "BANANA"), ("lowercase", "major"),
                        ("absent", "__ABSENT__"), ("nonstring", 3),
                        ("object", {"t": "MAJOR"}), ("empty", "")]:
        st = base_state(3, tier if tier != "__ABSENT__" else "MAJOR")
        if tier == "__ABSENT__":
            st.pop("tier")
        else:
            st["tier"] = tier
        st["verification_status"]["post_qa"] = "fail"
        rc, out, _ = run_hook(st, 2)
        check(f"S2/tier-{label}-fails-closed-to-blocking", rc, out, "block")

    # R6: CRITICAL is blocking BY NAME (reason string must say CRITICAL)
    st = base_state(3, "CRITICAL")
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, 2)
    ok = check("S2/tier-CRITICAL-blocks", rc, out, "block")
    RESULTS.append(("S2/tier-CRITICAL-named-in-reason", "CRITICAL" in out, rc, out[:200], "reason"))
    if not ("CRITICAL" in out):
        print(f"FAIL S2/tier-CRITICAL-named-in-reason: {out[:200]}")

    # --- S3 domain guard (CISO C2) ------------------------------------------
    # Fail-closed: absent / empty / null / unknown / DEV casing all ENFORCE hardening.
    for label, dom in [("absent", "__ABSENT__"), ("dev", "dev"), ("DEV", "DEV"),
                       ("Dev-padded", "  Dev  "), ("empty", ""), ("null", None),
                       ("unknown-fin", "fin")]:
        st = base_state(4, "MAJOR")
        if dom == "__ABSENT__":
            st.pop("domain", None)
        else:
            st["domain"] = dom
        st["hardening"]["status"] = "in_progress"
        rc, out, _ = run_hook(st, 3)
        check(f"S3/domain-{label}-ENFORCES-hardening", rc, out, "block")

    # Shed only on an explicitly known non-dev domain.
    for dom in MANIFEST["known_non_dev_domains"] + ["SOC", " soc "]:
        st = base_state(4, "MAJOR")
        st["domain"] = dom
        st["hardening"]["status"] = "in_progress"
        st["adversarialReview"]["status"] = "failed"
        rc, out, _ = run_hook(st, 3)
        check(f"S3/domain-{dom.strip() or 'empty'}-SHEDS-dev-only-gates", rc, out, "allow")

    # ...but a non-dev domain still enforces the always-applicable gates.
    st = base_state(4, "MAJOR")
    st["domain"] = "soc"
    st["verification_status"]["post_implementation"] = "fail"
    rc, out, _ = run_hook(st, 3)
    check("S3/domain-soc-still-enforces-post_implementation", rc, out, "block")

    # CISO test: domain absent at phase-3 exit with hardening UNSET must block.
    st = base_state(4, "MAJOR")
    st.pop("domain", None)
    st.pop("hardening", None)
    rc, out, _ = run_hook(st, 3)
    check("S3/CISO-domain-absent-hardening-unset-at-phase3-exit-BLOCKS", rc, out, "block")

    # --- S4 adversarial_review legacy alias ---------------------------------
    st = base_state(4, "MAJOR")
    st.pop("adversarialReview")
    st["adversarial_review"] = {"status": "completed"}
    rc, out, _ = run_hook(st, 3)
    check("S4/adversarial_review-legacy-alias-satisfies", rc, out, "allow")
    st = base_state(4, "MAJOR")
    st.pop("adversarialReview")
    st["adversarial_review"] = {"status": "failed"}
    rc, out, _ = run_hook(st, 3)
    check("S4/adversarial_review-legacy-alias-failed-blocks", rc, out, "block")
    # camelCase wins over snake_case when both present
    st = base_state(4, "MAJOR")
    st["adversarialReview"]["status"] = "failed"
    st["adversarial_review"] = {"status": "completed"}
    rc, out, _ = run_hook(st, 3)
    check("S4/camelCase-precedence-over-legacy", rc, out, "block")

    # --- S5 N3 current_phase shapes (CISO C3) -------------------------------
    st = base_state(3, "MAJOR")
    st["current_phase"] = 3                       # bare int
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, 2)
    check("S5/current_phase-bare-int-IS-enforced", rc, out, "block")

    st = base_state(3, "MAJOR")
    st["current_phase"] = "phase_3_implementation"  # bare string
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, 2)
    check("S5/current_phase-bare-STRING-is-KNOWN-UNENFORCED", rc, out, "allow")

    st = base_state(3, "MAJOR")
    st["current_phase"] = "2.5"                     # numeric-looking bare string
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, 2)
    check("S5/current_phase-numeric-STRING-is-KNOWN-UNENFORCED", rc, out, "allow")

    st = base_state(3, "MAJOR")
    st["current_phase"] = {"name": "no number"}     # object without .number
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, 2)
    check("S5/current_phase-object-without-number-unenforced", rc, out, "allow")

    st = base_state(3, "MAJOR")
    st["current_phase"] = {"number": "3", "name": "x", "started_at": "2026-08-12T00:00:00Z"}
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, 2)
    check("S5/current_phase-number-as-numeric-string-IS-enforced", rc, out, "block")

    # --- S6 fractional phases (R6) ------------------------------------------
    # A fractional phase has no row, so its parent's exit gates can only fire on the
    # write that LEAVES the parent phase. 3 -> 3.5 enforces nothing for phase 3, so
    # 3.5 -> 4 must: before this was fixed, N -> N.5 -> N+1 passed every phase-N
    # exit gate unevaluated.
    for frac in ["0.5", "2.5", "3.5"]:
        st = base_state(4, "MAJOR")
        st["verification_status"]["post_implementation"] = "fail"
        st["verification_status"]["post_qa"] = "fail"
        rc, out, _ = run_hook(st, frac)
        check(f"S6/transition-FROM-fractional-{frac}-across-an-integer-boundary-enforces-the-parent-exit",
              rc, out, "block")
    # ... and is allowed once every gate of every phase it leaves has passed
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, "3.5")
    check("S6/transition-FROM-fractional-3.5-allowed-when-phase-3-gates-pass", rc, out, "allow")
    # only the phases actually left: 3.5 -> 4 does not re-judge phase 2
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_qa"] = "fail"                # a PHASE 2 gate
    rc, out, _ = run_hook(st, "3.5")
    check("S6/transition-FROM-fractional-3.5-does-not-enforce-phase-2", rc, out, "allow")
    # a move between sub-steps of ONE phase leaves nothing behind
    st = base_state(5, "MAJOR")
    st["current_phase"]["number"] = "5.7"
    st["verification_status"]["post_documentation"] = "fail"     # a PHASE 5 gate
    rc, out, _ = run_hook(st, "5.5")
    check("S6/transition-between-sub-steps-of-one-phase-enforces-nothing", rc, out, "allow")
    # the phase-5 exit is enforced when it happens through a sub-step
    st = base_state(6, "MAJOR")
    st["verification_status"]["post_supply_chain"] = "fail"      # a PHASE 5 gate
    rc, out, _ = run_hook(st, "5.7")
    check("S6/transition-5.7-to-6-enforces-the-phase-5-exit", rc, out, "block")
    # 5.5 -> 4 is a rollback, which never blocks (H5)
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_implementation"] = "fail"
    rc, out, _ = run_hook(st, "5.5")
    check("S6/transition-FROM-fractional-5.5-backward-is-a-rollback", rc, out, "allow")
    # transition INTO a fractional phase still enforces the integer source phase
    st = base_state(4, "MAJOR")
    st["current_phase"]["number"] = "3.5"
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, 2)
    check("S6/transition-INTO-fractional-still-enforces-source-phase", rc, out, "block")

    # --- S7 no phase on record: judged from phase 1 ---------------------------
    st = base_state(4, "MAJOR")
    rc, out, tmp = run_hook(st, None, keep=True, workdir=mkdtemp(prefix="gcx-clone-"))
    check("S7/no-record-with-every-gate-passes", rc, out, "allow")
    cachef = os.path.join(tmp, ".conductor-cache", "conductor_run_phase")
    seeded = os.path.isfile(cachef) and Path(cachef).read_text().split()[0] == "4"
    RESULTS.append(("S7/no-record-seeds-the-record", seeded, rc, "", "seeded"))
    if not seeded:
        print("FAIL S7/no-record-seeds-the-record")
    st["current_phase"]["number"] = 5
    st["verification_status"]["pre_release"] = "fail"
    rc, out, _ = run_hook(st, None, workdir=tmp)
    check("S7/no-record-next-transition-is-enforced", rc, out, "block")
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_ciso"] = "fail"
    del st["verification_status"]["post_qa"]
    st["verification_status"]["post_implementation"] = "pending"
    tmp = mkdtemp(prefix="gcx-clone-")
    for n in (1, 2, 3):  # and again after the record is deleted
        rc, out, _ = run_hook(st, None, workdir=tmp)
        check(f"S7/no-record-with-missing-gates-is-blocked-{n}", rc, out, "block")
        ok = all(g in out for g in ("gate post_ciso is fail", "gate post_qa is null", "gate post_implementation is pending", "from phase 1 on"))
        RESULTS.append((f"S7/the-block-names-every-missing-gate-{n}", ok, rc, out[:300], "block"))
        if not ok:
            print(f"FAIL S7/the-block-names-every-missing-gate-{n} out={out[:500]}")
        Path(tmp, ".conductor-cache", "conductor_run_phase").unlink(missing_ok=True)

    # --- S8 block persistence ------------------------------------------------
    work = mkdtemp(prefix="gcx-persist-")
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_implementation"] = "fail"
    rc1, out1, _ = run_hook(st, 3, workdir=work)
    check("S8/first-write-blocks", rc1, out1, "block")
    cachef = os.path.join(work, ".conductor-cache", "conductor_run_phase")
    held = Path(cachef).read_text() == own_record(3, st)
    RESULTS.append(("S8/cache-NOT-advanced-on-block", held, rc1, "", "held-at-3"))
    if not held:
        print(f"FAIL S8/cache-NOT-advanced-on-block: cache={Path(cachef).read_text()!r}")
    rc2, out2, _ = run_hook(st, None, workdir=work)   # rewrite, cache still 3
    check("S8/second-write-blocks-again", rc2, out2, "block")
    # and once the gate is satisfied the same write is allowed
    st["verification_status"]["post_implementation"] = "pass"
    rc3, out3, _ = run_hook(st, None, workdir=work)
    check("S8/write-allowed-once-gate-satisfied", rc3, out3, "allow")

    # --- S9 git ratchet ------------------------------------------------------
    gwork = mkdtemp(prefix="gcx-git-")
    subprocess.run(["git", "init", "-q", gwork], check=True)
    subprocess.run(["git", "-C", gwork, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", gwork, "config", "user.name", "t"], check=True)
    Path(gwork, "README").write_text("x\n")
    subprocess.run(["git", "-C", gwork, "add", "-A"], check=True)
    subprocess.run(["git", "-C", gwork, "commit", "-qm", "init"], check=True)
    st = base_state(4, "MAJOR")
    # M1: the state file and the cache dir are excluded from the ratchet, so the
    # dirt has to be real work — an uncommitted source file.
    Path(gwork, "README").write_text("uncommitted edit\n")
    rc, out, _ = run_hook(st, 3, workdir=gwork)
    check("S9/git-ratchet-blocks-on-uncommitted-changes", rc, out, "block")
    Path(gwork, "README").write_text("x\n")
    subprocess.run(["git", "-C", gwork, "add", "-A"], check=True)
    subprocess.run(["git", "-C", gwork, "commit", "-qm", "state"], check=True)
    # clean tree, but the state write dirties it again -> still blocks; use .gitignore
    Path(gwork, ".gitignore").write_text("conductor-state.json\n.conductor-cache/\n")
    subprocess.run(["git", "-C", gwork, "rm", "-q", "--cached", "conductor-state.json"], check=True)
    subprocess.run(["git", "-C", gwork, "add", "-A"], check=True)
    subprocess.run(["git", "-C", gwork, "commit", "-qm", "ignore"], check=True)
    with open(os.path.join(gwork, ".conductor-cache", "conductor_run_phase"), "w") as f:
        f.write(own_record("3"))
    rc, out, _ = run_hook(st, None, workdir=gwork)
    check("S9/git-ratchet-allows-on-clean-tree", rc, out, "allow")

    # --- M1 the ratchet must not block on the write that triggered it --------
    # A repo that TRACKS conductor-state.json: the hook's own trigger dirties it,
    # and the cache dir is workflow scratch. Neither is uncommitted work.
    mwork = mkdtemp(prefix="gcx-m1-")
    subprocess.run(["git", "init", "-q", mwork], check=True)
    subprocess.run(["git", "-C", mwork, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", mwork, "config", "user.name", "t"], check=True)
    Path(mwork, "README").write_text("x\n")
    Path(mwork, "conductor-state.json").write_text("{}\n")
    subprocess.run(["git", "-C", mwork, "add", "-A"], check=True)
    subprocess.run(["git", "-C", mwork, "commit", "-qm", "init"], check=True)
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, 3, workdir=mwork)   # only the tracked state file is dirty
    check("M1/ratchet-ignores-the-state-file-it-was-triggered-by", rc, out, "allow")
    # any OTHER dirty file still ratchets
    Path(mwork, "README").write_text("dirty\n")
    with open(os.path.join(mwork, ".conductor-cache", "conductor_run_phase"), "w") as f:
        f.write(own_record("3"))
    rc, out, _ = run_hook(st, None, workdir=mwork)
    check("M1/ratchet-still-blocks-on-any-other-dirty-file", rc, out, "block")

    # --- M1b the change tracker's own audit log is not uncommitted work ------
    # conductor-dev's change-tracker.sh appends to <root>/.conductor/change-log.jsonl
    # on every Write/Edit in the SAME PostToolUse round as this hook. In a repo
    # that tracks the log, every phase transition was unsatisfiable (a downstream project,
    # 2026-10-16). Only that exact file is excluded; .conductor/ is not a hole.
    cwork = mkdtemp(prefix="gcx-m1b-")
    subprocess.run(["git", "init", "-q", cwork], check=True)
    subprocess.run(["git", "-C", cwork, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", cwork, "config", "user.name", "t"], check=True)
    os.makedirs(os.path.join(cwork, ".conductor"), exist_ok=True)
    Path(cwork, "README").write_text("x\n")
    Path(cwork, "conductor-state.json").write_text("{}\n")
    Path(cwork, ".conductor", "change-log.jsonl").write_text('{"seq":1}\n')
    Path(cwork, ".conductor", "other.json").write_text("{}\n")
    subprocess.run(["git", "-C", cwork, "add", "-A"], check=True)
    subprocess.run(["git", "-C", cwork, "commit", "-qm", "init"], check=True)
    st = base_state(4, "MAJOR")
    with open(os.path.join(cwork, ".conductor", "change-log.jsonl"), "a") as f:
        f.write('{"seq":2}\n')
    rc, out, _ = run_hook(st, 3, workdir=cwork)   # state file + tracked change log dirty
    check("M1b/ratchet-ignores-the-change-tracker-log", rc, out, "allow")
    # any other file under .conductor/ still ratchets
    Path(cwork, ".conductor", "other.json").write_text('{"dirty":true}\n')
    with open(os.path.join(cwork, ".conductor-cache", "conductor_run_phase"), "w") as f:
        f.write(own_record("3"))
    rc, out, _ = run_hook(st, None, workdir=cwork)
    check("M1b/ratchet-still-blocks-on-other-conductor-dir-files", rc, out, "block")

    # --- S10 cache / symlink -------------------------------------------------
    swork = mkdtemp(prefix="gcx-symlink-")
    os.makedirs(os.path.join(swork, ".conductor-cache"), exist_ok=True)
    victim = os.path.join(swork, "VICTIM")
    Path(victim).write_text("do-not-clobber\n")
    link = os.path.join(swork, ".conductor-cache", "conductor_run_phase")
    os.symlink(victim, link)
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, None, workdir=swork)
    intact = Path(victim).read_text() == "do-not-clobber\n"
    RESULTS.append(("S10/symlinked-cache-not-followed", intact and not os.path.islink(link),
                    rc, "", "symlink-removed"))
    if not (intact and not os.path.islink(link)):
        print(f"FAIL S10/symlinked-cache-not-followed victim={Path(victim).read_text()!r} "
              f"islink={os.path.islink(link)}")
    # garbage in the cache file normalises to "" -> treated as no previous phase
    gwork2 = mkdtemp(prefix="gcx-garbage-")
    os.makedirs(os.path.join(gwork2, ".conductor-cache"))
    with open(os.path.join(gwork2, ".conductor-cache", "conductor_run_phase"), "w") as f:
        f.write("3; rm -rf /\n")
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_implementation"] = "fail"
    rc, out, _ = run_hook(st, None, workdir=gwork2)
    # an unreadable record is no record: judged from phase 1
    check("S10/garbage-cache-value-is-judged-from-phase-1", rc, out, "block")
    ok = "from phase 1 on" in out and "post_implementation" in out
    RESULTS.append(("M2/corrupt-cache-names-the-reason", ok, rc, out[:220], "block"))
    if not ok:
        print(f"FAIL M2/corrupt-cache-names-the-reason out={out[:300]}")

    # --- L: a new project starts without a word -------------------------------
    for number in (0, 1):
        st = base_state(number, "MAJOR")
        st["verification_status"] = {}
        rc, out, _ = run_hook(st, None, workdir=mkdtemp(prefix="gcx-init-"))
        ok = rc == 0 and "phase 1 on" not in out and "decision" not in out
        RESULTS.append((f"L/a-new-project-starts-in-phase-{number}", ok, rc, out[:220], "allow"))
        if not ok:
            print(f"FAIL L/a-new-project-starts-in-phase-{number} out={out[:300]}")

    # --- S11 hook ignores non-state files -----------------------------------
    proc = subprocess.run(["bash", HOOK],
                          input='{"tool_input":{"file_path":"/tmp/other.json"}}',
                          capture_output=True, text=True, check=False)
    check("S11/ignores-non-conductor-files", proc.returncode, proc.stdout, "allow")

    # --- H2 same-write tier / domain downgrade -------------------------------
    # Cache carries the baseline the previous write was judged under.
    st = base_state(4, "MINOR")                       # every gate satisfied
    rc, out, _ = run_hook(st, "3 MAJOR dev")
    ok = rc == BLOCK_RC and "downgrad" in out
    RESULTS.append(("H2/tier-downgrade-WITH-transition-BLOCKS", ok, rc, out[:220], "block"))
    if not ok:
        print(f"FAIL H2/tier-downgrade-WITH-transition-BLOCKS rc={rc} out={out[:300]}")
    st = base_state(4, "TRIVIAL")
    rc, out, _ = run_hook(st, "3 STANDARD dev")
    check("H2/tier-downgrade-STANDARD-to-TRIVIAL-with-transition-BLOCKS", rc, out, "block")
    # ...without movement it is legitimate reclassification: allowed, but recorded
    st = base_state(4, "MINOR")
    rc, out, _ = run_hook(st, "4 MAJOR dev")
    ok = rc == 0 and "RECLASSIFIED" in out
    RESULTS.append(("H2/tier-downgrade-WITHOUT-transition-notes-and-allows", ok, rc, out[:220], "advise"))
    if not ok:
        print(f"FAIL H2/tier-downgrade-WITHOUT-transition-notes-and-allows rc={rc} out={out[:300]}")
    # upgrading while transitioning is fine
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, "3 MINOR dev")
    check("H2/tier-upgrade-with-transition-allows", rc, out, "allow")
    # same tier, transition, gates satisfied -> allowed
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, "3 MAJOR dev")
    check("H2/same-tier-transition-allows", rc, out, "allow")
    # domain: dev -> soc in the transitioning write sheds the dev gates
    st = base_state(4, "MAJOR")
    st["domain"] = "soc"
    rc, out, _ = run_hook(st, "3 MAJOR dev")
    ok = rc == BLOCK_RC and "soc" in out
    RESULTS.append(("H2/domain-dev-to-soc-WITH-transition-BLOCKS", ok, rc, out[:220], "block"))
    if not ok:
        print(f"FAIL H2/domain-dev-to-soc-WITH-transition-BLOCKS rc={rc} out={out[:300]}")
    st = base_state(4, "MAJOR")
    st["domain"] = "soc"
    rc, out, _ = run_hook(st, "4 MAJOR dev")
    check("H2/domain-change-WITHOUT-transition-notes-and-allows", rc, out, "advise")
    # a legacy one-field cache carries no baseline -> no downgrade assertion
    st = base_state(4, "MINOR")
    rc, out, _ = run_hook(st, "3")
    check("H2/legacy-one-field-cache-makes-no-downgrade-claim", rc, out, "allow")

    # --- H3 atomic cache write ------------------------------------------------
    awork = mkdtemp(prefix="gcx-atomic-")
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, "3 MAJOR dev", workdir=awork)
    cdir = os.path.join(awork, ".conductor-cache")
    cfile = os.path.join(cdir, "conductor_run_phase")
    line = Path(cfile).read_text().split()
    leftovers = [f for f in os.listdir(cdir) if f.startswith(".phase.")]
    # A2 Step 5: the line is SIX fields — <phase> <tier> <domain> <prev_phase>
    # <write_id> <run>. Field 4 is the phase this write transitioned FROM (here "3", the
    # phase the fixture's cache was seeded at) or the literal "-" when there was
    # none. Field 5 is the write identity digest, field 6 the run. Asserting the
    # length is what makes them a contract rather than an accident.
    ok = (len(line) == 6 and line[5] == own_record(0).split()[5]
          and line[:3] == ["4", "MAJOR", "dev"]
          and line[3] == "3"
          and re.match(r"^[0-9a-f]{16,}$", line[4]) is not None
          and not leftovers and not os.path.islink(cfile))
    RESULTS.append(("H3/cache-line-is-phase-tier-domain-prevphase-writeid-run-and-no-temp-left-behind",
                    ok, rc, f"line={line} leftovers={leftovers}", "atomic"))
    if not ok:
        print(f"FAIL H3/cache-line... line={line} leftovers={leftovers}")
    # a symlink at the cache path is never written through: the target must survive
    swork2 = mkdtemp(prefix="gcx-symlink2-")
    os.makedirs(os.path.join(swork2, ".conductor-cache"), exist_ok=True)
    victim2 = os.path.join(swork2, "VICTIM2")
    Path(victim2).write_text("untouched\n")
    link2 = os.path.join(swork2, ".conductor-cache", "conductor_run_phase")
    os.symlink(victim2, link2)
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, None, workdir=swork2)
    ok = (Path(victim2).read_text() == "untouched\n"
          and not os.path.islink(link2)
          and os.path.isfile(link2)
          and Path(link2).read_text().split()[0] == "4")
    RESULTS.append(("H3/symlinked-cache-replaced-not-written-through", ok, rc,
                    f"victim={Path(victim2).read_text()!r}", "symlink-safe"))
    if not ok:
        print(f"FAIL H3/symlinked-cache-replaced-not-written-through victim={Path(victim2).read_text()!r}")

    # --- H1 numeric phase-token spellings are canonicalised ------------------
    # "3.0" / "03" / "3.00" name phase 3. Before canonicalisation the PHASE_GATES
    # lookup missed the row and the transition went silently unenforced.
    for spelling in ["3.0", "03", "3.00", "3"]:
        st = base_state(4, "MAJOR")
        st["verification_status"]["post_implementation"] = "fail"
        rc, out, _ = run_hook(st, spelling)
        check(f"H1/prev-cache-{spelling}-canonicalises-and-BLOCKS", rc, out, "block")
    # the same spellings on the state side
    for spelling in ["3.0", "03"]:
        st = base_state(4, "MAJOR")
        st["current_phase"]["number"] = spelling
        st["verification_status"]["post_qa"] = "fail"
        rc, out, _ = run_hook(st, 2)
        check(f"H1/curr-phase-{spelling}-canonicalises-and-BLOCKS", rc, out, "block")
    # canonicalisation must NOT invent a transition between equal spellings
    st = base_state(3, "MAJOR")
    st["current_phase"]["number"] = "3.0"
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, "3")
    check("H1/equal-phases-different-spelling-is-not-a-transition", rc, out, "allow")
    # a fractional source is canonicalised too (2.50 == 2.5) and, crossing an
    # integer boundary, enforces the exit gates of the phases it leaves
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_implementation"] = "fail"
    rc, out, _ = run_hook(st, "2.50")
    check("H1/fractional-2.50-to-4-enforces-the-phase-3-exit", rc, out, "block")

    # --- H5 backward transitions never block ---------------------------------
    st = base_state(2, "MAJOR")
    st["verification_status"]["post_implementation"] = "fail"
    st["hardening"]["status"] = "failed"
    rc, out, _ = run_hook(st, 3)
    ok = rc == 0 and "ROLLBACK" in out
    RESULTS.append(("H5/backward-3-to-2-allows-with-rollback-note", ok, rc, out[:220], "advise"))
    if not ok:
        print(f"FAIL H5/backward-3-to-2-allows-with-rollback-note rc={rc} out={out[:300]}")
    # ...and a backward move is not blocked by the git ratchet either
    st = base_state(2, "MAJOR")
    rc, out, _ = run_hook(st, 5)
    check("H5/backward-5-to-2-allows", rc, out, "advise")
    # forward is still enforced
    st = base_state(3, "MAJOR")
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, 2)
    check("H5/forward-2-to-3-still-BLOCKS", rc, out, "block")

    # --- H6 multi-phase jumps enforce every phase left behind ----------------
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_qa"] = "fail"          # a PHASE 2 gate
    rc, out, _ = run_hook(st, 1)
    ok = rc == BLOCK_RC and "post_qa" in out
    RESULTS.append(("H6/jump-1-to-4-BLOCKS-on-the-skipped-phase-2-gate", ok, rc, out[:220], "block"))
    if not ok:
        print(f"FAIL H6/jump-1-to-4-BLOCKS-on-the-skipped-phase-2-gate rc={rc} out={out[:300]}")
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_implementation"] = "fail"   # a PHASE 3 gate
    rc, out, _ = run_hook(st, 1)
    check("H6/jump-1-to-4-BLOCKS-on-the-skipped-phase-3-gate", rc, out, "block")
    st = base_state(7, "MAJOR")
    st["verification_status"]["post_ciso"] = "fail"             # a PHASE 1 gate
    rc, out, _ = run_hook(st, 1)
    check("H6/jump-1-to-7-BLOCKS-on-the-source-phase-gate", rc, out, "block")
    # every gate of every skipped phase satisfied -> the jump is allowed
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, 1)
    check("H6/jump-1-to-4-allowed-when-all-skipped-phases-pass", rc, out, "allow")
    # a jump into a fractional phase enforces up to intpart(curr)-1 only
    st = base_state(4, "MAJOR")
    st["current_phase"]["number"] = "3.5"
    st["verification_status"]["post_implementation"] = "fail"   # phase-3 exit gate
    rc, out, _ = run_hook(st, 2)
    check("H6/into-3.5-does-not-yet-enforce-phase-3-exit", rc, out, "allow")

    # --- H4 jq absent: enforcement is disabled, and says so ------------------
    farm = make_path_farm(exclude="jq")
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_implementation"] = "fail"
    rc, out, _ = run_hook(st, 3, path=farm)
    ok = rc == 0 and "jq not found" in out and "DISABLED" in out
    RESULTS.append(("H4/jq-absent-warns-loudly-and-does-not-block", ok, rc, out[:220], "warn"))
    if not ok:
        print(f"FAIL H4/jq-absent-warns-loudly-and-does-not-block rc={rc} out={out[:300]}")
    # control: with jq present the same state blocks
    rc, out, _ = run_hook(st, 3)
    check("H4/control-jq-present-still-blocks", rc, out, "block")

    # --- L exact basename match on the state file ----------------------------
    nwork = mkdtemp(prefix="gcx-names-")
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_implementation"] = "fail"
    os.makedirs(os.path.join(nwork, ".conductor-cache"), exist_ok=True)
    for name, should_enforce in [("workflow-state.json", True),
                                 ("conductor-state.json", True),
                                 ("my-conductor-state.json", False),
                                 ("conductor-state.json.bak", False),
                                 ("conductor-state.jsonx", False)]:
        target = os.path.join(nwork, name)
        with open(target, "w") as f:
            json.dump(st, f)
        with open(os.path.join(nwork, ".conductor-cache", "conductor_run_phase"), "w") as f:
            f.write(own_record("3 MAJOR dev"))
        proc = subprocess.run(["bash", HOOK], input=json.dumps({"tool_input": {"file_path": target}}),
                              capture_output=True, text=True, check=False, cwd=nwork)
        got = proc.returncode == BLOCK_RC
        ok = got == should_enforce
        RESULTS.append((f"L/basename-{name}-{'enforced' if should_enforce else 'ignored'}",
                        ok, proc.returncode, proc.stdout[:160], "basename"))
        if not ok:
            print(f"FAIL L/basename-{name}: rc={proc.returncode} expected_enforce={should_enforce}")

    # --- S12 single JSON object on stdout ------------------------------------
    st = base_state(3, "MINOR")
    st["verification_status"]["post_qa"] = "fail"
    st["bogus_root_key_to_trip_schema"] = 1        # schema warning + advisory
    rc, out, _ = run_hook(st, 2)
    n_objs = out.count('{"systemMessage"')
    ok = rc == 0 and n_objs == 1
    RESULTS.append(("S12/at-most-one-json-object-on-stdout", ok, rc, out[:200], "one-object"))
    if not ok:
        print(f"FAIL S12/at-most-one-json-object-on-stdout objs={n_objs} out={out[:300]}")

    # --- S13 divergent hook copies: evaluation is ORDER-INDEPENDENT (NC-5) ----
    #
    # S13, not S12: S12 is taken by at-most-one-json-object-on-stdout above, which
    # predates A9 (commit 46bd4da). Filing these cases under it would give the
    # group a name that lies about its contents — the same defect A2 Step 5 fixes
    # when it renames H3. Recorded as plan defect D24 (editorial).
    #
    # THE FIXTURE IS TWO HOOK COPIES, NOT ONE HOOK TWICE. conductor-kernel and
    # conductor-dev each ship this hook and each register it independently as a
    # PostToolUse handler on Write|Edit, so BOTH fire on the same state write,
    # against the same ${STATE_DIR}/.conductor-cache/conductor_run_phase, with no
    # lock. Whichever finishes first advances the cache; the second then reads
    # PREV_PHASE == CURR_PHASE, concludes "no transition occurred", and enforces
    # NOTHING — so every gate that exists only in the second copy's PHASE_GATES
    # table is silently never evaluated. That is NC-5.
    dwork = mkdtemp(prefix="gcx-divergent-")
    hook_a = os.path.join(dwork, "hook_a.sh")
    hook_b = os.path.join(dwork, "hook_b.sh")
    shutil.copy2(HOOK, hook_a)

    # Copy B's table knows a gate copy A has never heard of.
    _subs = [
        # With the row before it: the table of process version 2 has the same phase 3 row.
        ("2:spec_alignment,post_architect,post_qa\n"
         "3:builder_readback,post_implementation,hardening,adversarial_review",
         "2:spec_alignment,post_architect,post_qa\n"
         "3:builder_readback,post_implementation,hardening,adversarial_review,"
         "divergent_probe"),
        ('_gate_applicable() {\n    local gate="$1" state_file="$2"\n'
         '    case "$gate" in\n',
         '_gate_applicable() {\n    local gate="$1" state_file="$2"\n'
         '    case "$gate" in\n'
         '        divergent_probe) return 0 ;;\n'),
        ('_gate_satisfied() {\n    local status="$1" gate="$2" mode="$3"\n'
         '    case "$gate" in\n',
         '_gate_satisfied() {\n    local status="$1" gate="$2" mode="$3"\n'
         '    case "$gate" in\n'
         '        divergent_probe)    [ "$status" = "pass" ] ;;\n'),
    ]
    bsrc = Path(HOOK).read_text()
    _sub_ok = True
    for _old, _new in _subs:
        if bsrc.count(_old) != 1:
            _sub_ok = False
            break
        bsrc = bsrc.replace(_old, _new)
    Path(hook_b).write_text(bsrc)
    os.chmod(hook_b, 0o755)

    # Asserted, never assumed. A substitution that silently failed to apply would
    # leave hook_b byte-identical to hook_a and turn every case below into one
    # that CANNOT go red — a green group proving nothing.
    _diverged = _sub_ok and Path(hook_b).read_text() != Path(hook_a).read_text()
    RESULTS.append(("S13/fixture-copy-B-really-diverges-from-copy-A", _diverged, "-",
                    f"substitutions_applied={_sub_ok}", "fixture"))
    if not _diverged:
        print("FAIL S13/fixture-copy-B-really-diverges-from-copy-A — hook_b.sh was "
              "not actually diverged; the rest of S13 would prove nothing")

    def _fire(hook_path, state_path, proj):
        env = dict(os.environ)
        env.pop("SESSION_DIR", None)
        proc = subprocess.run(
            ["bash", hook_path],
            input=json.dumps({"tool_input": {"file_path": state_path}}),
            capture_output=True, text=True, env=env, cwd=proj, check=False)
        return proc.returncode, proc.stdout

    # Phase 4 / MAJOR, every gate satisfied EXCEPT the one only copy B knows about,
    # cache at "3 MAJOR dev". Copy A runs first and legitimately allows: its table
    # has no divergent_probe row, so from A's point of view 3 -> 4 is clean.
    dproj = mkdtemp(prefix="gcx-divergent-proj-")
    st = base_state(4, "MAJOR")
    st["verification_status"]["divergent_probe"] = "fail"
    dsp = os.path.join(dproj, "conductor-state.json")
    Path(dsp).write_text(json.dumps(st, indent=2))
    os.makedirs(os.path.join(dproj, ".conductor-cache"), exist_ok=True)
    Path(dproj, ".conductor-cache", "conductor_run_phase").write_text(own_record("3 MAJOR dev"))

    rc_a, out_a = _fire(hook_a, dsp, dproj)
    check("S13/copy-A-allows-and-advances-the-shared-cache", rc_a, out_a, "allow")

    # THE NC-5 ASSERTION. Copy B fires second, on the SAME write, against the cache
    # copy A just advanced. It must still evaluate 3 -> 4 under ITS OWN table and
    # block on divergent_probe. Before A2 it returned rc 0, because field 1 of the
    # cache already read "4" and B saw no transition to enforce.
    rc_b, out_b = _fire(hook_b, dsp, dproj)
    ok = (rc_b == BLOCK_RC and '"decision":"block"' in out_b.replace(" ", "")
          and "divergent_probe" in out_b)
    RESULTS.append(("S13/copy-B-enforces-its-own-gate-after-copy-A-advanced-the-cache",
                    ok, rc_b, out_b[:220], "block"))
    if not ok:
        print("FAIL S13/copy-B-enforces-its-own-gate-after-copy-A-advanced-the-cache "
              f"rc={rc_b} out={out_b[:300]}")

    # With no phase on record, too: the first copy's record does not vouch for the second's own gate.
    dcold = mkdtemp(prefix="gcx-divergent-new-")
    st_c = base_state(4, "MAJOR")
    st_c["verification_status"]["divergent_probe"] = "fail"
    csp = os.path.join(dcold, "conductor-state.json")
    Path(csp).write_text(json.dumps(st_c, indent=2))
    rc_ac, out_ac = _fire(hook_a, csp, dcold)
    rc_bc, out_bc = _fire(hook_b, csp, dcold)
    check("S13/no-record-copy-A-passes", rc_ac, out_ac, "allow")
    ok = rc_bc == BLOCK_RC and "divergent_probe" in out_bc
    RESULTS.append(("S13/no-record-copy-B-enforces-its-own-gate", ok, rc_bc, out_bc[:220], "block"))
    if not ok:
        print(f"FAIL S13/no-record-copy-B-enforces-its-own-gate rc={rc_bc} out={out_bc[:300]}")

    # --- S13 legacy cache contract (A2 Step 4) --------------------------------
    # A one-, two-, three- or four-field line is an OLDER WRITER, not an attack.
    # Missing write_id = "no write identity known"; missing prev_phase = "no
    # recorded origin". Neither absence may block, crash or downgrade.
    # H2/legacy-one-field-cache-makes-no-downgrade-claim covers one field.
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, "3 MAJOR")
    check("S13/legacy-two-field-cache-allows-when-gates-satisfied", rc, out, "allow")

    st = base_state(4, "MAJOR")
    st["verification_status"]["post_implementation"] = "fail"
    rc, out, _ = run_hook(st, "3 MAJOR dev -")
    check("S13/legacy-four-field-cache-with-dash-prevphase-still-enforces", rc, out, "block")

    # Field 4 is load-bearing ONLY when field 5 identifies the write being
    # processed right now. With no write_id the reader must still take FIELD 1 as
    # PREV_PHASE. post_qa is a phase-2 gate and appears in no phase-3 row, so
    # reading field 1 (3) allows and reading field 4 (2) would block — the two
    # readings are distinguishable, which is the only reason this case is worth
    # running.
    st = base_state(4, "MAJOR")
    st["verification_status"]["post_qa"] = "fail"
    rc, out, _ = run_hook(st, "3 MAJOR dev 2")
    check("S13/four-field-cache-without-write-id-uses-field-1-not-field-4", rc, out, "allow")

    # --- S13 the reader is more dangerous than the writer ---------------------
    # `read -r _p _t _d` with THREE names funnels every field past the second into
    # $_d, so a five-field line set PREV_DOMAIN="dev 2 <write_id>" — which is not
    # "dev", so the H2 dev -> non-dev downgrade guard stopped firing entirely. The
    # old `case "${_d:-}" in [a-z0-9-]*)` was a PREFIX glob and ACCEPTED that
    # garbage rather than rejecting it. Both halves are asserted here.
    st = base_state(4, "MAJOR")
    st["domain"] = "soc"
    rc, out, _ = run_hook(st, "3 MAJOR dev 2 " + "a" * 32)
    ok = rc == BLOCK_RC and "soc" in out
    RESULTS.append(("S13/five-field-cache-preserves-the-dev-to-nondev-downgrade-guard",
                    ok, rc, out[:220], "block"))
    if not ok:
        print("FAIL S13/five-field-cache-preserves-the-dev-to-nondev-downgrade-guard "
              f"rc={rc} out={out[:300]}")

    # An unparseable field 3 is NOT a domain. The anchored full-string test rejects
    # it to empty, so no downgrade claim is made in either direction. Under the
    # PREFIX glob "dev;evil" was ACCEPTED as a domain and, differing from the
    # state's effective domain, produced a bogus RECLASSIFIED advisory claiming a
    # domain change that never happened. The correct answer is silence.
    #
    # Asserted as "rc 0 AND no RECLASSIFIED", not via check(..., "allow"): "allow"
    # only requires rc 0 and the absence of a block decision, so it passes happily
    # with a spurious systemMessage attached. Measured — with check(..., "allow")
    # this case stayed green under a deliberate revert to the prefix glob, i.e. it
    # could not go red, which is no assertion at all.
    st = base_state(4, "MAJOR")
    rc, out, _ = run_hook(st, "4 MAJOR dev;evil 3 " + "b" * 32)
    ok = rc == 0 and '"decision"' not in out and "RECLASSIFIED" not in out
    RESULTS.append(("S13/malformed-domain-field-is-rejected-not-taken-as-a-domain",
                    ok, rc, out[:220], "allow-silently"))
    if not ok:
        print("FAIL S13/malformed-domain-field-is-rejected-not-taken-as-a-domain "
              f"rc={rc} out={out[:300]}")


# --------------------------------------------------------------------------- #
# 3. A7 — SHEDDING IS LOUD, AND THE DECLARED DOMAIN IS CROSS-CHECKED
# --------------------------------------------------------------------------- #
def _audit_run(state, prev_phase, events):
    """Run the hook with a file-transport audit sink; return (rc, stdout, lines)."""
    d = mkdtemp(prefix="gcx-audit-")
    p = os.path.join(d, "audit.jsonl")
    st = json.loads(json.dumps(state))
    st["audit_sink"] = {"enabled": True, "transport": "file",
                        "syslog_target": p, "events_to_emit": events}
    rc, out, _ = run_hook(st, prev_phase)
    txt = Path(p).read_text() if os.path.isfile(p) else ""
    return rc, out, txt


def _rec(name, ok, rc, detail, kind):
    RESULTS.append((name, ok, rc, detail[:300], kind))
    if not ok:
        print(f"FAIL {name}: rc={rc} {detail[:300]}")


def a7_shed_is_loud():
    """CISO C9 / C10 / NC-13.

    `_gate_applicable` is consulted as `... || continue` at both enforcement
    loops. It is the only enforcement-reducing path in the hook that says
    nothing: rollback emits phase_rollback,
    re-tier emits tier_reclassified. These cases assert the shed is announced
    once per write, names the effective domain and EVERY gate dropped, and is
    audited -- and that the domain/initiator cross-check is loud on mismatch
    and completely silent on absence.
    """
    SHED_BOTH = ["hardening", "adversarial_review"]

    # --- (a) + (b): one aggregated systemMessage naming domain and every gate --
    # Both dev-only gates are unsatisfied AND both are shed, so an
    # implementation that reports only the first gate it drops fails here.
    for dom in MANIFEST["known_non_dev_domains"]:
        st = base_state(4, "MAJOR", dom)
        st["hardening"]["status"] = "in_progress"
        st["adversarialReview"]["status"] = "failed"
        rc, out, _ = run_hook(st, 3)

        _rec(f"A7a/shed-{dom}/still-allows", rc == 0 and '"decision"' not in out,
             rc, out, "allow")
        _rec(f"A7a/shed-{dom}/emits-systemMessage", "systemMessage" in out,
             rc, out, "advise")
        _rec(f"A7a/shed-{dom}/names-effective-domain", dom in out, rc, out, "advise")
        for g in SHED_BOTH:
            _rec(f"A7a/shed-{dom}/names-gate-{g}", g in out, rc, out, "advise")
        # Aggregated: ONE object on stdout, not one per gate shed.
        _rec(f"A7a/shed-{dom}/exactly-one-stdout-object",
             out.count('{"systemMessage"') == 1, rc, out, "advise")

    # --- (a) the audit event itself -------------------------------------------
    st = base_state(4, "MAJOR", "soc")
    st["hardening"]["status"] = "in_progress"
    st["adversarialReview"]["status"] = "failed"
    rc, out, txt = _audit_run(st, 3, ["gate_shed"])
    _rec("A7a/shed-emits-gate_shed-audit-event", "gate_shed" in txt, rc, txt, "audit")
    for g in SHED_BOTH:
        _rec(f"A7a/gate_shed-payload-names-{g}", g in txt, rc, txt, "audit")
    _rec("A7a/gate_shed-payload-names-domain", "soc" in txt, rc, txt, "audit")

    # --- negative: a dev-domain write sheds nothing and must say nothing -------
    st = base_state(4, "MAJOR", "dev")
    rc, out, txt = _audit_run(st, 3, ["gate_shed"])
    _rec("A7a/dev-domain-emits-no-gate_shed", "gate_shed" not in txt, rc, txt, "audit")
    _rec("A7a/dev-domain-no-shed-wording", "GATES SHED" not in out, rc, out, "advise")

    # --- negative: a non-dev domain NOT crossing a phase exit sheds nothing ----
    # No transition -> no gate set -> nothing is dropped, so nothing is claimed.
    st = base_state(4, "MAJOR", "soc")
    rc, out, txt = _audit_run(st, 4, ["gate_shed"])
    _rec("A7a/no-transition-emits-no-gate_shed", "gate_shed" not in txt, rc, txt, "audit")

    # --- (c) domain / initiator mismatch is audited ---------------------------
    # A dev initiator that declares a non-dev domain is the hazard NC-13 names:
    # self-declared applicability with no cross-check is an honour system.
    st = base_state(4, "MAJOR", "soc")
    st["verification_status"]["workflow_initiator"] = "conductor-dev:conduct"
    st["hardening"]["status"] = "in_progress"
    rc, out, txt = _audit_run(st, 3, ["domain_initiator_mismatch"])
    _rec("A7c/mismatch-is-audited", "domain_initiator_mismatch" in txt, rc, txt, "audit")
    _rec("A7c/mismatch-is-visible", "conductor-dev:conduct" in out, rc, out, "advise")
    _rec("A7c/mismatch-does-not-block", rc == 0 and '"decision"' not in out,
         rc, out, "allow")

    # --- agreement is NOT a mismatch ------------------------------------------
    st = base_state(4, "MAJOR", "soc")
    st["verification_status"]["workflow_initiator"] = "clue-soc:clue"
    st["hardening"]["status"] = "in_progress"
    rc, out, txt = _audit_run(st, 3, ["domain_initiator_mismatch"])
    _rec("A7c/matching-initiator-not-flagged",
         "domain_initiator_mismatch" not in txt, rc, txt, "audit")

    # --- (Step 4) absence fails open: no note, no failure, no crash -----------
    # Every state file on disk today lacks workflow_initiator. A note on absence
    # would fire on every write of every workflow and train operators to ignore
    # it. Loudness is reserved for the mismatch.
    for dom, prev in (("soc", 3), ("dev", 3), ("soc", 4), ("dev", 4)):
        st = base_state(4, "MAJOR", dom)
        st["hardening"]["status"] = "in_progress"
        assert "workflow_initiator" not in st["verification_status"]
        rc, out, txt = _audit_run(st, prev, ["domain_initiator_mismatch"])
        _rec(f"A7d/absent-initiator-{dom}@{prev}/no-mismatch-audit",
             "domain_initiator_mismatch" not in txt, rc, txt, "audit")
        _rec(f"A7d/absent-initiator-{dom}@{prev}/no-provenance-wording",
             "workflow_initiator" not in out and "provenance" not in out.lower(),
             rc, out, "advise")
        _rec(f"A7d/absent-initiator-{dom}@{prev}/does-not-crash", rc in (0, BLOCK_RC),
             rc, out, "allow")

    # --- absence must not become a block on any tier --------------------------
    for tier in BLOCKING_TIERS:
        st = base_state(4, tier, "soc")
        st["hardening"]["status"] = "in_progress"
        rc, out, _ = run_hook(st, 3)
        _rec(f"A7d/absent-initiator-{tier}-still-allows",
             rc == 0 and '"decision"' not in out, rc, out, "allow")


def d39_unparseable_phase_is_loud():
    """D39. A schema-valid state file must never turn the gates off in silence.

    `_read_phase` yields empty for a bare-string phase, an object with no
    `.number`, or an absent `current_phase`. All three are legal --
    workflow-state.schema.json declares current_phase as oneOf [object, string]
    with required: [] -- and all three skip the entire enforcement block AND the
    cold-start alarm, which is guarded by `[ -n "$CURR_PHASE" ]`.

    Before the fix every case below produced exit 0 and EMPTY stdout. The suite's
    existing S5 cases assert `allow` for these shapes and keep passing, because
    `allow` means "rc 0 and no decision" -- it has never meant "silent". That is
    exactly how the shapes stayed unenforced and unreported at the same time.
    """
    SHAPES = [
        ("bare-string",          "phase_3_implementation"),
        ("numeric-string",       "2.5"),
        ("object-without-number", {"name": "no number"}),
        ("absent",               "__ABSENT__"),
        ("null",                 None),
        ("empty-object",         {}),
    ]
    for tier in BLOCKING_TIERS:
        for label, shape in SHAPES:
            st = base_state(4, tier, "dev")
            if shape == "__ABSENT__":
                st.pop("current_phase", None)
            else:
                st["current_phase"] = shape
            # Every gate of every phase is left UNSATISFIED, so a hook that were
            # enforcing would block. It cannot enforce -- there is no phase -- so
            # the point of the case is that it says so.
            st["verification_status"]["post_pentest"] = "fail"
            st["hardening"]["status"] = "in_progress"
            rc, out, _ = run_hook(st, 3)

            _rec(f"D39/{label}/{tier}/does-not-block",
                 rc == 0 and '"decision"' not in out, rc, out, "allow")
            _rec(f"D39/{label}/{tier}/is-NOT-silent",
                 "systemMessage" in out, rc, out, "advise")
            _rec(f"D39/{label}/{tier}/names-enforcement-off",
                 "GATES NOT ENFORCED" in out, rc, out, "advise")

    # The audit trail records it too, not just the message.
    st = base_state(4, "CRITICAL", "dev")
    st["current_phase"] = "phase_3_implementation"
    rc, out, txt = _audit_run(st, 3, ["phase_unparseable"])
    _rec("D39/audit/emits-phase_unparseable", "phase_unparseable" in txt, rc, txt, "audit")

    # NEGATIVE CONTROL -- a well-formed phase must NOT trigger it. Without this
    # the assertions above would pass on a hook that shouted on every write.
    for tier in BLOCKING_TIERS:
        st = base_state(4, tier, "dev")
        rc, out, _ = run_hook(st, 3)
        _rec(f"D39/well-formed-phase/{tier}/no-false-alarm",
             "GATES NOT ENFORCED" not in out, rc, out, "allow")


def f3_enforcement_visibility_is_not_opt_in():
    """F3. An operator who turned auditing ON must not have to ALSO ask to be
    told that enforcement was turned OFF.

    `audit_emitter.py` gated every event on three conditions: `audit_sink.enabled`,
    a transport/target, and the event type appearing in `events_to_emit`. The
    third meant `gate_shed` and `domain_initiator_mismatch` -- both added in A7
    precisely to make enforcement reduction visible -- were silently dropped for
    any operator who had not listed them by name.

    The first two gates are NOT relaxed and are asserted here to stay: with no
    sink, or a disabled sink, there is genuinely nowhere to send the record. That
    is absent configuration, not a suppressed event.
    """
    NOT_LISTED = ["some_unrelated_event"]

    # gate_shed + domain_initiator_mismatch, on a write that triggers both.
    st = base_state(4, "MAJOR", "soc")
    st["hardening"]["status"] = "in_progress"
    st["adversarialReview"]["status"] = "failed"
    st["verification_status"]["workflow_initiator"] = "conductor-dev:conduct"
    rc, out, txt = _audit_run(st, 3, NOT_LISTED)
    for e in ("gate_shed", "domain_initiator_mismatch"):
        _rec(f"F3/{e}/emitted-though-not-listed", e in txt, rc, txt, "audit")

    # phase_unparseable likewise.
    st = base_state(4, "MAJOR", "dev")
    st["current_phase"] = "phase_3_implementation"
    rc, out, txt = _audit_run(st, 3, NOT_LISTED)
    _rec("F3/phase_unparseable/emitted-though-not-listed",
         "phase_unparseable" in txt, rc, txt, "audit")

    # GATE 1 must still hold: a DISABLED sink emits nothing, listed or not.
    st = base_state(4, "MAJOR", "soc")
    st["hardening"]["status"] = "in_progress"
    d = mkdtemp(prefix="gcx-f3-"); p = os.path.join(d, "audit.jsonl")
    st["audit_sink"] = {"enabled": False, "transport": "file",
                        "syslog_target": p, "events_to_emit": ["gate_shed"]}
    rc, out, _ = run_hook(st, 3)
    _rec("F3/disabled-sink-still-emits-nothing",
         not os.path.isfile(p) or "gate_shed" not in Path(p).read_text(),
         rc, "", "audit")

    # An ordinary event is still opt-in -- the relaxation is scoped, not blanket.
    st = base_state(4, "MAJOR", "dev")
    rc, out, txt = _audit_run(st, 3, NOT_LISTED)
    _rec("F3/ordinary-events-remain-opt-in",
         "tier_reclassified" not in txt and "phase_transition" not in txt,
         rc, txt, "audit")


# --------------------------------------------------------------------------- #
# Optional Phase 6: a jump OVER a phase that never ran does not leave it
# --------------------------------------------------------------------------- #
def optional_phase_6_skip():
    """gate-contract.json post_deployment: "Phase 6 is optional; if never entered, no
    6-exit transition occurs and the gate never fires." The 2026-12-14 PRD-to-delivery
    run skipped deployment and its 5 -> 7 write was blocked on post_deployment.
    Phase 6 counts as entered when the hook saw a write at phase 6, when the state
    records it, or when its gate has any status; only then is post_deployment judged
    on a jump past it. Every other gate in the range is enforced as before."""

    def _skip6_state(phase, tier="STANDARD"):
        st = base_state(phase, tier)
        st["verification_status"].pop("post_deployment", None)
        return st

    def _expect(name, rc, out, expect, must_name=None):
        ok = ((rc == BLOCK_RC and '"decision":"block"' in out.replace(" ", ""))
              if expect == "block" else (rc == 0 and '"decision"' not in out))
        if must_name:
            ok = ok and must_name in out
        RESULTS.append((name, ok, rc, out.strip()[:220], expect))
        if not ok:
            print(f"FAIL {name} rc={rc} out={out[:300]}")

    # 1. Phase 6 never entered: 5 -> 7 passes, for every blocking tier, and says so.
    for tier in BLOCKING_TIERS:
        rc, out, _ = run_hook(_skip6_state(7, tier), 5)
        _expect(f"OPT6/skip-6-5-to-7-allows/{tier}", rc, out, "allow", "OPTIONAL PHASE SKIPPED")
    # ...also from a phase-5 sub-step, and on an advisory tier with no post_deployment warning.
    rc, out, _ = run_hook(_skip6_state(7), 5.7)
    _expect("OPT6/skip-6-5.7-to-7-allows", rc, out, "allow", "OPTIONAL PHASE SKIPPED")
    for tier in ADVISORY_TIERS:
        rc, out, _ = run_hook(_skip6_state(7, tier), 5)
        _expect(f"OPT6/skip-6-advisory-no-post_deployment-warning/{tier}", rc, out, "allow",
                "OPTIONAL PHASE SKIPPED")
        RESULTS.append((f"OPT6/skip-6-advisory-does-not-warn-on-post_deployment/{tier}",
                        "gate 'post_deployment'" not in out, rc, out[:220], "allow"))

    # 2. Phase 6 ran (the hook saw it) and post_deployment was never recorded: blocks.
    #    5 -> 6 (allowed), 6 -> 5 rollback, then 5 -> 7: the rollback cannot hide phase 6.
    d = mkdtemp(prefix="gcx-opt6-ran-")
    rc1, out1, _ = run_hook(_skip6_state(6), 5, workdir=d)
    rc2, out2, _ = run_hook(_skip6_state(5), None, workdir=d)
    rc3, out3, _ = run_hook(_skip6_state(7), None, workdir=d)
    _expect("OPT6/ran-6-then-rolled-back-5-to-7-BLOCKS-on-post_deployment", rc3, out3, "block",
            "post_deployment")
    RESULTS.append(("OPT6/ran-6-sequence-earlier-writes-allowed", rc1 == 0 and rc2 == 0, rc1,
                    (out1 + out2)[:220], "allow"))
    # ...and with no rollback: 6 -> 7 straight out of phase 6 (and out of 6.5) still blocks.
    for prev in (6, 6.5):
        rc, out, _ = run_hook(_skip6_state(7), prev)
        _expect(f"OPT6/ran-6-exit-{prev}-to-7-BLOCKS", rc, out, "block", "post_deployment")
    # ...a cache written by an older hook that recorded the phase-6 write in field 4.
    d = mkdtemp(prefix="gcx-opt6-legacy-")
    os.makedirs(os.path.join(d, ".conductor-cache"))
    with open(os.path.join(d, ".conductor-cache", "conductor_run_phase"), "w") as f:
        f.write(own_record("5 STANDARD dev 6 00000000000000000000000000000000"))
    rc, out, _ = run_hook(_skip6_state(7), None, workdir=d)
    _expect("OPT6/older-cache-names-phase-6-in-field-4-BLOCKS", rc, out, "block", "post_deployment")
    # ...a marker that is a symlink still counts as entered (never followed, never ignored).
    d = mkdtemp(prefix="gcx-opt6-link-")
    os.makedirs(os.path.join(d, ".conductor-cache"))
    os.symlink(os.path.join(d, "nowhere"), os.path.join(d, ".conductor-cache", "phase_entered_6"))
    rc, out, _ = run_hook(_skip6_state(7), 5, workdir=d)
    _expect("OPT6/symlinked-marker-counts-as-entered-BLOCKS", rc, out, "block", "post_deployment")
    RESULTS.append(("OPT6/symlinked-marker-not-written-through",
                    not os.path.exists(os.path.join(d, "nowhere")), rc, "", "intact"))

    # 3. The state records phase 6 (any one signal is enough): blocks.
    for label, mutate in (
            ("phase_6_completed_at", lambda st: st.__setitem__("phase_6_completed_at", "2026-12-14T00:00:00Z")),
            ("verification_status_phase_6", lambda st: st.__setitem__("verification_status_phase_6", {"x": 1})),
            ("completed_phases-number", lambda st: st.__setitem__("completed_phases", [1, 2, 3, 4, 5, 6])),
            ("phases_completed-string", lambda st: st.__setitem__("phases_completed", ["5", " 6 "])),
            ("post_deployment-fail", lambda st: st["verification_status"].__setitem__("post_deployment", "fail")),
            ("post_deployment-skipped", lambda st: st["verification_status"].__setitem__("post_deployment", "skipped")),
            ("post_deployment-pending", lambda st: st["verification_status"].__setitem__("post_deployment", "pending")),
            ("post_deployment-non-string", lambda st: st["verification_status"].__setitem__("post_deployment", {"ok": True}))):
        st = _skip6_state(7)
        mutate(st)
        rc, out, _ = run_hook(st, 5)
        _expect(f"OPT6/state-records-phase-6/{label}-BLOCKS", rc, out, "block", "post_deployment")
    # ...a phase-6 entry in an unrelated list is not phase 6.
    st = _skip6_state(7)
    st["completed_phases"] = [1, 2, 3, 4, 5, 16, "phase 6 planned"]
    rc, out, _ = run_hook(st, 5)
    _expect("OPT6/16-or-prose-is-not-phase-6-allows", rc, out, "allow", "OPTIONAL PHASE SKIPPED")
    # post_deployment recorded as passing on a jump: allowed, and nothing is skipped.
    st = base_state(7, "STANDARD")
    rc, out, _ = run_hook(st, 5)
    _expect("OPT6/post_deployment-pass-on-5-to-7-allows", rc, out, "allow")
    RESULTS.append(("OPT6/post_deployment-pass-is-judged-not-skipped",
                    "OPTIONAL PHASE SKIPPED" not in out, rc, out[:220], "allow"))

    # 4. Every other gate in the range is enforced exactly as before.
    for gate in ("post_documentation", "post_supply_chain"):     # phase-5 gates on 4 -> 7
        st = _skip6_state(7)
        st["verification_status"][gate] = "fail"
        rc, out, _ = run_hook(st, 4)
        _expect(f"OPT6/jump-4-to-7-still-enforces-phase-5-{gate}-BLOCKS", rc, out, "block", gate)
    for gate in ("pre_release", "post_pentest"):                  # phase-4 gates on 4 -> 7
        st = _skip6_state(7)
        st["verification_status"][gate] = "fail"
        rc, out, _ = run_hook(st, 4)
        _expect(f"OPT6/jump-4-to-7-still-enforces-phase-4-{gate}-BLOCKS", rc, out, "block", gate)
    rc, out, _ = run_hook(_skip6_state(7), 4)
    _expect("OPT6/jump-4-to-7-all-else-satisfied-allows", rc, out, "allow", "OPTIONAL PHASE SKIPPED")
    st = _skip6_state(8)
    st["verification_status"]["completeness_validation"] = "fail"  # phase-7 gate on 5 -> 8
    rc, out, _ = run_hook(st, 5)
    _expect("OPT6/jump-5-to-8-still-enforces-phase-7-BLOCKS", rc, out, "block", "completeness_validation")
    st = _skip6_state(7)
    st["verification_status"]["post_documentation"] = "fail"
    rc, out, _ = run_hook(st, 5)
    _expect("OPT6/skip-6-5-to-7-still-enforces-phase-5-BLOCKS", rc, out, "block", "post_documentation")


# --------------------------------------------------------------------------- #
# Block delivery, phase_unparseable tier, workflow-state ratchet
# --------------------------------------------------------------------------- #
def block_delivery_tier_and_ratchet():
    # B1. A block must reach Claude Code. The hook used to print the block JSON
    # and exit 1, a code older harness versions treat as a non-blocking error
    # (JSON ignored, stderr not shown). It now exits 2 with the reason on stderr
    # and keeps the JSON on stdout.
    st = base_state(3, "MAJOR")
    st["verification_status"]["post_qa"] = "fail"
    d = mkdtemp(prefix="gcx-b1-")
    sp = os.path.join(d, "conductor-state.json")
    Path(sp).write_text(json.dumps(st, indent=2))
    os.makedirs(os.path.join(d, ".conductor-cache"), exist_ok=True)
    Path(d, ".conductor-cache", "conductor_run_phase").write_text(own_record("2 MAJOR dev"))
    env = dict(os.environ)
    env.pop("SESSION_DIR", None)
    proc = subprocess.run(["bash", HOOK], input=json.dumps({"tool_input": {"file_path": sp}}),
                          capture_output=True, text=True, env=env, cwd=d, check=False)
    _rec("B1/block-exits-2", proc.returncode == 2, proc.returncode, proc.stdout, "block")
    _rec("B1/block-json-on-stdout", '"decision":"block"' in proc.stdout.replace(" ", ""),
         proc.returncode, proc.stdout, "block")
    _rec("B1/block-reason-on-stderr", "Phase transition blocked" in proc.stderr,
         proc.returncode, proc.stderr, "block")
    # Negative control: an allowed transition writes nothing to stderr and exits 0.
    st = base_state(3, "MAJOR")
    Path(sp).write_text(json.dumps(st, indent=2))
    Path(d, ".conductor-cache", "conductor_run_phase").write_text(own_record("2 MAJOR dev"))
    proc = subprocess.run(["bash", HOOK], input=json.dumps({"tool_input": {"file_path": sp}}),
                          capture_output=True, text=True, env=env, cwd=d, check=False)
    _rec("B1/allow-exits-0-with-empty-stderr",
         proc.returncode == 0 and "Phase transition blocked" not in proc.stderr,
         proc.returncode, proc.stderr, "allow")

    # C13 (F5). phase_unparseable reported tier "unread": TIER was read after the
    # event was emitted. The event must carry the state's real tier.
    for tier in BLOCKING_TIERS:
        st = base_state(4, tier, "dev")
        st["current_phase"] = "phase_3_implementation"
        rc, out, txt = _audit_run(st, 3, ["phase_unparseable"])
        tiers = [json.loads(l).get("payload", {}).get("tier")
                 for l in txt.splitlines() if '"phase_unparseable"' in l]
        _rec(f"C13/phase_unparseable-carries-real-tier/{tier}", tiers == [tier], rc,
             f"tiers={tiers}", "audit")

    # C14. The ratchet excluded conductor-state.json but not workflow-state.json,
    # the other basename the hook enforces. In a repo that tracks
    # workflow-state.json the triggering write itself dirtied the tree, so no
    # blocking transition could ever pass.
    wwork = mkdtemp(prefix="gcx-c14-")
    subprocess.run(["git", "init", "-q", wwork], check=True)
    subprocess.run(["git", "-C", wwork, "config", "user.email", "t@t"], check=True)
    subprocess.run(["git", "-C", wwork, "config", "user.name", "t"], check=True)
    Path(wwork, "README").write_text("x\n")
    Path(wwork, "workflow-state.json").write_text("{}\n")
    subprocess.run(["git", "-C", wwork, "add", "README", "workflow-state.json"], check=True)
    subprocess.run(["git", "-C", wwork, "commit", "-qm", "init"], check=True)
    wsp = os.path.join(wwork, "workflow-state.json")
    Path(wsp).write_text(json.dumps(base_state(4, "MAJOR"), indent=2))
    os.makedirs(os.path.join(wwork, ".conductor-cache"), exist_ok=True)
    Path(wwork, ".conductor-cache", "conductor_run_phase").write_text(own_record("3 MAJOR dev"))
    proc = subprocess.run(["bash", HOOK], input=json.dumps({"tool_input": {"file_path": wsp}}),
                          capture_output=True, text=True, env=env, cwd=wwork, check=False)
    check("C14/ratchet-ignores-the-tracked-workflow-state-file-it-was-triggered-by",
          proc.returncode, proc.stdout, "allow")
    # Negative control: any other dirty file still ratchets.
    Path(wwork, "README").write_text("dirty\n")
    Path(wwork, ".conductor-cache", "conductor_run_phase").write_text(own_record("3 MAJOR dev"))
    proc = subprocess.run(["bash", HOOK], input=json.dumps({"tool_input": {"file_path": wsp}}),
                          capture_output=True, text=True, env=env, cwd=wwork, check=False)
    check("C14/ratchet-still-blocks-on-any-other-dirty-file", proc.returncode, proc.stdout, "block")


# --------------------------------------------------------------------------- #
def main():
    if not os.path.isfile(HOOK):
        print(f"hook not found: {HOOK}")
        sys.exit(2)
    contract_assertions()
    derived_matrix()
    specials()
    a7_shed_is_loud()
    d39_unparseable_phase_is_loud()
    f3_enforcement_visibility_is_not_opt_in()
    block_delivery_tier_and_ratchet()
    optional_phase_6_skip()
    failed = [r for r in RESULTS if not r[1]]
    print()
    # Stated so a run's evidence records HOW it ran. The case set is identical at
    # every job count; only the dispatch width changes.
    print(f"derived matrix dispatched with {JOBS} worker"
          f"{'' if JOBS == 1 else 's'}{' (serial)' if JOBS == 1 else ''}; "
          f"specials run serially")
    print(f"derived+special cases: {len(RESULTS)}  passed: {len(RESULTS)-len(failed)}  failed: {len(failed)}")
    if failed:
        print("\nFAILURES:")
        for name, _, rc, out, exp in failed:
            print(f"  {name}  expect={exp} rc={rc} out={out}")
        sys.exit(1)
    print("ALL PASS")


if __name__ == "__main__":
    main()
