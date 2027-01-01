#!/usr/bin/env python3
"""tests/test-linked-state.py: a state file reached through a link loses no evidence and blocks no clean project.

conductor-kernel and conductor-dev ship this file with the same text, as they ship hooks/scripts/post-state-write.sh.
"""
import json
import os
import subprocess
import sys
import tempfile
import time
from pathlib import Path

HOOK = Path(__file__).resolve().parent.parent / "hooks" / "scripts" / "post-state-write.sh"
A, B = "conductor-state.json", "workflow-state.json"
GATES = ("post_ciso", "post_extraction", "post_architect", "post_qa", "post_implementation", "pre_release", "post_pentest", "post_documentation", "post_supply_chain")
RESULTS = []


def check(name, ok, detail=""):
    RESULTS.append(bool(ok))
    print(("ok   " if ok else "FAIL ") + name + ("" if ok else f"\n     {detail}"))


def write(path, phase, tier="STANDARD"):
    """(whether the hook lets this write of the state stand, what it says). Every gate up to phase 5 is satisfied."""
    path.write_text(json.dumps({
        "workflow_id": "w", "tier": tier, "domain": "dev", "current_phase": {"number": phase}, "verification_status": {gate: "pass" for gate in GATES},
        "spec_alignment": {"verdict": "ALIGNED"}, "review_budget": {"gates": {"2:spec_alignment": {"phase": "2", "gate": "spec_alignment", "rounds_used": 1, "status": "passed", "history": [
            {"round": 1, "at": "2026-08-12T00:00:00Z", "reviewer": "conductor-kernel:critic", "blocking": 0, "ids": [], "verdict": "ALIGNED"}]}}},
        "builder_readback": {"verdict": "PROCEED"}, "hardening": {"status": "completed"}, "adversarial_review": {"status": "completed"}}))
    done = subprocess.run(["bash", str(HOOK)], env={k: v for k, v in os.environ.items() if k != "SESSION_DIR"}, capture_output=True, text=True, cwd=path.parent,
                          input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(path)}}))
    return done.returncode == 0, done.stdout


def folders(tmp):
    """A link in `project` to the state file in `store`, and the cache that an older version kept beside the link."""
    project, store = Path(tmp).resolve() / "project", Path(tmp).resolve() / "store"
    (project / ".conductor-cache").mkdir(parents=True)
    store.mkdir()
    (store / A).write_text("{}")
    (project / A).symlink_to(store / A)
    return project / A, store / A, project / ".conductor-cache"


for left, line in (("phase_entered_6", ""), ("conductor_run_phase", "5 STANDARD dev 6 0123456789abcdef dw=="), ("conductor_last_phase", "5 STANDARD dev 6 0123456789abcdef"),
                   ("conductor_run_phase", "6 STANDARD dev 5 0123456789abcdef dw==")):
    for later in ("link", "real file"):
        with tempfile.TemporaryDirectory() as tmp:
            link, real, beside = folders(tmp)
            (beside / left).write_text(line and line + "\n")
            first = write(link, 5)
            ok, said = write(link if later == "link" else real, 7)
            check(f"{left} {line[:16]!r} beside the link: phase 6 was entered, so 5 to 7 through the {later} asks for its gate",
                  first[0] and not ok and "post_deployment" in said, (first, said))
            check("and nothing is written beside the link", sorted(p.name for p in beside.iterdir()) == [left])
with tempfile.TemporaryDirectory() as tmp:
    link, real, beside = folders(tmp)
    first = write(real, 1), write(real, 5)
    (beside / "conductor_last_phase").write_text("5 STANDARD dev 6 0123456789abcdef\n")
    ok, said = write(link, 7)
    check("the older line beside the link counts, too, when the real file has a valid record",
          all(one[0] for one in first) and not ok and "post_deployment" in said, (first, said))
with tempfile.TemporaryDirectory() as tmp:
    link, real, beside = folders(tmp)
    check("no evidence of phase 6: 5 to 7 passes", write(link, 5)[0] and write(link, 7)[0])
with tempfile.TemporaryDirectory() as tmp:
    link, real, beside = folders(tmp)
    write(link, 1)
    write(link, 5)
    (beside / "phase_entered_6").touch()
    (real.parent / ".conductor-cache").chmod(0o500)
    ok, said = write(link, 7)
    (real.parent / ".conductor-cache").chmod(0o700)
    check("the mark beside the link counts where none can be made beside the real file", not ok and "post_deployment" in said, said)
with tempfile.TemporaryDirectory() as tmp:
    link, real, beside = folders(tmp)
    write(real, 1)
    write(real, 5)
    (beside / "conductor_run_phase").write_text("3 STANDARD dev 5 0123456789abcdef dw==\n")
    os.utime(beside / "conductor_run_phase", (time.time() + 60,) * 2)
    ok, said = write(link, 4)
    check("a newer record beside the link: the write is no rollback from the older one, it is judged from phase 1", "ROLLBACK" not in said, said)

for where, name in (("run", B), ("run", A)):
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp).resolve()
        git = ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@example.invalid"]
        subprocess.run([*git, "init", "-q"], check=True)
        (repo / where).mkdir()
        (repo / where / name).write_text("{}")
        (repo / where / "notes.txt").write_text("a")
        (repo / A).symlink_to(f"{where}/{name}")
        subprocess.run([*git, "add", A, where], check=True)
        subprocess.run([*git, "commit", "-q", "-m", "start"], check=True)
        said = [write(repo / A, phase) for phase in (1, 2, 3)]
        check(f"a tracked link to a tracked {where}/{name}: every phase passes in a clean project", all(ok for ok, _ in said), said)
        (repo / where / "notes.txt").write_text("b")
        ok, said = write(repo / A, 4)
        check("another changed file beside the real one still blocks", not ok and "uncommitted" in said, said)
        (repo / where / "notes.txt").write_text("a")
        other = repo / where / (A if name == B else B)
        other.write_text("{}")
        ok, said = write(repo / A, 4)
        check("and so does another file with a state file's name", not ok and "uncommitted" in said, said)

print(f"\n{sum(RESULTS)} passed, {len(RESULTS) - sum(RESULTS)} failed")
sys.exit(0 if all(RESULTS) else 1)
