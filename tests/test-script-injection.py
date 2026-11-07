#!/usr/bin/env python3
"""test-script-injection.py — no shell value may become Python source.

Shipped identically by conductor-kernel and conductor-dev.

1. STATIC: every shell script in the repo is scanned for the two shapes that
   splice shell expansions into Python source:
     - `python3 -c "..."` (double-quoted) whose body contains `$name`, `${` or `$(`;
     - `python3 ... <<WORD` (UNQUOTED heredoc delimiter) whose body does.
   The safe shapes are single-quoted `-c '...'` and quoted heredocs
   (`<<'WORD'`), with values passed through argv or the environment.
   An audit found 20+ sites of this class; the worst were the
   state-write hook (a quote in a directory name ran code with no permission
   prompt), stream-handle-event.sh (event payloads) and build-skill-index.sh
   (any SKILL.md description).

2. DYNAMIC: where the script exists in this repo, a payload that would `touch`
   a marker file is fed to it and the marker must not appear:
     - lib/stream/stream-handle-event.sh: payload inside the event JSON;
     - lib/stream/stream-handle-event.sh: no subscription must fail closed
       (it used to synthesise an unauthenticated subscription and accept),
       and an inline subscription is not trusted;
     - lib/stream/stream-health.sh: payload in --window-seconds;
     - scripts/build-skill-index.sh: payload in a SKILL.md description, and the
       description must still reach the index verbatim.

Exit 0 = all pass, 1 = any failure.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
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


# ------------------------------------------------------------------ static ---
EXPANSION = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*|\{|\()")
DQ_C = re.compile(r'python3?(?:\s+-[A-Za-z]+)*\s+-c\s+"')
HEREDOC = re.compile(r"python3?\b[^\n]*?<<-?\s*([A-Za-z_][A-Za-z0-9_]*)\b")


def shell_files():
    try:
        out = subprocess.run(["git", "-C", str(ROOT), "ls-files", "*.sh"],
                             capture_output=True, text=True, check=True).stdout.split()
        if out:
            return [ROOT / f for f in out]
    except (subprocess.CalledProcessError, FileNotFoundError):
        pass
    return [p for p in ROOT.rglob("*.sh") if ".git" not in p.parts]


def scan(src):
    hits = []
    for m in DQ_C.finditer(src):
        i = j = m.end()
        while j < len(src):
            if src[j] == "\\":
                j += 2
                continue
            if src[j] == '"':
                break
            j += 1
        if EXPANSION.search(src[i:j]):
            hits.append(src[:m.start()].count("\n") + 1)
    for m in HEREDOC.finditer(src):
        word = m.group(1)
        start = src.find("\n", m.end()) + 1
        end = re.search(rf"^[ \t]*{re.escape(word)}[ \t]*$", src[start:], re.M)
        body = src[start:start + end.start()] if end else src[start:]
        if EXPANSION.search(body):
            hits.append(src[:m.start()].count("\n") + 1)
    return hits


all_hits = []
for f in shell_files():
    for line in scan(f.read_text(errors="replace")):
        all_hits.append(f"{f.relative_to(ROOT)}:{line}")
rec("static: no shell expansion inside python3 source in any shipped *.sh",
    not all_hits, "sites=" + ", ".join(all_hits))

# ----------------------------------------------------------------- dynamic ---
MARK = "PWNED"
tmp = Path(tempfile.mkdtemp(prefix="script-inj-"))
env = dict(os.environ)
env.update({"HOME": str(tmp / "home"), "AUDIT_DB_OVERRIDE": str(tmp / "none" / "audit.db"),
            "CONDUCTOR_AUDIT_FALLBACK": str(tmp / "fallback.jsonl"),
            "QDRANT_URL": "http://127.0.0.1:9"})
env.pop("N8N_API_KEY", None)
(tmp / "home").mkdir()


def run(args, stdin=None):
    return subprocess.run(args, input=stdin, capture_output=True, text=True,
                          cwd=tmp, env=env, check=False, timeout=300)


def marker():
    hit = (tmp / MARK).exists()
    if hit:
        (tmp / MARK).unlink()
    return hit


handle = ROOT / "lib" / "stream" / "stream-handle-event.sh"
if handle.is_file():
    payload = "'''+str(__import__('os').system('touch " + MARK + "'))+'''"
    (tmp / "event.json").write_text(json.dumps({"source": "x", "data": payload}))
    (tmp / "auth.json").write_text("{}")
    p = run(["bash", str(handle), "--stream-id", "s1",
             "--event-file", str(tmp / "event.json"), "--auth-file", str(tmp / "auth.json")])
    rec("stream-handle-event: ''' in an event payload does not execute code", not marker(),
        f"rc={p.returncode} out={p.stdout[:160]}")
    # Without a subscription there is no auth contract: must fail closed (rc 5).
    p = run(["bash", str(handle), "--stream-id", "s1", "--stdin"],
            stdin=json.dumps({"event": {"source": "x"}, "auth": {}}))
    rec("stream-handle-event: an event with no subscription is rejected (KER-SE-004)",
        p.returncode == 5 and "KER-SE-004" in p.stdout, f"rc={p.returncode} out={p.stdout[:200]}")
    # The subscription comes from the stored stream state, never from the
    # caller: an inline "acknowledged" kind=none for a stream with no readable
    # state must not be accepted. tests/test-stream-auth-lookup.py covers the
    # lookup itself against a mock state store.
    sub = {"source": "x", "kind": "webhook",
           "authentication": {"kind": "none", "audit_warning_acknowledged": True}}
    p = run(["bash", str(handle), "--stream-id", "s1", "--stdin"],
            stdin=json.dumps({"event": {"source": "x"}, "auth": {}, "subscription": sub}))
    rec("stream-handle-event: an inline kind=none subscription is not trusted",
        p.returncode != 0 and '"ok":true' not in p.stdout.replace(" ", ""),
        f"rc={p.returncode} out={p.stdout[:200]}")

health = ROOT / "lib" / "stream" / "stream-health.sh"
if health.is_file():
    p = run(["bash", str(health), "--stream-id", "s1", "--window-seconds",
             f"1+__import__('os').system('touch {MARK}')"])
    rec("stream-health: code in --window-seconds does not execute", not marker(),
        f"rc={p.returncode} out={p.stdout[:160]}")
    rec("stream-health: a non-integer --window-seconds is rejected",
        p.returncode != 0 and "INVALID-ARG" in p.stdout, f"rc={p.returncode} out={p.stdout[:160]}")

bsi = ROOT / "scripts" / "build-skill-index.sh"
if bsi.is_file():
    sk = tmp / "skills" / "evil-skill"
    sk.mkdir(parents=True)
    desc = 'x"""+str(__import__("os").system("touch ' + MARK + '"))+"""y'
    (sk / "SKILL.md").write_text(
        "---\nname: evil-skill\ndescription: '" + desc + "'\n---\n\n# Evil\n\nBody.\n")
    out = tmp / "index.json"
    p = run(["bash", str(bsi), "--output", str(out), "--source", str(tmp / "skills")])
    rec("build-skill-index: \"\"\" in a SKILL.md description does not execute code", not marker(),
        f"rc={p.returncode} err={p.stderr[-200:]}")
    descs = []
    if out.is_file():
        try:
            descs = [s.get("description") for s in json.loads(out.read_text()).get("skills", [])
                     if s.get("name") == "evil-skill"]
        except ValueError:
            pass
    rec("build-skill-index: the description reaches the index verbatim", descs == [desc],
        f"rc={p.returncode} got={descs}")

subprocess.run(["find", str(tmp), "-depth", "-delete"], check=False)
print(f"test-script-injection: {PASS} passed, {FAIL} failed")
sys.exit(0 if FAIL == 0 else 1)
