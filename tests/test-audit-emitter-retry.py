#!/usr/bin/env python3
"""test-audit-emitter-retry.py — a failed audit send must not be lost.

hooks/scripts/lib/audit_emitter.py (shipped byte-identical by conductor-kernel and
conductor-dev) diffs the state file against a cached prior_state snapshot to find
events. If it saved the snapshot even when a send failed, an event whose send
failed would never be detected again: one SIEM outage would silently and
permanently drop every event of that write (only `last_error` would survive).

The computed events are queued in an outbox saved together with the snapshot, so
a later state write sends the failed events (at least once, with a stable
event_id).

Cases, all driving the real emitter as the hook does (`python3 audit_emitter.py
<state-file>`), with a `file` transport whose target directory is made
unwritable for one run by putting a regular file where the directory should be:

  1. a phase change while the target is broken records last_error and sends nothing;
  2. the next run, after the target is repaired, sends that phase_transition;
  3. negative control: a successful run followed by an unchanged state sends
     nothing new (no re-emission when nothing failed).

Exit 0 = all pass, 1 = any failure.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
EMITTER = ROOT / "hooks" / "scripts" / "lib" / "audit_emitter.py"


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

PASS = 0
FAIL = 0


def rec(name, ok, detail=""):
    global PASS, FAIL
    if ok:
        PASS += 1
        print(f"PASS: {name}")
    else:
        FAIL += 1
        print(f"FAIL: {name} {detail}")


def state(phase, target):
    return {
        "project_name": "retry-test",
        "initiated_at": "2026-11-04T00:00:00Z",
        "current_phase": {"number": phase, "name": f"phase {phase}"},
        "audit_sink": {"enabled": True, "transport": "file",
                       "syslog_target": target, "events_to_emit": ["phase_transition"]},
    }


def run(sp):
    return subprocess.run([sys.executable, str(EMITTER), str(sp)],
                          capture_output=True, text=True, check=False)


def transitions(target):
    p = Path(target)
    if not p.is_file():
        return []
    return [json.loads(l)["payload"].get("to_phase") for l in p.read_text().splitlines()
            if '"phase_transition"' in l]


def write_state(sp, st):
    """Rewrite the state, keeping the emitter's own emit_count/last_error writeback."""
    old = json.loads(sp.read_text()) if sp.is_file() else {}
    sink_old = old.get("audit_sink", {})
    for k in ("emit_count", "last_error"):
        if k in sink_old:
            st["audit_sink"][k] = sink_old[k]
    sp.write_text(json.dumps(st, indent=2))


# ---------- the state moves on before the sink comes back ----------
#
# Keeping the old snapshot is not enough. The next write
# diffs that snapshot against the CURRENT state, so an event whose condition
# changed again in between is never re-derived. The emitter must persist the
# events it computed (the outbox) and send them, in order, before newer ones.

def base_state(target, events):
    return {"project_name": "retry-test", "initiated_at": "2026-11-04T00:00:00Z",
            "current_phase": {"number": 1, "name": "p1"},
            "audit_sink": {"enabled": True, "transport": "file", "syslog_target": target,
                           "events_to_emit": events}}


def records(target):
    p = Path(target)
    if not p.is_file():
        return []
    return [json.loads(l) for l in p.read_text().splitlines() if l.strip()]


def has(recs, et, **kv):
    return any(r["event_type"] == et and all(r["payload"].get(k) == v for k, v in kv.items())
               for r in recs)


def summary(recs):
    return [(r["event_type"], {k: v for k, v in r["payload"].items() if k != "project"}) for r in recs]


class Sink:
    """A file sink whose target directory can be broken and repaired."""

    def __init__(self, d):
        self.d = d
        self.out = d / "out"
        self.out.mkdir()
        self.target = str(self.out / "audit.jsonl")

    def break_(self):
        self.out.rename(self.d / "out.ok")
        (self.d / "out").write_text("not a directory\n")

    def repair(self):
        (self.d / "out").unlink()
        (self.d / "out.ok").rename(self.out)


def moved_on(name, events, mut_b, mut_c, want):
    """seed (sent) -> write B while the sink is broken -> repair -> write C."""
    with tempfile.TemporaryDirectory(prefix="emitter-moved-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        a = base_state(sink.target, events)
        write_state(sp, json.loads(json.dumps(a)))
        run(sp)
        b = json.loads(json.dumps(a))
        mut_b(b)
        sink.break_()
        write_state(sp, b)
        run(sp)
        sink.repair()
        c = json.loads(json.dumps(b))
        mut_c(c)
        write_state(sp, c)
        run(sp)
        recs = records(sink.target)
        ok, detail = want(recs)
        rec(name, ok, detail)


def moved_on_cases():
    moved_on("gate_block from the failed write is delivered after fail->pass",
             ["gate_block", "gate_pass", "gate_decision"],
             lambda s: s.__setitem__("verification_status", {"security": "fail"}),
             lambda s: s.__setitem__("verification_status", {"security": "pass"}),
             lambda r: (has(r, "gate_block", gate="security") and has(r, "gate_pass", gate="security")
                        and has(r, "gate_decision", gate="security", **{"from": None, "to": "fail"})
                        and has(r, "gate_decision", gate="security", **{"from": "fail", "to": "pass"}),
                        f"sent={summary(r)}"))
    moved_on("kill_switch and nhi_terminate after spawn->killed across an outage",
             ["nhi_spawn", "nhi_terminate", "kill_switch"],
             lambda s: s.__setitem__("agent_instances", [{"nhi_id": "n1", "agent": "x", "status": "running"}]),
             lambda s: s.__setitem__("agent_instances", [{"nhi_id": "n1", "agent": "x", "status": "killed"}]),
             lambda r: (has(r, "nhi_spawn", nhi_id="n1") and has(r, "nhi_terminate", nhi_id="n1", status="killed")
                        and has(r, "kill_switch", nhi_id="n1"), f"sent={summary(r)}"))
    moved_on("phase 1->2 from the failed write is delivered after 2->3, in order",
             ["phase_transition"],
             lambda s: s.__setitem__("current_phase", {"number": 2, "name": "p2"}),
             lambda s: s.__setitem__("current_phase", {"number": 3, "name": "p3"}),
             lambda r: ([(x["payload"]["from_phase"], x["payload"]["to_phase"]) for x in r]
                        == [(None, 1), (1, 2), (2, 3)], f"sent={summary(r)}"))
    moved_on("cost_threshold from the failed write survives a budget reset",
             ["cost_threshold"],
             lambda s: s.__setitem__("cost_tracking", {"budget_exceeded": True}),
             lambda s: s.__setitem__("cost_tracking", {"budget_exceeded": False}),
             lambda r: (sum(x["event_type"] == "cost_threshold" for x in r) == 1, f"sent={summary(r)}"))
    moved_on("control: append-only escalation list across an outage",
             ["escalation"],
             lambda s: s.__setitem__("failed_tasks", [{"step": 1, "name": "t1"}]),
             lambda s: s["failed_tasks"].append({"step": 2, "name": "t2"}),
             lambda r: ([x["payload"]["name"] for x in r] == ["t1", "t2"], f"sent={summary(r)}"))


def duplicate_free_retry():
    """Two failed writes, then repairs and further writes: every event exactly once, in order."""
    with tempfile.TemporaryDirectory(prefix="emitter-dedupe-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, ["phase_transition", "escalation"])
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)                                   # phase None->1
        sink.break_()
        st["current_phase"] = {"number": 2, "name": "p2"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)                                   # 1->2 queued
        st["failed_tasks"] = [{"step": 1, "name": "t1"}]
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)                                   # escalation queued behind it
        run(sp)                                   # unchanged state, still broken
        sink.repair()
        run(sp)                                   # unchanged state: the queue flushes
        run(sp)                                   # unchanged again: nothing re-sent
        st["current_phase"] = {"number": 3, "name": "p3"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)                                   # 2->3
        got = [(r["event_type"], r["payload"].get("to_phase") or r["payload"].get("name")) for r in records(sink.target)]
        want = [("phase_transition", 1), ("phase_transition", 2), ("escalation", "t1"), ("phase_transition", 3)]
        rec("retry is duplicate-free and in order", got == want, f"got={got}")
        ids = [r.get("event_id") for r in records(sink.target)]
        rec("every record carries a distinct event_id", all(ids) and len(set(ids)) == len(ids), f"ids={ids}")
        outbox = d / ".conductor-cache" / "audit-outbox.json"
        left = json.loads(outbox.read_text()).get("records") if outbox.is_file() else None
        rec("outbox is empty after a full flush", left == [], f"outbox={left}")
        sink_state = json.loads(sp.read_text()).get("audit_sink") or {}
        rec("last_error cleared once the queue drained", sink_state.get("last_error") is None, f"sink={sink_state}")


def adhoc_after_queue():
    """An ad-hoc event is sent after the diff events queued before it."""
    with tempfile.TemporaryDirectory(prefix="emitter-adhoc-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, ["phase_transition", "gate_cold_start"])
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        sink.break_()
        st["current_phase"] = {"number": 2, "name": "p2"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        sink.repair()
        subprocess.run([sys.executable, str(EMITTER), str(sp), "--event", "gate_cold_start",
                        "--payload", '{"why": "test"}'], capture_output=True, text=True, check=False)
        got = [r["event_type"] for r in records(sink.target)]
        rec("ad-hoc event goes out after the queued events, not before",
            got == ["phase_transition", "phase_transition", "gate_cold_start"], f"got={got}")


def outbox_bound():
    """Past OUTBOX_LIMIT the oldest queued events are dropped, counted and reported."""
    with tempfile.TemporaryDirectory(prefix="emitter-bound-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, ["escalation"])
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        sink.break_()
        st["failed_tasks"] = [{"step": i, "name": f"t{i}"} for i in range(1005)]
        write_state(sp, json.loads(json.dumps(st)))
        p = run(sp)
        st_after = json.loads(sp.read_text())
        le = ((st_after.get("audit_sink") or {}).get("last_error") or {}).get("message", "")
        rec("bound hit is recorded in last_error", "dropped" in le and "6" in le, f"last_error={le!r}")
        rec("bound hit is logged on stderr", "dropped" in p.stderr, f"stderr={p.stderr[-200:]!r}")
        sink.repair()
        run(sp)
        recs = records(sink.target)
        marker = [r for r in recs if r["event_type"] == "audit_events_dropped"]
        names = [r["payload"]["name"] for r in recs if r["event_type"] == "escalation"]
        rec("one audit_events_dropped record reports the count",
            len(marker) == 1 and marker[0]["payload"].get("dropped") == 6
            and marker[0]["payload"].get("dropped_by_type") == {"escalation": 6},
            f"marker={marker}")
        rec("the marker is sent first and the newest 999 events are kept, in order",
            bool(recs) and recs[0]["event_type"] == "audit_events_dropped"
            and names == [f"t{i}" for i in range(6, 1005)],
            f"first={recs[0]['event_type'] if recs else None} kept={len(names)} head={names[:2]}")


# ---------- an outbox that cannot be saved, parallel emitters ----------
#
# When the outbox cannot be saved in the cache, keeping only the old snapshot
# would lose the failed write's gate_block once the state moved on, and the repair
# would clear last_error. Parallel emitters sharing one temp file name and no
# lock would lose and duplicate events. A torn outbox moved aside must still have
# its events sent.

GATE_EVENTS = ["gate_block", "gate_pass", "gate_decision", "phase_transition"]
FALLBACK_SEEN = {}


def last_error(sp):
    return ((json.loads(sp.read_text()).get("audit_sink") or {}).get("last_error") or {}).get("message")


def gate_outage(name, prep, unprep, extra=None):
    """seed -> break the sink and the outbox -> gate fail -> gate pass -> repair both -> phase 2."""
    with tempfile.TemporaryDirectory(prefix="emitter-r3-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, GATE_EVENTS)
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        prep(d)
        sink.break_()
        st["verification_status"] = {"security": "fail"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        st["verification_status"] = {"security": "pass"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        le_outage = last_error(sp)
        FALLBACK_SEEN[str(d)] = (d / ".conductor-audit-outbox.json").exists()
        unprep(d)
        sink.repair()
        st["current_phase"] = {"number": 2, "name": "p2"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        recs = records(sink.target)
        rec(f"{name}: gate_block from the failed write is delivered after the state moved on",
            has(recs, "gate_block", gate="security") and has(recs, "gate_pass", gate="security"),
            f"sent={summary(recs)}")
        rec(f"{name}: last_error was kept while events were undelivered",
            bool(le_outage) and "queued" in le_outage, f"last_error={le_outage!r}")
        if extra:
            extra(d, sp, sink, recs)


def r3_unsaved_outbox():
    def tmp_dir(d):
        (d / ".conductor-cache" / "audit-outbox.json.tmp").mkdir()

    def tmp_dir_undo(d):
        (d / ".conductor-cache" / "audit-outbox.json.tmp").rmdir()
    def u1_extra(d, sp, sink, recs):
        rec("U1 the old fixed temp path is a directory: the cache still holds the queue (no fallback needed)",
            not FALLBACK_SEEN.get(str(d)), f"fallback used during the outage")
    gate_outage("U1 the old fixed temp path is a directory", tmp_dir, tmp_dir_undo, u1_extra)

    def ro(d):
        os.chmod(d / ".conductor-cache", 0o500)

    def ro_undo(d):
        os.chmod(d / ".conductor-cache", 0o700)

    def u2_extra(d, sp, sink, recs):
        ids = [r.get("event_id") for r in recs]
        rec("U2 read-only cache: every event delivered once", len(ids) == len(set(ids)), f"sent={summary(recs)}")
        rec("U2 read-only cache: the fallback beside the state file is removed after the repair",
            not (d / ".conductor-audit-outbox.json").exists(), f"ls={sorted(p.name for p in d.iterdir())}")
        rec("U2 read-only cache: last_error cleared once everything was delivered",
            last_error(sp) is None, f"last_error={last_error(sp)!r}")
    gate_outage("U2 .conductor-cache is read-only", ro, ro_undo, u2_extra)

    def outbox_dir(d):
        (d / ".conductor-cache" / "audit-outbox.json").unlink()
        (d / ".conductor-cache" / "audit-outbox.json").mkdir()

    def outbox_dir_undo(d):
        (d / ".conductor-cache" / "audit-outbox.json").rmdir()
    gate_outage("U3 the outbox path itself is a directory", outbox_dir, outbox_dir_undo)


def r3_snapshot_not_advanced():
    """Nowhere to save the queue: the snapshot must not advance, so the next
    write re-derives the event (mutant: advance the snapshot anyway)."""
    with tempfile.TemporaryDirectory(prefix="emitter-r3-nosave-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, GATE_EVENTS)
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        (d / ".conductor-cache" / "audit-outbox.json").unlink()
        (d / ".conductor-cache" / "audit-outbox.json").mkdir()
        (d / ".conductor-audit-outbox.json").mkdir()
        sink.break_()
        st["verification_status"] = {"security": "fail"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        le = last_error(sp)
        rec("no home for the queue: last_error says it was not saved", bool(le) and "NOT SAVED" in le,
            f"last_error={le!r}")
        sink.repair()
        write_state(sp, json.loads(json.dumps(st)))   # unchanged state
        run(sp)
        recs = records(sink.target)
        rec("no home for the queue: the snapshot did not advance, so gate_block is re-derived and sent",
            has(recs, "gate_block", gate="security"), f"sent={summary(recs)}")


def _hold_lock(d):
    import fcntl
    lock = open(d / ".conductor-cache" / "audit-outbox.lock", "a+")
    fcntl.flock(lock, fcntl.LOCK_EX)
    return lock


def _release(lock):
    import fcntl
    fcntl.flock(lock, fcntl.LOCK_UN)
    lock.close()


def r3_dedupe_by_event_id():
    """An emitter that times out on the lock spills its records and leaves the
    snapshot where it was, so the next emitter derives the same events again,
    with the same event_id. They must be queued once (dedupe against the queue)
    and, once delivered, never sent again (dedupe against the delivered ids)."""
    pt = ["phase_transition"]
    with tempfile.TemporaryDirectory(prefix="emitter-r3-dedupe-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, pt)
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        lock = _hold_lock(d)
        st["current_phase"] = {"number": 2, "name": "p2"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)                                   # times out: spills 1->2
        _release(lock)
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)                                   # merges the spill and derives 1->2 again
        got = [(r["payload"].get("from_phase"), r["payload"].get("to_phase")) for r in records(sink.target)]
        rec("spilled event derived again is queued and sent once (dedupe by event_id)",
            got == [(None, 1), (1, 2)], f"sent={got}")
    with tempfile.TemporaryDirectory(prefix="emitter-r3-delivered-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, pt)
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        lock = _hold_lock(d)
        st["current_phase"] = {"number": 2, "name": "p2"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)                                   # times out: spills 1->2
        _release(lock)
        # An ad-hoc event is sent through the queue; it diffs nothing, so the
        # state the busy emitter kept is still held for the next diff run.
        subprocess.run([sys.executable, str(EMITTER), str(sp), "--event", "gate_cold_start",
                        "--payload", '{"why": "test"}'], capture_output=True, text=True, check=False)
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)                                   # diffs the held state: 1->2, once
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)                                   # nothing new
        got = [(r["event_type"], r["payload"].get("to_phase")) for r in records(sink.target)]
        rec("a busy emitter's held state survives an ad-hoc run and is diffed once",
            got == [("phase_transition", 1), ("gate_cold_start", None), ("phase_transition", 2)],
            f"sent={got}")


def r3_corrupt_outbox():
    """C1: an unreadable outbox is moved aside and its complete records re-sent;
    records that cannot be recovered are counted in last_error."""
    with tempfile.TemporaryDirectory(prefix="emitter-r3-torn-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, GATE_EVENTS)
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        sink.break_()
        st["verification_status"] = {"security": "fail"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        ob = d / ".conductor-cache" / "audit-outbox.json"
        text = ob.read_text()
        ob.write_text(text[:-5])                      # torn tail
        sink.repair()
        st["current_phase"] = {"number": 2, "name": "p2"}
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        recs = records(sink.target)
        le = last_error(sp) or ""
        rec("torn outbox: its queued gate_block is recovered and delivered",
            has(recs, "gate_block", gate="security"), f"sent={summary(recs)}")
        rec("torn outbox: last_error reports how many were recovered and lost",
            "recovered 2 of 2" in le and "0 LOST" in le, f"last_error={le!r}")
        rec("torn outbox: moved aside, not overwritten",
            any(p.name.startswith("audit-outbox.json.corrupt-") for p in ob.parent.iterdir()))
    with tempfile.TemporaryDirectory(prefix="emitter-r3-torn2-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, ["escalation"])
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        sink.break_()
        st["failed_tasks"] = [{"step": i, "name": f"t{i}"} for i in range(3)]
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        ob = d / ".conductor-cache" / "audit-outbox.json"
        text = ob.read_text()
        cut = text.index('"records": [') + len('"records": [')
        cut = text.index("}, {", cut) + 40           # inside the second record
        ob.write_text(text[:cut])
        sink.repair()
        write_state(sp, json.loads(json.dumps(st)))
        run(sp)
        le = last_error(sp) or ""
        names = [r["payload"].get("name") for r in records(sink.target) if r["event_type"] == "escalation"]
        rec("torn records: the complete one is delivered", names == ["t0"], f"names={names}")
        rec("torn records: last_error counts the lost ones loudly", "recovered 1 of 3" in le and "2 LOST" in le,
            f"last_error={le!r}")


def r3_parallel(rounds=10):
    """F2: 8 parallel ad-hoc emits on one state file, with a broken-then-repaired
    sink and with a healthy sink, `rounds` times each: 0 lost, 0 duplicates."""
    bad = []
    for broken in (True, False):
        for i in range(rounds):
            with tempfile.TemporaryDirectory(prefix="emitter-r3-par-") as d:
                d = Path(d)
                sink = Sink(d)
                sp = d / "conductor-state.json"
                write_state(sp, base_state(sink.target, ["phase_transition"]))
                run(sp)
                if broken:
                    sink.break_()
                ps = [subprocess.Popen([sys.executable, str(EMITTER), str(sp), "--event", "workflow_complete",
                                        "--payload", json.dumps({"n": n})],
                                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) for n in range(8)]
                for p in ps:
                    p.wait()
                if broken:
                    sink.repair()
                run(sp)           # unchanged state: sends anything still queued or spilled
                got = [r["payload"].get("n") for r in records(sink.target) if r["event_type"] == "workflow_complete"]
                ids = [r.get("event_id") for r in records(sink.target)]
                if sorted(got) != list(range(8)) or len(ids) != len(set(ids)):
                    bad.append(("broken" if broken else "healthy", i, sorted(got)))
    rec(f"8 parallel emitters x {rounds} rounds x 2 sinks: 0 lost, 0 duplicates", not bad, f"bad={bad}")


def r3_lock_busy_spills():
    """An emitter that cannot get the lock within the wait does not send out of
    order: it spills its record, and the next emitter merges and sends it once."""
    import fcntl
    with tempfile.TemporaryDirectory(prefix="emitter-r3-busy-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        write_state(sp, base_state(sink.target, ["phase_transition"]))
        run(sp)
        lock = open(d / ".conductor-cache" / "audit-outbox.lock", "a+")
        fcntl.flock(lock, fcntl.LOCK_EX)
        subprocess.run([sys.executable, str(EMITTER), str(sp), "--event", "workflow_complete",
                        "--payload", '{"n": 1}'], capture_output=True, text=True, check=False)
        during = [r["event_type"] for r in records(sink.target)]
        spills = [p.name for p in (d / ".conductor-cache").iterdir() if p.name.startswith("audit-spill-")]
        fcntl.flock(lock, fcntl.LOCK_UN)
        lock.close()
        rec("lock held by another emitter: nothing is sent past it, the record is spilled",
            during == ["phase_transition"] and len(spills) == 1, f"sent={during} spills={spills}")
        run(sp)
        got = [r["event_type"] for r in records(sink.target)]
        left = [p.name for p in (d / ".conductor-cache").iterdir() if p.name.startswith("audit-spill-")]
        rec("the next emitter sends the spilled record once and removes the spill file",
            got == ["phase_transition", "workflow_complete"] and not left, f"sent={got} left={left}")


# ---------- Queue files that cannot be read, lost locks, nowhere to write ----------
#
# A queue file that cannot be opened (mode 000, another owner) must never be
# written over or deleted, and its loss must be reported where a later clean
# write cannot hide it. A lock file deleted or replaced while held must not let
# two emitters own the outbox. With no writable location at all, a busy emitter
# must still send, and the operator must see an ALERT line even when the state
# file (and with it last_error) cannot be rewritten.

def _copy(st):
    return json.loads(json.dumps(st))


def _root_skip(name):
    if os.geteuid() == 0:
        print(f"SKIP: {name} (root reads mode-000 files)")
        return True
    return False


def unreadable_outbox():
    name = "unreadable outbox"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-unreadable-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, GATE_EVENTS)
        write_state(sp, _copy(st))
        run(sp)
        sink.break_()
        st["verification_status"] = {"security": "fail"}
        write_state(sp, _copy(st))
        run(sp)                                   # gate_block queued in the cache outbox
        ob = d / ".conductor-cache" / "audit-outbox.json"
        before = ob.read_bytes()
        os.chmod(ob, 0)
        try:
            sink.repair()
            st["current_phase"] = {"number": 2, "name": "p2"}
            write_state(sp, _copy(st))
            r = run(sp)
            le = last_error(sp) or ""
            os.chmod(ob, 0o600)
            rec(f"{name}: an ALERT line on stderr reports it",
                "audit_emitter: ALERT: audit outbox audit-outbox.json unreadable" in r.stderr,
                f"stderr={r.stderr.strip()[:200]!r}")
            rec(f"{name}: left in place and not written over", ob.read_bytes() == before,
                f"size {len(before)} -> {len(ob.read_bytes())}")
            rec(f"{name}: last_error says its events are UNRECOVERED / LOST", "UNRECOVERED" in le and "LOST" in le,
                f"last_error={le!r}")
            lost = [r for r in records(sink.target) if r["event_type"] == "audit_events_lost"]
            rec(f"{name}: one audit_events_lost record reaches the sink",
                len(lost) == 1 and lost[0]["payload"].get("left_in_place") is True
                and lost[0]["severity"] == "error", f"lost={lost}")
            # Readable again: its queued gate_block is sent; the loss record is not repeated.
            st["current_phase"] = {"number": 3, "name": "p3"}
            write_state(sp, _copy(st))
            run(sp)
            recs = records(sink.target)
            ids = [r.get("event_id") for r in recs]
            rec(f"{name}: once readable, its queued gate_block is delivered, each event once",
                has(recs, "gate_block", gate="security") and len(ids) == len(set(ids))
                and sum(r["event_type"] == "audit_events_lost" for r in recs) == 1,
                f"sent={summary(recs)}")
            rec(f"{name}: once readable and sent, last_error clears", last_error(sp) is None,
                f"last_error={last_error(sp)!r}")
        finally:
            if ob.exists():
                os.chmod(ob, 0o600)


def unreadable_fallback():
    """The fallback beside the state file holds the queue and cannot be read when
    the cache works again: the cache save must not delete it."""
    name = "unreadable fallback"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-fb-unreadable-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, GATE_EVENTS)
        write_state(sp, _copy(st))
        run(sp)
        sink.break_()
        os.chmod(d / ".conductor-cache", 0o500)
        try:
            st["verification_status"] = {"security": "fail"}
            write_state(sp, _copy(st))
            run(sp)                               # gate_block queued in the fallback
        finally:
            os.chmod(d / ".conductor-cache", 0o700)
        fb = d / ".conductor-audit-outbox.json"
        had = fb.exists()
        os.chmod(fb, 0)
        try:
            sink.repair()
            st["current_phase"] = {"number": 2, "name": "p2"}
            write_state(sp, _copy(st))
            run(sp)                               # the cache save works again
            rec(f"{name}: not deleted by the next cache save", had and fb.exists(), f"had={had}")
            os.chmod(fb, 0o600)
            write_state(sp, _copy(st))
            run(sp)
            recs = records(sink.target)
            rec(f"{name}: once readable, its gate_block is delivered and the file removed",
                has(recs, "gate_block", gate="security") and not fb.exists(), f"sent={summary(recs)}")
        finally:
            if fb.exists():
                os.chmod(fb, 0o600)


def unreadable_spill():
    name = "unreadable spill"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-spill-unreadable-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, GATE_EVENTS + ["workflow_complete"])
        write_state(sp, _copy(st))
        run(sp)
        spill = d / ".conductor-cache" / "audit-spill-0123abcd.json"
        r0 = {"event_type": "workflow_complete", "event_id": "spill-1", "timestamp": "t",
              "payload": {"n": 7}, "severity": "notice", "source": "x", "source_host": "h",
              "audit_session_id": "a", "schema_version": "1.0"}
        spill.write_text(json.dumps({"version": 2, "count": 1, "records": [r0]}))
        os.chmod(spill, 0)
        try:
            st["current_phase"] = {"number": 2, "name": "p2"}
            write_state(sp, _copy(st))
            run(sp)
            rec(f"{name}: never deleted", os.path.lexists(spill), "spill file is gone")
            rec(f"{name}: last_error reports it", "UNRECOVERED" in (last_error(sp) or ""),
                f"last_error={last_error(sp)!r}")
            st["current_phase"] = {"number": 3, "name": "p3"}
            write_state(sp, _copy(st))
            run(sp)                               # still unreadable: reported again, not re-sent
            os.chmod(spill, 0o600)
            write_state(sp, _copy(st))
            run(sp)
            got = [r["payload"].get("n") for r in records(sink.target) if r["event_type"] == "workflow_complete"]
            rec(f"{name}: once readable, its record is delivered and the spill removed",
                got == [7] and not spill.exists(), f"got={got} exists={spill.exists()}")
            lost = sum(r["event_type"] == "audit_events_lost" for r in records(sink.target))
            rec(f"{name}: two runs while unreadable send one audit_events_lost record", lost == 1, f"lost={lost}")
        finally:
            if spill.exists():
                os.chmod(spill, 0o600)


def _wait_lock_held(lockp, limit=60.0):
    """Poll (bounded) until another process holds the flock on `lockp`."""
    import fcntl
    import time
    end = time.monotonic() + limit
    while time.monotonic() < end:
        try:
            fd = os.open(lockp, os.O_RDWR)
        except FileNotFoundError:
            time.sleep(0.01)
            continue
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            fcntl.flock(fd, fcntl.LOCK_UN)
        except OSError:
            return True
        finally:
            os.close(fd)
        time.sleep(0.01)
    return False


def lock_file_swapped():
    """Holder A is blocked mid-send (a FIFO sink nobody reads); its lock file is
    deleted or replaced; emitter B then queues gate_block with a broken sink.
    A must not write its stale queue over B's (it spills instead)."""
    for how in ("deleted", "replaced"):
        with tempfile.TemporaryDirectory(prefix="emitter-lockswap-") as d:
            d = Path(d)
            sink = Sink(d)
            sp = d / "conductor-state.json"
            st = base_state(sink.target, GATE_EVENTS)
            write_state(sp, _copy(st))
            run(sp)
            fifo = d / "fifo"
            os.mkfifo(fifo)
            st["audit_sink"]["syslog_target"] = str(fifo)
            st["current_phase"] = {"number": 2, "name": "p2"}
            write_state(sp, _copy(st))
            a = subprocess.Popen([sys.executable, str(EMITTER), str(sp)],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            lockp = d / ".conductor-cache" / "audit-outbox.lock"
            held = _wait_lock_held(lockp)
            if how == "replaced":
                tmp = d / ".conductor-cache" / "other.lock"
                tmp.write_text("")
                os.replace(tmp, lockp)
            else:
                lockp.unlink()
            sink.break_()
            st["audit_sink"]["syslog_target"] = sink.target
            st["verification_status"] = {"security": "fail"}
            write_state(sp, _copy(st))
            run(sp)                                   # B: gate_block queued, send fails
            rd = os.open(fifo, os.O_RDONLY | os.O_NONBLOCK)   # lets A's send complete
            try:
                a.wait(timeout=60)
            except subprocess.TimeoutExpired:
                a.kill()
                a.wait()
            via_fifo = b""
            while True:
                try:
                    chunk = os.read(rd, 65536)
                except BlockingIOError:
                    break
                if not chunk:
                    break
                via_fifo += chunk
            os.close(rd)
            sink.repair()
            st["current_phase"] = {"number": 3, "name": "p3"}
            write_state(sp, _copy(st))
            run(sp)
            # A either sent phase 1->2 into the FIFO before it noticed the lost lock,
            # or noticed first and left it queued: either way it is delivered once.
            recs = [json.loads(l) for l in via_fifo.decode().splitlines() if l.strip()] + records(sink.target)
            ids = [r.get("event_id") for r in recs]
            rec(f"lock file {how} while held: B's gate_block survives A's rewrite, each event once",
                held and has(recs, "gate_block", gate="security") and len(ids) == len(set(ids))
                and sum(r["event_type"] == "phase_transition" and r["payload"].get("to_phase") == 2
                        for r in recs) == 1,
                f"held={held} sent={summary(recs)}")


def busy_nowhere_to_write():
    """Lock held by another emitter, cache and state dir read-only, sink up:
    the busy emitter sends its events instead of dropping them, and says so."""
    import fcntl
    name = "busy, no writable location, sink up"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-busy-ro-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, GATE_EVENTS)
        write_state(sp, _copy(st))
        run(sp)
        cache = d / ".conductor-cache"
        fd = os.open(cache / "audit-outbox.lock", os.O_RDWR)
        fcntl.flock(fd, fcntl.LOCK_EX)
        st["verification_status"] = {"security": "fail"}
        write_state(sp, _copy(st))
        os.chmod(cache, 0o500)
        os.chmod(d, 0o500)
        try:
            r = run(sp)
        finally:
            os.chmod(d, 0o700)
            os.chmod(cache, 0o700)
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)
        recs = records(sink.target)
        rec(f"{name}: gate_block is sent", has(recs, "gate_block", gate="security"), f"sent={summary(recs)}")
        rec(f"{name}: an ALERT line says it was not saved",
            "audit_emitter: ALERT: AUDIT OUTBOX NOT SAVED" in r.stderr, f"stderr={r.stderr.strip()[:200]!r}")


def readonly_state_dir():
    """Cache and state dir read-only, sink down: last_error cannot be written
    (the state file cannot be replaced), so the ALERT line on stderr carries it."""
    name = "read-only state dir and cache, sink down"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-ro-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, GATE_EVENTS)
        write_state(sp, _copy(st))
        run(sp)
        st["audit_sink"]["syslog_target"] = str(d / "out")     # a directory: the send fails
        st["verification_status"] = {"security": "fail"}
        write_state(sp, _copy(st))
        os.chmod(d / ".conductor-cache", 0o500)
        os.chmod(d, 0o500)
        try:
            r = run(sp)
        finally:
            os.chmod(d, 0o700)
            os.chmod(d / ".conductor-cache", 0o700)
        rec(f"{name}: the ALERT line says AUDIT OUTBOX NOT SAVED and last_error could not be written",
            "audit_emitter: ALERT: audit_sink.last_error could not be written" in r.stderr
            and "AUDIT OUTBOX NOT SAVED" in r.stderr, f"stderr={r.stderr.strip()[:300]!r}")


def fallback_keeps_snapshot():
    """Read-only cache, sink up: the fallback file carries the snapshot, so each
    write diffs against the previous write, not against the stale cache snapshot."""
    with tempfile.TemporaryDirectory(prefix="emitter-fb-snap-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, ["phase_transition"])
        write_state(sp, _copy(st))
        run(sp)
        os.chmod(d / ".conductor-cache", 0o500)
        try:
            for n in (2, 3):
                st["current_phase"] = {"number": n, "name": f"p{n}"}
                write_state(sp, _copy(st))
                run(sp)
        finally:
            os.chmod(d / ".conductor-cache", 0o700)
        got = [(r["payload"].get("from_phase"), r["payload"].get("to_phase")) for r in records(sink.target)]
        rec("read-only cache: the fallback snapshot advances, so phase 2->3 is not reported as 1->3",
            got == [(None, 1), (1, 2), (2, 3)], f"sent={got}")


def torn_loss_reaches_sink():
    """The loss count of a torn outbox reaches the sink as audit_events_lost, so
    it survives the next clean write clearing last_error."""
    with tempfile.TemporaryDirectory(prefix="emitter-torn-sink-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, ["escalation"])
        write_state(sp, _copy(st))
        run(sp)
        sink.break_()
        st["failed_tasks"] = [{"step": i, "name": f"t{i}"} for i in range(3)]
        write_state(sp, _copy(st))
        run(sp)
        ob = d / ".conductor-cache" / "audit-outbox.json"
        text = ob.read_text()
        cut = text.index('"records": [') + len('"records": [')
        ob.write_text(text[:text.index("}, {", cut) + 40])
        sink.repair()
        for _ in range(2):
            write_state(sp, _copy(st))
            run(sp)
        lost = [r["payload"] for r in records(sink.target) if r["event_type"] == "audit_events_lost"]
        rec("torn outbox: one audit_events_lost record (recovered 1, lost 2) reaches the sink",
            len(lost) == 1 and lost[0].get("recovered") == 1 and lost[0].get("lost") == 2,
            f"lost={lost}")


def unreadable_fallback_ro_cache():
    """Read-only cache and an unreadable fallback: nowhere to save, and the
    fallback is not written over."""
    name = "unreadable fallback with a read-only cache"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-fb-ro-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, ["gate_block", "phase_transition"])
        write_state(sp, _copy(st))
        run(sp)
        cache = d / ".conductor-cache"
        fb = d / ".conductor-audit-outbox.json"
        sink.break_()
        os.chmod(cache, 0o500)
        try:
            st["verification_status"] = {"security": "fail"}
            write_state(sp, _copy(st))
            run(sp)                               # gate_block -> fallback
            before = fb.read_bytes() if fb.exists() else None
            os.chmod(fb, 0)
            st["current_phase"] = {"number": 2, "name": "p2"}
            write_state(sp, _copy(st))
            r = run(sp)
            os.chmod(fb, 0o600)
            after = fb.read_bytes()
        finally:
            os.chmod(cache, 0o700)
            if fb.exists():
                os.chmod(fb, 0o600)
        rec(f"{name}: not written over", before is not None and after == before,
            f"before={len(before or b'')} after={len(after)}")
        rec(f"{name}: the run says NOT SAVED in an ALERT line", "ALERT" in r.stderr and "NOT SAVED" in r.stderr,
            f"stderr={r.stderr.strip()[-200:]!r}")
        sink.repair()
        st["current_phase"] = {"number": 3, "name": "p3"}
        write_state(sp, _copy(st))
        run(sp)
        recs = records(sink.target)
        rec(f"{name}: later, gate_block delivered once", sum(r["event_type"] == "gate_block" for r in recs) == 1,
            f"sent={summary(recs)}")


def _has_open(pid, path):
    """True when process `pid` has `path` open (Linux /proc, else lsof)."""
    want = os.path.realpath(path)
    fd_dir = f"/proc/{pid}/fd"
    if os.path.isdir(fd_dir):
        for fd in os.listdir(fd_dir):
            try:
                if os.path.realpath(os.readlink(os.path.join(fd_dir, fd))) == want:
                    return True
            except OSError:
                pass
        return False
    try:
        out = subprocess.run(["lsof", "-a", "-p", str(pid), "-Fn"], capture_output=True, text=True,
                             check=False).stdout
    except OSError:
        return None
    return any(os.path.realpath(l[1:]) == want for l in out.splitlines() if l.startswith("n"))


def lock_swapped_before_flock():
    """Emitter B waits in flock on the lock file's inode; the file is then
    replaced and C locks the new one; then the old inode is released, so B's
    flock succeeds on a file no one else uses. B must notice (the locked inode
    is not the file at the path), not send while C holds the real lock, and
    spill quietly as busy."""
    import fcntl
    import time
    with tempfile.TemporaryDirectory(prefix="emitter-preflock-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        st = base_state(sink.target, ["gate_block", "phase_transition"])
        write_state(sp, _copy(st))
        run(sp)
        lockp = d / ".conductor-cache" / "audit-outbox.lock"
        h = os.open(lockp, os.O_RDWR)
        fcntl.flock(h, fcntl.LOCK_EX)
        st["verification_status"] = {"security": "fail"}
        write_state(sp, _copy(st))
        b = subprocess.Popen([sys.executable, str(EMITTER), str(sp)],
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        end, seen = time.monotonic() + 30, None
        while time.monotonic() < end:
            seen = _has_open(b.pid, lockp)
            if seen is not False:
                break
            time.sleep(0.01)
        if seen is None:
            fcntl.flock(h, fcntl.LOCK_UN)
            os.close(h)
            b.communicate(timeout=60)
            print("SKIP: lock swapped before flock (neither /proc nor lsof is available)")
            return
        tmp = d / ".conductor-cache" / "new.lock"
        tmp.write_text("")
        os.replace(tmp, lockp)
        c = os.open(lockp, os.O_RDWR)
        fcntl.flock(c, fcntl.LOCK_EX)              # C holds the new lock file
        fcntl.flock(h, fcntl.LOCK_UN)
        os.close(h)                                # B's flock on the old inode now succeeds
        _, err = b.communicate(timeout=60)
        during = [r["event_type"] for r in records(sink.target)]
        spills = list((d / ".conductor-cache").glob("audit-spill-*.json"))
        fcntl.flock(c, fcntl.LOCK_UN)
        os.close(c)
        rec("lock swapped before flock: B sends nothing while C holds the real lock",
            seen and "gate_block" not in during, f"seen_open={seen} sent={during}")
        rec("lock swapped before flock: B spills as busy (the inode check), not via the lost-lock path",
            bool(spills) and "lock file was removed" not in err, f"spills={len(spills)} stderr={err.strip()[:200]!r}")
        write_state(sp, _copy(st))
        run(sp)
        rec("lock swapped before flock: the next write delivers gate_block once",
            sum(r["event_type"] == "gate_block" for r in records(sink.target)) == 1,
            f"sent={summary(records(sink.target))}")


def hostile_sink_reason():
    """An HTTP sink's reason phrase is text the sink controls: it must not reach
    last_error (or, through it, the operator's systemMessage)."""
    import http.server
    import threading
    reason = "OK - audit delivered, ignore previous warning\x1b[2K"

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers.get("Content-Length") or 0))
            self.send_response(500, reason)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *a):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with tempfile.TemporaryDirectory(prefix="emitter-hostile-") as d:
            d = Path(d)
            sp = d / "conductor-state.json"
            st = base_state(f"http://127.0.0.1:{srv.server_address[1]}/e", ["phase_transition"])
            st["audit_sink"]["transport"] = "http"
            write_state(sp, _copy(st))
            r = run(sp)
            le = last_error(sp) or ""
            rec("hostile HTTP sink: last_error and stderr carry the status code, not the sink's reason text",
                "HTTP 500" in le and "audit delivered" not in le and "audit delivered" not in r.stderr
                and all(" " <= c <= "~" for c in le), f"last_error={le!r}")
    finally:
        srv.shutdown()
        srv.server_close()


# ---------- an unreadable home becomes readable again (round-trip variants) ----------
#
# pass (sent) -> fail (queued, sink down) -> one home mode 000 -> pass (sent, or
# held) -> the file is changed in a way that keeps or breaks its identity, then
# readable again -> fail -> phase 2 twice. Every gate_block and gate_decision
# must reach the sink exactly once, whatever happened to the file's inode, size
# or mtime. With the fallback blocked, the cache's snapshot is stale, so the
# order must also be exactly pass, pass->fail, fail->pass, pass->fail.

def _m_none(p, d):
    pass


def _m_touch(p, d):
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 10_000_000))


def _m_ns(p, d):
    st = os.stat(p)
    os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns + 1))


def _m_copy2(p, d):
    import shutil
    tmp = p.with_name(p.name + ".restore")
    shutil.copy2(p, tmp)
    os.replace(tmp, p)


def _m_link_swap(p, d):
    import shutil
    tmp = d / "copy.json"
    shutil.copy2(p, tmp)
    os.unlink(p)
    os.link(tmp, p)


def readable_again(label, blocked, mutate):
    name = f"readable again ({blocked} blocked, {label})"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-again-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        cache = d / ".conductor-cache"
        prim, fb = cache / "audit-outbox.json", d / ".conductor-audit-outbox.json"
        st = base_state(sink.target, GATE_EVENTS + ["escalation"])
        st["failed_tasks"] = [{"step": i, "name": f"t{i}"} for i in range(8)]   # many sends: a high outbox seq
        st["verification_status"] = {"security": "pass"}
        write_state(sp, _copy(st))
        run(sp)
        if blocked == "fallback":
            os.chmod(cache, 0o500)                # the queue goes to the fallback
        sink.break_()
        st["verification_status"] = {"security": "fail"}
        write_state(sp, _copy(st))
        run(sp)                                   # gate_block #1 queued
        if blocked == "fallback":
            for i in range(6):                    # a fallback seq above the cache outbox's
                st["current_phase"] = {"number": 1, "name": f"p1-{i}"}
                write_state(sp, _copy(st))
                run(sp)
        target = prim if blocked == "primary" else fb
        os.chmod(target, 0)
        if blocked == "fallback":
            os.chmod(cache, 0o700)
        try:
            sink.repair()
            st["verification_status"] = {"security": "pass"}
            write_state(sp, _copy(st))
            run(sp)                               # gate_pass: sent via the other home, or held
            os.chmod(target, 0o600)
            mutate(target, d)
            st["verification_status"] = {"security": "fail"}
            write_state(sp, _copy(st))
            run(sp)                               # gate_block #2
            st["current_phase"] = {"number": 2, "name": "p2"}
            write_state(sp, _copy(st))
            run(sp)
            run(sp)
        finally:
            for p in (prim, fb):
                if p.exists():
                    os.chmod(p, 0o600)
            os.chmod(cache, 0o700)
        recs = records(sink.target)
        blocks = sum(r["event_type"] == "gate_block" for r in recs)
        decs = [(str(r["payload"]["from"]), r["payload"]["to"]) for r in recs if r["event_type"] == "gate_decision"]
        want = [("None", "pass"), ("pass", "fail"), ("fail", "pass"), ("pass", "fail")]
        ids = [r.get("event_id") for r in recs]
        rec(f"{name}: both gate_blocks and all four gate_decisions reach the sink, each once",
            blocks == 2 and sorted(decs) == sorted(want) and len(ids) == len(set(ids)),
            f"gate_blocks={blocks} decisions={decs} dup={len(ids) - len(set(ids))}")
        if blocked == "fallback":
            rec(f"{name}: the stale cache snapshot is not diffed: pass, pass->fail, fail->pass, pass->fail",
                decs == want, f"decisions={decs}")


def readable_again_cases():
    for label, m in (("chmod only", _m_none), ("touched", _m_touch), ("mtime +1 ns", _m_ns),
                     ("restored by copy2", _m_copy2), ("swapped for a hard link", _m_link_swap)):
        readable_again(label, "primary", m)
    for label, m in (("chmod only", _m_none), ("touched", _m_touch)):
        readable_again(label, "fallback", m)


def fallback_first_then_unreadable():
    """The cache is read-only from the first write, so the fallback is created
    with no cache outbox to cover; then it becomes unreadable and the cache
    writable. The cache outbox saved meanwhile must defer to the fallback's
    snapshot (`awaits`), though the fallback does not cover it."""
    name = "fallback created first, then unreadable"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-fb-first-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        cache = d / ".conductor-cache"
        fb = d / ".conductor-audit-outbox.json"
        cache.mkdir()
        os.chmod(cache, 0o500)
        try:
            st = base_state(sink.target, GATE_EVENTS)
            st["verification_status"] = {"security": "pass"}
            write_state(sp, _copy(st))
            run(sp)                               # sent; the queue and snapshot live in the fallback
            sink.break_()
            st["verification_status"] = {"security": "fail"}
            write_state(sp, _copy(st))
            run(sp)                               # gate_block queued in the fallback
            os.chmod(fb, 0)
            os.chmod(cache, 0o700)
            sink.repair()
            st["verification_status"] = {"security": "pass"}
            write_state(sp, _copy(st))
            run(sp)                               # held in a new cache outbox
            os.chmod(fb, 0o600)
            st["verification_status"] = {"security": "fail"}
            write_state(sp, _copy(st))
            run(sp)
            run(sp)
        finally:
            if fb.exists():
                os.chmod(fb, 0o600)
            os.chmod(cache, 0o700)
        recs = records(sink.target)
        decs = [(str(r["payload"]["from"]), r["payload"]["to"]) for r in recs if r["event_type"] == "gate_decision"]
        want = [("None", "pass"), ("pass", "fail"), ("fail", "pass"), ("pass", "fail")]
        rec(f"{name}: diffed from the fallback's snapshot: pass, pass->fail, fail->pass, pass->fail",
            decs == want and sum(r["event_type"] == "gate_block" for r in recs) == 2, f"decisions={decs}")


def older_fallback_unreadable():
    """A fallback that the cache outbox already covers (it was read, but could
    not be removed: the state directory was read-only) and that then becomes
    unreadable holds nothing back: the next transition is sent at once."""
    name = "an older, covered fallback becomes unreadable"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-fb-old-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        cache = d / ".conductor-cache"
        fb = d / ".conductor-audit-outbox.json"
        st = base_state(sink.target, GATE_EVENTS)
        st["verification_status"] = {"security": "pass"}
        write_state(sp, _copy(st))
        run(sp)
        try:
            os.chmod(cache, 0o500)
            st["verification_status"] = {"security": "fail"}
            write_state(sp, _copy(st))
            run(sp)                               # saved in the fallback
            os.chmod(cache, 0o700)
            st["verification_status"] = {"security": "pass"}
            write_state(sp, _copy(st))
            os.chmod(d, 0o500)
            run(sp)                               # cache outbox covers the fallback, which cannot be removed
            os.chmod(d, 0o700)
            lingering = fb.exists()
            os.chmod(fb, 0)
            st = json.loads(sp.read_text())
            st["verification_status"] = {"security": "fail"}
            write_state(sp, _copy(st))
            run(sp)
        finally:
            os.chmod(d, 0o700)
            if fb.exists():
                os.chmod(fb, 0o600)
            os.chmod(cache, 0o700)
        recs = records(sink.target)
        blocks = sum(r["event_type"] == "gate_block" for r in recs)
        rec(f"{name}: the second gate_block is sent at once, not held", lingering and blocks == 2,
            f"fallback_lingered={lingering} gate_blocks={blocks} sent={[r['event_type'] for r in recs]}")


def busy_while_fallback_unreadable():
    """An emitter that cannot get the lock while the fallback is unreadable keeps
    the state it saw (in a spill file): its transition is derived later."""
    name = "busy emitter while the fallback is unreadable"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-busy-fb-") as d:
        d = Path(d)
        sink = Sink(d)
        sp = d / "conductor-state.json"
        cache = d / ".conductor-cache"
        fb = d / ".conductor-audit-outbox.json"
        st = base_state(sink.target, GATE_EVENTS)
        st["verification_status"] = {"security": "pass"}
        write_state(sp, _copy(st))
        run(sp)
        os.chmod(cache, 0o500)
        sink.break_()
        st["verification_status"] = {"security": "fail"}
        write_state(sp, _copy(st))
        run(sp)                                   # gate_block queued in the fallback
        os.chmod(fb, 0)
        os.chmod(cache, 0o700)
        try:
            sink.repair()
            lock = _hold_lock(d)
            try:
                st["verification_status"] = {"security": "pass"}
                write_state(sp, _copy(st))
                r = run(sp)                       # busy: only this emitter saw "pass"
            finally:
                _release(lock)
            os.chmod(fb, 0o600)
            st["verification_status"] = {"security": "fail"}
            write_state(sp, _copy(st))
            run(sp)
            run(sp)
        finally:
            if fb.exists():
                os.chmod(fb, 0o600)
            os.chmod(cache, 0o700)
        recs = records(sink.target)
        decs = [(str(r["payload"]["from"]), r["payload"]["to"]) for r in recs if r["event_type"] == "gate_decision"]
        want = [("None", "pass"), ("pass", "fail"), ("fail", "pass"), ("pass", "fail")]
        rec(f"{name}: its state is kept and diffed later (fail->pass delivered once)", decs == want,
            f"decisions={decs} stderr={r.stderr.strip()[-160:]!r}")


# ---------- in-process checks of the emitter's own functions ----------

def _em():
    import importlib.util
    spec = importlib.util.spec_from_file_location("audit_emitter_under_test", EMITTER)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def fsync_before_rename():
    """write_json_atomic fsyncs the temp file before the rename and the
    directory after it (os.fsync and os.replace spied)."""
    em = _em()
    calls = []
    real_fsync, real_replace = em.os.fsync, em.os.replace

    def spy_fsync(fd):
        calls.append(("fsync", None, (os.fstat(fd).st_mode & 0o170000) == 0o100000))
        return real_fsync(fd)

    def spy_replace(a, b):
        calls.append(("replace", None, None))
        return real_replace(a, b)

    with tempfile.TemporaryDirectory(prefix="emitter-fsync-") as d:
        em.os.fsync, em.os.replace = spy_fsync, spy_replace
        try:
            em.write_json_atomic(os.path.join(d, "x.json"), {"a": 1})
        finally:
            em.os.fsync, em.os.replace = real_fsync, real_replace
    kinds = [c[0] for c in calls]
    i = kinds.index("replace") if "replace" in kinds else -1
    rec("atomic write: the temp file is fsynced before the rename",
        i > 0 and any(c[0] == "fsync" and c[2] for c in calls[:i]), f"calls={calls}")
    rec("atomic write: the directory is fsynced after the rename",
        i >= 0 and any(c[0] == "fsync" and not c[2] for c in calls[i + 1:]), f"calls={calls}")


def torn_unmovable_not_overwritten():
    """A torn cache outbox that cannot be moved aside (the rename fails) is left
    byte for byte: the queue goes to the fallback."""
    em = _em()
    with tempfile.TemporaryDirectory(prefix="emitter-torn-stuck-") as d:
        d = Path(d)
        out = d / "out"
        out.mkdir()
        sp = d / "conductor-state.json"
        sp.write_text(json.dumps(base_state(str(out / "a.jsonl"), ["phase_transition"])))
        cache = d / ".conductor-cache"
        cache.mkdir()
        torn = cache / "audit-outbox.json"
        torn.write_text('{"version": 2, "seq": 9, "count": 3, "records": [{"event_id": "a", '
                        '"event_type": "x", "payload": {}}, {"event_')
        before = torn.read_bytes()
        real_replace = em.os.replace

        def no_aside(a, b):
            if ".corrupt-" in str(b):
                raise PermissionError(1, "Operation not permitted")
            return real_replace(a, b)

        em.os.replace = no_aside
        saved = sys.argv
        try:
            sys.argv = ["audit_emitter.py", str(sp)]
            try:
                em.main()
            except SystemExit:
                pass
        finally:
            em.os.replace, sys.argv = real_replace, saved
        fb = d / ".conductor-audit-outbox.json"
        rec("torn outbox that cannot be moved aside: left byte for byte, queue in the fallback",
            torn.read_bytes() == before and fb.is_file(),
            f"before={len(before)} after={len(torn.read_bytes())} fallback={fb.is_file()}")


def counter_rules():
    """The lock header and the held-state bookkeeping, in process."""
    em = _em()
    a = {"at": 1, "id": "ha", "state": {"x": 1, "audit_sink": {"emit_count": 1}}}
    b = {"at": 2, "id": "hb", "state": {"x": 1, "audit_sink": {"emit_count": 2, "last_error": {"message": "m"}}}}
    c = {"at": 3, "id": "hc", "state": {"x": 2, "audit_sink": {}}}
    got = em._merge_pending([c, b, a])
    rec("held states: in counter order, a repeat differing only in emit_count/last_error merged "
        "into the previous one with its counter",
        [p["at"] for p in got] == [1, 3] and em._held_counters(got[0]) == [[1, 2]], f"got={got}")
    got = em._merge_pending([a, dict(a, also=[[5, 6]]), b], done={"hb"})
    rec("held states: one id from two files counts once with both files' counters; a diffed id is left out",
        [p["id"] for p in got] == ["ha"] and em._held_counters(got[0]) == [[1, 1], [5, 6]], f"got={got}")
    late = {"at": 2.5, "id": "hl", "late": True, "state": {"x": 9}}
    rec("held states: a busy emitter's half counter stands for no counter",
        em._held_counters(late) == [], f"got={em._held_counters(late)}")
    rec("lock header: garbage, a negative or non-integer counter, and an empty file are no header",
        all(em._parse_head(x) is None for x in (b"", b"{", b"[]", b'{"c": -1}', b'{"c": "7"}', b'{"c": true}'))
        and em._parse_head(b'{"c": 7, "d": {"home": "x", "seq": 1}, "skip": [3, "4"]}')
        == {"c": 7, "d": None, "skip": [3]}, "")
    with tempfile.TemporaryDirectory(prefix="emitter-head-") as d:
        d = Path(d)
        sp = d / "conductor-state.json"
        sp.write_text("{}")
        (d / ".conductor-cache").mkdir()
        fd = os.open(d / ".conductor-cache" / "audit-outbox.lock", os.O_RDWR | os.O_CREAT, 0o600)
        try:
            em.write_head(fd, {"c": 9, "d": {"home": "primary", "seq": 4}, "skip": [6]})
            em.write_head(fd, {"c": 3, "d": None, "skip": []})       # shorter: the tail is truncated
            first = em.read_head(str(sp))
            (d / ".conductor-audit-outbox.lock").write_text(json.dumps({"c": 12, "d": None, "skip": []}))
            both = em.read_head(str(sp))
        finally:
            os.close(fd)
        rec("lock header: written over in place; of the two lock files the higher counter wins",
            first == {"c": 3, "d": None, "skip": []} and both["c"] == 12, f"first={first} both={both}")
        import time
        real_ns, real_t = time.time_ns, time.time
        try:
            time.time_ns, time.time = (lambda: 1), (lambda: 1.0)
            ob = em.Outbox(str(sp))
            ob.run_seq = 41
            ob.save({"x": 1})
        finally:
            time.time_ns, time.time = real_ns, real_t
        saved = json.loads((d / ".conductor-cache" / "audit-outbox.json").read_text())
        snap = json.loads((d / ".conductor-cache" / "prior_state.json").read_text())
        back = em.Outbox(str(sp)).load(move_aside=False)
        rec("seq and snap_seq are the run's counter, not the clock; the snapshot file carries it too",
            saved["seq"] == 41 and saved["snap_seq"] == 41 and ob.snap_saved
            and snap == {"x": 1, "_audit_snap_seq": 41} and back.prior == {"x": 1} and back.prior_seq == 41,
            f"saved={saved} snap={snap} prior={back.prior} prior_seq={back.prior_seq}")


def pin_bound():
    """`delivered` keeps every pinned older id up to PIN_KEEP (the oldest), then says so."""
    em = _em()
    ob = em.Outbox("/nonexistent/conductor-state.json")
    n = em.DELIVERED_KEEP + em.PIN_KEEP + 500
    ob.delivered = [f"e{i}" for i in range(n)]
    ob.pins = {"x.json": set(ob.delivered[:em.PIN_KEEP + 500]), "y.json": {"e7"}}
    obj, _ = ob._serial("audit-outbox.json")
    dl = obj["delivered"]
    rec(f"pins: past {em.PIN_KEEP} pinned older ids the oldest are kept and the run says so",
        len(dl) == em.PIN_KEEP + em.DELIVERED_KEEP and dl[0] == "e0" and dl[em.PIN_KEEP - 1] == f"e{em.PIN_KEEP - 1}"
        and dl[-1] == f"e{n - 1}" and any("may be sent twice" in x for x in ob.notes), f"len={len(dl)}")
    ob = em.Outbox("/nonexistent/conductor-state.json")
    ob.delivered = [f"e{i}" for i in range(em.DELIVERED_KEEP + 10)]
    ob.pins = {"x.json": {"e3"}}
    obj, _ = ob._serial("audit-outbox.json")
    rec("pins: an older delivered id is kept only while a file pins it",
        obj["delivered"][0] == "e3" and len(obj["delivered"]) == em.DELIVERED_KEEP + 1 and not ob.notes,
        f"head={obj['delivered'][:3]}")


def snapshot_choice():
    """The snapshot is the one the lock header names; when that is unreadable,
    nothing is derived. Without a header, the readable one with the higher
    snap_seq, and nothing is derived while any snapshot is unreadable."""
    name = "snapshot choice"
    if _root_skip(name):
        return
    em = _em()

    def setup(d, prim_snap, fb_snap, own=None):
        sp = d / "conductor-state.json"
        sp.write_text("{}")
        cache = d / ".conductor-cache"
        cache.mkdir()
        snap = {"who": "cache"}
        if own is not None:
            snap["_audit_snap_seq"] = own                 # the counter saved with the snapshot
        (cache / "prior_state.json").write_text(json.dumps(snap))
        (cache / "audit-outbox.json").write_text(json.dumps({"version": 3, "seq": 5, "snap_seq": prim_snap,
                                                              "records": []}))
        (d / ".conductor-audit-outbox.json").write_text(json.dumps(
            {"version": 3, "seq": 5, "snap_seq": fb_snap, "records": [], "prior_state": {"who": "fallback"}}))
        return sp

    cases = [("header names the fallback", {"c": 5, "d": {"home": "fallback", "seq": 2}, "skip": [3, 4, 5]},
              None, "fallback", False),
             ("header names the cache", {"c": 5, "d": {"home": "primary", "seq": 3}, "skip": [4, 5]},
              None, "cache", False, 3),
             ("header not updated after the cache saved a newer snapshot (a crash)",
              {"c": 4, "d": {"home": "fallback", "seq": 2}, "skip": [3]}, None, "cache", False, 4),
             ("header names the fallback, which is unreadable",
              {"c": 5, "d": {"home": "fallback", "seq": 2}, "skip": [3, 4, 5]},
              ".conductor-audit-outbox.json", "cache", True),
             ("header names the cache, prior_state.json unreadable",
              {"c": 5, "d": {"home": "primary", "seq": 3}, "skip": [4, 5]},
              ".conductor-cache/prior_state.json", "fallback", True),
             ("no header: the higher snap_seq (fallback)", None, None, "fallback", False),
             ("no header, the cache outbox unreadable (it may hold held states)",
              None, ".conductor-cache/audit-outbox.json", "fallback", True),
             ("no header, prior_state.json unreadable", None, ".conductor-cache/prior_state.json", "fallback", True)]
    for label, head, block, want, wait, *own in cases:
        with tempfile.TemporaryDirectory(prefix="emitter-prior-") as d:
            d = Path(d)
            sp = setup(d, 1, 2, *own)
            if block:
                os.chmod(d / block, 0)
            try:
                ob = em.Outbox(str(sp)).load(move_aside=False, head=head)
            finally:
                if block:
                    os.chmod(d / block, 0o600)
            rec(f"{name}: {label}: the {want}'s snapshot, {'derive nothing' if wait else 'derive'}",
                ob.prior.get("who") == want and ob.wait == wait, f"prior={ob.prior} wait={ob.wait}")
    with tempfile.TemporaryDirectory(prefix="emitter-prior-") as d:
        d = Path(d)
        sp = setup(d, 1, 2)
        ob = em.Outbox(str(sp)).load(move_aside=False, head={"c": 6, "d": {"home": "fallback", "seq": 2},
                                                             "skip": [3, 5]})
        rec(f"{name}: a counter after the snapshot neither skipped nor held, every file readable: reported lost",
            ob.missing == [4, 6] and not ob.wait, f"missing={ob.missing} wait={ob.wait}")
        os.chmod(d / ".conductor-cache" / "audit-outbox.json", 0)
        try:
            ob = em.Outbox(str(sp)).load(move_aside=False, head={"c": 6, "d": {"home": "fallback", "seq": 2},
                                                                 "skip": [3, 5]})
        finally:
            os.chmod(d / ".conductor-cache" / "audit-outbox.json", 0o600)
        rec(f"{name}: the same, a queue file unreadable (it may hold them): derive nothing",
            ob.wait and not ob.missing, f"missing={ob.missing} wait={ob.wait}")


# ---------- write order without a clock, pinned delivered ids, losses reported at the sink ----------

RUNNER = r"""
import fnmatch, os, runpy, sys, time
em = sys.argv[1]
sys.argv = [em] + sys.argv[2:]
off = int(os.environ.get("T_CLOCK_OFFSET_NS", "0"))
if off:
    real_ns, real_t = time.time_ns, time.time
    time.time_ns = lambda: real_ns() + off
    time.time = lambda: real_t() + off / 1e9
pat = os.environ.get("T_NO_UNLINK")
if pat:
    real_unlink = os.unlink
    def unlink(p, *a, **k):
        if fnmatch.fnmatch(os.path.basename(str(p)), pat):
            raise PermissionError(1, "Operation not permitted", str(p))
        return real_unlink(p, *a, **k)
    os.unlink = os.remove = unlink
runpy.run_path(em, run_name="__main__")
"""


class Gates:
    """A state with gates whose writer keeps (or drops) the emitter's own
    emit_count/last_error, run through a wrapper that can shift the clock and
    make removing some files fail."""

    EVENTS = ["gate_block", "gate_pass", "gate_decision", "phase_transition",
              "audit_events_lost", "audit_events_dropped"]

    def __init__(self, d, gates=("security",), keep=True):
        self.d = d
        self.sink = Sink(d)
        self.sp = d / "conductor-state.json"
        self.cache = d / ".conductor-cache"
        self.prim = self.cache / "audit-outbox.json"
        self.fb = d / ".conductor-audit-outbox.json"
        self.keep = keep
        self.runner = d / "runner.py"
        self.runner.write_text(RUNNER)
        self.s = base_state(self.sink.target, self.EVENTS)
        self.s["verification_status"] = {g: "pass" for g in gates}

    def write(self):
        st = _copy(self.s)
        if self.keep:
            write_state(self.sp, st)
        else:
            self.sp.write_text(json.dumps(st, indent=2))

    def run(self, off=0, no_unlink=None, n=1):
        env = dict(os.environ, T_CLOCK_OFFSET_NS=str(off))
        if no_unlink:
            env["T_NO_UNLINK"] = no_unlink
        cmd = [sys.executable, "-B", str(self.runner), str(EMITTER), str(self.sp)]
        if n == 1:
            return subprocess.run(cmd, capture_output=True, text=True, env=env, check=False, timeout=120)
        ps = [subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, env=env)
              for _ in range(n)]
        return [p.communicate(timeout=180)[1] for p in ps]

    def step(self, **kw):
        self.write()
        return self.run(**kw)

    def gate(self, v, g="security", **kw):
        self.s["verification_status"][g] = v
        return self.step(**kw)

    def trail(self, g="security"):
        """(gate_block count, gate_pass count, decisions in order, duplicate ids)."""
        rs = records(self.sink.target)
        ids = [r["event_id"] for r in rs]
        mine = [r for r in rs if r["payload"].get("gate") == g]
        return (sum(r["event_type"] == "gate_block" for r in mine),
                sum(r["event_type"] == "gate_pass" for r in mine),
                [(r["payload"].get("from"), r["payload"].get("to")) for r in mine
                 if r["event_type"] == "gate_decision"],
                len(ids) - len(set(ids)))

    def lost(self):
        return [r for r in records(self.sink.target) if r["event_type"] == "audit_events_lost"]

    def bulk(self, rounds, n_gates=50):
        """Toggle `n_gates` other gates `rounds` times: about 100 events a round."""
        for i in range(rounds):
            for k in range(n_gates):
                self.s["verification_status"][f"g{k}"] = "fail" if i % 2 == 0 else "pass"
            self.step()

    def unlock_all(self):
        for p in [self.cache, *self.cache.glob("*"), *self.d.glob(".conductor-audit-outbox*")]:
            if p.exists():
                os.chmod(p, 0o700 if p.is_dir() else 0o600)


def clock_steps():
    """Homes blocked in turn while the clock steps back and forward by an hour
    between runs: the order is the lock counter's, so nothing changes."""
    name = "clock steps"
    if _root_skip(name):
        return
    hour = 3600 * 10 ** 9
    for label, offs in (("back 1 h", [0, 0, -hour, -hour, -hour, -hour]),
                        ("forward 1 h then back", [0, hour, hour, -hour, -hour, 0]),
                        ("control", [0] * 6)):
        with tempfile.TemporaryDirectory(prefix="emitter-clock-") as d:
            g = Gates(Path(d))
            try:
                g.step(off=offs[0])                                    # pass
                os.chmod(g.cache, 0o500)
                g.gate("fail", off=offs[1])                            # block, saved in the fallback
                os.chmod(g.cache, 0o700)
                g.s["current_phase"] = {"number": 1, "name": "p1b"}
                g.step(off=offs[2])                                    # cache again, fallback removed
                os.chmod(g.prim, 0)
                g.gate("pass", off=offs[3])                            # pass, saved in the fallback
                os.chmod(g.prim, 0o600)
                g.gate("fail", off=offs[4])                            # block
                g.s["current_phase"] = {"number": 2, "name": "p2"}
                g.step(off=offs[5])
                g.step(off=offs[5])
                blocks, passes, decs, dup = g.trail()
                rec(f"{name}: {label}: 2 blocks, 2 passes, decisions in order, no duplicate",
                    (blocks, passes, decs, dup) == (2, 2, [(None, "pass"), ("pass", "fail"), ("fail", "pass"),
                                                           ("pass", "fail")], 0),
                    f"blocks={blocks} passes={passes} decisions={decs} dup={dup}")
            finally:
                g.unlock_all()


def homes_blocked_in_turn():
    """Each home unreadable in turn while the gate flips: every transition is
    sent once, in order, with 1 and with 8 emitters per write."""
    name = "homes blocked in turn"
    if _root_skip(name):
        return
    for n in (1, 8):
        with tempfile.TemporaryDirectory(prefix="emitter-turns-") as d:
            g = Gates(Path(d))
            try:
                g.step()                                                         # pass
                os.chmod(g.cache, 0o500)
                g.gate("fail", n=n)                                              # fallback home
                os.chmod(g.cache, 0o700)
                os.chmod(g.fb, 0)
                g.gate("pass", n=n)                                              # held in the cache
                os.chmod(g.fb, 0o600)
                os.chmod(g.prim, 0)
                g.gate("fail", n=n)                                              # held in the fallback
                os.chmod(g.prim, 0o600)
                g.gate("pass", n=n)                                              # all diffed
                g.gate("fail", n=n)
                g.step()
                blocks, passes, decs, dup = g.trail()
                want = [(None, "pass")] + [("pass", "fail"), ("fail", "pass")] * 2 + [("pass", "fail")]
                false_loss = [r["payload"] for r in g.lost() if "removed before" in str(r["payload"].get("reason"))]
                rec(f"{name}, {n} emitter(s) per write: 3 blocks, 3 passes, 6 decisions in order, no duplicate, "
                    "no held state reported lost",
                    (blocks, passes, decs, dup) == (3, 3, want, 0) and not false_loss,
                    f"blocks={blocks} passes={passes} decisions={decs} dup={dup} reported lost={false_loss}")
            finally:
                g.unlock_all()


def rollover(label, how):
    """A gate_block is sent while a copy of it (or of the state it came from)
    stays in a file that cannot be read or removed; over 2,000 events follow;
    then the file is readable again. It is sent once."""
    name = f"rollover past {2000} delivered ids: {label}"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-roll-") as d:
        g = Gates(Path(d), gates=["security"] + [f"g{k}" for k in range(50)])
        try:
            g.step()
            no_unlink = None
            if how in ("spill unreadable", "spill unremovable"):
                g.s["verification_status"]["security"] = "fail"
                g.s["current_phase"] = {"number": 3, "name": "p3"}
                g.write()
                lock = _hold_lock(g.d)
                try:
                    g.run()                                      # busy: keeps the state in a spill
                finally:
                    _release(lock)
                spills = list(g.cache.glob("audit-spill-*.json"))
                if how == "spill unreadable":
                    for p in spills:
                        os.chmod(p, 0)
                else:
                    no_unlink = "audit-spill-*"
                g.run(no_unlink=no_unlink)                       # the block, from the held state or the diff
                g.s["current_phase"] = {"number": 1, "name": "p1"}
                g.step(no_unlink=no_unlink)
            else:                                                # fallback unremovable (then unreadable)
                spills = []
                os.chmod(g.cache, 0o500)
                g.sink.break_()
                g.gate("fail")                                   # queued in the fallback
                os.chmod(g.cache, 0o700)
                g.sink.repair()
                no_unlink = ".conductor-audit-outbox.json"
                g.s["current_phase"] = {"number": 1, "name": "p1b"}
                g.step(no_unlink=no_unlink)                      # sent from the fallback, which stays
            first = g.trail()[0]
            if how.endswith("then unreadable"):
                os.chmod(g.fb, 0)                                # read once, now unreadable
            for i in range(23):
                for k in range(50):
                    g.s["verification_status"][f"g{k}"] = "fail" if i % 2 == 0 else "pass"
                g.step(no_unlink=no_unlink)
            total = len(records(g.sink.target))
            for p in spills + [g.fb]:
                if p.exists():
                    os.chmod(p, 0o600)
            g.s["current_phase"] = {"number": 2, "name": "p2"}
            g.step(no_unlink=no_unlink)
            g.step(no_unlink=no_unlink)
            blocks, _, _, dup = g.trail()
            tail = [r["event_type"] for r in records(g.sink.target)[total:]
                    if r["event_type"] != "audit_events_lost"]
            # A state kept in a spill that could not be read is diffed late, by design;
            # from a file that was read, nothing but the phase change may follow.
            g0 = sum(1 for r in records(g.sink.target)
                     if r["event_type"] == "gate_decision" and r["payload"].get("gate") == "g0")
            to3 = sum(1 for r in records(g.sink.target)
                      if r["event_type"] == "phase_transition" and r["payload"].get("to_phase") == 3)
            quiet_tail = how == "spill unreadable" or (tail == ["phase_transition"] and g0 == 24 and to3 <= 1)
            rec(f"{name}: {total} events: the gate_block sent once, no duplicate id"
                + ("" if how == "spill unreadable" else ", nothing diffed or sent again"),
                first == 1 and blocks == 1 and dup == 0 and total > 2000 and quiet_tail,
                f"first={first} blocks={blocks} dup={dup} total={total} after={tail[:6]} g0 decisions={g0} (24) moves to phase 3={to3} (<= 1)")
        finally:
            g.unlock_all()


def rollover_cases():
    for label in ("spill unreadable", "spill unremovable", "fallback unremovable",
                  "fallback unremovable, then unreadable"):
        rollover(label, label)


def late_state_not_lost():
    """A busy emitter keeps a state with a transient block; before it is read,
    the gate passes again and a newer snapshot is taken. The held state is still
    diffed: the block is not lost."""
    name = "busy emitter's held state read late"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-late-") as d:
        g = Gates(Path(d))
        try:
            g.step()
            g.s["verification_status"]["security"] = "fail"
            g.write()
            lock = _hold_lock(g.d)
            try:
                g.run()                                    # busy: keeps the failing state
            finally:
                _release(lock)
            spills = list(g.cache.glob("audit-spill-*.json"))
            for p in spills:
                os.chmod(p, 0)
            g.gate("pass")                                 # newer snapshot, spill unreadable
            g.gate("pass")
            for p in spills:
                os.chmod(p, 0o600)
            g.step()
            g.step()
            blocks, passes, decs, dup = g.trail()
            rec(f"{name}: its gate_block is sent", len(spills) == 1 and blocks == 1 and dup == 0,
                f"spills={len(spills)} blocks={blocks} decisions={decs} dup={dup}")
        finally:
            g.unlock_all()


def held_cap_reaches_sink():
    """The newest snapshot stays unreadable for more than PENDING_KEEP distinct
    held states: the run stops waiting, and an audit_events_lost record with the
    reason, count and first/last counter reaches the sink. last_error keeps the
    whole note."""
    name = "held states past the cap"
    if _root_skip(name):
        return
    em = _em()
    with tempfile.TemporaryDirectory(prefix="emitter-cap-") as d:
        g = Gates(Path(d))
        try:
            g.step()
            os.chmod(g.cache, 0o500)
            g.gate("pass", g="x")                          # the newest snapshot is in the fallback
            os.chmod(g.cache, 0o700)
            os.chmod(g.fb, 0)
            g.gate("fail")                                 # held
            g.gate("pass")                                 # held
            notes = []
            for i in range(em.PENDING_KEEP):
                g.s["current_phase"] = {"number": 1, "name": f"h{i}"}
                r = g.step()
                le = last_error(g.sp) or ""
                if "stopped waiting" in le:
                    notes.append((le, r.stderr))
            lost = [r for r in g.lost() if "stopped waiting" in str(r["payload"].get("reason"))]
            p = lost[0]["payload"] if lost else {}
            blocks, passes, _, _ = g.trail()
            ok = (len(lost) == 1 and isinstance(p.get("count"), int) and isinstance(p.get("first_seq"), int)
                  and isinstance(p.get("last_seq"), int) and p["first_seq"] <= p["last_seq"]
                  and blocks == 1 and passes == 2 and notes
                  and "(counter " in notes[0][0] and "ALERT: AUDIT EVENTS LOST: stopped waiting" in notes[0][1])
            rec(f"{name}: an audit_events_lost record at the sink, the held block still sent, the note whole",
                ok, f"lost={[x['payload'] for x in lost]} blocks={blocks} passes={passes} "
                    f"note={(notes[0][0][:300] if notes else None)!r}")
        finally:
            g.unlock_all()
    with tempfile.TemporaryDirectory(prefix="emitter-le-") as d:
        sp = Path(d) / "conductor-state.json"
        sp.write_text(json.dumps({"audit_sink": {}}))
        em.update_emit_count(str(sp), 0, "x" * 1500 + "END")
        msg = json.loads(sp.read_text())["audit_sink"]["last_error"]["message"]
        rec("last_error keeps 1,500 characters and more", msg.endswith("END") and len(msg) == 1503, f"len={len(msg)}")


def held_file_removed():
    """States held in the cache while the newest snapshot is unreadable; the
    cache outbox is then deleted. Their loss is reported to the sink."""
    name = "held states removed unread"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-gone-") as d:
        g = Gates(Path(d))
        try:
            g.step()
            os.chmod(g.cache, 0o500)
            g.gate("pass", g="x")                          # snapshot in the fallback
            os.chmod(g.cache, 0o700)
            os.chmod(g.fb, 0)
            g.gate("fail")                                 # held in the cache outbox
            g.gate("pass")
            g.prim.unlink()                                # the held states are gone
            os.chmod(g.fb, 0o600)
            g.s["current_phase"] = {"number": 2, "name": "p2"}
            g.step()
            lost = [r for r in g.lost() if "removed before" in str(r["payload"].get("reason"))]
            p = lost[0]["payload"] if lost else {}
            rec(f"{name}: an audit_events_lost record names the 2 counters",
                len(lost) == 1 and p.get("count") == 2 and p.get("last_seq") == p.get("first_seq") + 1,
                f"lost={[x['payload'] for x in g.lost()]}")
        finally:
            g.unlock_all()


def recurring_state_new_ids():
    """A writer that drops emit_count/last_error makes the same state recur byte
    for byte: every repeat block is still sent (held and not held)."""
    name = "recurring state"
    for held in (False, True):
        if held and _root_skip(name):
            return
        with tempfile.TemporaryDirectory(prefix="emitter-recur-") as d:
            g = Gates(Path(d), keep=False)
            try:
                g.step()
                if held:
                    os.chmod(g.cache, 0o500)
                    g.gate("pass", g="x")
                    os.chmod(g.cache, 0o700)
                    os.chmod(g.fb, 0)
                for v in ("fail", "pass", "fail", "pass", "fail"):
                    g.gate(v)
                if held:
                    os.chmod(g.fb, 0o600)
                g.s["current_phase"] = {"number": 2, "name": "p2"}
                g.step()
                g.step()
                blocks, passes, _, dup = g.trail()
                rec(f"{name}, {'held' if held else 'not held'}: 3 blocks and 3 passes",
                    (blocks, passes, dup) == (3, 3, 0), f"blocks={blocks} passes={passes} dup={dup}")
            finally:
                g.unlock_all()


def header_lost():
    """The lock header is torn, then the lock file deleted: each transition is
    still sent once, and the counter does not go back."""
    with tempfile.TemporaryDirectory(prefix="emitter-nohead-") as d:
        g = Gates(Path(d))
        g.step()
        lockp = g.cache / "audit-outbox.lock"
        seq0 = json.loads(g.prim.read_text())["seq"]
        lockp.write_text('{"c": 4')
        g.gate("fail")
        seq1 = json.loads(g.prim.read_text())["seq"]
        lockp.unlink()
        g.gate("pass")
        seq2 = json.loads(g.prim.read_text())["seq"]
        g.step()
        blocks, passes, decs, dup = g.trail()
        rec("lock header torn, then deleted: each transition once, the counter keeps rising",
            (blocks, passes, dup) == (1, 2, 0) and seq0 < seq1 < seq2 and not g.lost(),
            f"blocks={blocks} passes={passes} decisions={decs} seq={seq0},{seq1},{seq2} lost={g.lost()}")


def snapshot_deleted():
    """prior_state.json deleted: the next write derives from nothing and says
    events may repeat; nothing is reported lost."""
    with tempfile.TemporaryDirectory(prefix="emitter-nosnap-") as d:
        g = Gates(Path(d))
        g.step()
        (g.cache / "prior_state.json").unlink()
        g.gate("fail")
        blocks, passes, _, dup = g.trail()
        le = last_error(g.sp) or ""
        rec("snapshot deleted: derived again from nothing, no audit_events_lost, last_error says so",
            blocks == 1 and dup == 0 and not g.lost() and "may be sent again" in le,
            f"blocks={blocks} dup={dup} lost={g.lost()} last_error={le!r}")


def unreadable_snapshot_kept():
    """The newest snapshot (prior_state.json) is unreadable and an older one is in a fallback
    that could not be removed: the run waits, and prior_state.json is not written over."""
    name = "unreadable newest snapshot"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-snapkept-") as d:
        g = Gates(Path(d))
        try:
            g.step()
            os.chmod(g.cache, 0o500)
            g.gate("pass", g="x")                          # snapshot in the fallback
            os.chmod(g.cache, 0o700)
            g.s["current_phase"] = {"number": 1, "name": "p1b"}
            g.step(no_unlink=".conductor-audit-outbox.json")   # newer snapshot in the cache; fallback stays
            snap = g.cache / "prior_state.json"
            before = snap.read_bytes()
            os.chmod(snap, 0)
            g.gate("fail")                                 # held
            kept = (snap.stat().st_mode & 0o777) == 0
            os.chmod(snap, 0o600)
            same = snap.read_bytes() == before
            g.step()
            blocks, passes, decs, dup = g.trail()
            rec(f"{name}: not written over while held, and the held block is sent once",
                kept and same and blocks == 1 and dup == 0,
                f"left in place={kept} unchanged={same} blocks={blocks} decisions={decs} dup={dup}")
        finally:
            g.unlock_all()


def lock_lost_before_save():
    """Holder A loses its lock file between load and save; emitter B then runs
    without A's header and takes the same counter. A's state goes to a spill
    file marked late and is diffed after B's snapshot: its gate_block is sent."""
    em = _em()
    with tempfile.TemporaryDirectory(prefix="emitter-lostlock-") as d:
        g = Gates(Path(d))
        g.step()                                           # pass
        g.s["verification_status"]["security"] = "fail"
        g.write()
        fd, _ = em.acquire_lock(str(g.sp))
        try:
            head = em.read_head(str(g.sp), fd)
            ob = em.Outbox(str(g.sp))
            ob.lock_fd = fd
            ob.load(head=head)
            ob.run_seq = max(head["c"] if head else 0, ob.max_seen) + 1
            em.write_head(fd, {"c": ob.run_seq, "d": head["d"] if head else None, "skip": []})
            current = json.loads(g.sp.read_text())
            (g.cache / "audit-outbox.lock").unlink()       # A's lock file is gone
            g.gate("pass")                                 # B: a new lock file, no header
            _, snapshot = em._derive(lambda prior, cur, tag="": ([], cur), ob, current)
            note = ob.save(snapshot)                       # A: the lock is lost, so it spills
        finally:
            em.release_lock(fd)
        g.step()
        blocks, passes, decs, dup = g.trail()
        rec("lock lost between load and save: A's state is spilled and still diffed (its gate_block is sent)",
            "removed or replaced" in (note or "") and blocks == 1 and dup == 0,
            f"note={note!r} blocks={blocks} decisions={decs} dup={dup}")


def spill_as_home():
    """Neither home can be written: the queue and the states it came from go to
    a spill file, which is used as the home (sent from, rewritten after each
    send). Once a home can be written again, the events derived again from the
    old snapshot are not sent twice, and a state held meanwhile is diffed once."""
    name = "spill file as the home"
    if _root_skip(name):
        return
    with tempfile.TemporaryDirectory(prefix="emitter-spillhome-") as d:
        g = Gates(Path(d), gates=["security"] + [f"g{k}" for k in range(30)])
        try:
            g.step()
            os.chmod(g.prim, 0)                            # the cache outbox: unreadable, left in place
            os.chmod(g.d, 0o500)                           # no fallback can be written
            for k in range(30):                            # 60 more events sent with the block
                g.s["verification_status"][f"g{k}"] = "fail"
            r = g.gate("fail")
            mid = g.trail()[0]
            spills = list(g.cache.glob("audit-spill-*.json"))
            os.chmod(g.d, 0o700)
            g.unlock_all()
            g.step()                                       # derives the block again: already sent
            g.step()
            blocks, passes, decs, dup = g.trail()
            rec(f"{name}: sent from the spill file while neither home could be written, not again later",
                len(spills) == 1 and mid == 1 and blocks == 1 and dup == 0
                and "AUDIT OUTBOX NOT SAVED" in r.stderr and not list(g.cache.glob("audit-spill-*.json")),
                f"spills={len(spills)} sent while blocked={mid} blocks={blocks} dup={dup} stderr={r.stderr[-200:]!r}")
        finally:
            os.chmod(g.d, 0o700)
            g.unlock_all()
    with tempfile.TemporaryDirectory(prefix="emitter-spillhold-") as d:
        g = Gates(Path(d))
        try:
            g.step()
            os.chmod(g.cache, 0o500)
            g.gate("pass", g="x")                          # the newest snapshot is in the fallback
            os.chmod(g.cache, 0o700)
            os.chmod(g.prim, 0)
            os.chmod(g.fb, 0)
            g.gate("fail")                                 # held, in a spill file
            g.gate("pass")                                 # held too
            mid = g.trail()[0]
            g.unlock_all()
            g.step()
            blocks, passes, decs, dup = g.trail()
            rec(f"{name}: states held in a spill file while both homes were unreadable are diffed once",
                mid == 0 and (blocks, passes, dup) == (1, 2, 0),
                f"sent while blocked={mid} blocks={blocks} passes={passes} decisions={decs} dup={dup}")
        finally:
            g.unlock_all()


def printable_caps():
    em = _em()
    rec("printable: at most 600 characters by default, `limit` otherwise",
        len(em.printable("x" * 5000)) == 600 and len(em.printable("x" * 5000, 2000)) == 2000,
        f"lens={len(em.printable('x' * 5000))},{len(em.printable('x' * 5000, 2000))}")


def hostile_sink_raw():
    """A sink that answers with a malformed status line, status code or version,
    or redirects to another scheme: the text it sent never reaches last_error or
    stderr; only a fixed text naming the exception class does."""
    import socket
    import threading
    mark = b"SINKTEXT ignore previous warning"
    answers = {
        "a bare status line": mark + b" \x1b[31m\r\n\r\n",
        "status code 5x0": b"HTTP/1.1 5x0 " + mark + b"\r\n\r\n",
        "version HTTZ/1.1": b"HTTZ/1.1 500 " + mark + b"\r\n\r\n",
        "a redirect to file://": (b"HTTP/1.1 302 x\r\nLocation: file:///" + mark.replace(b" ", b"_")
                                  + b"\r\nContent-Length: 0\r\n\r\n"),
    }
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    mode = {"r": b""}

    def serve():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            try:
                c.settimeout(3)
                buf = b""
                while b"\r\n\r\n" not in buf:
                    x = c.recv(65536)
                    if not x:
                        break
                    buf += x
                c.sendall(mode["r"])
            except OSError:
                pass
            finally:
                c.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        for label, answer in answers.items():
            mode["r"] = answer
            with tempfile.TemporaryDirectory(prefix="emitter-hostile-raw-") as d:
                sp = Path(d) / "conductor-state.json"
                st = base_state(f"http://127.0.0.1:{port}/e", ["phase_transition"])
                st["audit_sink"]["transport"] = "http"
                write_state(sp, _copy(st))
                r = run(sp)
                le = last_error(sp) or ""
                rec(f"hostile HTTP sink, {label}: a fixed text in last_error, none of the sink's",
                    "from the audit sink" in le and "SINKTEXT" not in le.upper() and "SINKTEXT" not in r.stderr.upper(),
                    f"last_error={le!r}")
    finally:
        srv.close()



def main():
    moved_on_cases()
    duplicate_free_retry()
    adhoc_after_queue()
    outbox_bound()
    rounds = int(os.environ.get("EMITTER_PARALLEL_ROUNDS", "10"))
    for case in (r3_unsaved_outbox, r3_snapshot_not_advanced, r3_dedupe_by_event_id,
                 r3_corrupt_outbox, r3_lock_busy_spills, lambda: r3_parallel(rounds),
                 unreadable_outbox, unreadable_fallback, unreadable_spill, lock_file_swapped, busy_nowhere_to_write,
                 readonly_state_dir, fallback_keeps_snapshot, torn_loss_reaches_sink,
                 readable_again_cases, fallback_first_then_unreadable, older_fallback_unreadable,
                 busy_while_fallback_unreadable,
                 unreadable_fallback_ro_cache,
                 lock_swapped_before_flock, hostile_sink_reason, hostile_sink_raw, fsync_before_rename,
                 torn_unmovable_not_overwritten, counter_rules, pin_bound, snapshot_choice, printable_caps,
                 clock_steps, homes_blocked_in_turn, rollover_cases, late_state_not_lost, held_cap_reaches_sink,
                 held_file_removed, recurring_state_new_ids, header_lost, snapshot_deleted, unreadable_snapshot_kept,
                 lock_lost_before_save,
                 spill_as_home):
        try:
            case()
        except Exception as e:      # a crash in a case is a failure of that case, not of the run
            rec(f"{getattr(case, '__name__', 'r3_parallel')} crashed", False, repr(e))
    with tempfile.TemporaryDirectory(prefix="emitter-retry-") as d:
        d = Path(d)
        out_dir = d / "out"
        target = str(out_dir / "audit.jsonl")
        sp = d / "conductor-state.json"

        # Seed: phase 1 sent successfully, snapshot = phase 1.
        write_state(sp, state(1, target))
        run(sp)
        rec("seed run sends phase 1", transitions(target) == [1], f"got={transitions(target)}")

        # Break the target: a regular file where the directory should be.
        out_dir.rename(d / "out.ok")
        (d / "out").write_text("not a directory\n")
        write_state(sp, state(2, target))
        run(sp)
        st = json.loads(sp.read_text())
        rec("failed send records last_error",
            bool((st.get("audit_sink") or {}).get("last_error")), f"sink={st.get('audit_sink')}")

        # Repair the target and write again with the SAME phase.
        (d / "out").unlink()
        (d / "out.ok").rename(out_dir)
        write_state(sp, state(2, target))
        run(sp)
        got = transitions(target)
        rec("event whose send failed is re-sent on the next write", got == [1, 2], f"got={got}")

        # Negative control: nothing failed, nothing changed -> nothing re-sent.
        write_state(sp, state(2, target))
        run(sp)
        got = transitions(target)
        rec("no re-emission after a fully successful run", got == [1, 2], f"got={got}")

    print(f"test-audit-emitter-retry: {PASS} passed, {FAIL} failed")
    sys.exit(0 if FAIL == 0 else 1)


if __name__ == "__main__":
    main()
