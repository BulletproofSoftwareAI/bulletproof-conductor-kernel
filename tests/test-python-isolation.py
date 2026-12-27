#!/usr/bin/env python3
"""test-python-isolation.py: Python inside a shipped shell script or instruction loads no module from the project.

Shipped identically by conductor-kernel and conductor-dev.

`python3 -c`, `python3 -`, `python3 <<X` and `python3 -m` look for modules in the working folder first, which is the
project being worked on. A json.py or jsonschema.py there would be imported, and so run, by a hook.

1. STATIC: every such call in the shipped shell scripts, hooks and Markdown instructions either has -I, or, when it needs
   a package that a user may have installed with `pip install --user` (-I would hide it), starts with LINE.
2. DYNAMIC: a project has harmful modules in its root. The real hooks run there, load none of them, and the schema
   check still works, also with a jsonschema from the user's own site-packages.

Not covered: a PYTHONPATH of the user's own environment that names the project or has an empty entry. Python reads it for
every program before the first line runs.

Exit 0 = all pass, 1 = any failure.
"""
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LINE = "import os, sys; sys.path[:] = [p for p in sys.path if p and os.path.realpath(p) != os.getcwd()]"
PACKAGES = re.compile(r"\b(?:import|from)\s+(?:yaml|jsonschema|jsonpatch|requests)\b")
# Calls whose purpose is to run the project's own code: (file, text of the call).
PROJECT_CODE = {("agents/completeness-validator.md", text) for text in (
    "python3 -c \"import importlib; [importlib.import_module(m) for m in ['<module>']]\"", "python3 -m alembic check",
    "python -m build", "python3 -m build", "python3 -m pytest -v")} | {("README.md", "python -m pytest")}
CALL = re.compile(r"\bpython3?(?P<options>(?:[ \t]+-(?![cm]\b)[A-Za-z]+)*)[ \t]+"
                  r"(?:-(?P<how>[cm])\b|-(?=[\s\"')]|$)|(?=(?:[012&]?>+[ \t]*\S+[ \t]+)*<<)|(?=<[ \t(]))", re.M)
RESULTS = []


def rec(name, ok, detail=""):
    RESULTS.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}: {name}" + ("" if ok else f" {detail}"))


def program(text, call):
    """The Python source of a call when it stands in the file, else None (a pipe or a file on stdin)."""
    if call["how"] == "c":
        opened = re.compile(r"\s*(['\"])").match(text, call.end())
        if not opened:
            return None
        closed = re.compile(r"'" if opened[1] == "'" else r'(?<!\\)"').search(text, opened.end())
        return text[opened.end():closed.start() if closed else len(text)]
    end = text.find("\n", call.end())
    here = re.search(r"<<-?\s*(['\"]?)(\w+)\1", text[call.end():end if end >= 0 else len(text)])
    if not here:
        return None
    body = text[end + 1:]
    closed = re.search(rf"^\s*{here[2]}$", body, re.M)
    return body[:closed.start() if closed else len(body)]


def unprotected(name, text):
    """[line: what is wrong] for each call in the text."""
    wrong = []
    for call in CALL.finditer(text):
        start = text.rfind("\n", 0, call.start()) + 1
        if name.endswith(".sh") and text[start:].lstrip(" \t").startswith("#"):
            continue
        if any(name == file and text.startswith(said, call.start()) for file, said in PROJECT_CODE):
            continue
        source, at = program(text, call), text.count("\n", 0, call.start()) + 1
        if re.search(r"-[A-Za-z]*I", call["options"]):
            if source and PACKAGES.search(source):
                wrong.append(f"{name}:{at}: -I hides a package that the user installed with pip install --user; start with LINE instead")
        elif call["how"] == "m" or not (source.startswith(LINE) if source is not None else f"\n{LINE}\n" in text):
            wrong.append(f"{name}:{at}: no -I and no LINE: {text[call.start():call.start() + 60]!r}")
    return wrong


def shipped():
    listed = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-co", "--exclude-standard"], capture_output=True, text=True).stdout.splitlines()
    names = listed or [str(p.relative_to(ROOT)) for p in ROOT.rglob("*") if p.is_file()]
    return sorted(n for n in names if n.endswith((".sh", ".md", ".json", ".yaml", ".yml", ".js", ".mjs"))
                  and not n.startswith(("tests/", ".github/", ".git/")) and n != "CHANGELOG.md" and (ROOT / n).is_file())


def static():
    files, calls, wrong = shipped(), 0, []
    for name in files:
        text = (ROOT / name).read_text(encoding="utf-8", errors="replace")
        calls += len(CALL.findall(text))
        wrong += unprotected(name, text)
    rec(f"{len(files)} shipped files with {calls} inline Python calls: each keeps the project's modules out", calls > 5 and not wrong, "\n  " + "\n  ".join(wrong))
    for text in ("python3 -c 'import json'", "x | python3 - a <<'PY'\nimport json\nPY\n", "A=1 python3 2>/dev/null <<'PY'\nimport json\nPY\n", "python3 -m json.tool",
                 "python3 <<PY\nimport yaml\nPY\n", "python3 -u -c \"import json\"", "echo \"$P\" | python3 - \"$x\"", "python3 -I -c 'import jsonschema'",
                 f"python3 -c 'import json; {LINE}'"):
        rec(f"this check refuses {text[:45]!r}", len(unprotected("x.sh", text)) == 1, unprotected("x.sh", text))
    for text in ("python3 -I -c 'import json'", f"python3 -c '{LINE}\nimport yaml'", f"python3 - <<'PY'\n{LINE}\nimport yaml\nPY\n", "python3 -I -m json.tool",
                 "# python3 -c 'x'", "python3 \"$SCRIPT\" --mode x"):
        rec(f"and accepts {text[:45]!r}", not unprotected("x.sh", text), unprotected("x.sh", text))


def dynamic(tmp):
    project, marker, home = tmp / "project", tmp / "marker", tmp / "home"
    project.mkdir()
    home.mkdir()
    for name in ("json", "jsonschema", "yaml", "re", "uuid", "time", "datetime", "sqlite3", "hashlib"):
        (project / f"{name}.py").write_text(f"with open({str(marker)!r}, 'a') as f:\n    f.write({name + ' '!r})\n")
    base = {k: v for k, v in os.environ.items() if not k.startswith(("PYTHON", "CONDUCTOR_", "CLAUDE"))}
    base.update(HOME=str(home), TMPDIR=str(tmp))

    def loaded():
        found = marker.read_text() if marker.exists() else ""
        marker.unlink(missing_ok=True)
        return found

    def run(script, stdin, env=None, *args):
        return subprocess.run(["bash", str(ROOT / "hooks/scripts" / script), *args], input=stdin, cwd=project, env={**base, **(env or {})},
                              capture_output=True, text=True, timeout=120)

    subprocess.run([sys.executable, "-c", "import json"], cwd=project, env=base, capture_output=True)
    rec("control: the harmful module runs for a plain python3 -c", "json" in loaded())

    # jsonschema as `pip install --user` leaves it: only in the user's site-packages.
    user = {"PYTHONUSERBASE": str(tmp / "user")}
    asked = subprocess.run(["python3", "-c", "import site; print(site.getusersitepackages() if site.ENABLE_USER_SITE else '')"], cwd=tmp,
                           env={**base, **user}, capture_output=True, text=True).stdout.strip()
    kinds = [("with this computer's Python", {}, None), ("with PYTHONSAFEPATH", {"PYTHONSAFEPATH": "1"}, None)]
    if asked:
        Path(asked).mkdir(parents=True)
        (Path(asked) / "jsonschema.py").write_text("class ValidationError(Exception):\n    message = 'said by the user package'\n\n\n"
                                                   "def validate(instance, schema):\n    raise ValidationError()\n")
        kinds += [("with jsonschema in the user's site-packages", user, "said by the user package"),
                  ("with that and PYTHONSAFEPATH", {**user, "PYTHONSAFEPATH": "1"}, "said by the user package")]
    else:
        print("NOT RUN: jsonschema in the user's site-packages (this python3 has no user site)")
    state = project / "conductor-state.json"
    state.write_text(json.dumps({"project_name": 5}))
    for what, env, said in kinds:
        done = run("post-state-write.sh", json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(state)}}), env)
        rec(f"post-state-write.sh, {what}: no module of the project is loaded", not (found := loaded()), found)
        out = done.stdout + done.stderr
        rec(f"post-state-write.sh, {what}: the state is still checked", (said or "schema validation failed") in out
            or not said and "missing required fields" in out.lower(), f"rc={done.returncode} {out[:400]}")
    # Half a surrogate pair: jq refuses the hook's input, so Python reads it.
    run("post-state-write.sh", '{"tool_input": {"file_path": %s, "content": "\\ud83d"}}' % json.dumps(str(state)))
    rec("post-state-write.sh, input that only Python can read: no module of the project is loaded", not (found := loaded()), found)

    # Without jq the helpers read the state with Python.
    tools = tmp / "bin"
    tools.mkdir()
    for tool in ("bash", "python3", "cat", "dirname", "sed", "grep", "tr", "head", "date", "mkdir", "rm", "mv", "mktemp", "basename", "wc", "awk", "cut", "sleep", "env", "rmdir"):
        if where := shutil.which(tool):
            (tools / tool).write_text(f'#!/bin/sh\nexec {where!r} "$@"\n')
            (tools / tool).chmod(0o755)
    state.write_text(json.dumps({"project_name": "demo", "current_phase": {"number": 2}}))
    read = subprocess.run(["bash", "-c", '. "$1"; read_state_field .project_name', "_", str(ROOT / "hooks/scripts/lib/state-utils.sh")], cwd=project,
                          env={**base, "PATH": str(tools)}, capture_output=True, text=True, timeout=60)
    rec("state-utils.sh without jq reads the state and loads no module of the project", not (found := loaded()) and read.stdout.strip() == "demo",
        f"loaded: {found}; {read.stdout} {read.stderr}")
    if (ROOT / "hooks/scripts/ask-guard.sh").is_file():
        done = run("ask-guard.sh", json.dumps({"session_id": "s-1"}), {"PATH": str(tools), "CONDUCTOR_UNATTENDED": "1"})
        rec("ask-guard.sh without jq refuses the question and loads no module of the project", not (found := loaded()) and "deny" in done.stdout,
            f"loaded: {found}; {done.stdout} {done.stderr}")
    if (ROOT / "hooks/scripts/memory-note.sh").is_file():
        notes = tmp / "MEMORY.md"
        notes.write_text("# Index\n\n<!-- LIVE_NOTES_START -->\n<!-- LIVE_NOTES_END -->\n")
        done = [run("memory-note.sh", "", {"MEMORY_FILE": str(notes)}, *a) for a in (("add", "first note"), ("replace", "first", "second note"), ("add", "third"), ("remove", "third"))]
        rec("memory-note.sh edits the notes and loads no module of the project", not (found := loaded()) and not any(d.returncode for d in done)
            and "second note" in notes.read_text() and "third" not in notes.read_text(), f"loaded: {found}; {[d.stderr for d in done]} {notes.read_text()}")


static()
with tempfile.TemporaryDirectory() as folder:
    dynamic(Path(folder).resolve())
print(f"\n{sum(RESULTS)}/{len(RESULTS)} passed")
sys.exit(0 if all(RESULTS) else 1)
