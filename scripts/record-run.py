#!/usr/bin/env python3
"""Recorded check runs and the code gates they satisfy (W4-9, R1).

    record-run.py record [--project DIR] [--check NAME ...]
    record-run.py exec   [--project DIR] --name NAME [--hook] [--stdin FILE] -- COMMAND [ARG ...]
    record-run.py gate   [--project DIR] --gate GATE
    record-run.py design [--project DIR] --red | --green      (docs/DESIGN-GATE.md)
    record-run.py accept-plan [--project DIR] --plan FILE     (docs/DESIGN-GATE.md)
    record-run.py design [--project DIR] --lint               (process version 2, as the next two)
    record-run.py phase1-check [--project DIR] --source FILE
    record-run.py record-plan [--project DIR] --plan FILE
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
system message when it cannot run (a state file that cannot be opened, a broken gates.yaml). On a blocking tier an error or the
time limit refuses where something is at stake: a code gate being set, the entry into Phase 3, a builder's
start. `gate` and `record` fail closed: a check they cannot judge is a refusal.

Standard library only; Python 3.9+.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import datetime as _dt
import hashlib
import importlib.util
import json
import os
import re
import shlex
import signal
import stat
import subprocess
import sys
import tempfile
import time
import urllib.parse
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # no POSIX locks: two processes at once can lose a record, which refuses
    fcntl = None  # type: ignore[assignment]

RUN_FORMAT = "bulletproof.recorded-run.v1"
CHECKS_FORMAT = "bulletproof.checks.v1"
KERNEL_ROOT = Path(__file__).resolve().parent.parent
GATES_FILE = KERNEL_ROOT / "gates.yaml"
SELF = f"python3 {shlex.quote(str(KERNEL_ROOT / 'scripts' / 'record-run.py'))}"  # a refusal names a command that runs
STATE_FILES = ("conductor-state.json", "workflow-state.json")


def _run_me(project: Path, what: str) -> str:
    """The command a refusal names; it runs from any folder."""
    return f"`{SELF} {what} --project {shlex.quote(os.path.abspath(project))}`"


# The build's own bookkeeping changes during a build without changing the code a check ran on.
FINGERPRINT_EXCLUDE = (".conductor/runs/", ".conductor/change-log.jsonl", ".conductor/change-log-archive/",
                       ".conductor-cache/", "conductor-state.json", "workflow-state.json", "BRD-tracker.json",
                       "claude_progress.txt")
NAME_RE = re.compile(r"[a-z][a-z0-9_-]{0,31}")
MAX_OUTPUT = 64 * 1024 * 1024
DEFAULT_TIMEOUT = 1800
GIT_TIMEOUT = [120]  # seconds per git call; the hook lowers it to stay inside its own 30 s budget
RESERVED_NAMES = {"gate-status", "design-red", "design-green", "design-plans", "design-status",
                  "design-answers", "design-summary", "design-phase1", "review-rounds", "token-cap-status"}
BLOCKING_TIERS = {"STANDARD", "MAJOR", "CRITICAL"}
ADVISORY_TIERS = {"MINOR", "TRIVIAL"}
DESIGN_FILE = ".conductor/design.json"
DESIGN_FORMAT = "bulletproof.design.v1"
DESIGN_RUN_FORMAT = "bulletproof.design-run.v1"
DESIGN_KINDS = ("security", "privacy", "acceptance")
DROPPABLE = {"MEDIUM", "LOW", "INFO"}  # a finding above these closes with a test, never with a reason
RULE_KEYS = ("kind", "rule", "file", "test")  # a recorded run is of the rule with these words
PLAN_SECTIONS = ("Understanding", "Files", "Approach", "Assumptions", "Questions")
SECURITY_OFFICER = ["conductor-kernel:ciso"]
DESIGN_GATES = ("post_architect", "post_qa", "post_ciso", "post_extraction")  # beside spec_alignment, process version 2
DESIGN_DOCS = ("docs/architecture.md", "docs/security-review.md")
DESIGN_MAPS = ("TODO/00-brd-mapping.md", "TODO/00-page-inventory.md", "TODO/00-link-matrix.md")
LINT_CHECKS = (  # what `design --lint` names as checked: the design review looks at the rest by hand
    f"the maps exist: {', '.join(DESIGN_MAPS)}", "every requirement and integration has a todo_file",
    "every todo_file exists", "every todo_file names its requirement", "placeholder text", "every link has a destination",
    "every destination has a specification, and no link is dead", "orphan files",
    "circular links (of Type Redirect; pages that link to each other are ordinary navigation)", "dead-end pages",
    "every requirement has a rule, and every rule id exists", "no rule text stands in a second document")
SPEC_IDS = {"FR-", "TR-", "AR-", "AC-"}  # numbered anew in every specification, so no rule ids there
PLACEHOLDER = re.compile(r"\bTBD\b|\bFIXME\b|\bTODO:|lorem ipsum|coming soon|to be (?:determined|defined|decided)|"
                         r"\[(?:insert|placeholder)\b", re.I)
REQUIREMENT_ID = re.compile(r"(?<![\w-])(?:REQ|INT|FR|NFR|BR|US)-(?:[A-Z]+-)*\d+(?![\w-])")
ANY_ID = re.compile(r"^[\s>#*|_`+-]*(?:\[[ xX]\]\s*)?[*_`]*([A-Z][A-Z0-9]*(?:-[A-Z]+)*-\d+)[*_`]*\s*(?:[:|.)\u2013\u2014-]|$)")
FINISHED = {"completed", "complete", "released", "failed", "cancelled", "stopped"}  # as efficiency-guard.py
OLDER_RUN = "design tests: not applied, run started before this version"
CHANGED = {"test_changed_after_red": "test changed after the failing run",
           "command_changed_after_red": "test command changed after the failing run"}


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

def _git(project: Path, *args: str, stdin: bytes | None = None) -> bytes:
    # no repository-configured helper runs while the code is only being read (core.fsmonitor is a command)
    proc = subprocess.run(["git", "-c", "core.fsmonitor=false", "-c", "core.untrackedCache=false", "-c",
                           "core.fileMode=true", "-C",
                           str(project), *args], input=stdin, capture_output=True, timeout=GIT_TIMEOUT[0],
                          env={**os.environ, "GIT_NO_LAZY_FETCH": "1"})  # a fetch would start core.sshCommand
    if proc.returncode != 0:
        raise RunError(f"git {args[0]} failed: {proc.stderr.decode('utf-8', 'replace').strip()[:200]}")
    return proc.stdout


_OUTBOX = re.compile(r"^\.conductor-audit-outbox\.(?:json|lock|spill-[0-9a-f]{32}\.json)"
                     r"(?:\.(?:[a-z0-9_]{8}\.tmp|corrupt-[0-9]+-[0-9]+))?$")


# The files conductor-dev's release gate writes, by name: a name added to GATE_OUTPUT in its scripts/rc-gate.py must be
# added here. Any other file beside them is code. An artifact counts as output only as a built package.
_RC_TAG = r"v(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)-rc\.[1-9]\d*"
_RELEASE_OUTPUT = re.compile(
    rf"compliance-evidence/attestations/{_RC_TAG}\.intoto\.jsonl"
    rf"|\.conductor/rc/(?:{_RC_TAG}|unversioned)/(?:gate-result\.json|rc-manifest\.json|\.coverage"
    r"|tests-(?:python|node|configured)\.log|install-(?:python|node)\.log|build\.log|coverage-python\.json"
    r"|coverage-(?:node|configured)(?:\.(?:json|info|lcov|xml|txt))?|compliance-report\.(?:json|md|log)"
    r"|provenance-signing-key\.pub\.pem|scans/semgrep\.json|scans/(?:semgrep|gitleaks|trivy)\.(?:sarif|log)"
    r"|scans/codehardener-(?:scan|findings)\.json|conductor-state\.json|junit/[A-Za-z0-9._-]+\.xml"
    rf"|[A-Za-z0-9._-]+-{_RC_TAG}\.src\.tar|artifacts/[A-Za-z0-9._+-]+\.(?:whl|tar\.gz|tgz|zip))")


def _excluded(rel: str) -> bool:
    if _OUTBOX.match(rel) or _RELEASE_OUTPUT.fullmatch(rel):
        return True
    return any(rel == p.rstrip("/") or (p.endswith("/") and rel.startswith(p)) for p in FINGERPRINT_EXCLUDE)


def _blob_id(raw_len: int, chunks, algo: str) -> str:
    h = hashlib.new(algo)
    h.update(b"blob %d\0" % raw_len)
    for chunk in chunks:
        h.update(chunk)
    return h.hexdigest()


def _outside_link(full: Path, top: Path) -> None:
    """Refuse a symbolic link that leaves the repository: what it points to can change without the code changing."""
    target = os.path.realpath(full)
    if target != os.devnull and Path(target) != top and top not in Path(target).parents:
        raise RunError(f"{full.relative_to(top)} is a symbolic link to something outside the repository, so a change "
                       f"there would not be seen; put the file itself in the repository, or add the link to .gitignore "
                       f"without a slash at its end and take it out of git (git rm --cached)")


def _worktree_entry(full: Path, algo: str, known: str | None = None, attrs: dict[str, str] | None = None,
                    crlf: tuple[bool, bool] = (False, False), links_as_files: bool = False) -> str | None:
    """'<mode> <object id>' for what is on disk, as git would store it, so a run recorded on uncommitted changes keeps
    its fingerprint once the same content is committed. None for a deleted file. `known` is the entry git has. The
    file's own bytes count: git is not asked whether it changed, because its answer depends on commands and settings
    of the repository. Two conversions are done here, both of content alone: CRLF line endings where git writes them
    on checkout, and the pointer of a Git LFS file."""
    try:
        info = os.lstat(full)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except OSError as exc:
        raise RunError(f"cannot read {full.name} to fingerprint the code: {exc.strerror or exc}") from None
    mode_known, _, oid_known = (known or "").partition(" ")
    if stat.S_ISLNK(info.st_mode):
        target = os.fsencode(os.readlink(full))
        return f"120000 {_blob_id(len(target), [target], algo)}"
    if stat.S_ISDIR(info.st_mode):  # a submodule or a nested repository: its checked-out commit
        if not os.path.lexists(full / ".git"):  # asked there, git would answer for the repository around it
            if mode_known != "160000":
                return None  # a folder where a file was; its files are listed themselves
            # macOS leaves a .DS_Store file in any folder
            if not any(e.name != ".DS_Store" or e.is_symlink() or not e.is_file() for e in full.iterdir()):
                return known  # a submodule that is not checked out
            raise RunError(NO_COMMIT.format(full.name))
        try:
            prefix, _, head = _git(full, "rev-parse", "--show-prefix", "HEAD").decode().partition("\n")
        except (RunError, OSError, subprocess.TimeoutExpired):
            prefix, head = "?", ""
        if prefix:  # nothing readable, or the answer of the repository around it
            raise RunError(NO_COMMIT.format(full.name))
        return f"160000 {head.strip()}"
    if not stat.S_ISREG(info.st_mode):
        return None
    mode = "100755" if info.st_mode & 0o100 else "100644"
    try:
        with open(full, "rb") as fh:
            if info.st_size > MAX_OUTPUT:
                oid = _blob_id(info.st_size, iter(lambda: fh.read(1 << 20), b""), algo)
                fh.seek(0)
                raw, sha = b"", hashlib.sha256()
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    sha.update(chunk)
                size, digest = info.st_size, sha.hexdigest()
            else:
                raw = fh.read()
                size, digest = len(raw), ""
                oid = _blob_id(size, [raw], algo)
    except OSError as exc:  # an unreadable file is a refusal, never a crash
        raise RunError(f"cannot read {full.name} to fingerprint the code: {exc.strerror or exc}") from None
    if mode_known == "120000" and oid == oid_known and links_as_files:
        return known  # core.symlinks=false: git writes a link as a file that holds its target
    if oid != oid_known and attrs:
        if attrs.get("filter") == "lfs" and size and not raw.startswith(LFS_POINTER):
            pointer = LFS_POINTER + (f"\noid sha256:{digest or hashlib.sha256(raw).hexdigest()}\n"
                                     f"size {size}\n").encode()
            oid = _blob_id(len(pointer), [pointer], algo)
        elif _checked_out_as_crlf(attrs, crlf, raw):
            unix = raw.replace(b"\r\n", b"\n")
            oid = _blob_id(len(unix), [unix], algo)
    return f"{mode} {oid}"


NO_COMMIT = ("the folder {} is a repository of its own (a submodule or a nested repository) with no commit that can be "
             "read, so a change in it would not be seen; commit in it, check the submodule out again, or ignore it")
LFS_POINTER = b"version https://git-lfs.github.com/spec/v1"


def _checked_out_as_crlf(attrs: dict[str, str], crlf: tuple[bool, bool], raw: bytes) -> bool:
    """Whether every line of `raw` ends in CRLF and git writes this file so (gitattributes(5): text, its older name
    crlf, and eol). `crlf`: what the configuration asks for, for a file marked as text and for one without a mark."""
    marks, eol = ("set", "unset", "input", "auto"), attrs.get("eol")
    text = next((attrs[k] for k in ("text", "crlf") if attrs.get(k) in marks), None)  # another value is no mark
    if text == "unset" or not raw.count(b"\n") == raw.count(b"\r\n") > 0:
        return False
    if (text == "auto" or not text and eol not in ("lf", "crlf")) and _binary_for_git(raw):
        return False
    if eol in ("lf", "crlf"):
        return eol == "crlf"
    if text == "input":
        return False
    return crlf[0] if text in ("set", "auto") else crlf[1]


def _binary_for_git(raw: bytes) -> bool:
    """git's own test for a file without a mark (convert.c): a NUL byte, a CR that ends no line, or more than one
    unprintable byte in 128 printable ones."""
    if b"\0" in raw or raw.count(b"\r") != raw.count(b"\r\n"):
        return True
    body = raw.translate(None, b"\r\n")
    odd = len(body) - len(body.translate(None, bytes(c for c in range(32) if c not in b"\b\t\x1b\x0c") + b"\x7f"))
    return (len(body) - odd) >> 7 < odd - raw.endswith(b"\x1a")


def _setting(project: Path, key: str) -> str:
    try:
        return _git(project, "config", "--get", key).decode("utf-8", "replace").strip().lower()
    except RunError:  # not set
        return ""


def _wants_crlf(project: Path) -> tuple[bool, bool]:
    """Whether git writes CRLF for (a file marked as text, a file without a mark)."""
    auto = _setting(project, "core.autocrlf")
    every = auto in ("true", "yes", "on", "1")
    return every or (auto != "input" and _setting(project, "core.eol") == "crlf"), every


def _attributes(project: Path, paths: list[str]) -> dict[str, dict[str, str]]:
    """The attributes that say how git converts each path. Reading them starts no command."""
    if not paths:
        return {}
    names = "\0".join(paths).encode("utf-8", "surrogateescape") + b"\0"
    fields = _git(project, "check-attr", "-z", "--stdin", "filter", "text", "crlf", "eol", stdin=names).split(b"\0")
    out: dict[str, dict[str, str]] = {}
    for path, name, value in zip(fields[::3], fields[1::3], fields[2::3]):
        if value != b"unspecified":
            out.setdefault(path.decode("utf-8", "surrogateescape"), {})[name.decode()] = value.decode("utf-8", "replace")
    return out


def code_fingerprint(project: Path) -> dict[str, Any]:
    """{"commit", "fingerprint"}: the project as git would commit it now (every file at HEAD with every
    uncommitted change git does not ignore applied, by mode and object id), leaving out the build's own
    bookkeeping (FINGERPRINT_EXCLUDE). The same content gives the same fingerprint committed or not, and for a clean
    checkout it is the one of `git ls-tree -r HEAD`: conductor-dev computes that one from the commit it releases."""
    project = project.resolve()
    try:
        top = Path(_git(project, "rev-parse", "--show-toplevel").decode().strip()).resolve()
    except (RunError, OSError, subprocess.TimeoutExpired):
        raise RunError(f"{project} is not in a git repository, so a run cannot be tied to the code") from None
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
    known: dict[str, str] = {}
    staged: set[str] = set()
    if commit:  # both lists, from inside the project, give paths relative to it
        for item in [e for e in _git(project, "ls-tree", "-r", "-z", "HEAD", "--", ".").split(b"\0") if e]:
            meta, _, path = item.partition(b"\t")
            mode, _kind, oid = meta.decode().split(" ")
            known[path.decode("utf-8", "surrogateescape")] = f"{mode} {oid}"
    for item in [e for e in _git(project, "ls-files", "-s", "-z", "--", ".").split(b"\0") if e]:
        meta, _, path = item.partition(b"\t")
        mode, oid, _stage = meta.decode().split(" ")
        rel = path.decode("utf-8", "surrogateescape")
        staged.add(rel)
        if mode == "160000":  # the commit a submodule is to have, also when it is not checked out
            known[rel] = f"{mode} {oid}"
        known.setdefault(rel, f"{mode} {oid}")
    for rel in [r for r, entry in known.items() if entry.startswith("160000 ") and r not in staged]:
        del known[rel]  # a submodule taken out of the index: what is left of it is listed as untracked
    new = _git(project, "ls-files", "-z", "--others", "--exclude-standard", "--", ".").split(b"\0")
    untracked = {e.decode("utf-8", "surrogateescape").rstrip("/") for e in new if e}
    names = untracked | set(known)
    paths = sorted(n for n in names if not _excluded(n))
    attrs, crlf = _attributes(project, paths), _wants_crlf(project)
    links_as_files = _setting(project, "core.symlinks") in ("false", "no", "off", "0")
    tree: dict[str, str] = {}
    for rel in paths:
        if (project / rel).is_symlink() and (rel in staged or rel in untracked):  # else: ignored, on its way out
            _outside_link(project / rel, top)
        entry = _worktree_entry(project / rel, algo, known.get(rel), attrs.get(rel) or ({"text": ""} if crlf[1] else None),
                                crlf, links_as_files)
        if entry is not None:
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


def _run_command(project: Path, argv: list[str], timeout: float, stdin_raw: bytes | None = None
                 ) -> tuple[bytes, bytes, int | None, bool]:
    """(stdout, stderr, exit code or None, timed out) of one command, run without a shell."""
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
    return stdout, stderr, exit_code, timed_out


def _joined_output(stdout: bytes, stderr: bytes) -> bytes:
    output = stdout + (b"\n--- stderr ---\n" + stderr if stderr else b"")
    if len(output) > MAX_OUTPUT:
        output = output[:MAX_OUTPUT] + b"\n[record-run: output truncated at 64 MiB]\n"
    return output


def run_and_record(project: Path, runs_dir: str, name: str, argv: list[str], timeout: int, *,
                   stdin_raw: bytes | None = None, hook: bool = False, declared: bool = False) -> dict[str, Any]:
    if not NAME_RE.fullmatch(name) or name in RESERVED_NAMES:
        raise RunError(f"check name {name!r} is reserved or not lower-case letters, digits, - or _")
    code = code_fingerprint(project)  # before the run: the code the command was given
    started, t0 = _now(), time.monotonic()
    stdout, stderr, exit_code, timed_out = _run_command(project, argv, timeout, stdin_raw)
    duration = round(time.monotonic() - t0, 3)
    after = code_fingerprint(project)
    output = _joined_output(stdout, stderr)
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

def _code_now(project: Path):
    """The fingerprint of the code as it is, taken once and only when a record needs it."""
    cache: list[dict[str, Any]] = []

    def now() -> dict[str, Any]:
        if not cache:
            cache.append(code_fingerprint(project))
        return cache[0]
    return now


def judge_gate(project: Path, gate: str, gates: dict[str, Any], now=None) -> tuple[bool, list[str], list[str]]:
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
    now = now or _code_now(project)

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
            reasons.append(f"no recorded run of `{name}` (run `{SELF} record`)")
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
                           f"`{SELF} record`, not `exec`)")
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


# ---------- the design gate (docs/DESIGN-GATE.md) ----------

def _project_file(project: Path, rel: Any, what: str) -> Path:
    """A real file inside the project, named by a relative path that cannot read as an option."""
    if not (isinstance(rel, str) and rel) or rel.startswith("-") or os.path.isabs(rel) or ".." in Path(rel).parts:
        raise RunError(f"{what} {rel!r} must be a relative path inside the project that does not start with '-'")
    full = (project / rel).resolve()
    if project.resolve() not in full.parents or not full.is_file():
        raise RunError(f"{what} {rel!r} is not a file of the project")
    return full


def _strings(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) and v.strip() for v in value)


def _test_name(rule: dict[str, Any]) -> str:
    """The rule's test without its file, when it is written as a pytest node id."""
    first, sep, rest = rule["test"].partition("::")
    return rest if sep and first == rule["file"] else rule["test"]


def _check_rule(project: Path, rule: dict[str, Any]) -> None:
    if rule.get("kind") not in DESIGN_KINDS:
        raise RunError(f"kind must be one of {', '.join(DESIGN_KINDS)}")
    if not (isinstance(rule.get("rule"), str) and rule["rule"].strip()):
        raise RunError("needs \"rule\", the rule in words")
    for key in ("requirements", "findings", "legal_refs"):
        if not _strings(rule.get(key, [])):
            raise RunError(f"{key} must be a list of ids")
    if "already_met" in rule and not (isinstance(rule["already_met"], str) and rule["already_met"].strip()):
        raise RunError("already_met must name the existing code that meets the rule")
    test, full = rule.get("test"), _project_file(project, rule.get("file"), "test file")
    if not (isinstance(test, str) and test.strip()) or test.startswith("-"):
        raise RunError(f"test {test!r} must be a test name that does not start with '-'")
    test, text = _test_name(rule), full.read_text(encoding="utf-8", errors="replace")
    if "/" in test.partition("::")[0] and "::" in test:
        raise RunError(f"test {test!r} names another file than {rule['file']}")
    dotted = "" if re.search(r"\s", test) else test.rsplit(".", 1)[-1]
    if not (test in text or all(part in text for part in re.split(r"::| > ", test)) or (dotted and dotted in text)):
        raise RunError(f"{rule['file']} has no test named {test!r}")


def _design_data(project: Path) -> dict[str, Any] | None:
    """The design file as it is written, or None when there is none."""
    path = project / DESIGN_FILE
    if not os.path.lexists(path):
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise RunError(f"cannot read {DESIGN_FILE}: {type(exc).__name__}: {str(exc)[:120]}") from None
    if not isinstance(data, dict) or data.get("format") != DESIGN_FORMAT or not isinstance(data.get("rules"), list):
        raise RunError(f"{DESIGN_FILE}: expected {{\"format\": \"{DESIGN_FORMAT}\", \"run\": {{...}}, \"rules\": [...]}}")
    return data


def load_design(project: Path) -> dict[str, Any] | None:
    """The design's rules and how to run their tests, or None when there is no design file."""
    data = _design_data(project)
    if data is None:
        return None
    run, none, dropped = data.get("run"), data.get("none", {}), data.get("dropped", [])
    argv = run.get("argv") if isinstance(run, dict) else None
    if not (_strings(argv) and argv) or not any("{test}" in a or "{junit}" in a for a in argv):
        raise RunError(f"{DESIGN_FILE}: run.argv must be a list of strings with {{test}} (one start per rule) or "
                       f"{{junit}} (one start for all rules)")
    limits = {k: run.get(k, d) for k, d in (("timeout_s", 60), ("total_timeout_s", DEFAULT_TIMEOUT))}
    if not all(type(v) is int and 1 <= v <= 86400 for v in limits.values()):
        raise RunError(f"{DESIGN_FILE}: run.timeout_s and run.total_timeout_s must be 1 to 86400 seconds")
    if not isinstance(none, dict) or not isinstance(dropped, list) or not all(
            isinstance(d, dict) and _strings(d.get("findings")) for d in dropped):
        raise RunError(f"{DESIGN_FILE}: \"none\" maps a kind to a reason; \"dropped\" lists {{findings, reason}}")
    rules, problems = {}, []
    for n, rule in enumerate(data["rules"], 1):
        rid = rule.get("id") if isinstance(rule, dict) else None
        if not (isinstance(rid, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}", rid)) or rid in rules:
            problems.append(f"rule {n} needs an id of its own (letters, digits, '.', '_' or '-')")
            continue
        rules[rid] = rule
        try:
            _check_rule(project, rule)
        except (RunError, OSError) as exc:
            problems.append(f"{rid}: {exc}")
    for kind in DESIGN_KINDS:
        reason = none.get(kind)
        if not any(r.get("kind") == kind for r in rules.values()) and (
                kind == "acceptance" or not (isinstance(reason, str) and reason.strip())):
            problems.append(f"no {kind} rule" + ("" if kind == "acceptance" else f", and no reason in none.{kind}"))
    if problems:
        raise RunError(f"{DESIGN_FILE}: " + "; ".join(problems))
    return {"rules": rules, "argv": argv, **limits,
            "dropped": {f for d in dropped if isinstance(d.get("reason"), str) and d["reason"].strip()
                        for f in d["findings"]}}


def _load_record(project: Path, name: str, key: str) -> dict[str, Any]:
    """The `key` mapping of a record this script wrote under the runs folder; {} when there is none."""
    path = project / ".conductor" / "runs" / name
    if path.parent.is_symlink() or path.parent.parent.is_symlink():
        raise RunError(f"{path.parent} is or sits under a symbolic link; recorded runs must be a real folder")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError) as exc:
        raise RunError(f"cannot read {name}: {type(exc).__name__}") from None
    value = data.get(key) if isinstance(data, dict) else None
    if key == "rules" and value and data.get("code_changed_during_run") is not False and name == "design-green.json":
        raise RunError("the design's tests changed the project while they ran; gitignore what they write, then run "
                       f"{_run_me(project, 'design --green')}")
    if not isinstance(value, dict) or not all(isinstance(v, dict) for v in value.values()):
        raise RunError(f"{name} is not a record this script wrote")
    return value


@contextlib.contextmanager
def _locked(project: Path):
    """Loading and saving a record is one step: a second process waits."""
    out_dir = project / ".conductor" / "runs"
    ensure_runs_dir(out_dir)
    with open(out_dir / "design.lock", "a") as fh:
        if fcntl:
            fcntl.flock(fh, fcntl.LOCK_EX)
        yield


def _save_record(project: Path, name: str, data: dict[str, Any]) -> None:
    out_dir = project / ".conductor" / "runs"
    ensure_runs_dir(out_dir)
    _atomic_write(out_dir / name, (json.dumps(data, indent=2, sort_keys=True) + "\n").encode())


def _sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _in_project(project: Path, name: str) -> str:
    """An absolute path as the project's own: the longest end of it that is a file there. A report made in a
    container has other folders above the project."""
    parts = Path(name).parts
    if not name.startswith("/"):
        return name
    return next((rel for i in range(1, len(parts)) for rel in ["/".join(parts[i:])] if (project / rel).is_file()), name)


def junit_results(project: Path, report: Path, rules: dict[str, dict[str, Any]]) -> tuple[dict[str, str], bool]:
    """(passed, failed, skipped, missing or ambiguous for each rule's test, whether any test failed) from a report."""
    try:
        raw = report.read_bytes()
        if b"<!DOCTYPE" in raw or b"<!ENTITY" in raw or b"\0" in raw:  # no entities, no UTF-16 to hide them
            raise RunError("the JUnit report declares a document type, which this check does not read")
        cases = [(" ".join(_in_project(project, c.get(k) or "") for k in ("classname", "file")), c.get("name") or "",
                  "skipped" if c.find("skipped") is not None or c.get("status") in ("notrun", "disabled") else
                  "failed" if c.find("failure") is not None or c.find("error") is not None else "passed")
                 for c in ET.fromstring(raw).iter("testcase")]
    except (OSError, ET.ParseError):
        cases = []

    def of_file(where: str, file: str) -> bool:  # by path, or as a dotted module name
        path, module = re.escape(file), re.escape(os.path.splitext(file)[0].replace("/", "."))
        return bool(re.search(rf"(?:^|\s)(?:(?:\./)?{path}|{module})(?![\w-])", where))

    def of_rule(where: str, file: str) -> bool:
        if re.search(r"[/.]", where):
            return of_file(where, file)
        name = where[:-1] if where.endswith(" ") else ""  # the class name alone: the report gives no file
        root = project / f"{name}.py"  # pytest names a file in the root `test_a`, without a dot or slash
        if name and file.lower().endswith(".py") and os.path.isfile(root):
            try:
                return os.path.samefile(project / file, root)
            except OSError:
                return False
        return True  # the report names no file

    def has(where: str, scope: str) -> bool:  # a class or describe block, as a whole name
        return bool(re.search(r"(?<!\w)" + re.escape(scope) + r"(?!\w)", where))
    out = {}
    for rid, rule in rules.items():
        *scopes, last = _test_name(rule).split("::")
        found = [(name, result) for where, name, result in cases
                 if of_rule(where, rule["file"])
                 and all(has(where, s) for s in scopes)
                 and (name in (_test_name(rule), last) or name.endswith(" > " + last) or name.startswith(last + "["))]
        variants = {name for name, _ in found if name.startswith(last + "[")}  # one parametrised test
        results = {result for _, result in found}
        out[rid] = ("missing" if not found else
                    "ambiguous" if len(found) > 1 and len(variants) != len(found) else
                    next((r for r in ("failed", "skipped") if r in results), "passed"))
    if "missing" in out.values():
        print(f"NOTE the report names its tests' files as: {', '.join(sorted({w.strip() for w, _, _ in cases})[:5])}")
    return out, any(result == "failed" for _, _, result in cases)


def run_design(project: Path, design: dict[str, Any], rules: dict[str, dict[str, Any]], workflow: str
               ) -> tuple[dict[str, Any], bool]:
    """(one entry per rule, whether the runs changed the project). A command with {junit} starts once."""
    code, entries = code_fingerprint(project), {}
    end = time.monotonic() + design["total_timeout_s"]
    out_dir = project / ".conductor" / "runs"
    ensure_runs_dir(out_dir)

    def run(batch: dict[str, dict[str, Any]], shown: list[str], argv: list[str], limit: float, report: Path | None):
        tests = {rid: _sha(project / rule["file"]) for rid, rule in batch.items()}  # as they are run
        started, t0 = _now(), time.monotonic()
        left = min(limit, end - t0)
        stdout, stderr, exit_code, timed_out = _run_command(project, argv, left) if left > 0 else (b"", b"", None, True)
        output = _joined_output(stdout, stderr)
        if timed_out:
            results = dict.fromkeys(batch, "timeout")
        elif exit_code < 0 or exit_code >= 126:  # killed by a signal, or never started
            results = dict.fromkeys(batch, "not_started" if exit_code in (126, 127) else "crashed")
        elif report:
            results, any_failed = junit_results(project, report, batch)
            if exit_code and not any_failed:  # it ended with an error that no test is
                results = {rid: "crashed" if r == "passed" else r for rid, r in results.items()}
        else:
            results = dict.fromkeys(batch, "failed" if exit_code else "passed")
        digest = hashlib.sha256(output).hexdigest()
        _atomic_write(out_dir / f"design-{digest[:16]}.out", output)
        for rid, rule in batch.items():
            entries[rid] = {
                "kind": rule["kind"], "rule": rule["rule"], "file": rule["file"], "test": rule["test"],
                **{k: rule.get(k, []) for k in ("requirements", "legal_refs", "findings")},
                "already_met": rule.get("already_met"), "test_sha256": tests[rid],
                "test_changed_after_red": False,
                "command_changed_after_red": False, "command": design["argv"], "result": results[rid],
                "argv": shown, "exit_code": exit_code,
                "started_at": started, "duration_s": round(time.monotonic() - t0, 3),
                "output_file": f"design-{digest[:16]}.out", "output_sha256": digest, "code": code,
                "workflow": workflow}

    if any("{junit}" in a for a in design["argv"]):
        files = list(dict.fromkeys(r["file"] for r in rules.values()))
        shown = [x for a in design["argv"] for x in (files if a == "{files}" else [a])]
        with tempfile.TemporaryDirectory() as tmp:  # a path of its own: an old report cannot be read
            report = Path(tmp) / "junit.xml"
            run(rules, shown, [a.replace("{junit}", str(report)) for a in shown], design["total_timeout_s"], report)
    else:
        for rid, rule in rules.items():
            argv = [re.sub(r"\{(file|test)\}", lambda m: rule[m.group(1)], a) for a in design["argv"]]
            run({rid: rule}, argv, argv, design["timeout_s"], None)
    return entries, code_fingerprint(project)["fingerprint"] != code["fingerprint"]


def _tracker(project: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(requirements, integrations) of BRD-tracker.json, each with an id of its own."""
    try:
        data = json.loads(_project_file(project, "BRD-tracker.json", "the requirements file").read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as exc:
        raise RunError(f"cannot read BRD-tracker.json: {type(exc).__name__}") from None
    lists = [data.get("requirements"), data.get("integrations", [])] if isinstance(data, dict) else [None]
    if not all(isinstance(x, list) for x in lists) or not lists[0]:
        raise RunError("BRD-tracker.json needs a list of requirements (and integrations, if any)")
    ids = [x.get("id") if isinstance(x, dict) else None for x in lists[0] + lists[1]]
    if not _strings(ids) or len(set(ids)) != len(ids):
        raise RunError("every entry of BRD-tracker.json needs an id of its own")
    return lists[0], lists[1]


def _names(text: str, rid: str) -> bool:
    """Whether the text names this id, and not a longer one."""
    return re.search(rf"(?<![\w-]){re.escape(rid)}(?![\w-])", text) is not None


def _plain(text: str) -> str:
    return " " + re.sub(r"[\W_]+", " ", text).strip().casefold() + " "


def _placeholders(text: str) -> list[int]:
    """The lines with text still to be written. A checklist line that rules such text out has none."""
    return [n for n, line in enumerate(text.splitlines(), 1) if PLACEHOLDER.search(line)
            and not re.match(r"(?i)\s*[-*] \[[ x]\].*\bno\b", line)]


def _prose(text: str) -> str:
    """The text without its fenced blocks."""
    return re.sub(r"(?ms)^[ \t]*(```|~~~).*?(?:^[ \t]*\1[^\n]*$|\Z)", "", text)


def _dead_links(project: Path, rel: str, text: str, maps: bool) -> list[str]:
    """Links to files that are not there. A document that maps (`maps`) also names its files without a link."""
    prose, here = _prose(text), (project / rel).parent
    linked = re.sub(r"`[^`\n]*`", "", prose)
    targets = re.findall(r"\]\(\s*<?([^)\s>]+)", linked) + re.findall(r"(?m)^ {0,3}\[[^\]^][^\]]*\]:\s*<?([^\s>]+)", linked)
    targets = [urllib.parse.unquote(re.split(r"[#?]", t)[0]) for t in targets
               if not re.match(r"[a-zA-Z][a-zA-Z0-9+.-]*:|/", t)]  # another site, or a route of the product
    places = {t: [here] for t in targets if t}
    if maps:
        bare = re.sub(r"\]\([^)]*\)|https?://\S+", "", prose)
        places.update({t: [here, project / "TODO", project] for t in re.findall(r"[\w./-]*\w\.md\b", bare)
                       if t not in places})
    root = project.resolve()
    faults = [f"{rel}: dead link to {t}" for t, folders in places.items() if not any(
        (f / t).exists() and root in ((f / t).resolve(), *(f / t).resolve().parents) for f in folders)]
    matrix = False
    for line in prose.splitlines() if maps else []:
        cells = [c.strip() for c in line.strip().strip("|").split("|")] if line.strip().startswith("|") else []
        if not cells or cells[-1].casefold() == "spec status":
            matrix = bool(cells)
        elif matrix and ".md" not in cells[-1] and re.search(r"\w", line) and "external" not in map(str.casefold, cells):
            faults.append(f"{rel}: the link {cells[0]} names no specification")
    return faults


def _rows(text: str) -> list[dict[str, str]]:
    """The rows of the tables in a document, each by its column names in small letters."""
    rows, head = [], None
    for line in _prose(text).splitlines():
        if not line.strip().startswith("|"):
            head = None
            continue
        cells = [c.strip(" `*") for c in line.strip().strip("|").split("|")]
        if head is None:
            head = [c.casefold() for c in cells]
        elif re.search(r"\w", line):
            rows.append(dict(zip(head, cells)))
    return rows


def _ways(texts: dict[str, str]) -> tuple[list[str], list[str]]:
    """(faults, what no script can tell) of the three maps: that they exist, pages without a way out, and links that
    lead in a circle without a click. Pages that link to each other are ordinary navigation."""
    faults = [f"{rel} is missing" for rel in DESIGN_MAPS if rel not in texts]
    if any(rel not in texts for rel in DESIGN_MAPS[1:]):
        return faults, [f"{what}: a map is missing" for what in ("dead-end pages", "circular links")]
    inventory, matrix = (_rows(texts[rel]) for rel in DESIGN_MAPS[1:])
    pages = {r["page"].casefold(): r["page"] for r in inventory if "spec file" in r and r.get("page")}
    unverified = [] if pages else [f"dead-end pages: {DESIGN_MAPS[1]} lists no page in a table with Page and Spec File"]
    links, known = [], {name: name for name in pages}  # a page by its name, and by the route that leads to its file

    def file_of(row: dict[str, str]) -> str | None:
        found = re.search(r"[\w.-]*\w\.md\b", row.get("spec status") or row.get("spec file") or "")
        return found[0] if found else None
    for row in inventory + matrix:
        source = row.get("source") or row.get("source page")
        to = next((row[k] for k in ("destination", "destination page", "url") if k in row), None)
        if source is None or to is None:
            continue
        if not to:
            faults.append(f"the link {row.get('link id') or source} has no destination")
            continue
        links.append((source.casefold(), to.casefold(), "redirect" in row.get("type", "").casefold()))
        of_file = [r["page"].casefold() for r in inventory if file_of(row) and r.get("page") and file_of(r) == file_of(row)]
        if len(of_file) == 1:
            known.setdefault(to.casefold(), of_file[0])
    out: dict[str, set[str]] = {name: set() for name in pages}
    onward: dict[str, set[str]] = {}
    for source, to, redirect in links:
        to = known.get(to, to)
        for page in pages if source == "all pages" else [known.get(source, source)]:
            if to != page:
                out.setdefault(page, set()).add(to)
            if redirect:
                onward.setdefault(page, set()).add(to)
    faults += [f"{DESIGN_MAPS[1]}: the page {pages[name]} is a dead end, no link leads out of it (a link names its "
               "source as the inventory does)" for name in pages if not out[name]]
    reach = {}
    for start in onward:
        seen, todo = set(), [start]
        while todo:
            fresh = onward.get(todo.pop(), set()) - seen
            seen |= fresh
            todo += fresh
        reach[start] = seen
    circles = {tuple(sorted(x for x in reach[a] if a in reach.get(x, ()))) for a in reach if a in reach[a]}
    return faults + [f"{DESIGN_MAPS[2]}: circular links, these redirect to each other for ever: {', '.join(c)}"
                     for c in sorted(circles)], unverified


def lint_design(project: Path, design: dict[str, Any]) -> tuple[list[str], list[str]]:
    """(what is wrong with the design on paper, what no script can tell). Raises when a part of it cannot be read."""
    rules, (requirements, integrations) = design["rules"], _tracker(project)
    items = {x["id"]: x for x in requirements + integrations}
    used, texts = set(), {}

    def read(rel: str) -> str:
        if rel not in texts:
            try:
                texts[rel] = _project_file(project, rel, "design document").read_text(encoding="utf-8")
            except (OSError, ValueError) as exc:
                raise RunError(f"cannot read {rel}: {type(exc).__name__}") from None
        return texts[rel]

    ruled = {q for r in rules.values() for q in r.get("requirements", [])}
    faults = [f"{x['id']}: no rule in {DESIGN_FILE} names this requirement" for x in requirements if x["id"] not in ruled]
    faults += [f"{rid}: names the requirement {q}, which BRD-tracker.json does not have"
               for rid, r in rules.items() for q in r.get("requirements", []) if q not in items]
    for rid, item in items.items():
        rel = item.get("todo_file")
        try:
            used.add(_project_file(project, rel, "todo_file"))
        except RunError as exc:
            faults.append(f"{rid}: {exc}")
            continue
        if not _names(read(rel), rid):
            faults.append(f"{rid}: its file {rel} does not name it")
    todo = project / "TODO"
    if todo.is_symlink():
        raise RunError("TODO is a symbolic link; the specifications must be in a real folder")
    specs = sorted(p.relative_to(project).as_posix() for p in todo.rglob("*.md"))
    for rel in [*specs, *(d for d in DESIGN_DOCS if os.path.lexists(project / d))]:
        read(rel)
    faults += [f"{rel} is missing" for rel in DESIGN_DOCS if rel not in texts]
    maps = [rel for rel in texts if Path(rel).name.startswith("00-") or rel == DESIGN_DOCS[0]]
    mapped = "\n".join(texts[rel] for rel in maps)
    faults += [f"{rel}: orphan, no requirement and no map names it" for rel in specs if rel not in maps
               and (project / rel).resolve() not in used and not _names(mapped, Path(rel).name)]
    heads = {m[1] for m in (re.match(r"([A-Za-z]+-?)(?:.*[-._])?\d+$", rid) for rid in rules) if m}
    for rel, text in texts.items():
        faults += _dead_links(project, rel, text, rel in maps)
        faults += [f"{rel}:{n}: placeholder" for n in _placeholders(text)]
        plain = _plain(text)
        faults += [f"{rel}: repeats the text of rule {rid}; name the id instead" for rid, r in rules.items()
                   if len(r["rule"].split()) > 2 and _plain(r["rule"]) in plain]
        for head in sorted(heads if rel in DESIGN_DOCS else heads - SPEC_IDS):
            tail = r"(?:[A-Za-z0-9]+[-._])*\d+" if head.endswith("-") else r"\d+"
            found = re.findall(rf"(?<![\w-]){re.escape(head)}{tail}(?![\w-])", text)
            faults += [f"{rel}: unknown rule id {x}" for x in dict.fromkeys(found) if x not in rules and x not in items]
    wrong, unverified = _ways(texts)
    faults += wrong
    worded = [(k, r["rule"]) for k, r in rules.items()] + [(k, str(x.get("description", ""))) for k, x in items.items()]
    return faults + [f"{rid}: placeholder in its text" for rid, text in worded if _placeholders(text)], unverified


def _intent_gaps(intent: Any) -> list[str]:
    """The parts of the state's intent block that say nothing."""
    intent = intent if isinstance(intent, dict) else {}

    def said(value: Any) -> bool:
        return isinstance(value, str) and bool(value.strip()) and not PLACEHOLDER.search(value)

    def each(key: str, field: str) -> bool:
        rows = intent.get(key)
        return isinstance(rows, list) and bool(rows) and all(isinstance(r, dict) and said(r.get(field)) for r in rows)
    limits, bounds = intent.get("hard_limits"), intent.get("delegation_boundaries")
    bounds = [bounds.get(k) for k in ("autonomous", "human_in_loop", "human_only")] if isinstance(bounds, dict) else [None]
    filled = {"objectives": each("objectives", "goal"), "trade_offs": each("trade_offs", "resolution"),
              "delegation_boundaries": all(isinstance(b, list) and all(map(said, b)) for b in bounds) and any(bounds),
              "hard_limits": isinstance(limits, list) and bool(limits) and all(map(said, limits))}
    return [f"intent.{key} in the state is missing or not filled in" for key, ok in filled.items() if not ok]


def _security_session(state: dict[str, Any]) -> bool:
    """Whether the state records a finished session of the security officer."""
    def finished(rows: Any, key: str, done: str) -> bool:
        return isinstance(rows, list) and any(
            isinstance(r, dict) and _is_agent(r.get("agent"), SECURITY_OFFICER) and r.get(key) == done for r in rows)
    return finished(state.get("completed_tasks"), "outcome", "success") or \
        finished(state.get("agent_instances"), "status", "completed")


def _numbered(source: str, text: str) -> tuple[list[str], list[str]]:
    """(the requirement ids of the source, what this script cannot compare)."""
    found = [(n, line, [*REQUIREMENT_ID.findall(line), *ANY_ID.findall(line)])
             for n, line in enumerate(text.splitlines(), 1)]
    ids = list(dict.fromkeys(x for _, _, here in found for x in here))
    if not ids:
        return [], [f"the requirements of {source}: they have no numbers"]
    loose = [str(n) for n, line, here in found if not here and re.search(r"(?i)\b(?:must|shall)\b", line)]
    return ids, [f"{source}, line(s) {', '.join(loose)}: must or shall without a number"] if loose else []


def cmd_phase1_check(args: argparse.Namespace) -> int:
    project = Path(args.project)
    try:
        state = _version_two(project, "phase1-check")
        who = _identity(state)

        def save(entry: dict[str, Any] | None) -> None:
            with _locked(project):
                flows = _load_record(project, "design-phase1.json", "workflows")
                flows = {k: v for k, v in flows.items() if not _same_run(v, state)}
                _save_record(project, "design-phase1.json", {"format": "bulletproof.design-phase1.v1", "workflows": {
                    **flows, **({who: entry} if entry else {})}})
        save(None)  # an earlier answer does not outlive a check that fails or cannot be made
        full = _project_file(project, args.source, "source")
        text = full.read_text(encoding="utf-8")
        if not text.strip():
            raise RunError(f"{args.source} is empty")
        requirements, integrations = _tracker(project)
        held = "\n".join(v for x in requirements + integrations for v in x.values() if isinstance(v, str))
        ids, unverified = _numbered(args.source, text)
        faults = [f"{x} of {args.source} is not in BRD-tracker.json" for x in ids if not _names(held, x)]
        faults += [f"{x['id']} has no description in BRD-tracker.json" for x in requirements
                   if not (isinstance(x.get("description"), str) and x["description"].strip())]
        faults += _intent_gaps(state.get("intent"))
        # its tests come in phase 2, so the rules are not loaded as `--red` loads them
        rules = [r for r in (_design_data(project) or {"rules": []})["rules"] if isinstance(r, dict)]
        security = [str(r["id"]) for r in rules if r.get("kind") == "security" and r.get("id")
                    and isinstance(r.get("rule"), str) and r["rule"].strip() and not PLACEHOLDER.search(r["rule"])]
        if not security:
            faults.append(f"no security rule in {DESIGN_FILE}")
        if not (project / DESIGN_DOCS[1]).is_file():
            faults.append(f"{DESIGN_DOCS[1]} is missing")
        if not _security_session(state):
            faults.append(f"the state records no finished session of {SECURITY_OFFICER[0]} (completed_tasks with outcome "
                          "success, or agent_instances with status completed)")
        if not faults:
            save({"workflow": who, "phase1_ready": True, "checked_at": _now(),
                  "source": {"path": args.source, "sha256": _sha(full)},
                  "tracker_sha256": _sha(project / "BRD-tracker.json"), "requirements": len(requirements),
                  "security_review_sha256": _sha(project / DESIGN_DOCS[1]),
                  # what POST-CISO reads of a rule: the requirement ids and the test are added to it in phase 2
                  "security_plan": [{k: r.get(k) for k in ("id", "kind", "rule")} for r in rules
                                    if r.get("kind") in ("security", "privacy")],
                  "security_rules": security, "not_verified_by_script": unverified})
    except (RunError, OSError, ValueError) as exc:
        print(f"record-run: phase 1 not checked: {exc}", file=sys.stderr)
        return 2
    for fault in faults:
        print(f"REFUSED {fault}")
    for what in unverified:
        print(f"NOT VERIFIED not verified by script: {what}. The design review must confirm each of them by name")
    print(f"PHASE 1 {'NOT READY' if faults else 'READY'}: {len(requirements)} requirements, {len(security)} security rule(s)")
    return 1 if faults else 0


def _red_holds(rule: dict[str, Any], entry: dict[str, Any] | None, state: dict[str, Any]) -> bool:
    """The recorded run before the code is of this workflow, this rule and its test, and is what the rule claims."""
    return entry is not None and _same_run(entry, state) and \
        all(entry.get(k) == rule[k] for k in RULE_KEYS) and \
        set(rule.get("findings", [])) <= set(entry.get("findings") or []) and \
        entry.get("result") == ("passed" if rule.get("already_met") else "failed")


def _take_out(project: Path) -> str:
    return (f"take the code out (for example with git), run {_run_me(project, 'design --red')}, put the code back, then run "
            f"{_run_me(project, 'design --green')} and {_run_me(project, 'record')}")


def _still_judged(state: dict[str, Any]) -> list[str]:
    """Why a run that no longer names a judged tier or domain is judged."""
    if _judged(state):
        return []
    return ["this run was of a judged tier and domain before and stays so: only a new workflow, with an id or start "
            "time of its own, is not. If this write starts one, write its first phase first (current_phase.number below "
            "3), then this write"]


def _green_holds(rule: dict[str, Any], entry: dict[str, Any] | None, state: dict[str, Any]) -> bool:
    return entry is not None and _same_run(entry, state) and entry.get("result") == "passed" and \
        all(entry.get(k) == rule[k] for k in RULE_KEYS)


def judge_start(project: Path, state: dict[str, Any], fresh: bool) -> list[str]:
    """Why Phase 3 code may not start: every rule needs its run before the code. With `fresh`, of the test as it is."""
    design = load_design(project)
    how = f"then run {_run_me(project, 'design --red')}"
    if design is None:
        return [f"there is no {DESIGN_FILE}: write the security, privacy and acceptance rules with one test each "
                f"(for a run already being built, those of the remaining work), {how}", *_still_judged(state)]
    red = _load_record(project, "design-red.json", "rules")
    bad = [rid for rid, rule in design["rules"].items() if not _red_holds(rule, red.get(rid), state) or
           (fresh and red[rid].get("test_sha256") != _sha(project / rule["file"]))]
    reasons = [f"no recorded run before the code for {', '.join(bad)} as it is written now (its text, kind, test and "
               f"findings count): put a changed rule back, or write the tests, {how}. If the code is already there and its "
               f"records are lost or were never made, {_take_out(project)}"] if bad else []
    if not bad and all(r.get("already_met") for r in design["rules"].values()):
        reasons.append(f"no rule has a failing test, so nothing is left to build: add the rules of the new code, {how}. "
                       f"If that code is already there, {_take_out(project)}")
    return reasons + _still_judged(state) if reasons else []


def _lost_rounds(project: Path, state: dict[str, Any]) -> list[str]:
    """Without its review rounds a run reads as one without findings; review-budget.py says when they are lost."""
    module = _load_module(KERNEL_ROOT / "scripts" / "review-budget.py", "review_budget")
    try:
        path, disk = _run_state(project)
    except RunError:
        path, disk = None, {}
    path = os.path.abspath(path or project / STATE_FILES[0])
    try:
        module.check_budget_block(state, path)  # a damaged block is no proof that it holds rounds
        # a write that enters Phase 3 has not landed: the run is still in the phase on disk
        same = bool(disk) and _identity(disk) in (_identities(state) or [""])
        why = module.lost_message(state, path, _phase(disk if same else state))
    except module.UsageError as exc:
        return [str(exc)]
    return [why] if why else []


def _untested_must_fixes(project: Path, state: dict[str, Any]) -> list[str]:
    """The must-fixes (open items that block the release of a run that goes on) no failing test shows."""
    budget = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
    if budget.get("stopped"):
        return []
    # judge_start has just checked that every rule without already_met has its failing run
    tested = {f for r in load_design(project)["rules"].values() if not r.get("already_met") for f in r.get("findings", [])}
    left = [f for f in (f"{i.get('phase')}:{i.get('gate')}:{i.get('id')}" for i in budget.get("open_items") or []
                        if isinstance(i, dict) and i.get("status") == "blocks_run") if f not in tested]
    return [f"must-fix without a failing test: {', '.join(left)}. Name each in the `findings` of a rule in "
            f"{DESIGN_FILE} (not one with already_met) and run {_run_me(project, 'design --red')}; if no test can show it, an "
            f"unattended run ends here"] if left else []


def _changed(entries: dict[str, Any]) -> list[str]:
    """What differs from the failing run, for the reviewer."""
    named = {text: [rid for rid, e in entries.items() if e.get(key)] for key, text in CHANGED.items()}
    return [f"{text}, to be reviewed: {', '.join(rids)}" for text, rids in named.items() if rids]


def _named_findings(state: dict[str, Any]) -> list[str]:
    """Every finding of the run's review budget, open or closed."""
    budget = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
    gates = budget.get("gates") if isinstance(budget.get("gates"), dict) else {}
    return [f"{key}:{f.get('id')}" for key, g in gates.items() if isinstance(g, dict)
            for f in g.get("findings") or [] if isinstance(f, dict)] + [
        f"{b.get('phase')}:{b.get('gate')}:{b.get('finding_id')}" for b in budget.get("backlog") or []
        if isinstance(b, dict)]


def _closed_findings(state: dict[str, Any]) -> dict[str, tuple[str, str]]:
    """Each finding review-budget.py recorded as resolved or fixed: what closes it without a test, and its severity.

    "reason": a reason in the design. "operator": also the operator's recorded answer. "test": nothing else."""
    budget = state.get("review_budget") if isinstance(state.get("review_budget"), dict) else {}
    gates = budget.get("gates") if isinstance(budget.get("gates"), dict) else {}
    closed = [(f"{key}:{f.get('id')}", f) for key, g in gates.items() if isinstance(g, dict)
              for f in g.get("findings") or [] if isinstance(f, dict) and f.get("resolved") is True]
    closed += [(f"{b.get('phase')}:{b.get('gate')}:{b.get('finding_id')}", b) for b in budget.get("backlog") or []
               if isinstance(b, dict) and b.get("status") == "fixed"]
    order, out = ("reason", "operator", "test"), {}
    for fid, f in closed:
        severity = str(f.get("severity"))
        how = "test" if severity not in DROPPABLE | {"HIGH"} else \
            "operator" if severity == "HIGH" or f.get("stop_level") else "reason"
        out[fid] = max(out.get(fid, (how, severity)), (how, severity), key=lambda x: order.index(x[0]))
    return out


def _unattended(state: dict[str, Any]) -> bool:
    """As review-budget.py: a run without an operator to ask."""
    mode = state.get("run_mode")
    return os.environ.get("CONDUCTOR_UNATTENDED") == "1" or (
        isinstance(mode, dict) and mode.get("mode") == "unattended")


def _is_code(rel: str, tests: set[str]) -> bool:
    """Whether a committed file is the product's: no document, no test, none of the build's own files."""
    path = Path(rel)
    return not (rel in tests or _excluded(rel) or path.suffix.lower() == ".md"
                or path.parts[0] in (".conductor", "TODO", "docs")
                or any(p.lower() in ("test", "tests", "__tests__", "spec", "e2e") for p in path.parts[:-1])
                or re.match(r"(?i)test_|conftest\.py$|.*[_.-](test|spec)\.\w+$", path.name))


def _first_code_commit(project: Path, state: dict[str, Any], tests: set[str]) -> int | None:
    """When the first commit with code after the design's failing runs was made, None without one."""
    red = [e for e in _load_record(project, "design-red.json", "rules").values() if _same_run(e, state)]
    code = min(red, key=lambda e: str(e.get("started_at")), default={}).get("code")
    if not isinstance(code, dict) or "commit" not in code:
        raise RunError("no recorded run before the code says where the code began")
    base = code["commit"]
    if base is not None and not re.fullmatch(r"[0-9a-f]{40,64}", str(base)):
        raise RunError("design-red.json is not a record this script wrote")
    if not _git(project, "rev-list", "-n1", "--all").strip():
        return None
    log = _git(project, "log", "--relative", "--name-only", "--no-renames", "-z", "--format=%x01%at %ct",
               f"{base}..HEAD" if base else "HEAD", "--", ".").decode("utf-8", "surrogateescape")
    times: list[int] = []
    for part in log.split("\1")[1:]:
        when, *names = [x for x in re.split(r"[\0\n]", part) if x]
        if any(_is_code(n, tests) for n in names):
            times += map(int, when.split())  # the earlier of the two: an amended commit keeps its first
    return min(times, default=None)


def _plan_evidence(project: Path, state: dict[str, Any], tests: set[str]) -> tuple[list[str], list[str]]:
    """Process version 2: (why no plan from before the code backs the gate, what backs it)."""
    def when(entry: dict[str, Any], key: str) -> float:
        try:
            return _dt.datetime.strptime(str(entry.get(key)), "%Y-%m-%dT%H:%M:%S.%fZ").replace(
                tzinfo=_dt.timezone.utc).timestamp()
        except ValueError:
            raise RunError("design-plans.json is not a record this script wrote") from None
    plans, own = _plans(project)
    found = [(when(e, "accepted_at"), name, e, "accepted") for name, e in plans.items() if _same_run(e, state)]
    if _tier_of(state) == "STANDARD":
        found += [(when(e, "recorded_at"), name, e, "recorded by its builder, not approved")
                  for name, e in own.items() if _same_run(e, state) and not _was_major(project, state)]
    if not found:
        return ["no plan is on record: the builder writes one and runs "
                f"{_run_me(project, 'record-plan --plan <file>')} before its first edit"], []
    at, name, entry, how = min(found, key=lambda f: f[0])
    began = _first_code_commit(project, state, tests)
    if began is not None and int(at) > began:
        return [f"the first plan on record ({name}) is later than the first commit with code, and a plan comes before "
                "the code"], []
    if _sha(_project_file(project, name, "plan")) != entry.get("sha256"):
        return [f"the plan {name} is not as it was recorded: put it back; what changed goes into a plan of its own"], []
    return [], [f"plan {name} {how}"]


def judge_design(project: Path, state: dict[str, Any], now) -> tuple[list[str], list[str]]:
    """(why the design does not back a gate that ends Phase 3, what backs it)."""
    reasons = judge_start(project, state, fresh=False) + _lost_rounds(project, state)
    design = load_design(project)
    if design is None:
        _drop_summary(project)
        return reasons, []
    rules, red = design["rules"], _load_record(project, "design-red.json", "rules")
    planned: list[str] = []
    if _version(state) == 2:
        why, planned = _plan_evidence(project, state, {r["file"] for r in rules.values()})
        reasons += why
    gone = [rid for rid, entry in red.items() if rid not in rules and _same_run(entry, state)]
    if gone:
        reasons.append(f"{', '.join(gone)} had a recorded run before the code but left {DESIGN_FILE}: put it back")
    green = _load_record(project, "design-green.json", "rules")
    again = f"run {_run_me(project, 'design --green')}"
    failed = [rid for rid, rule in rules.items() if not _green_holds(rule, green.get(rid), state)]
    if failed:
        reasons.append(f"no recorded passing run for {', '.join(failed)} as written now: fix the code, then {again}")
    elif any(green[rid].get("code", {}).get("fingerprint") != now()["fingerprint"] for rid in rules):
        reasons.append(f"the design's tests passed on other code than is here now: {again}")
    else:
        for name, digest in {(green[rid].get("output_file"), green[rid].get("output_sha256")) for rid in rules}:
            path = project / ".conductor" / "runs" / str(name)
            if not path.is_file() or _sha(path) != digest:
                reasons.append(f"the recorded output {name} is missing or changed: {again}")
    closed = _closed_findings(state)
    tested = {f for rid, r in rules.items() if not r.get("already_met") and _red_holds(r, red.get(rid), state)
              for f in r.get("findings", [])}
    weak = {f: rid for rid, r in rules.items() for f in r.get("findings", [])}
    answers = {} if _unattended(state) else {
        f: a for f, a in _load_record(project, "design-answers.json", "answers").items() if _same_run(a, state)}
    left = {f: how for f, (how, _) in closed.items() if f not in tested and not (
        f in design["dropped"] and (how == "reason" or (how == "operator" and f in answers)))}
    named = {how: ", ".join(f + (f" ({weak[f]} never failed)" if f in weak else "") for f in left if left[f] == how)
             for how in left.values()}
    if named:
        reasons.append(f"closed without a test that failed before the fix: {', '.join(named.values())}. Name each in "
                       f"the `findings` of a rule in {DESIGN_FILE} and record its --red run on the code without the fix")
    if "reason" in named:
        reasons.append(f"or, for {named['reason']}: name it in `dropped` with a reason")
    if "operator" in named:
        reasons.append(f"or, for {named['operator']}, if it was wrong: name it in `dropped` with a reason and have the "
                       "operator choose the option `Drop <finding>` in AskUserQuestion (not in an unattended run)")
    review = _changed(green)
    revised = [f"{r.get('id')} ({r.get('change')})" for r in
               _load_record(project, "design-red.json", "revised").values() if _same_run(r, state)]
    if revised:
        review.append(f"rules changed after Phase 3 had begun, to be reviewed: {', '.join(revised)}")
    dropped = [{"finding": f, "severity": severity, **{k: answers[f].get(k) for k in ("question", "words", "at")}}
               for f, (how, severity) in closed.items() if how == "operator" and f not in tested and f not in left]
    if not reasons:
        _save_summary(project, {"workflow": _identity(state), "judged_at": _now(), "code": now(), "rules": len(rules),
                                "to_review": review, "dropped_by_operator": dropped})
    else:
        _drop_summary(project)
    return reasons, [f"{len(rules)} design rules passed", *planned, *review,
                     *(f"dropped, by a recorded answer: {d['finding']} \"{d['words']}\" {d['at']}" for d in dropped)]


def _drop_summary(project: Path) -> None:
    """A refusal leaves no summary of an earlier judgement behind."""
    try:
        ensure_runs_dir(project / ".conductor" / "runs")  # not through a link
        (project / ".conductor" / "runs" / "design-summary.json").unlink()
    except (OSError, RunError):
        pass


def _save_summary(project: Path, data: dict[str, Any]) -> None:
    """What a release gate and a dossier bind: the judged design and the hash of every file it was read from."""
    names = [DESIGN_FILE, *(f".conductor/runs/design-{n}.json" for n in ("red", "green", "plans", "answers"))]
    files = [{"path": n, "sha256": _sha(project / n), "bytes": (project / n).stat().st_size}
             for n in names if (project / n).is_file()]
    try:
        _save_record(project, "design-summary.json", {"format": "bulletproof.design-summary.v1", **data, "files": files})
    except (OSError, RunError):
        _drop_summary(project)  # the gate is judged from the records themselves


def _phase(state: dict[str, Any]) -> float | None:
    """The phase number as post-state-write.sh reads it; None for a named phase, which it does not order either."""
    phase = state.get("current_phase")
    phase = phase.get("number") if isinstance(phase, dict) else phase if not isinstance(phase, str) else None
    text = "" if isinstance(phase, bool) else re.sub(r"\s", "", str(phase))
    return float(text) if re.fullmatch(r"[0-9]+(\.[0-9]+)?", text) else None


REPAIR = "Repair the file, or move it out of the project if its run is over"


def _read_state(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
        state = json.loads(text[1:] if text.startswith("\ufeff") else text)
    except (OSError, ValueError, RecursionError) as exc:
        raise RunError(f"cannot read {path}: {type(exc).__name__}. {REPAIR}") from None
    if not isinstance(state, dict):
        raise RunError(f"{path} is not a JSON object. {REPAIR}")
    return state


def _finished(state: dict[str, Any]) -> bool:
    status = str(state.get("workflow_status") or state.get("status") or "").lower()
    return state.get("workflow_complete") is True or status in FINISHED


def _judged(state: dict[str, Any]) -> bool:
    """Whether the design gate is for a run of this tier and domain."""
    try:
        others = json.loads((KERNEL_ROOT / "schemas" / "gate-contract.json").read_text(encoding="utf-8"))
        others = others["known_non_dev_domains"]
    except (OSError, ValueError, KeyError):
        others = []
    domain = state.get("domain")
    domain = re.sub(r"\s", "", domain).lower() if isinstance(domain, str) else ""
    return _tier_of(state) not in ADVISORY_TIERS and domain not in others


def _opted_in(project: Path) -> bool:
    """Whether the project uses the recorder. In any other project the hooks write nothing."""
    return any(os.path.lexists(project / name) for name in (".conductor/checks.json", DESIGN_FILE))


def _keeps_tier(project: Path, checks_file: str) -> bool:
    """Whether the code gates' bookkeeping is kept: gates.yaml can name another checks file."""
    return _opted_in(project) or os.path.lexists(project / checks_file)


def _run_token(state: dict[str, Any]) -> str:
    """Which run a state names, as hooks/scripts/post-state-write.sh (_run_token) writes it into its phase record."""
    def texts(*keys: str) -> list[str]:
        return [v for v in map(state.get, keys) if isinstance(v, str) and re.search(r"\S|[\x1c-\x1f]", v)]
    ids = texts("initiated_at", "session_started_at")[:1] + texts("workflow_id")
    # half of a surrogate pair is U+FFFD, as jq reads it
    return base64.b64encode(re.sub("[\ud800-\udfff]", "\ufffd", "\n".join(ids)).encode()).decode()


def _phase_on_record(project: Path, state: dict[str, Any]) -> float | None:
    """The phase that the kernel's phase record holds for this run, None without a whole one. The record of this version
    decides alone where there is one. Else that of an older version, which names no run, is the sign of an older run."""
    folder = project / ".conductor-cache"
    own = folder / "conductor_run_phase"
    older = Path(os.environ.get("SESSION_DIR") or folder) / "conductor_last_phase"
    named = os.path.lexists(own)
    if os.path.lexists(project / ".conductor-phase-not-saved"):  # a save has failed since: the record may be outdated
        return None
    try:
        line = (own if named else older).read_text(encoding="utf-8").split()
    except (OSError, ValueError):
        return None
    if len(line) < 5 or line[1] not in ADVISORY_TIERS | BLOCKING_TIERS or not re.fullmatch(r"[a-z0-9-]+", line[2]):
        return None  # cut short or damaged
    if (named or len(line) > 5) and line[5:] != [_run_token(state)]:
        return None  # another run's, or of a state without an id
    return _phase({"current_phase": {"number": line[0]}})


def design_scope(project: Path, state_name: str, disk: dict[str, Any], state: dict[str, Any] | None = None,
                 landed: bool = False) -> tuple[str, bool, bool]:
    """The one place that says whether the design gate judges a run: ("judge" | "older" | "off", first time seen as
    older, judged from now on although it was not before).

    Each workflow's status is remembered. "applies": judged, whatever tier or domain a later write names. "seen": of a
    tier or domain that is not judged, until a write changes that. "older": the kernel's own phase record
    (post-state-write.sh) had it in Phase 3 before this version saw it (`landed`: `disk` is the write just made)."""
    state = disk if state is None else state
    now, ident = _judged(state), _identity(disk)
    if not ident:  # nothing to remember it by: a tier the code gates saw as blocking stays so
        try:
            pins = json.loads((project / ".conductor/runs/gate-status.json").read_text(encoding="utf-8"))
            pinned = pins.get(f"_tier:{state_name}") in BLOCKING_TIERS
        except (OSError, ValueError, AttributeError):
            pinned = False
        return "judge" if now or _judged({**state, **({"tier": "MAJOR"} if pinned else {})}) else "off", False, False
    try:
        seen = _load_record(project, "design-status.json", "workflows")
    except RunError:
        return "judge" if now or _judged(disk) else "off", False, False
    mine = next((m for k, m in seen.items() if k.split("#")[0] == state_name and _same_run(m, disk)), {})
    was = status = mine.get("status")
    if was is None:
        last = _phase_on_record(project, disk)
        # where nothing is remembered, the half after the write asks it too: the half before refused a new entry
        ask = _judged(disk) and not (landed and _opted_in(project))
        status = "older" if ask and min(_phase(disk) or 0, last or 0) >= 3 else "seen"
    if status == "seen" and _judged(disk):
        status = "applies"
    known = was is not None and mine.get("phase3") is True
    begun = known or (landed and (_phase(disk) or 0) >= 3)
    if _opted_in(project) and (status != was or begun != known):
        entry = {"workflow": mine.get("workflow", ident), "status": status, "at": _now(), "phase3": begun}
        try:
            with _locked(project):
                seen = _load_record(project, "design-status.json", "workflows")
                seen[f"{state_name}#{entry['workflow']}"] = entry
                _save_record(project, "design-status.json",
                             {"format": "bulletproof.design-status.v1", "workflows": seen})
        except (OSError, RunError):
            pass
    if status == "older":
        return "older" if now else "off", now and was is None, False
    turned = now and (was == "seen" or (was is None and not _judged(disk)))
    return "judge" if now or status == "applies" else "off", False, turned


class Deadline(BaseException):
    """The hook's time is over. Not an Exception, so that no handler on the way goes on without a limit."""


AT_STAKE: list[Any] = [None]  # how to refuse the write or dispatch being judged; None: nothing to refuse


def _unjudged(exc: BaseException) -> str:
    """A check that failed refuses: what went wrong, and what to do."""
    if isinstance(exc, RunError):
        return str(exc)
    if isinstance(exc, Deadline):
        return (f"{exc}: the machine is busy, or the project's files are too large to read in that time. Try again, "
                f"or take large generated files out of git and ignore them (docs/RECORDED-RUNS.md, Large projects)")
    return (f"the check itself failed ({type(exc).__name__}: {str(exc)[:200]}): remove the cause and try again; "
            f"`{SELF} gate --gate post_implementation` shows it outside the hook")


def _hook_dispatch() -> int:
    """PreToolUse on Agent|Task: an implementing builder starts only on failing tests and an accepted plan."""
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        ti = payload.get("tool_input") or {}
        implementer = _is_agent(ti.get("subagent_type"), load_gates()["design_gate"]["implementers"])
    except (ValueError, AttributeError, KeyError, TypeError, RunError) as exc:
        print(json.dumps({"systemMessage": f"BUILDER DISPATCH NOT CHECKED (design gate): {type(exc).__name__}"}))
        return 0
    if not implementer:
        return 0

    def refuse(reason: str) -> int:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                                 "permissionDecisionReason": reason}}))
        return 0
    AT_STAKE[0] = refuse
    try:
        reasons, note = judge_dispatch(Path(payload.get("cwd") or "."), str(ti.get("prompt") or ""))
    except Exception as exc:  # a builder that cannot be judged does not start
        reasons, note = [_unjudged(exc)], ""
    if reasons:
        refuse("BUILDER DISPATCH REFUSED (design gate, docs/DESIGN-GATE.md): " + " | ".join(reasons))
    elif note:
        print(json.dumps({"systemMessage": note}))
    return 0


def _is_agent(name: Any, listed: list[str]) -> bool:
    """Claude Code finds an agent whatever the case and separators of its name, and without its plugin's name."""
    def plain(text: str) -> str:
        return re.sub(r"[\W_]+", "", text).casefold()
    return isinstance(name, str) and any(
        plain(name) in (plain(full), plain(full.partition(":")[2] or full)) for full in listed)


def _state_runs() -> Any:
    """hooks/scripts/lib/state_runs.py, which the phase hook runs too: it alone says when a folder has two runs."""
    return _load_module(KERNEL_ROOT / "hooks" / "scripts" / "lib" / "state_runs.py", "state_runs")


def _load_module(path: Path, name: str) -> Any:
    try:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    except (Exception, SystemExit) as exc:
        raise RunError(f"cannot load {path}: {type(exc).__name__}") from None


def _state_files(folder: Path) -> list[Path]:
    """The state files that name a run or cannot be read; without one, the first that is there."""
    there = [folder / n for n in STATE_FILES if os.path.lexists(folder / n)]
    if len(there) < 2:
        return there
    return [folder / name for name, _ in _state_runs().runs(folder)] or there[:1]


def _states(cwd: Any) -> list[Path]:
    """Every state file from the folder upward, inside its git repository, and those of the session's project."""
    found: list[Path] = []
    for start in filter(None, (cwd or ".", os.environ.get("CLAUDE_PROJECT_DIR"))):
        here = Path(os.path.abspath(start))
        for folder in (here, *here.parents):
            found += [path for path in _state_files(folder) if path not in found]
            if (folder / ".git").exists():
                break
    return found


def judge_dispatch(cwd: Path, prompt: str) -> tuple[list[str], str]:
    """(why this builder may not start, a note). A state that is not judged never hides one that is."""
    paths, notes = _states(cwd), []
    for folder in dict.fromkeys(path.parent for path in paths):
        said = _state_runs().two_runs(folder)
        if said:
            return [f"{folder}: {said}"], ""
    refused: dict[str, list[str]] = {"running": [], "finished": []}
    running = False
    for path in paths:
        why, note, how = _judge_dispatch(path, prompt)
        running = running or how == "running"
        if why:
            refused[how].append(f"{path}: {'; '.join(why)}")
        notes += [note] if note else []
    # beside a run that goes on, judged or older than this check, a finished one is history; alone it is judged
    reasons = refused["running"] + ([] if running else refused["finished"])
    if reasons and len(paths) > 1:
        reasons.append("if one of these workflows is over, move its state file away")
    if not paths:
        notes = [f"builder dispatch not judged (design gate): no workflow state in {os.path.abspath(cwd)} or above"]
    return reasons, " | ".join(notes)


def _judge_dispatch(path: Path, prompt: str) -> tuple[list[str], str, str]:
    """(why not, a note, "running" | "finished" | "" for a tier or domain that is not judged)"""
    project, state = path.parent, _read_state(path)
    finished = _finished(state)
    scope, first, _ = design_scope(project, path.name, state)
    modes = {m.strip(" \t\r\"'*`,}").lower() for m in re.findall(r"(?im)^[\s\"'{*`-]*mode[\"'*`]*\s*[:=](.*)$", prompt)}
    how = "" if scope == "off" else "finished" if finished else "running"
    if scope != "judge" or modes == {"plan-only"}:
        return [], OLDER_RUN if first and not finished else "", how
    if finished and _design_passed(project, state):
        return [], "", how
    reasons = judge_start(project, state, fresh=False)
    if (_phase(state) or 0) < 3:
        reasons.append("the state does not say Phase 3 yet: write current_phase.number 3 first (a dispatch that only "
                       "plans says `MODE: plan-only` on a line of its own)")
    if modes == {"plan-and-implement"} and _pinned_version(project, path.name, state) == 2 and \
            _tier_of(state) == "STANDARD" and _pinned_tier(project, path.name) in (None, "STANDARD") and \
            not _was_major(project, state):
        return reasons + _direct_build(project, state, prompt), "", how
    plans = [p.strip(" \t\r\"'*`,") for p in re.findall(r"(?m)^[\s\"'*`-]*PLAN[\"'*`]*:(.*)$", prompt)]
    if not plans:
        reasons.append("the prompt names no accepted plan: have the builder write one (`MODE: plan-only`), read it, "
                       f"run `{SELF} accept-plan --plan <file>` and put `PLAN: <file>` in the prompt")
    accepted = _load_record(project, "design-plans.json", "plans")
    for plan in plans:
        entry = accepted.get(plan)
        try:
            same = bool(entry) and _same_run(entry, state) and entry.get("sha256") == _sha(
                _project_file(project, plan, "plan"))
        except RunError:
            same = False
        if not same:
            reasons.append(f"the plan {plan} is not accepted as it is now: read it, then run "
                           f"`{SELF} accept-plan --plan {shlex.quote(plan)}`")
    if reasons and finished:
        reasons.append("the state says the workflow is finished, but its design was never recorded passing, so it is "
                       "judged like a running one: finish it, or start a new workflow")
    return reasons, "", how


def _direct_build(project: Path, state: dict[str, Any], prompt: str) -> list[str]:
    """Why this builder may not plan and build in one session, beside what every builder needs."""
    vs = state.get("verification_status") if isinstance(state.get("verification_status"), dict) else {}
    aligned = state.get("spec_alignment") if isinstance(state.get("spec_alignment"), dict) else {}
    left = [g for g in DESIGN_GATES if not _satisfying(vs.get(g), False)]
    left += [] if aligned.get("verdict") == "ALIGNED" else ["spec_alignment"]
    reasons = [f"the design is not approved: {', '.join(left)} not passed"] if left else []
    if not _load_module(KERNEL_ROOT / "scripts" / "review-budget.py", "review_budget").design_review_passed(state, str(project)):
        reasons.append("no design review of this run is on record as passed, whatever the state says: dispatch the critic for "
                       "it and record its report with review-budget.py round --phase 2 --gate design_review")
    files = [p.strip(" \t\r\"'*`,") for p in re.findall(r"(?m)^[\s\"'*`-]*PLAN-TO[\"'*`]*:(.*)$", prompt)]
    ok = len(files) == 1 and files[0] and not files[0].startswith("-") and not os.path.isabs(files[0]) and \
        ".." not in Path(files[0]).parts and project.resolve() in (project / files[0]).resolve().parents
    return reasons if ok else [*reasons, "`MODE: plan-and-implement` needs one line `PLAN-TO: <file>`, a file inside the "
                               "project for the builder's plan"]


def _design_passed(project: Path, state: dict[str, Any]) -> bool:
    design, green = load_design(project), _load_record(project, "design-green.json", "rules")
    return design is not None and all(_green_holds(r, green.get(rid), state) for rid, r in design["rules"].items())


def _hook_answer() -> int:
    """PostToolUse on AskUserQuestion: the operator's choice of `Drop <finding>` is kept, any other answer to that
    question takes it back. No other answer is stored."""
    payload = json.loads(sys.stdin.read() or "{}")
    result = payload.get("tool_response")
    result = json.loads(result) if isinstance(result, str) else result
    given = result.get("answers") if isinstance(result, dict) else None
    if payload.get("tool_name") != "AskUserQuestion" or not isinstance(given, dict):
        return 0
    chosen: dict[str, dict[str, Any] | None] = {}
    for q in (payload.get("tool_input") or {}).get("questions") or []:
        words, labels = given.get(q.get("question")), [str(o.get("label")).strip() for o in q.get("options") or []]
        if not isinstance(words, str):
            continue
        picked = _picked(words.strip(), labels, q.get("multiSelect") is True)
        for label in labels:
            finding = re.fullmatch(r"Drop ([^:]+:[^:]+:.+)", label)
            if finding:
                chosen[finding[1]] = {"question": q["question"], "words": words.strip(), "at": _now()} \
                    if label in picked else None
    runs = []
    for path in _states(payload.get("cwd")) if chosen else []:
        try:
            state = _run_state(path.parent)[1]
        except RunError as exc:
            if not _opted_in(path.parent):
                continue
            print(json.dumps({"systemMessage": f"OPERATOR'S ANSWER NOT KEPT (design gate): {exc}, and it may be the run "
                                               "the answer is for. Put that right, then ask the question again"}))
            return 0
        if not _unattended(state) and _opted_in(path.parent):
            runs.append((path.parent, state))
    runs.sort(key=lambda run: _finished(run[1]))  # else the nearest first
    for finding, said in chosen.items() if runs else []:
        # ids are unique within one run only: the answer is for the run that names the finding
        project, state = next((r for r in runs if finding in _named_findings(r[1])), runs[0])
        with _locked(project):
            answers = _load_record(project, "design-answers.json", "answers")
            answers.pop(finding, None)
            if said:
                answers[finding] = {"workflow": _identity(state), **said}
            _save_record(project, "design-answers.json",
                         {"format": "bulletproof.design-answers.v1", "answers": answers})
    return 0


def _picked(words: str, labels: list[str], several: bool) -> list[str]:
    """The offered labels the answer consists of; none if it holds anything else, such as typed text."""
    if words in labels:
        return [words]
    for label in sorted(labels, key=len, reverse=True) if several else []:
        if label and words.startswith(label + ", "):
            rest = _picked(words[len(label) + 2:], labels, True)
            if rest:
                return [label, *rest]
    return []


def _run_state(project: Path) -> tuple[Path | None, dict[str, Any]]:
    """The folder's state file and state; refuses when two of them name a run."""
    said = _state_runs().two_runs(project)
    if said:
        raise RunError(said)
    path = next(iter(_state_files(project)), None)
    return (path, _read_state(path)) if path else (None, {})


def _plan_sections(text: str) -> dict[str, str]:
    """The text under each heading of PLAN_SECTIONS, with its subheadings and code blocks."""
    names, out = {s.casefold() for s in PLAN_SECTIONS}, {}
    current, level, code = "", 0, False
    for line in text.splitlines():
        code ^= line.lstrip().startswith(("```", "~~~"))
        head = None if code else re.fullmatch(r"(#+)[ \t]*(.*?)[ \t]*", line)
        if head and (head[2].casefold() in names or len(head[1]) <= level):
            current, level = head[2].casefold(), len(head[1])
        else:
            out[current] = out.get(current, "") + line + "\n"
    return {k: v.strip() for k, v in out.items()}


def _plans(project: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """(the accepted plans, those a builder recorded itself), each by file name."""
    plans = _load_record(project, "design-plans.json", "plans")
    path = project / ".conductor" / "runs" / "design-plans.json"
    own = json.loads(path.read_text(encoding="utf-8")).get("self_recorded", {}) if path.exists() else {}
    if not isinstance(own, dict) or not all(isinstance(v, dict) for v in own.values()):
        raise RunError("design-plans.json is not a record this script wrote")
    return plans, own


def _save_plans(project: Path, plans: dict[str, Any], own: dict[str, Any]) -> None:
    _save_record(project, "design-plans.json", {"format": "bulletproof.design-plans.v1", "plans": plans,
                                                **({"self_recorded": own} if own else {})})


def _whole_plan(project: Path, plan: str) -> tuple[Path, dict[str, str]]:
    """A plan with text under every heading and no open question."""
    full = _project_file(project, plan, "plan")
    sections = _plan_sections(full.read_text(encoding="utf-8"))
    empty = [s for s in PLAN_SECTIONS if not re.sub(r"(?m)^#.*$", "", sections.get(s.casefold(), "")).strip()]
    if empty:
        raise RunError(f"{plan} has no text under the heading(s) {', '.join(empty)}")
    if sections["questions"].strip(" .-*").casefold() != "none":
        raise RunError(f"{plan} has open questions: answer them, have the builder write the answers into the "
                       f"plan and `none` under Questions, then accept or record it")
    return full, sections


def cmd_accept_plan(args: argparse.Namespace) -> int:
    project = Path(args.project)
    try:
        full, sections = _whole_plan(project, args.plan)
        state = _run_state(project)[1]
        entry = {"sha256": _sha(full), "accepted_at": _now(), "workflow": _identity(state)}
        with _locked(project):
            plans, own = _plans(project)
            plans[args.plan] = entry
            _save_plans(project, plans, own)
    except (RunError, OSError, ValueError) as exc:
        print(f"record-run: plan not accepted: {exc}", file=sys.stderr)
        return 2
    print(f"ACCEPTED {args.plan} (sha256 {plans[args.plan]['sha256'][:16]}...). Assumptions: "
          f"{' '.join(sections['assumptions'].split())[:400]}")
    return 0


def cmd_record_plan(args: argparse.Namespace) -> int:
    """The builder's own record of its plan. Nobody has approved it, and it never counts as accepted."""
    project = Path(args.project)
    try:
        state = _version_two(project, "record-plan")
        full, _ = _whole_plan(project, args.plan)
        with _locked(project):
            plans, own = _plans(project)
            old = own.get(args.plan)
            if old is None or not _same_run(old, state):
                own[args.plan] = {"sha256": _sha(full), "recorded_at": _now(), "workflow": _identity(state)}
                _save_plans(project, plans, own)
            elif old.get("sha256") != _sha(full):
                raise RunError(f"{args.plan} was recorded with other text, which stays on record: put it back and write "
                               "what changed into a plan of its own")
    except (RunError, OSError, ValueError) as exc:
        print(f"record-run: plan not recorded: {exc}", file=sys.stderr)
        return 2
    print(f"PLAN_RECORDED {args.plan} (sha256 {own[args.plan]['sha256'][:16]}...), by its builder, not approved")
    return 0


def _named_refs(project: Path, rules: dict[str, dict[str, Any]], state: dict[str, Any]) -> dict[str, list[str]]:
    """Every legal reference a rule of this workflow has named for a requirement, now or in an earlier `--red`.

    Without an id or a start time an older run's references cannot be told from this run's: then none."""
    if not _identities(state):
        return {}
    with _locked(project):
        try:
            kept = _load_record(project, "design-refs.json", "requirements")
            bad = [q for q, e in kept.items() if not isinstance(e.get("workflow"), str) or not isinstance(
                e.get("legal_refs"), list) or not all(isinstance(x, str) for x in e["legal_refs"])]
            if bad:
                raise RunError(f"design-refs.json is damaged at {', '.join(bad)}")
        except RunError as exc:
            raise RunError(f"{exc}: delete .conductor/runs/design-refs.json and run {_run_me(project, 'design --red')} "
                           "again. What the rules had named until then is lost with it: a person takes an unconfirmed reference that no "
                           "rule names any more out of both lists in BRD-tracker.json") from None
        named = {q: list(e["legal_refs"]) for q, e in kept.items() if _same_run(e, state)}
        for rule in rules.values():
            for q in rule.get("requirements", []):
                refs = named.setdefault(q, [])
                refs += [x for x in rule.get("legal_refs", []) if x not in refs]
        _save_record(project, "design-refs.json", {"format": "bulletproof.design-refs.v1", "requirements": {
            q: {"workflow": _identity(state), "legal_refs": refs} for q, refs in named.items() if refs}})
    return named


def _link_requirements(project: Path, rules: dict[str, dict[str, Any]], state: dict[str, Any]) -> str:
    """Copy each rule's legal_refs to the requirements it names in BRD-tracker.json; say which have no rule.

    A copied reference also goes into legal_refs_proposed: an agent chose it. A person confirms it by taking it out
    of that list; it stays in legal_refs, so a later run does not propose it again. An unconfirmed reference that a
    rule of this workflow named for the requirement and none names any more is taken out of both lists, also when an
    earlier workflow had proposed it first; a confirmed one, and one that only an earlier workflow named, never is."""
    path = project / "BRD-tracker.json"
    try:
        tracker = json.loads(path.read_text(encoding="utf-8"))
        items = {r["id"]: r for r in tracker["requirements"] if isinstance(r.get("id"), str)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return ""
    before, gone, unread = json.dumps(tracker), [], ""
    try:
        ours = _named_refs(project, rules, state)
    except (RunError, OSError) as exc:
        ours, unread = {}, f"NOTE no unconfirmed legal_refs taken out: {exc}"
    for rid, item in items.items():
        have, told = item.get("legal_refs"), item.get("legal_refs_proposed")
        if isinstance(have, list) and isinstance(told, list):
            asked = [x for r in rules.values() if rid in r.get("requirements", []) for x in r.get("legal_refs", [])]
            # a mark that fits no reference may be a typing error: without it that reference would look confirmed
            old = [x for x in told if x in have and x not in asked and x in ours.get(rid, [])]
            if old:
                item["legal_refs"] = [x for x in have if x not in old]
                item["legal_refs_proposed"] = [x for x in told if x not in old]
                gone.append(rid)
    for rule in rules.values():
        for item in [items[q] for q in rule.get("requirements", []) if q in items]:
            have = item.get("legal_refs")
            have = have if isinstance(have, list) else [have] if isinstance(have, str) and have.strip() else []
            new = [x for x in rule.get("legal_refs", []) if x not in have]
            if new:
                item["legal_refs"] = have + new
                told = item.get("legal_refs_proposed")
                told = told if isinstance(told, list) else []
                item["legal_refs_proposed"] = told + [x for x in new if x not in told]
    skipped = ""
    if json.dumps(tracker) != before and path.is_symlink():
        skipped = "NOTE legal_refs not copied: BRD-tracker.json is a symbolic link"
        gone = []
    elif json.dumps(tracker) != before:
        try:
            raw = json.dumps(tracker, indent=2, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:  # half a surrogate pair, which only an escape can hold
            raw = json.dumps(tracker, indent=2).encode("ascii")
        mode = path.stat().st_mode & 0o777
        _atomic_write(path, raw + b"\n")
        os.chmod(path, mode)
    named = {q for r in rules.values() for q in r.get("requirements", [])}
    left = [q for q in items if q not in named]
    taken = f"NOTE took out unconfirmed legal_refs that no rule names any more: {', '.join(gone)}" if gone else ""
    return "\n".join(filter(None, (skipped, unread, taken,
                                   f"NOTE requirements without a rule: {', '.join(left)}" if left else "")))


def cmd_design(args: argparse.Namespace) -> int:
    project = Path(args.project)
    try:
        design = load_design(project)
        if design is None:
            raise RunError(f"there is no {DESIGN_FILE} (docs/DESIGN-GATE.md)")
        rules, red = design["rules"], _load_record(project, "design-red.json", "rules")
        path, state = _run_state(project)
        if args.run == "lint":
            _version_two(project, "design --lint")
        if args.run != "green" and path and _pinned_version(project, path.name, state) == 2:
            faults, unverified = lint_design(project, design)
            for fault in faults:
                print(f"REFUSED {fault}")
            for what in unverified:
                print(f"NOT VERIFIED not verified by script: {what}. The design review must confirm it by name")
            for what in LINT_CHECKS if args.run == "lint" else ():
                if not any(x.startswith(what.split(" (")[0]) for x in unverified):
                    print(f"CHECKED {what}")
            if faults or args.run == "lint":
                print(f"DESIGN LINT: {len(faults)} fault(s) in {len(rules)} rules and their documents")
                return 1 if faults else 0
        building = (_phase(state) or 0) >= 3
        want = "green" == args.run
        todo = rules if want else {
            rid: r for rid, r in rules.items() if not _red_holds(r, red.get(rid), state) or
            # once the code is being built, a changed test keeps its first record, so the change stays visible
            (not building and red[rid].get("test_sha256") != _sha(project / r["file"]))}
        entries, changed = run_design(project, design, todo, _identity(state)) if todo else ({}, False)
        record = {"format": DESIGN_RUN_FORMAT, "run": args.run, "code_changed_during_run": changed,
                  "recorder": "bulletproof-conductor-kernel scripts/record-run.py"}
        problems, new = [], {}
        for rid, entry in entries.items():
            passes = want or bool(rules[rid].get("already_met"))
            before = red.get(rid, {}) if want else {}
            entry["test_changed_after_red"] = bool(before) and before.get("test_sha256") != entry["test_sha256"]
            entry["command_changed_after_red"] = bool(before) and before.get("command") != entry["command"]
            had = not want and building and entry["result"] == "passed" and _same_run(red.get(rid, {}), state) \
                and red[rid].get("result") == "failed"
            if not want and entry["test_sha256"] != _sha(project / rules[rid]["file"]):
                problems.append(f"REFUSED {rid}: its test file {rules[rid]['file']!r} changed while it ran, so nothing shows "
                                f"which test failed: run {_run_me(project, 'design --red')} again")
            elif had:
                problems.append(f"REFUSED {rid}: its test {rules[rid]['test']!r} passes on the code, but the rule has a "
                                f"failing run from before it, with the test {red[rid].get('test')!r}: put the rule and "
                                f"its test back as they were (name, text, kind and findings count) and run "
                                f"{_run_me(project, 'design --green')}, or {_take_out(project)}")
            elif entry["result"] != ("passed" if passes else "failed"):
                hint = "" if want or entry["result"] != "passed" else \
                    ("; it must fail before the code: if the code that meets it was written in this run, "
                     f"{_take_out(project)}; if it is older, name it in already_met")
                problems.append(f"REFUSED {rid}: its test {rules[rid]['test']!r} is {entry['result']}, not "
                                f"{'passed' if passes else 'failed'} (.conductor/runs/{entry['output_file']}){hint}")
            elif not want:
                new[rid] = entry
        if want:
            _save_record(project, "design-green.json", {**record, "revised": {}, "rules": entries})
        else:
            with _locked(project):  # as it is now: another run may have ended meanwhile
                red = _load_record(project, "design-red.json", "rules")
                revised = _load_record(project, "design-red.json", "revised")
                begun = [m for m in _load_record(project, "design-status.json", "workflows").values()
                         if m.get("phase3") is True]
                here = any(_same_run(m, state) for m in begun)  # also when the run got its id later
                for rid, old in red.items():  # after Phase 3 has begun a rule may change or go, but not unseen
                    gone, other = rid not in rules and not building, new.get(rid)
                    same = other is None or (building and all(
                        old.get(k) == other[k] for k in (*RULE_KEYS, "test_sha256")))
                    if (gone or not same) and ((building or here) and _same_run(old, state) or any(
                            m.get("workflow") == old.get("workflow") for m in begun)):
                        revised.setdefault(f"{rid}#{old.get('workflow')}", {
                            "id": rid, "change": "removed" if gone else "changed" if building else "recorded again",
                            "at": _now(), **{k: old.get(k) for k in ("workflow", *RULE_KEYS, "test_sha256")}})
                red = {rid: e for rid, e in {**red, **new}.items() if building or rid in rules}
                _save_record(project, "design-red.json", {**record, "revised": revised, "rules": red})
    except (RunError, OSError) as exc:
        print(f"record-run: {exc}", file=sys.stderr)
        return 2
    print("\n".join(problems), end="\n" if problems else "")
    met = [rid for rid, r in rules.items() if r.get("already_met")]
    if want:
        print(f"DESIGN GREEN: {len(rules) - len(problems)} of {len(rules)} rules passed")
        for text in _changed(entries):
            print(f"NOTE {text}")
        if changed:
            print("WARNING the tests changed the project, so this run backs no gate: gitignore what they write")
    else:
        failing = [rid for rid in rules if rid not in met and _red_holds(rules[rid], red.get(rid), state)]
        if not failing and not problems:
            problems.append("no failing test")
            print("REFUSED: no rule has a failing test: add the rules of the code to be built")
        print(f"DESIGN RED: {len(failing)} red, {len(met)} already met, of {len(rules)} rules")
        named = design["dropped"].union(*(r.get("findings", []) for r in rules.values()))
        loose = [f for f in _closed_findings(state) if f not in named]
        for note in (_link_requirements(project, rules, state), loose and "NOTE closed findings that no rule names, each needs "
                     f"a test that fails before the fix, or a drop: {', '.join(loose)}"):
            if note:
                print(note)
    security = [rid for rid, r in rules.items() if r["kind"] == "security"]
    if security and all(rid in met for rid in security):
        print("WARNING every security rule is already_met: no new security test failed before the code")
    return 1 if problems else 0


def cmd_gate(args: argparse.Namespace) -> int:
    project = Path(args.project)
    try:
        gates = load_gates()
        now = _code_now(project)
        _, reasons, backing = judge_gate(project, args.gate, gates, now)
        path, state = _run_state(project)
        if path:
            _pinned_version(project, path.name, state)
        scope = design_scope(project, path.name, state)[0] if path else "off"
        if scope == "judge":
            why, backs = judge_design(project, state, now)
            reasons, backing = reasons + why, backing + backs
        elif scope == "older":
            backing.append(OLDER_RUN)
    except RunError as exc:
        _drop_summary(project)
        print(f"REFUSED {args.gate}: cannot judge the gate: {exc}")
        return 1
    if not reasons:
        print(f"SATISFIED {args.gate}: " + "; ".join(backing))
        return 0
    print(f"REFUSED {args.gate}: " + "; ".join(reasons))
    return 1


# ---------- commands ----------

def cmd_record(args: argparse.Namespace) -> int:
    project = Path(args.project)
    try:
        gates = load_gates()
        _run_state(project)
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
        raise Deadline("the check took longer than its limit of 25 s")
    if hasattr(signal, "SIGALRM"):  # say so before the harness's 30 s timeout passes the write in silence
        signal.signal(signal.SIGALRM, _deadline)
        signal.alarm(25)
    try:
        return _hook_dispatch() if args.dispatch else _hook_answer() if args.answer else _hook(args)
    except (Exception, Deadline) as exc:  # a crash must not pass silently: say the gates were not checked
        if AT_STAKE[0]:
            return AT_STAKE[0](f"NOT JUDGED, so refused (W4-9 and the design gate): {_unjudged(exc)}")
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
        text = path.read_text(encoding="utf-8") if path.exists() else ""  # an edit of "" creates the file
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


def _identities(state: dict[str, Any]) -> list[str]:
    return [v for k in ("workflow_id", "initiated_at", "session_started_at", "started_at", "created_at")
            for v in [state.get(k)] if isinstance(v, str) and v]


def _identity(state: dict[str, Any]) -> str:
    return next(iter(_identities(state)), "")


def _same_run(entry: dict[str, Any], state: dict[str, Any]) -> bool:
    """The record was made in this workflow, also when the workflow got an id after it."""
    return entry.get("workflow") in (_identities(state) or [""])


def _tier_of(state: dict[str, Any], unknown: str = "MAJOR") -> str:
    """As post-state-write.sh reads it: `tier`, else governance.conductor_tier; unknown or absent is MAJOR."""
    tier = state.get("tier")
    if (tier is None or tier is False) and isinstance(state.get("governance"), dict):  # jq's `//`: null, false only
        tier = state["governance"].get("conductor_tier")
    tier = _as_shell_reads(tier)
    return tier if isinstance(tier, str) and tier in BLOCKING_TIERS | ADVISORY_TIERS else unknown


def _version(state: dict[str, Any]) -> int:
    """The process version of a run, set when it is created; absent is 1."""
    version = state.get("process_version", 1)
    if type(version) is not int or version not in (1, 2):
        raise RunError(f"process_version {version!r} in the state must be the number 1 or 2, or absent, which is 1")
    return version


def _known_version(state: dict[str, Any]) -> int | None:
    """The version on disk, None when it is none: a write may then put it right."""
    try:
        return _version(state)
    except RunError:
        return None


def _one_run(ids: list[str], state: dict[str, Any]) -> bool:
    """Whether the ids share one with the state: a run that is renamed but keeps its start time is the same run."""
    return bool(set(ids or [""]) & set(_identities(state) or [""]))


def _read_pins(path: Path) -> dict[str, Any] | None:
    """gate-status.json: {} without one, None when it cannot be read."""
    if path.parent.is_symlink() or path.parent.parent.is_symlink():
        return None
    try:
        pins = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError, RecursionError):
        return None
    return pins if isinstance(pins, dict) else None


def _against_pin(pins: dict[str, Any] | None, state_name: str, state: dict[str, Any]) -> int:
    """The state's process version; refuses one that differs from the version this run began with, under any name it had."""
    version, key = _version(state), f"_process_version:{state_name}"
    kept = [v for k, v in (pins or {}).items() if k == key or k.startswith(f"{key}#")]
    sound = [p for p in kept if isinstance(p, dict) and _names_runs(p.get("workflows")) and p.get("version") in (1, 2)]
    if version == 2 and (pins is None or len(sound) != len(kept)):
        raise RunError("gate-status.json in .conductor/runs cannot be read, so nothing shows which process version the run "
                       "began with: a person looks at it, then deletes it")
    for pin in sound:
        if _one_run(pin["workflows"], state) and pin["version"] != version:
            raise RunError(f"this run began with process version {pin['version']} and keeps it (the state says {version}): "
                           "put process_version back; only a new workflow can have another")
    return version


def _keep_names(seen: dict[str, Any], key: str, now: list[str]) -> None:
    """Before the pin `key` gets the names `now`: names it loses stay on record with their version, in `key#<version>`."""
    pin = seen.get(key)
    if not (isinstance(pin, dict) and _names_runs(pin.get("workflows")) and pin.get("version") in (1, 2)):
        return
    lost = set(pin["workflows"] or [""]) - set(now or [""])
    if lost:
        older = seen.get(f"{key}#{pin['version']}")
        older = older["workflows"] if isinstance(older, dict) and _names_runs(older.get("workflows")) else []
        seen[f"{key}#{pin['version']}"] = {"version": pin["version"], "workflows": sorted(lost | set(older))}


def _pinned_version(project: Path, state_name: str, state: dict[str, Any]) -> int:
    return _against_pin(_read_pins(project / ".conductor" / "runs" / "gate-status.json"), state_name, state)


def _pinned_tier(project: Path, state_name: str) -> Any:
    return (_read_pins(project / ".conductor" / "runs" / "gate-status.json") or {}).get(f"_tier:{state_name}")


def _names_runs(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)  # "" is the run without a name


def _was_major(project: Path, state: dict[str, Any]) -> bool:
    """Whether this run was once recorded as MAJOR or CRITICAL: lowering it later does not bring the one-session build back."""
    pins = _read_pins(project / ".conductor" / "runs" / "gate-status.json")
    runs = None if pins is None else pins.get("_major_runs", [])
    return not _names_runs(runs) or bool(runs) and _one_run(runs, state)


def _version_two(project: Path, what: str) -> dict[str, Any]:
    """The state of a run of process version 2, which alone has this command."""
    path, state = _run_state(project)
    if not path or _pinned_version(project, path.name, state) != 2:
        raise RunError(f"{what} is for a run with process_version 2 in its state")
    return state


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
                if low[-1].startswith("design-") or (base / gates_cfg["checks_file"]).exists() or \
                        any((base / n).exists() for n in STATE_FILES) or \
                        (base / gates_cfg["runs_dir"] / "gate-status.json").exists():
                    guarded = True
    if guarded:
        # a recorded run or the gate bookkeeping written by a tool, not by record-run.py: set it aside so it
        # cannot back a gate (the gate is judged again against what record-run.py writes)
        target = Path(file_path)
        if pre:
            return refuse(f"CODE GATE BOOKKEEPING REFUSED (W4-9): {target.name} under {gates_cfg['runs_dir']} is "
                          f"written by scripts/record-run.py only. Record a run with `{SELF} record`.")
        aside = target.with_name(f"{target.name}.tampered-{int(time.time())}")
        fate = f"the written file was moved to {aside.name} and does not count"
        try:
            if target.exists():
                os.replace(target, aside)
        except OSError as exc:
            fate = (f"the written file could not be moved aside ({exc.strerror or type(exc).__name__}): delete it, or "
                    f"it may be taken for a recorded run")
        return _block(f"CODE GATE BOOKKEEPING REFUSED (W4-9): {target.name} under {gates_cfg['runs_dir']} is "
                      f"written by scripts/record-run.py only; {fate}. Record a run with `{SELF} record`.")
    real = Path(file_path).resolve()
    canon = {n.casefold(): n for n in STATE_FILES}  # case-insensitive file systems: one file, two spellings
    target = canon.get(real.name.casefold())
    # a link is judged as the file it points to, in that file's project, and in the project the link itself is in
    here = Path(os.path.realpath(os.path.dirname(file_path) or "."), os.path.basename(file_path))
    chain = [here]
    while chain[-1].is_symlink() and len(chain) < 42:  # the system follows no longer chain
        onward = os.path.join(chain[-1].parent, os.readlink(chain[-1]))
        chain.append(Path(os.path.realpath(os.path.dirname(onward)), os.path.basename(onward)))
    first = (real, target) if target is not None else next(
        ((link, canon[link.name.casefold()]) for link in chain if link.name.casefold() in canon), None)
    if first is None:
        return 0
    by_folder: dict[Path, tuple[Path, str]] = {}  # a folder is judged once, under a state file's name if it has one
    for link in chain[:-1]:
        known_name = canon.get(link.name.casefold())
        if link.parent != first[0].parent and _opted_in(link.parent) and (known_name or link.parent not in by_folder):
            by_folder[link.parent] = (link, known_name or link.name)
    for link in chain[:-1] if pre else ():  # the phase hook asks in the folder of the link, and would ask too late
        name, text = canon.get(link.name.casefold()), _after_edit(link, ti, tool if isinstance(tool, str) else "")
        if name and text is not None and link.parent != first[0].parent and link.parent not in by_folder:
            two = _state_runs().two_runs(link.parent, (name, text))
            if two:
                return refuse(f"TWO RUNS IN ONE FOLDER: {two}")
    places = [first, *by_folder.values()]
    if len(places) > 1:  # one limit for both: when it is over, one of them may not be judged at all
        AT_STAKE[0] = refuse
    said = [_judge_state(pre, tool, ti, gates_cfg, path, str(name), refuse) for path, name in places]
    refusals = [text for kind, text in said if kind == "refuse"]
    notes = [text for kind, text in said if kind == "note"]
    return refuse(" ".join(refusals)) if refusals else note(" ".join(notes)) if notes else 0


def _store_seen(seen_path: Path, seen: dict[str, Any]) -> None:
    try:
        ensure_runs_dir(seen_path.parent)
        _atomic_write(seen_path, (json.dumps(seen, indent=2, sort_keys=True) + "\n").encode())
    except (OSError, RunError):
        try:  # stale bookkeeping must not vouch for a later write: without it every gate is judged again
            seen_path.unlink()
        except OSError:
            pass


def _judge_state(pre: bool, tool: Any, ti: dict[str, Any], gates: dict[str, Any], state_path: Path, state_name: str,
                 refuse_now: Any) -> tuple[str, str]:
    """One state file write judged in the folder of `state_path`: ("refuse" | "note" | "", what to say)."""
    def note(msg: str) -> tuple[str, str]:
        return "note", msg

    def refuse(reason: str) -> tuple[str, str]:
        return "refuse", reason

    before_vs: dict[str, Any] = {}
    before: Any = {}
    raw_before = ""

    def workflow(text: str) -> bool:
        """Whether a write that cannot be judged is one of a workflow's state: jq may still read what it leaves."""
        text = raw_before + text
        return _opted_in(state_path.parent) or "current_phase" in text or "\\u" in text  # its name with an escape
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
            # cannot tell what the write leaves, and a PostToolUse refusal cannot undo it
            return refuse("CODE GATE CHECK CANNOT JUDGE THIS EDIT (W4-9): the text it would leave in "
                          f"{state_path.name} cannot be worked out before it runs; write the whole file "
                          "with Write instead")
    else:
        if not state_path.is_file():
            return "", ""
        text = None
    if state_name in STATE_FILES:  # nothing is written while two files name a run, except what leaves one
        said = _state_runs().two_runs(state_path.parent, (state_name, text) if pre else None)
        if said:
            return refuse(f"TWO RUNS IN ONE FOLDER: {said}")
    if text is None:
        try:
            text = state_path.read_text(encoding="utf-8")
        except (OSError, ValueError) as exc:
            return note(f"CODE GATES NOT CHECKED (W4-9): {exc}")
    try:
        state = json.loads(text[1:] if text.startswith("\ufeff") else text)  # jq reads past a byte-order mark too
    except (ValueError, RecursionError):
        state = None
    if not isinstance(state, dict):
        if workflow(text):  # a state the kernel's jq may still read must not pass unjudged
            return refuse(f"CODE GATE CHECK CANNOT READ {state_path.name} (W4-9): it is not a JSON object this "
                          f"check can parse, so its code gates cannot be judged; write it as plain JSON")
        return "", ""
    project = state_path.parent
    seen_path = project / gates["runs_dir"] / "gate-status.json"
    rel_parts = Path(gates["runs_dir"]).parts
    linked = any(project.joinpath(*rel_parts[:i + 1]).is_symlink() for i in range(len(rel_parts)))
    try:
        seen = {} if linked else json.loads(seen_path.read_text(encoding="utf-8"))
        seen = seen if isinstance(seen, dict) else {}
    except (OSError, ValueError, RecursionError):
        seen = {}
    try:
        pins = None if linked else _read_pins(seen_path)
        version, pin = _against_pin(pins, state_name, state), (pins or {}).get(f"_process_version:{state_name}")
        pinned = isinstance(pin, dict) and _strings(pin.get("workflows")) and _one_run(pin["workflows"], state)
        if not pinned and isinstance(before, dict) and before and _one_run(_identities(before), state) and \
                _known_version(before) not in (None, version):
            raise RunError(f"this run has process version {_known_version(before)} and keeps it: put process_version back; "
                           "only a new workflow can have another")
    except RunError as exc:
        return refuse(f"PROCESS VERSION REFUSED (docs/DESIGN-GATE.md): {exc}")
    # process version 2: that a run was MAJOR or CRITICAL stays on record under every name it has, whatever it says later
    major = seen.get("_major_runs", [])
    if version == 2 and _names_runs(major):
        on_disk = pre and isinstance(before, dict) and _one_run(_identities(before), state) and _tier_of(before, "")
        if on_disk in ("MAJOR", "CRITICAL") or not pre and (
                _tier_of(state, "") in ("MAJOR", "CRITICAL") or major and _one_run(major, state)):
            names = _identities(state) or [""]
            known = sorted({*major, *names, *(_identities(before) if on_disk else [])})
            if known != major:
                seen["_major_runs"] = known
                _store_seen(seen_path, seen)
    # one workflow's bookkeeping never vouches for another's: keyed by the state file and the workflow's identity
    ident = _identity(state)
    key = state_name + (f"#{ident}" if ident else "")
    seen_here = seen.get(key) if isinstance(seen.get(key), dict) else {}
    new_seen = dict(seen_here)
    same = isinstance(before, dict) and _identity(before) in (_identities(state) or [""])  # also with a new id
    before = before if same else {}
    # a write cannot relax the tier this hook already saw for the workflow, nor the one on disk
    tier = _tier_of(state)
    pin_key = f"_tier:{state_name}"  # per state file: a write that renames the workflow keeps the pin
    if tier in ADVISORY_TIERS:
        tier = next((t for t in (seen.get(pin_key), _tier_of(before) if before else None) if t in BLOCKING_TIERS), tier)
    advisory = tier in ADVISORY_TIERS
    pin_changed = not pre and seen.get(pin_key) != tier  # only a write that landed pins the tier
    if not pre:
        seen[pin_key] = tier
    began = {"version": version, "workflows": _identities(state)}
    if not pre and seen.get(f"_process_version:{state_name}") != began:
        _keep_names(seen, f"_process_version:{state_name}", began["workflows"])
        seen[f"_process_version:{state_name}"] = began
        pin_changed = True
    vs = state.get("verification_status") if isinstance(state.get("verification_status"), dict) else {}
    refusals, notes = [], []
    if not advisory and (pre and (_phase(state) or 0) >= 3 and ((_phase(before) or 0) < 3 or not _judged(before)) or any(
            _satisfying(vs.get(g), advisory) and (seen_here.get(g) != vs.get(g) or pre and _as_shell_reads(
                before_vs.get(g)) != _as_shell_reads(vs.get(g))) for g in gates["code_gates"])):
        AT_STAKE[0] = refuse_now  # it enters Phase 3, raises a run there or sets a gate: not without a judgement
    # the tier on disk is kept before this write can lower it (first, as the next step can wait), for the same run only
    if pre and before and pin_key not in seen and _tier_of(before) in BLOCKING_TIERS and not linked \
            and (before.get("workflow_id") or "") == (state.get("workflow_id") or "") and _identity(before) == ident \
            and _keeps_tier(project, gates["checks_file"]):
        seen[pin_key] = _tier_of(before)
        _store_seen(seen_path, seen)
    # the design gate: what is on disk decides whether the run is older than this check, so a write cannot claim it
    scope, first, turned = design_scope(project, state_name, before if pre else state, state, landed=not pre)
    if turned and not advisory and any(_satisfying(vs.get(g), advisory) for g in gates["code_gates"]):
        AT_STAKE[0] = refuse_now
        if not pre and seen_here and not linked:  # judged again on later writes too, should the time run out now
            seen_here = {}
            seen[key] = {}
            _store_seen(seen_path, seen)
    if first:
        notes.append(OLDER_RUN)
    if scope == "judge" and pre and state.get("current_phase") is not None and _phase(state) is None:
        return refuse("PHASE NOT READABLE (design gate, docs/DESIGN-GATE.md): write current_phase.number as a number")
    if scope == "judge" and pre and (_phase(state) or 0) >= 3 and (turned or (_phase(before) or 0) < 3):
        try:
            entry = (_phase(before) or 0) < 3
            # only on entry: a must-fix a closing review finds later must not refuse its own fix
            start = judge_start(project, state, fresh=entry) or (
                entry and (_lost_rounds(project, state) or _untested_must_fixes(project, state)))
        except Exception as exc:
            start = [_unjudged(exc)]
        if start:
            return refuse("PHASE 3 REFUSED (design gate, docs/DESIGN-GATE.md): code starts once the design's tests "
                          "are recorded failing. " + " | ".join(start))
    now = _code_now(project)
    design_reasons: list[str] | None = None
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
        if not turned and seen_here.get(gate) == status and (
                not pre or _as_shell_reads(before_vs.get(gate)) == _as_shell_reads(status)):
            continue  # judged when it was set; a later state write does not re-judge it
        if scope == "judge" and design_reasons is None:
            try:
                design_reasons = judge_design(project, state, now)[0]
            except Exception as exc:
                design_reasons = [_unjudged(exc)]
        reasons = [checks_error] if checks_error else []
        if checks is None:  # nothing is stored as seen then: the note repeats until the project declares checks
            notes.append(f"{gate} is {status} but the project declares no checks ({gates['checks_file']}), so no "
                         f"recorded run backs it (W4-9; docs/RECORDED-RUNS.md)")
        elif not checks_error:
            try:
                reasons = judge_gate(project, gate, gates, now)[1]
            except Exception as exc:
                reasons = [_unjudged(exc)]
        reasons += design_reasons or []
        if not reasons:
            new_seen[gate] = status
        else:
            new_seen.pop(gate, None)  # judged again on every later write, whatever it was before
            refusals.append(f"{gate} is set to {status}, but {'; '.join(reasons)}")
    if pre or not ident:  # the write may never land / no workflow to tie it to: store no acceptance
        new_seen = {k: v for k, v in seen_here.items() if k in new_seen}
    stale = [] if pre else [k for k in seen if k.startswith(state_name + "#") and k != key]
    for k in stale:  # one workflow at a time per state file: an older identity's acceptance never comes back
        del seen[k]
    changed = checks is not None and new_seen != seen_here  # a design alone: its gates are judged at every write
    if changed:
        seen[key] = new_seen
    if (changed or pin_changed or stale) and not linked and (version == 2 or _keeps_tier(project, gates["checks_file"])):
        _store_seen(seen_path, seen)
    if refusals:
        reason = ("CODE GATE REFUSED (W4-9): a code gate is satisfied only by a recorded run of the project's "
                  "declared checks. " + " | ".join(refusals) + f". Run `{SELF} record` in the "
                  "project and fix what fails, or set the gate back.")
        if advisory:
            return note(reason.replace("REFUSED", "NOT BACKED (advisory tier)", 1))
        return refuse(reason)
    if notes:
        return note(("CODE GATES NOT BACKED (W4-9): " if notes != [OLDER_RUN] else "") + " | ".join(notes))
    return "", ""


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
    h.add_argument("--dispatch", action="store_true", help="judge an agent dispatch (PreToolUse on Agent|Task)")
    h.add_argument("--answer", action="store_true", help="keep an operator's answer (PostToolUse on AskUserQuestion)")
    h.set_defaults(func=cmd_hook)
    d = sub.add_parser("design", help="run the tests of .conductor/design.json and record them")
    d.add_argument("--project", default=".")
    which = d.add_mutually_exclusive_group(required=True)
    which.add_argument("--red", dest="run", action="store_const", const="red", help="before the code: they must fail")
    which.add_argument("--green", dest="run", action="store_const", const="green", help="on the code: they must pass")
    which.add_argument("--lint", dest="run", action="store_const", const="lint", help="check the design on paper")
    d.set_defaults(func=cmd_design)
    a = sub.add_parser("accept-plan", help="record that a builder's plan was read and accepted")
    a.add_argument("--project", default=".")
    a.add_argument("--plan", required=True, help="the plan file, relative to the project")
    a.set_defaults(func=cmd_accept_plan)
    b = sub.add_parser("record-plan", help="a builder records its own plan before its first edit (process version 2)")
    b.add_argument("--project", default=".")
    b.add_argument("--plan", required=True, help="the plan file, relative to the project")
    b.set_defaults(func=cmd_record_plan)
    o = sub.add_parser("phase1-check", help="check the requirements, intent and security rules (process version 2)")
    o.add_argument("--project", default=".")
    o.add_argument("--source", required=True, help="the requirements document, relative to the project")
    o.set_defaults(func=cmd_phase1_check)
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
