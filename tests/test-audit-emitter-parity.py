#!/usr/bin/env python3
"""Regression: the substrate audit transport must not be kernel-only.

`emit_substrate()` once existed only in the
kernel's copy of hooks/scripts/lib/audit_emitter.py. The conductor-dev copies still returned early
on `not sink.get("syslog_target")`, so a workflow configured with `"transport": "substrate"` got
NO audit record and NO error from a dev root (`last_error=None`), while the kernel recorded the
failure. Prescribed fix (ledger D2 precedent, "the kernel wins"): make every copy byte-identical
to the kernel's, then declare the path `identical_everywhere` in scripts/copies-manifest.json so a
future fork is caught by check-copies.sh.

This suite asserts three things:

  A. scripts/copies-manifest.json declares hooks/scripts/lib/audit_emitter.py under
     identical_everywhere for the kernel, dev, bp_kernel and bp_dev roots.
  B. BEHAVIOUR, per root that carries the emitter: with audit_sink enabled, transport=substrate,
     no syslog_target and no trusted substrate config, an enforcement-visibility event leaves a
     non-empty audit_sink.last_error naming the substrate. (The F2 copies leave it None.)
  C. IDENTITY, per root: the emitter is byte-identical to this checkout's.

Roots resolve exactly as scripts/check-gate-contract.sh resolves them: CONDUCTOR_<NAME>_ROOT in
the environment, else copies-manifest.json .roots[<name>] (with `~/` expanded). The `kernel` root
is always this checkout. A root that does not resolve is a visible SKIP; under STRICT=1 it is a
FAIL. Exit 0 = all asserted cases pass; 1 = any failure.
"""
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REL = "hooks/scripts/lib/audit_emitter.py"
MANIFEST = os.path.join(REPO_ROOT, "scripts", "copies-manifest.json")
REQUIRED_ROOTS = ["kernel", "dev", "bp_kernel", "bp_dev"]
STRICT = os.environ.get("STRICT", "0") == "1"

passed = failed = skipped = 0


def ok(msg):
    global passed
    passed += 1
    print(f"PASS: {msg}")


def bad(msg):
    global failed
    failed += 1
    print(f"FAIL: {msg}")


def skip(msg):
    global skipped
    if STRICT:
        bad(f"{msg} (STRICT=1: an unresolved root is a failure)")
        return
    skipped += 1
    print(f"SKIP: {msg}  (no assertion made)")


def sha256(path):
    with open(path, "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def load_manifest():
    try:
        with open(MANIFEST, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        bad(f"copies-manifest.json unreadable: {e}")
        return None


def resolve_roots(manifest):
    roots = {}
    declared = (manifest or {}).get("roots") or {}
    for name in REQUIRED_ROOTS:
        env = os.environ.get(f"CONDUCTOR_{name.upper()}_ROOT")
        val = env or declared.get(name) or ""
        if val.startswith("~/"):
            val = os.path.join(os.path.expanduser("~"), val[2:])
        roots[name] = val
    roots["kernel"] = REPO_ROOT  # the tree under test is always the kernel reference
    return roots


def case_a_manifest_declares(manifest):
    if manifest is None:
        return
    entries = [e for e in manifest.get("identical_everywhere", []) if e.get("path") == REL]
    if len(entries) != 1:
        bad(f"A: copies-manifest.json declares {REL} under identical_everywhere {len(entries)} times, expected 1")
        return
    got = sorted(entries[0].get("roots", []))
    if got == sorted(REQUIRED_ROOTS):
        ok(f"A: copies-manifest.json declares {REL} identical_everywhere across {','.join(REQUIRED_ROOTS)}")
    else:
        bad(f"A: {REL} roots are {got}, expected {sorted(REQUIRED_ROOTS)}")
    variants = [e for e in manifest.get("expected_variants", []) if e.get("path") == REL]
    if variants:
        bad(f"A: {REL} is ALSO declared under expected_variants; a fork must not be declared legal")


def run_substrate_case(emitter):
    """Run one emitter against a substrate-transport state with no trusted config.
    Returns audit_sink after the run."""
    work = tempfile.mkdtemp(prefix="f2-parity-")
    try:
        state_path = os.path.join(work, "conductor-state.json")
        state = {
            "project_name": "f2-parity",
            "initiated_at": "2026-10-29T00:00:00Z",
            "audit_sink": {
                "enabled": True,
                "transport": "substrate",
                "events_to_emit": ["phase_transition"],
                "emit_count": 0,
                "last_error": None,
            },
        }
        with open(state_path, "w", encoding="utf-8") as f:
            json.dump(state, f)
        env = {k: v for k, v in os.environ.items() if not k.startswith("PYTHON")}
        # Absolute and guaranteed absent: the emitter must REPORT the missing trusted config.
        env["CONDUCTOR_AUDIT_SUBSTRATE_CONFIG"] = os.path.join(work, "no-such-dir", "audit-substrate.json")
        subprocess.run(
            [sys.executable, "-I", emitter, state_path, "--event", "gate_shed",
             "--payload", json.dumps({"reason": "f2-parity"})],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        with open(state_path, encoding="utf-8") as f:
            return (json.load(f).get("audit_sink") or {})
    finally:
        shutil.rmtree(work, ignore_errors=True)


def case_b_behaviour(roots):
    for name in REQUIRED_ROOTS:
        root = roots[name]
        emitter = os.path.join(root, REL) if root else ""
        if not root or not os.path.isfile(emitter):
            skip(f"B[{name}]: no emitter at {emitter or '<unresolved root>'}")
            continue
        sink = run_substrate_case(emitter)
        le = sink.get("last_error")
        le_text = json.dumps(le) if not isinstance(le, str) else le
        if le and "substrate" in le_text:
            ok(f"B[{name}]: substrate transport without a trusted config is recorded (last_error set)")
        else:
            bad(f"B[{name}]: substrate transport left NO trace — last_error={le!r}, "
                f"emit_count={sink.get('emit_count')!r} (F2: the event was dropped silently)")


def case_c_identity(roots):
    ref = os.path.join(REPO_ROOT, REL)
    ref_sha = sha256(ref)
    for name in REQUIRED_ROOTS:
        if name == "kernel":
            continue
        root = roots[name]
        emitter = os.path.join(root, REL) if root else ""
        if not root or not os.path.isfile(emitter):
            skip(f"C[{name}]: no emitter at {emitter or '<unresolved root>'}")
            continue
        got = sha256(emitter)
        if got == ref_sha:
            ok(f"C[{name}]: {REL} byte-identical to the kernel's ({ref_sha[:12]})")
        else:
            bad(f"C[{name}]: {REL} differs from the kernel's ({got[:12]} != {ref_sha[:12]}) — "
                f"the emitter has forked; copy the kernel's file (kernel wins)")


def main():
    manifest = load_manifest()
    roots = resolve_roots(manifest)
    for name in REQUIRED_ROOTS:
        print(f"RESOLVED: {name}={roots[name] or '<unresolved>'}")
    case_a_manifest_declares(manifest)
    case_b_behaviour(roots)
    case_c_identity(roots)
    print(f"\naudit-emitter parity: {passed} passed / {failed} failed / {skipped} skipped"
          + ("  ALL PASS" if failed == 0 else ""))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
