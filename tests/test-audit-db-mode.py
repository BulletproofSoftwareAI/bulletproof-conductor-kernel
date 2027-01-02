#!/usr/bin/env python3
"""The audit database, its side files and the JSONL fallback are readable by their owner only.

Runs the real kernel_audit_emit (scripts/lib/paths.sh) against throwaway files. The umask is 022 and the
files start open, as in an existing install. Exit 0 = all pass, 1 = any failure.
"""
import os
import pathlib
import sqlite3
import stat
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCHEMA = ("CREATE TABLE audit_events (event_id TEXT, timestamp TEXT, audit_session_id TEXT, event_type TEXT,"
          " agent_id TEXT, detail TEXT, outcome TEXT, human_user_id TEXT)")
failed = 0


def check(name, good, detail=""):
    global failed
    failed += not good
    print(f"{'PASS' if good else 'FAIL'}: {name}{'' if good else ': ' + str(detail)}")


def mode(p):
    return oct(stat.S_IMODE(os.stat(p).st_mode))


def emit(db, fallback):
    env = {"PATH": os.environ["PATH"], "HOME": str(fallback.parent), "AUDIT_DB_OVERRIDE": str(db),
           "CONDUCTOR_AUDIT_FALLBACK": str(fallback)}
    return subprocess.run(["bash", "-c", '. "$1/scripts/lib/paths.sh"; kernel_audit_emit t.mode "{}"', "_", str(ROOT)],
                          env=env, capture_output=True, text=True, timeout=120)


def verify(db):
    env = {"PATH": os.environ["PATH"], "HOME": str(db.parent), "AUDIT_DB_OVERRIDE": str(db)}
    return subprocess.run(["bash", str(ROOT / "scripts/verify-audit-emission.sh")], env=env,
                          capture_output=True, text=True, timeout=120)


def make(path, wal=False):
    con = sqlite3.connect(path)
    if wal:
        con.execute("PRAGMA journal_mode=WAL")
    con.execute(SCHEMA)
    con.commit()
    return con


def rows(path):
    con = sqlite3.connect(path)
    try:
        return con.execute("SELECT count(*) FROM audit_events").fetchone()[0]
    finally:
        con.close()


os.umask(0o022)
with tempfile.TemporaryDirectory() as d:
    tmp = pathlib.Path(d)

    # An existing open DB in WAL mode; the open connection keeps -wal and -shm on disk.
    db, fb = tmp / "wal.db", tmp / "wal.jsonl"
    con = make(db, wal=True)
    sides = [pathlib.Path(f"{db}-wal"), pathlib.Path(f"{db}-shm")]
    for p in [db, *sides]:
        os.chmod(p, 0o644)
    r = emit(db, fb)
    check("the event is in the database", r.returncode == 0 and rows(db) == 1 and not fb.exists(), r.stderr)
    for p in [db, *sides]:
        check(f"existing {p.name} is 0600 after a write", mode(p) == "0o600", mode(p))
    check("verify-audit-emission accepts it", verify(db).returncode == 0, verify(db).stdout)
    os.chmod(sides[0], 0o644)
    v = verify(db)
    check("verify-audit-emission refuses an open side file", v.returncode == 1 and "-wal" in v.stdout, v.stdout)
    con.close()

    # A link to the DB: the target keeps its mode. Open, it is not written; closed, it is.
    real, link, fb = tmp / "real.db", tmp / "link.db", tmp / "link.jsonl"
    con = make(real, wal=True)
    os.chmod(real, 0o664)
    os.chmod(f"{real}-wal", 0o664)
    link.symlink_to(real)
    r = emit(link, fb)
    check("an open database behind a link is not written and keeps its mode, the event is in the fallback",
          rows(real) == 0 and mode(real) == "0o664" and fb.exists() and "through a link" in r.stderr, r.stderr)
    os.chmod(real, 0o600)
    emit(link, fb)
    check("an open side file behind a link counts as well", rows(real) == 0 and mode(f"{real}-wal") == "0o664")
    for p in (f"{real}-wal", f"{real}-shm"):
        os.chmod(p, 0o600)
    emit(link, fb)
    check("a closed database behind a link is written", rows(real) == 1 and len(fb.read_text().splitlines()) == 2)
    con.close()

    # The mode cannot be made safe: a side file that is a link. Not written, kept in the fallback.
    db, fb, other = tmp / "bad.db", tmp / "bad.jsonl", tmp / "other"
    make(db).close()
    other.write_text("x")
    os.chmod(other, 0o644)
    pathlib.Path(f"{db}-shm").symlink_to(other)
    r = emit(db, fb)
    check("a side file that is a link: the database is not written, the event is in the fallback",
          rows(db) == 0 and fb.exists() and "not a regular file" in r.stderr, r.stderr)
    check("the target of that link keeps its mode", mode(other) == "0o644", mode(other))

    # A read-only DB never becomes writable.
    db, fb = tmp / "ro.db", tmp / "ro.jsonl"
    make(db).close()
    os.chmod(db, 0o444)
    emit(db, fb)
    check("a read-only database loses only the access of others", mode(db) == "0o400", mode(db))

    # The fallback: new, and one that exists already.
    fb = tmp / "new.jsonl"
    emit(tmp / "absent.db", fb)
    check("a new fallback file is 0600", mode(fb) == "0o600", mode(fb))
    os.chmod(fb, 0o644)
    emit(tmp / "absent.db", fb)
    check("an existing fallback file is 0600 after a write", mode(fb) == "0o600", mode(fb))
    check("both events are in it", len(fb.read_text().splitlines()) == 2)
    target, fb = tmp / "target.jsonl", tmp / "fb-link.jsonl"
    target.write_text("")
    os.chmod(target, 0o644)
    fb.symlink_to(target)
    emit(tmp / "absent.db", fb)
    check("a fallback that is a link takes the event, its target keeps its mode",
          mode(target) == "0o644" and len(target.read_text().splitlines()) == 1, mode(target))
    os.chdir(tmp)
    dash = pathlib.Path("-fb.jsonl")
    dash.write_text("")
    os.chmod(dash, 0o644)
    emit(tmp / "absent.db", dash)
    check("a fallback name that starts with a dash", mode(dash) == "0o600" and dash.read_text().count("\n") == 1, mode(dash))
    os.chdir(ROOT)

print(f"test-audit-db-mode: {'FAIL' if failed else 'ALL PASS'}")
sys.exit(1 if failed else 0)
