#!/usr/bin/env python3
"""Recorded check runs and the code gates they satisfy (W4-9, R1).

    record-run.py record [--project DIR] [--check NAME ...]
    record-run.py exec   [--project DIR] --name NAME [--hook] [--stdin FILE] -- COMMAND [ARG ...]
    record-run.py gate   [--project DIR] --gate GATE
    record-run.py hook                       (PostToolUse on Write|Edit; reads the hook JSON on stdin)

A project declares its lint, type and test commands in `.conductor/checks.json`:

    {"format": "bulletproof.checks.v1",
     "checks": {"test": {"argv": ["python3", "-m", "pytest", "-q"], "timeout_s": 1800},
                "lint": {"argv": ["ruff", "check", "."]}}}

`record` runs each declared check (an argv list, never a shell string) in the project
directory and writes, per check, `.conductor/runs/<name>.out` (stdout and stderr) and
`.conductor/runs/<name>.json`, a `bulletproof.recorded-run.v1` record: the command, its
exit code, the SHA-256 of the output and a fingerprint of the code it ran on (the git
HEAD tree plus every uncommitted change, leaving out the build's own state files). The
verdict is `passed` when the command exited 0 and `refused` otherwise. Exit 0 when every
check passed, 1 otherwise.

`exec` records any one command the same way, under a name of your choosing. With `--hook`
the command is a Claude Code hook: it is given `--stdin FILE` as its input, and its verdict
is `refused` when it denies or blocks (`permissionDecision: deny`, `decision: block`, or
exit 2), `passed` otherwise. This is how a guard's refusal becomes a recorded run.

`gate` judges one code gate from `gates.yaml` (shipped beside this script's directory):
every check the gate needs must have a record whose command is the declared one, whose
output still has its recorded hash, that exited 0, did not change the project while it ran,
and whose code fingerprint is the code as it is now; `exec` runs never back a gate. Prints SATISFIED or REFUSED with the reasons; exit 0 or 1.

`hook` is the Write/Edit handler: PostToolUse, and PreToolUse with `--pre`. On a write of
`conductor-state.json` or `workflow-state.json` it reads the state (with `--pre`, the text
the write would leave), and for each code gate whose status this write newly sets to a
satisfying value (`pass`, `advisory_pass_with_findings`, and `skipped` on an advisory tier)
it runs the `gate` check. A refusal on a blocking tier (STANDARD, MAJOR, CRITICAL, or an
unknown tier; `tier`, else governance.conductor_tier) denies the write with `--pre`, and
otherwise prints {"decision": "block", "reason": ...} and exits 2, as `post-state-write.sh`
does; on an advisory tier (MINOR, TRIVIAL) it is a system message. A project that declares
no checks gets a system message saying its code gates are backed by no recorded run; it is
not blocked (declaring checks is how a project opts in). A write under the runs folder is
refused (records are written by this script only). "Newly" is tracked per state file and
workflow in `.conductor/runs/gate-status.json`: a refused gate is removed from it, so every
later write that sets it is judged again until a passing run backs it.

Fail-open posture: like the kernel's other state hook, `hook` passes the write with a
system message when it cannot run (unreadable state, a broken gates.yaml, any internal error). `gate` and
`record` fail closed: a check they cannot judge is a refusal.

Standard library only; Python 3.9+.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

RUN_FORMAT = "bulletproof.recorded-run.v1"
CHECKS_FORMAT = "bulletproof.checks.v1"
KERNEL_ROOT = Path(__file__).resolve().parent.parent
GATES_FILE = KERNEL_ROOT / "gates.yaml"
STATE_FILES = ("conductor-state.json", "workflow-state.json")
# The build's own bookkeeping changes during a build without changing the code a check ran on.
FINGERPRINT_EXCLUDE = (".conductor/runs/", ".conductor/change-log.jsonl", ".conductor/change-log-archive/",
                       ".conductor-cache/", "conductor-state.json", "workflow-state.json", "BRD-tracker.json",
                       "claude_progress.txt")
NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_OUTPUT = 64 * 1024 * 1024
DEFAULT_TIMEOUT = 1800
GIT_TIMEOUT = [120]  # seconds per git call; the hook lowers it to stay inside its own 30 s budget
RESERVED_NAMES = {"gate-status"}
BLOCKING_TIERS = {"STANDARD", "MAJOR", "CRITICAL"}
ADVISORY_TIERS = {"MINOR", "TRIVIAL"}


class RunError(Exception):
    pass


# ---------- gates.yaml ----------

def _scalar(text: str) -> Any:
    text = text.strip()
    if text.startswith("[") and text.endswith("]"):
        inner = text[1:-1].strip()
        return [_scalar(p) for p in inner.split(",")] if inner else []
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "'\"":
        return text[1:-1]
    if not text or any(c in text for c in "{}[]&*!|>%@`"):
        raise RunError(f"gates.yaml: unsupported value {text!r}")
    return text


def parse_gates_yaml(text: str) -> dict[str, Any]:
    """The subset gates.yaml uses: comments, nested mappings by two-space indents, scalars, [a, b] lists."""
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]
    for n, raw in enumerate(text.splitlines(), 1):
        line = re.sub(r"\s+#.*$", "", raw) if not raw.lstrip().startswith("#") else ""
        if not line.strip():
            continue
        indent = len(line) - len(line.lstrip(" "))
        if "\t" in line[:indent + 1] or indent % 2:
            raise RunError(f"gates.yaml line {n}: indent with two spaces")
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_-]*):(?:\s+(.*))?", line.strip())
        if not m:
            raise RunError(f"gates.yaml line {n}: expected 'key: value' or 'key:'")
        while stack and indent <= stack[-1][0]:
            stack.pop()
        if not stack:
            raise RunError(f"gates.yaml line {n}: bad indentation")
        parent = stack[-1][1]
        key, value = m.group(1), m.group(2)
        if key in parent:
            raise RunError(f"gates.yaml line {n}: duplicate key {key}")
        if value is None or value == "":
            child: dict[str, Any] = {}
            parent[key] = child
            stack.append((indent, child))
        else:
            parent[key] = _scalar(value)
    return root


def load_gates(path: Path = GATES_FILE) -> dict[str, Any]:
    try:
        data = parse_gates_yaml(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise RunError(f"cannot read {path}: {exc}") from None
    gates = data.get("code_gates")
    if data.get("version") != 1 or not isinstance(gates, dict) or not gates:
        raise RunError(f"{path}: expected version: 1 and a code_gates mapping")
    for gid, spec in gates.items():
        if not isinstance(spec, dict) or not isinstance(spec.get("required", []), list) or \
                not isinstance(spec.get("if_declared", []), list):
            raise RunError(f"{path}: code gate {gid} needs required: [...] and if_declared: [...] lists")
    return data


# ---------- the project's declared checks ----------

def load_checks(project: Path, checks_file: str) -> dict[str, dict[str, Any]] | None:
    """The declared checks, or None when the project declares none. A malformed file is an error."""
    path = project / checks_file
    if not os.path.lexists(path):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise RunError(f"cannot read {checks_file}: {type(exc).__name__}: {str(exc)[:120]}") from None
    if not isinstance(data, dict) or data.get("format") != CHECKS_FORMAT or not isinstance(data.get("checks"), dict):
        raise RunError(f"{checks_file}: expected {{\"format\": \"{CHECKS_FORMAT}\", \"checks\": {{...}}}}")
    out = {}
    for name, spec in data["checks"].items():
        if not (isinstance(name, str) and NAME_RE.fullmatch(name)):
            raise RunError(f"{checks_file}: check name {name!r} is not lower-case letters, digits, - or _")
        argv = spec.get("argv") if isinstance(spec, dict) else None
        if not (isinstance(argv, list) and argv and all(isinstance(a, str) and a for a in argv)):
            raise RunError(f"{checks_file}: check {name} needs \"argv\", a non-empty list of strings")
        timeout = spec.get("timeout_s", DEFAULT_TIMEOUT)
        if not (isinstance(timeout, int) and not isinstance(timeout, bool) and 1 <= timeout <= 86400):
            raise RunError(f"{checks_file}: check {name}: timeout_s must be a whole number of seconds")
        out[name] = {"argv": argv, "timeout_s": timeout}
    return out


# ---------- the code fingerprint ----------

def _git(project: Path, *args: str) -> bytes:
    # no repository-configured helper runs while the code is only being read (core.fsmonitor is a command)
    proc = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c",
                           "core.fileMode=true", "-C",
                           str(project), *args], capture_output=True, timeout=GIT_TIMEOUT[0])
    if proc.returncode != 0:
        raise RunError(f"git {args[0]} failed: {proc.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return proc.stdout


_OUTBOX = re.compile(r"^\.conductor-audit-outbox\.(?:json|lock|spill-[0-9a-f]{32}\.json)"
                     r"(?:\.(?:[a-z0-9_]{8}\.tmp|corrupt-[0-9]+-[0-9]+))?$")


def _excluded(rel: str) -> bool:
    if _OUTBOX.match(rel):
        return True
    return any(rel == p.rstrip("/") or (p.endswith("/") and rel.startswith(p)) for p in FINGERPRINT_EXCLUDE)


def _blob_id(raw_len: int, chunks, algo: str) -> str:
    h = hashlib.new(algo)
    h.update(b"blob %d\0" % raw_len)
    for chunk in chunks:
        h.update(chunk)
    return h.hexdigest()


def _worktree_entry(full: Path, algo: str) -> str | None:
    """'<mode> <object id>' for a file as git would store it, so a run recorded on uncommitted changes keeps its
    fingerprint once the same content is committed. None for a deleted file."""
    if full.is_symlink():
        target = os.fsencode(os.readlink(full))
        return f"120000 {_blob_id(len(target), [target], algo)}"
    if full.is_dir():  # a submodule or a nested repository: its checked-out commit
        try:
            return f"160000 {_git(full, 'rev-parse', 'HEAD').decode().strip()}"
        except (RunError, OSError, subprocess.TimeoutExpired):
            return "160000 unknown"
    if not full.is_file():
        return None
    mode = "100755" if os.access(full, os.X_OK) else "100644"
    try:
        size = full.stat().st_size
        with open(full, "rb") as fh:
            return f"{mode} {_blob_id(size, iter(lambda: fh.read(1 << 20), b''), algo)}"
    except OSError as exc:  # an unreadable file is a refusal, never a crash
        raise RunError(f"cannot read {full.name} to fingerprint the code: {exc.strerror or exc}") from None


def code_fingerprint(project: Path) -> dict[str, Any]:
    """{"commit", "fingerprint"}: the project as git would commit it now (every file at HEAD with every
    uncommitted change git does not ignore applied, by mode and object id), leaving out the build's own
    bookkeeping (FINGERPRINT_EXCLUDE). The same content gives the same fingerprint committed or not."""
    project = project.resolve()
    try:
        top = Path(_git(project, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    except (RunError, OSError, subprocess.TimeoutExpired):
        raise RunError(f"{project} is not in a git repository, so a run cannot be tied to the code") from None
    prefix = "" if project == top else project.relative_to(top).as_posix() + "/"
    try:
        commit = _git(project, "rev-parse", "--verify", "-q", "HEAD").decode().strip()
    except RunError:
        commit = None
    try:
        algo = _git(project, "rev-parse", "--show-object-format").decode().strip() or "sha1"
    except RunError:
        algo = "sha1"
    algo = algo if algo in ("sha1", "sha256") else "sha1"
    hidden = [e[2:].decode("utf-8", "surrogateescape") for e in _git(project, "ls-files", "-v", "-z", "--", ".")
              .split(b"\0") if e and (e[:1].islower() or e[:1] == b"S")]
    if hidden:
        raise RunError(f"{len(hidden)} tracked file(s) are marked assume-unchanged or skip-worktree (e.g. "
                       f"{hidden[0]}), so git cannot say whether they changed; clear the mark "
                       f"(git update-index --no-assume-unchanged --no-skip-worktree)")
    tree: dict[str, str] = {}
    if commit:  # ls-tree from inside the project lists paths relative to it
        for item in [e for e in _git(project, "ls-tree", "-r", "-z", "HEAD", "--", ".").split(b"\0") if e]:
            meta, _, path = item.partition(b"\t")
            rel = path.decode("utf-8", "surrogateescape")
            if not _excluded(rel):
                mode, _kind, oid = meta.decode().split(" ")
                tree[rel] = f"{mode} {oid}"
    # status lists paths relative to the repository's top
    status = _git(project, "status", "--porcelain=v1", "-z", "--untracked-files=all", "--no-renames",
                  "--ignore-submodules=none", "--", ".")
    for item in [e for e in status.split(b"\0") if e]:
        path = item[3:].decode("utf-8", "surrogateescape")
        if prefix and not path.startswith(prefix):
            continue
        rel = path[len(prefix):].rstrip("/")
        if not _excluded(rel):
            entry = _worktree_entry(top / path, algo)
            if entry is None:
                tree.pop(rel, None)
            else:
                tree[rel] = entry
    digest = hashlib.sha256(("tree\n" + "\n".join(f"{k}\0{v}" for k, v in sorted(tree.items())))
                            .encode("utf-8", "surrogateescape"))
    return {"commit": commit, "fingerprint": "sha256:" + digest.hexdigest()}


# ---------- recording ----------

def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _atomic_write(path: Path, raw: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(raw)
        os.chmod(tmp, 0o600)  # evidence for the project's owner; a dossier copies it to share it
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def ensure_runs_dir(out_dir: Path) -> None:
    """Create the runs folder with a .gitignore of `*`: records are evidence kept beside the code, never part of
    it, so they leave `git status` clean (post-state-write.sh refuses a phase move on a dirty tree)."""
    if out_dir.is_symlink() or out_dir.parent.is_symlink():
        raise RunError(f"{out_dir} is or sits under a symbolic link; recorded runs must be a real folder of the "
                       f"project")
    out_dir.mkdir(parents=True, exist_ok=True)
    ignore = out_dir / ".gitignore"
    if not ignore.is_file():
        _atomic_write(ignore, b"# recorded runs (scripts/record-run.py): evidence, not code\n*\n")


def hook_decision(stdout: bytes, exit_code: int | None) -> str | None:
    """'deny' / 'block' when a Claude Code hook's output refuses the call, else None."""
    if exit_code == 2:
        return "block"
    try:
        data = json.loads(stdout.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    hso = data.get("hookSpecificOutput")
    if isinstance(hso, dict) and hso.get("permissionDecision") == "deny":
        return "deny"
    if data.get("decision") == "block":
        return "block"
    return None


def run_and_record(project: Path, runs_dir: str, name: str, argv: list[str], timeout: int, *,
                   stdin_raw: bytes | None = None, hook: bool = False, declared: bool = False) -> dict[str, Any]:
    if not NAME_RE.fullmatch(name) or name in RESERVED_NAMES:
        raise RunError(f"check name {name!r} is reserved or not lower-case letters, digits, - or _")
    code = code_fingerprint(project)  # before the run: the code the command was given
    started, t0 = _now(), time.monotonic()
    timed_out = False
    try:
        # its own process group, so a timeout kills what it started too (a grandchild holding the pipes open
        # would otherwise keep communicate() waiting after the timeout)
        proc = subprocess.Popen(argv, cwd=str(project), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, start_new_session=True)
        try:
            stdout, stderr = proc.communicate(stdin_raw if stdin_raw is not None else b"", timeout=timeout)
            exit_code = proc.returncode
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                proc.kill()
            try:
                stdout, stderr = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                stdout, stderr = b"", b""
            stdout, stderr, exit_code, timed_out = stdout or b"", stderr or b"", None, True
    except OSError as exc:
        stdout, stderr, exit_code = b"", f"record-run: cannot start {argv[0]}: {exc}\n".encode(), 127
    duration = round(time.monotonic() - t0, 3)
    after = code_fingerprint(project)
    output = stdout + (b"\n--- stderr ---\n" + stderr if stderr else b"")
    if len(output) > MAX_OUTPUT:
        output = output[:MAX_OUTPUT] + b"\n[record-run: output truncated at 64 MiB]\n"
    decision = hook_decision(stdout, exit_code) if hook else None
    passed = not timed_out and exit_code == 0 and decision is None
    record = {
        "format": RUN_FORMAT,
        "check": name,
        "argv": argv,
        "kind": "hook" if hook else "command",
        "started_at": started,
        "finished_at": _now(),
        "duration_s": duration,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "verdict": "passed" if passed else "refused",
        "output_file": f"{name}.out",
        "output_sha256": hashlib.sha256(output).hexdigest(),
        "output_bytes": len(output),
        "code": code,
        "code_changed_during_run": after["fingerprint"] != code["fingerprint"],
        "recorder": "bulletproof-conductor-kernel scripts/record-run.py",
        "declared": declared,
        "timeout_s": timeout,
    }
    if hook:
        record["hook_decision"] = decision
        record["stdin_sha256"] = hashlib.sha256(stdin_raw or b"").hexdigest()
    out_dir = project / runs_dir
    ensure_runs_dir(out_dir)
    _atomic_write(out_dir / f"{name}.out", output)
    _atomic_write(out_dir / f"{name}.json", (json.dumps(record, indent=2, sort_keys=True) + "\n").encode())
    return record


def _say_record(rec: dict[str, Any], runs_dir: str) -> str:
    how = "timed out" if rec["timed_out"] else f"exit {rec['exit_code']}"
    if rec.get("hook_decision"):
        how += f", hook decision {rec['hook_decision']}"
    return (f"RECORDED {rec['check']}: {rec['verdict']} ({how}), output sha256 {rec['output_sha256'][:16]}..., "
            f"{rec['duration_s']}s -> {runs_dir}/{rec['check']}.json")


# ---------- judging a gate ----------

def judge_gate(project: Path, gate: str, gates: dict[str, Any]) -> tuple[bool, list[str], list[str]]:
    """(satisfied, reasons it is not, what backs it)."""
    spec = gates["code_gates"].get(gate)
    if spec is None:
        raise RunError(f"{gate} is not a code gate in gates.yaml")
    checks = load_checks(project, gates["checks_file"])
    if checks is None:
        return False, [f"the project declares no checks ({gates['checks_file']} is missing)"], []
    needed = [c for c in spec.get("required", [])] + [c for c in spec.get("if_declared", []) if c in checks]
    reasons, backing = [], []
    for name in spec.get("required", []):
        if name not in checks:
            reasons.append(f"the project declares no `{name}` command in {gates['checks_file']}")
    now_cache: list[dict[str, Any]] = []

    def now() -> dict[str, Any]:  # the fingerprint only when a record needs it: a missing record is cheap to report
        if not now_cache:
            now_cache.append(code_fingerprint(project))
        return now_cache[0]

    runs = project / gates["runs_dir"]
    rel_parts = Path(gates["runs_dir"]).parts
    if any((project.joinpath(*rel_parts[:i + 1])).is_symlink() for i in range(len(rel_parts))):
        return False, [f"{gates['runs_dir']} is or sits under a symbolic link; recorded runs must be a real folder of "
                       f"the project"], []
    for name in dict.fromkeys(needed):
        if name not in checks:
            continue
        rec_path = runs / f"{name}.json"
        try:
            rec = json.loads(rec_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            reasons.append(f"no recorded run of `{name}` (run scripts/record-run.py record)")
            continue
        except (OSError, ValueError, RecursionError) as exc:
            reasons.append(f"the recorded run of `{name}` cannot be read: {type(exc).__name__}")
            continue
        if not isinstance(rec, dict) or rec.get("format") != RUN_FORMAT or rec.get("check") != name:
            reasons.append(f"{gates['runs_dir']}/{name}.json is not a {RUN_FORMAT} record of `{name}`")
            continue
        if rec.get("argv") != checks[name]["argv"] or rec.get("kind") != "command" or rec.get("declared") is not True \
                or rec.get("timeout_s") != checks[name]["timeout_s"]:
            reasons.append(f"the recorded run of `{name}` is not a run of the declared check (record it with "
                           f"`record-run.py record`, not `exec`)")
            continue
        try:
            out = (runs / f"{name}.out").read_bytes()
        except OSError:
            reasons.append(f"the recorded output of `{name}` is missing")
            continue
        if hashlib.sha256(out).hexdigest() != rec.get("output_sha256"):
            reasons.append(f"the recorded output of `{name}` no longer matches its recorded SHA-256")
            continue
        if type(rec.get("exit_code")) is not int or rec.get("exit_code") != 0 or rec.get("verdict") != "passed" \
                or rec.get("timed_out") is not False:
            how = "timed out" if rec.get("timed_out") else f"exited {rec.get('exit_code')}"
            reasons.append(f"the recorded run of `{name}` {how} (output sha256 {str(rec.get('output_sha256'))[:16]}"
                           f"..., {gates['runs_dir']}/{name}.out)")
            continue
        code = rec.get("code") if isinstance(rec.get("code"), dict) else {}
        if rec.get("code_changed_during_run") is not False:
            reasons.append(f"`{name}` changed the project while it ran (it wrote or edited a file git does not "
                           f"ignore), so what it checked is not known; gitignore what it writes and record it again")
            continue
        try:
            here = now()["fingerprint"]
        except RunError as exc:
            return False, [str(exc)], []
        if code.get("fingerprint") != here:
            reasons.append(f"the recorded run of `{name}` is of other code than is here now (the code changed "
                           f"after it ran); record it again")
            continue
        backing.append(f"`{name}` passed (exit 0, output sha256 {rec['output_sha256'][:16]}...)")
    return not reasons, reasons, backing


def cmd_gate(args: argparse.Namespace) -> int:
    try:
        gates = load_gates()
        ok, reasons, backing = judge_gate(Path(args.project), args.gate, gates)
    except RunError as exc:
        print(f"REFUSED {args.gate}: cannot judge the gate: {exc}")
        return 1
    if ok:
        print(f"SATISFIED {args.gate}: " + "; ".join(backing))
        return 0
    print(f"REFUSED {args.gate}: " + "; ".join(reasons))
    return 1


# ---------- commands ----------

def cmd_record(args: argparse.Namespace) -> int:
    project = Path(args.project)
    try:
        gates = load_gates()
        checks = load_checks(project, gates["checks_file"])
        if checks is None:
            raise RunError(f"the project declares no checks: write {gates['checks_file']} first")
        names = args.check or list(checks)
        if not names:
            raise RunError(f"{gates['checks_file']} declares no checks")
        unknown = [n for n in names if n not in checks]
        if unknown:
            raise RunError(f"not declared in {gates['checks_file']}: {', '.join(unknown)}")
        all_ok = True
        for name in names:
            rec = run_and_record(project, gates["runs_dir"], name, checks[name]["argv"], checks[name]["timeout_s"],
                                 declared=True)
            print(_say_record(rec, gates["runs_dir"]))
            all_ok = all_ok and rec["verdict"] == "passed"
    except RunError as exc:
        print(f"record-run: {exc}", file=sys.stderr)
        return 2
    return 0 if all_ok else 1


def cmd_exec(args: argparse.Namespace) -> int:
    project = Path(args.project)
    argv = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not argv or not all(argv):
        print("record-run: exec needs a command after --, with no empty argument", file=sys.stderr)
        return 2
    if not 1 <= args.timeout <= 86400:
        print("record-run: --timeout must be 1 to 86400 seconds", file=sys.stderr)
        return 2
    try:
        gates = load_gates()
        stdin_raw = Path(args.stdin).read_bytes() if args.stdin else None
        rec = run_and_record(project, gates["runs_dir"], args.name, argv, args.timeout, stdin_raw=stdin_raw,
                             hook=args.hook)
    except (RunError, OSError) as exc:
        print(f"record-run: {exc}", file=sys.stderr)
        return 2
    print(_say_record(rec, gates["runs_dir"]))
    return 0 if rec["verdict"] == "passed" else 1


def _as_shell_reads(value: Any) -> Any:
    """A JSON string as the kernel's `$(jq -r ...)` leaves it in a shell variable: NUL bytes dropped, trailing
    newlines stripped."""
    return value.replace("\x00", "").rstrip("\n") if isinstance(value, str) else value


def _satisfying(status: Any, advisory: bool) -> bool:
    status = _as_shell_reads(status)
    return status in ("pass", "advisory_pass_with_findings") or (advisory and status == "skipped")


def cmd_hook(args: argparse.Namespace) -> int:
    GIT_TIMEOUT[0] = 20  # inside the hook's 30 s budget

    def _deadline(_sig, _frm):
        raise TimeoutError("the check took longer than its 25 s budget")
    if hasattr(signal, "SIGALRM"):  # say so before the harness's 30 s timeout passes the write in silence
        signal.signal(signal.SIGALRM, _deadline)
        signal.alarm(25)
    try:
        return _hook(args)
    except Exception as exc:  # a crash must not pass silently: say the gates were not checked
        print(json.dumps({"systemMessage": f"CODE GATES NOT CHECKED (W4-9): the check failed: "
                                           f"{type(exc).__name__}: {str(exc)[:200]}"}))
        return 0


def _block(reason: str) -> int:
    print(json.dumps({"decision": "block", "reason": reason}))
    print(reason, file=sys.stderr)
    return 2


def _after_edit(path: Path, ti: dict[str, Any], tool: str) -> str | None:
    """The file's text once this Write / Edit / MultiEdit is applied, or None when that cannot be worked out."""
    if tool == "Write":
        content = ti.get("content")
        return content if isinstance(content, str) else None
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, ValueError):
        return None
    edits = ti.get("edits") if tool == "MultiEdit" else [ti]
    if not isinstance(edits, list):
        return None
    for e in edits:
        old, new = (e.get("old_string"), e.get("new_string")) if isinstance(e, dict) else (None, None)
        if not (isinstance(old, str) and isinstance(new, str)) or old not in text:
            return None
        text = text.replace(old, new) if e.get("replace_all") else text.replace(old, new, 1)
    return text


def _tier_of(state: dict[str, Any]) -> str:
    """As post-state-write.sh reads it: `tier`, else governance.conductor_tier; unknown or absent is MAJOR."""
    tier = state.get("tier")
    if (tier is None or tier is False) and isinstance(state.get("governance"), dict):  # jq's `//`: null, false only
        tier = state["governance"].get("conductor_tier")
    tier = _as_shell_reads(tier)
    return tier if isinstance(tier, str) and tier in BLOCKING_TIERS | ADVISORY_TIERS else "MAJOR"


def _hook(args: argparse.Namespace) -> int:
    pre = bool(getattr(args, "pre", False))

    def note(msg: str) -> int:
        print(json.dumps({"systemMessage": msg}))
        return 0

    def refuse(reason: str) -> int:
        if pre:  # before the write: it does not happen
            print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                     "permissionDecisionReason": reason}}))
            return 0
        return _block(reason)

    try:
        payload = json.loads(sys.stdin.read() or "{}")
        tool = payload.get("tool_name") if isinstance(payload, dict) else None
        ti = payload.get("tool_input") if isinstance(payload, dict) else None
        file_path = (ti or {}).get("file_path") or (ti or {}).get("filePath") if isinstance(ti, dict) else None
    except ValueError:
        return 0
    if not isinstance(file_path, str):
        return 0
    try:
        gates_cfg = load_gates()
    except RunError as exc:
        return note(f"CODE GATES NOT CHECKED (W4-9): {exc}")
    runs_parts = tuple(x.casefold() for x in Path(gates_cfg["runs_dir"]).parts)
    n = len(runs_parts)
    guarded = False  # a project's evidence folder: beside its checks.json or state file, or holding gate-status.json
    for parts in (Path(os.path.abspath(file_path)).parts, Path(file_path).resolve().parts):  # as named and resolved
        low = tuple(x.casefold() for x in parts)  # case-insensitive file systems
        for i in range(1, len(low) - n):
            if low[i:i + n] == runs_parts:
                base = Path(*parts[:i])
                if (base / gates_cfg["checks_file"]).exists() or any((base / n).exists() for n in STATE_FILES) or \
                        (base / gates_cfg["runs_dir"] / "gate-status.json").exists():
                    guarded = True
    if guarded:
        # a recorded run or the gate bookkeeping written by a tool, not by record-run.py: set it aside so it
        # cannot back a gate (the gate is judged again against what record-run.py writes)
        target = Path(file_path)
        if pre:
            return refuse(f"CODE GATE BOOKKEEPING REFUSED (W4-9): {target.name} under {gates_cfg['runs_dir']} is "
                          f"written by scripts/record-run.py only. Record a run with `scripts/record-run.py record`.")
        aside = target.with_name(f"{target.name}.tampered-{int(time.time())}")
        try:
            if target.exists():
                os.replace(target, aside)
        except OSError:
            pass
        return _block(f"CODE GATE BOOKKEEPING REFUSED (W4-9): {target.name} under {gates_cfg['runs_dir']} is "
                      f"written by scripts/record-run.py only; the written file was moved to {aside.name} and does "
                      f"not count. Record a run with `scripts/record-run.py record`.")
    real = Path(file_path).resolve()  # a link is judged as the file it points to, in that file's project
    canon = {n.casefold(): n for n in STATE_FILES}  # case-insensitive file systems: one file, two spellings
    named = canon.get(os.path.basename(file_path).casefold())
    target = canon.get(real.name.casefold())
    if named is None and target is None:
        return 0
    state_path = real if target is not None else Path(os.path.abspath(file_path))
    state_name = target or named
    gates = gates_cfg
    before_vs: dict[str, Any] = {}
    if pre:
        try:
            raw_before = state_path.read_text(encoding="utf-8") if state_path.is_file() else ""
            before = json.loads(raw_before[1:] if raw_before.startswith("\ufeff") else raw_before) if raw_before \
                else {}
            vsb = before.get("verification_status") if isinstance(before, dict) else None
            before_vs = vsb if isinstance(vsb, dict) else {}
        except (OSError, ValueError, RecursionError):
            before_vs = {}
        text = _after_edit(state_path, ti, tool if isinstance(tool, str) else "")
        if text is None:
            try:
                opted_in = load_checks(state_path.parent, gates["checks_file"]) is not None
            except RunError:
                opted_in = True
            if opted_in:  # cannot tell what the write leaves, and a PostToolUse refusal cannot undo it
                return refuse("CODE GATE CHECK CANNOT JUDGE THIS EDIT (W4-9): the text it would leave in "
                              f"{state_path.name} cannot be worked out before it runs; write the whole file "
                              "with Write instead")
            return 0
    else:
        if not state_path.is_file():
            return 0
        try:
            text = state_path.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            return note(f"CODE GATES NOT CHECKED (W4-9): {exc}")
    try:
        state = json.loads(text[1:] if text.startswith("\ufeff") else text)  # jq reads past a byte-order mark too
    except (ValueError, RecursionError):
        state = None
    if not isinstance(state, dict):
        try:
            opted_in = load_checks(state_path.parent, gates["checks_file"]) is not None
        except RunError:
            opted_in = True
        if opted_in:  # a state the kernel's jq may still read must not pass unjudged
            return refuse(f"CODE GATE CHECK CANNOT READ {state_path.name} (W4-9): it is not a JSON object this "
                          f"check can parse, so its code gates cannot be judged; write it as plain JSON")
        return 0
    project = state_path.parent
    seen_path = project / gates["runs_dir"] / "gate-status.json"
    rel_parts = Path(gates["runs_dir"]).parts
    linked = any(project.joinpath(*rel_parts[:i + 1]).is_symlink() for i in range(len(rel_parts)))
    try:
        seen = {} if linked else json.loads(seen_path.read_text(encoding="utf-8"))
        seen = seen if isinstance(seen, dict) else {}
    except (OSError, ValueError, RecursionError):
        seen = {}
    # one workflow's bookkeeping never vouches for another's: keyed by the state file and the workflow's identity
    ident = next((v for k in ("workflow_id", "initiated_at", "session_started_at", "started_at", "created_at")
                  for v in [state.get(k)] if isinstance(v, str) and v), "")
    key = state_name + (f"#{ident}" if ident else "")
    seen_here = seen.get(key) if isinstance(seen.get(key), dict) else {}
    new_seen = dict(seen_here)
    # a write cannot relax the tier this hook already saw for the workflow
    tier = _tier_of(state)
    pin_key = f"_tier:{state_name}"  # per state file: a write that renames the workflow keeps the pin
    if tier in ADVISORY_TIERS and seen.get(pin_key) in BLOCKING_TIERS:
        tier = seen[pin_key]
    advisory = tier in ADVISORY_TIERS
    pin_changed = not pre and seen.get(pin_key) != tier  # only a write that landed pins the tier
    if not pre:
        seen[pin_key] = tier
    vs = state.get("verification_status") if isinstance(state.get("verification_status"), dict) else {}
    refusals, notes = [], []
    checks_error = None
    try:
        checks = load_checks(project, gates["checks_file"])
    except RunError as exc:
        checks, checks_error = {}, str(exc)
    for gate in gates["code_gates"]:
        status = vs.get(gate)
        if not _satisfying(status, advisory):
            new_seen[gate] = status
            continue
        if seen_here.get(gate) == status and (not pre or _as_shell_reads(before_vs.get(gate)) == _as_shell_reads(status)):
            continue  # judged when it was set; a later state write does not re-judge it
        if checks is None:
            notes.append(f"{gate} is {status} but the project declares no checks ({gates['checks_file']}), so no "
                         f"recorded run backs it (W4-9; docs/RECORDED-RUNS.md)")
            continue  # not stored as seen: the note repeats until the project declares checks
        if checks_error:
            refusals.append(f"{gate} is set to {status}, but {checks_error}")
            continue
        try:
            ok, reasons, _ = judge_gate(project, gate, gates)
        except RunError as exc:
            ok, reasons = False, [str(exc)]
        if ok:
            new_seen[gate] = status
        else:
            new_seen.pop(gate, None)  # judged again on every later write, whatever it was before
            refusals.append(f"{gate} is set to {status}, but {'; '.join(reasons)}")
    if pre or not ident:  # the write may never land / no workflow to tie it to: store no acceptance
        new_seen = {k: v for k, v in seen_here.items() if k in new_seen}
    stale = [] if pre else [k for k in seen if k.startswith(state_name + "#") and k != key]
    for k in stale:  # one workflow at a time per state file: an older identity's acceptance never comes back
        del seen[k]
    if (new_seen != seen_here or pin_changed or stale) and checks is not None and not linked:
        seen[key] = new_seen
        try:
            ensure_runs_dir(seen_path.parent)
            _atomic_write(seen_path, (json.dumps(seen, indent=2, sort_keys=True) + "\n").encode())
        except (OSError, RunError):
            try:  # stale bookkeeping must not vouch for a later write: without it every gate is judged again
                seen_path.unlink()
            except OSError:
                pass
    if refusals:
        reason = ("CODE GATE REFUSED (W4-9): a code gate is satisfied only by a recorded run of the project's "
                  "declared checks. " + " | ".join(refusals) + ". Run `scripts/record-run.py record` in the "
                  "project and fix what fails, or set the gate back.")
        if advisory:
            return note(reason.replace("REFUSED", "NOT BACKED (advisory tier)", 1))
        return refuse(reason)
    if notes:
        return note("CODE GATES NOT BACKED (W4-9): " + " | ".join(notes))
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Recorded check runs and the code gates they satisfy (W4-9).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("record", help="run the project's declared checks and record each run")
    r.add_argument("--project", default=".")
    r.add_argument("--check", action="append", help="only this declared check (repeatable)")
    r.set_defaults(func=cmd_record)
    e = sub.add_parser("exec", help="run one command and record it under --name")
    e.add_argument("--project", default=".")
    e.add_argument("--name", required=True)
    e.add_argument("--hook", action="store_true", help="the command is a Claude Code hook; a deny/block refuses")
    e.add_argument("--stdin", help="file given to the command on stdin")
    e.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT)
    e.add_argument("command", nargs=argparse.REMAINDER)
    e.set_defaults(func=cmd_exec)
    g = sub.add_parser("gate", help="judge one code gate from gates.yaml against the recorded runs")
    g.add_argument("--project", default=".")
    g.add_argument("--gate", required=True)
    g.set_defaults(func=cmd_gate)
    h = sub.add_parser("hook", help="Write/Edit hook for conductor-state.json writes (PostToolUse; --pre: PreToolUse)")
    h.add_argument("--pre", action="store_true", help="judge the write before it happens and deny it")
    h.set_defaults(func=cmd_hook)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
