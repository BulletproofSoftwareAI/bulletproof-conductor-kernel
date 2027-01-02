#!/usr/bin/env python3
"""scripts/build-sbom.py: the committed SBOM matches, and a stale one or a new package file is refused."""
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parent.parent
failed = 0


def check(name, good, detail=""):
    global failed
    failed += not good
    print(f"{'PASS' if good else 'FAIL'}: {name}{'' if good else ': ' + str(detail)}")


def run(root, *args):
    return subprocess.run([sys.executable, str(root / "scripts/build-sbom.py"), *args],
                          capture_output=True, text=True, timeout=120)


r = run(ROOT, "--check")
check("the committed sbom.cdx.json matches the repository", r.returncode == 0, r.stderr)

with tempfile.TemporaryDirectory() as d:
    copy = pathlib.Path(d)
    for f in ("scripts/build-sbom.py", ".claude-plugin/plugin.json", "CHANGELOG.md", "sbom.cdx.json"):
        (copy / f).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(ROOT / f, copy / f)
    git = ["git", "-C", d]
    subprocess.run([*git, "init", "-q"], check=True)
    subprocess.run([*git, "add", "."], check=True)
    check("a copy of the repository gives the same file", run(copy, "--check").returncode == 0)

    plugin = copy / ".claude-plugin/plugin.json"
    data = json.loads(plugin.read_text())
    data["version"] = "99.0.0"
    plugin.write_text(json.dumps(data))
    log = copy / "CHANGELOG.md"
    log.write_text(log.read_text() + "\n## 99.0.0 — 2030-01-02\n")
    r = run(copy, "--check")
    check("a new version with the old SBOM is refused", r.returncode == 1 and "run scripts/build-sbom.py" in r.stderr, r)
    run(copy)
    bom = json.loads((copy / "sbom.cdx.json").read_text())
    check("building it again takes the version and the date",
          bom["metadata"]["component"]["version"] == "99.0.0" and bom["metadata"]["timestamp"].startswith("2030-01-02")
          and run(copy, "--check").returncode == 0, bom["metadata"])

    for name in ("tools/requirements.txt", "requirements/dev.txt", "environment.yml", "pylock.toml", "app.Dockerfile",
                 ".gitmodules", "app.csproj", "Package.swift", "pubspec.yaml", "vcpkg.json"):
        (copy / name).parent.mkdir(exist_ok=True)
        (copy / name).write_text("")
        subprocess.run([*git, "add", "--", name], check=True)
        r = run(copy, "--check")
        check(f"{name} is refused", r.returncode == 1 and name in r.stderr, r)
        subprocess.run([*git, "rm", "-q", "-f", "--", name], check=True)

print(f"test-build-sbom: {'FAIL' if failed else 'ALL PASS'}")
sys.exit(1 if failed else 0)
