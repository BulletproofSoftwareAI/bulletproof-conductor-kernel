#!/usr/bin/env python3
"""test-events-v1-audit-event.py — the kernel's audit-event v1 schema is the one events/v1 embeds.

THE HOLE. bulletproof-event-router's events/v1 contract carries kernel audit events as
`governance.audit_event` and embeds this repository's `schemas/events/audit-event.schema.json`,
unchanged, as `$defs/kernel_audit_event_v1`. The router's tests pin a hash of the copy it took
from kernel commit 672a8d1e. Nothing here noticed if the kernel schema moved on: an edit to
audit-event v1 would silently stop matching what the router validates, and every producer that
followed the kernel schema could start getting events refused, or accepted unchecked.

THE CONTRACT. A copy of `events-v1.schema.json` is vendored at `contracts/bulletproof-event-router/`
and pinned by SHA-256 in `pin.json`, with the upstream commit it was copied from.

Checks:
  1. the vendored schema's SHA-256 equals the pin, and it is events/v1 (its `$id`);
  2. its `$defs/kernel_audit_event_v1` equals this repository's audit-event schema, compared as
     parsed JSON (key order and whitespace aside);
  3. events/v1 enforces the embedded schema: a kernel audit event wrapped per the documented
     mapping (bulletproof-event-router contracts/README.md) validates as an envelope, and the
     same wrapping of an event the kernel schema refuses is refused by events/v1.

Controls (built at run time):
  - a copy with one byte changed fails the pin;
  - a kernel schema with one constraint changed no longer equals the embedded copy.

If check 2 fails because audit-event v1 was changed on purpose, the change is a contract change
for every events/v1 producer: land it in bulletproof-event-router (a new events/v1 file revision
or events/v2), then re-vendor the file here and update `pin.json` in the same commit.

Usage: python3 tests/test-events-v1-audit-event.py
Exit 0 = all pass. Exit 2 = jsonschema is not importable (the check did not run).
"""

import copy
import hashlib
import json
import sys
import tempfile
from pathlib import Path

try:
    import jsonschema
    from jsonschema.validators import Draft202012Validator
except ImportError:
    print("FAIL: jsonschema is not importable; this check cannot run")
    sys.exit(2)

ROOT = Path(__file__).resolve().parent.parent
VENDOR = ROOT / "contracts" / "bulletproof-event-router"
PIN = VENDOR / "pin.json"
KERNEL_SCHEMA = ROOT / "schemas" / "events" / "audit-event.schema.json"
EVENTS_V1_ID = "urn:bulletproof:contract:events:v1"
PASS = FAIL = 0


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name}{(' -- ' + detail) if detail else ''}")


def sha256(data):
    return hashlib.sha256(data).hexdigest()


def first_difference(a, b, path="$"):
    """A short description of where two parsed JSON values first differ, or None."""
    if type(a) is not type(b):
        return f"{path}: {type(a).__name__} != {type(b).__name__}"
    if isinstance(a, dict):
        for k in sorted(set(a) | set(b)):
            if k not in a or k not in b:
                return f"{path}.{k}: only in {'kernel' if k in a else 'events/v1'}"
            d = first_difference(a[k], b[k], f"{path}.{k}")
            if d:
                return d
        return None
    if isinstance(a, list):
        if len(a) != len(b):
            return f"{path}: {len(a)} items != {len(b)}"
        for i, (x, y) in enumerate(zip(a, b)):
            d = first_difference(x, y, f"{path}[{i}]")
            if d:
                return d
        return None
    return None if a == b else f"{path}: {a!r} != {b!r}"


def to_envelope(audit_event):
    """The reference mapping from audit-event v1 to an events/v1 envelope (event-router
    contracts/README.md, "Mapping"). Producers own the field equalities; this test only needs
    a faithful wrapping. The timestamp is lifted only when it is an RFC 3339 instant; the
    fixtures below use one."""
    env = {
        "category": "governance",
        "type": "audit_event",
        "source": audit_event.get("parent_id", "unknown:node"),
        "payload": {
            "audit_schema": "audit-event.v1",
            "audit_type": audit_event.get("event_type", "unknown"),
            "audit_event": audit_event,
        },
    }
    if audit_event.get("trace_id"):
        env["correlation_id"] = audit_event["trace_id"]
    return env


# --- 1. The pin ---------------------------------------------------------------------------------
pin = json.loads(PIN.read_text(encoding="utf-8"))
raw = (VENDOR / pin["file"]).read_bytes()
problems = []
if sha256(raw) != pin["sha256"]:
    problems.append(f"{pin['file']} sha256 {sha256(raw)} != pin {pin['sha256']}")
if len(str(pin.get("source", {}).get("commit", ""))) != 40:
    problems.append("pin.json source.commit is not a full commit SHA")
rec("the vendored events/v1 schema matches its sha256 pin", not problems, "; ".join(problems))
if problems:
    print(f"\nRESULT: {PASS} passed, {FAIL} failed (stopped: an unpinned copy is not the contract)")
    sys.exit(1)
events_v1 = json.loads(raw)
rec("the vendored file is events/v1", events_v1.get("$id") == EVENTS_V1_ID, f"$id is {events_v1.get('$id')!r}")

# --- 2. No drift --------------------------------------------------------------------------------
kernel = json.loads(KERNEL_SCHEMA.read_text(encoding="utf-8"))
embedded = events_v1.get("$defs", {}).get("kernel_audit_event_v1")
rec("events/v1 embeds a kernel audit-event schema", isinstance(embedded, dict))
diff = first_difference(kernel, embedded) if isinstance(embedded, dict) else "missing"
rec("schemas/events/audit-event.schema.json equals events/v1 $defs/kernel_audit_event_v1",
    diff is None, f"first difference at {diff}")

# --- 3. events/v1 enforces it -------------------------------------------------------------------
Draft202012Validator.check_schema(events_v1)
validator = Draft202012Validator(events_v1)
kernel_validator = Draft202012Validator(kernel)

good = {
    "event_type": "agent.dispatch",
    "trace_id": "trace-0001",
    "parent_id": "stream_a:node_1",
    "timestamp": "2026-12-13T12:00:00Z",
}
rec("fixture: a minimal audit event is kernel-valid", not list(kernel_validator.iter_errors(good)))
errs = [e.message for e in validator.iter_errors(to_envelope(good))]
rec("a kernel-valid audit event, wrapped per the mapping, is a valid events/v1 envelope",
    not errs, "; ".join(errs[:3]))

bad = copy.deepcopy(good)
bad["parent_id"] = "no-colon"  # violates the kernel's F-12 parent_id pattern
rec("fixture: a parent_id without <stream>:<node> is refused by the kernel schema",
    bool(list(kernel_validator.iter_errors(bad))))
rec("events/v1 refuses the same wrapped event (it enforces the kernel schema, not just a copy)",
    bool(list(validator.iter_errors(to_envelope(bad)))))

extra = dict(good, unexpected_field=1)  # kernel schema: additionalProperties false
rec("events/v1 refuses a wrapped audit event with a field the kernel schema does not allow",
    bool(list(validator.iter_errors(to_envelope(extra)))))

# --- Controls -----------------------------------------------------------------------------------
with tempfile.TemporaryDirectory() as td:
    tampered = Path(td) / "e.json"
    tampered.write_bytes(raw.replace(b"governance", b"governancE", 1))
    rec("control: a copy with one byte changed fails the pin", sha256(tampered.read_bytes()) != pin["sha256"])

drifted = copy.deepcopy(kernel)
drifted["properties"]["parent_id"]["pattern"] = "^.+$"
rec("control: a kernel schema with one constraint changed no longer equals the embedded copy",
    first_difference(drifted, embedded) is not None)

print(f"\nRESULT: {PASS} passed, {FAIL} failed")
sys.exit(1 if FAIL else 0)
