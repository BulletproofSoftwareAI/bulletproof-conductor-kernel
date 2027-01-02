#!/usr/bin/env python3
"""Build sbom.cdx.json (CycloneDX 1.5) from the repository, or compare it with --check.

The kernel bundles no third-party package, so the SBOM has one component: the kernel. Name, version,
licence and repository come from .claude-plugin/plugin.json, the date from that version's heading in
CHANGELOG.md, so the same commit always gives the same file. A tracked file with one of the names in
PACKAGE_FILES (package manifests, lock files, vendor folders, image recipes) ends the run with an error:
then a scanner such as Syft has to write the list. Other names, and code that somebody copies into a
source file, are not recognised.

Usage: scripts/build-sbom.py            write sbom.cdx.json
       scripts/build-sbom.py --check    exit 1 when sbom.cdx.json is not what the repository gives
"""
import json
import pathlib
import re
import subprocess
import sys
import uuid

ROOT = pathlib.Path(__file__).resolve().parent.parent
SBOM = ROOT / "sbom.cdx.json"
PACKAGE_FILES = re.compile(
    r"(^|/)(package(-lock)?\.json|npm-shrinkwrap\.json|yarn\.lock|pnpm-lock\.yaml|bun\.lockb?|"
    r"[^/]*requirements[^/]*\.(txt|in)|requirements/[^/]+\.(txt|in)|environment\.ya?ml|pylock(\.[^/]+)?\.toml|pyproject\.toml|setup\.(py|cfg)|Pipfile(\.lock)?|poetry\.lock|uv\.lock|"
    r"go\.(mod|sum)|Cargo\.(toml|lock)|Gemfile(\.lock)?|composer\.(json|lock)|pom\.xml|build\.gradle(\.kts)?|"
    r"\.gitmodules|[^/]+\.csproj|Package\.(swift|resolved)|pubspec\.(yaml|lock)|vcpkg\.json|"
    r"(Dockerfile|Containerfile)[^/]*|[^/]+\.Dockerfile|[^/]+\.(whl|jar|tgz|gem|so|dylib|dll|exe))$"
    r"|(^|/)(node_modules|vendor|third_party|site-packages)/", re.I)


def fail(text):
    print(f"build-sbom: {text}", file=sys.stderr)
    sys.exit(1)


def build():
    r = subprocess.run(["git", "-C", str(ROOT), "ls-files", "-z"], capture_output=True, text=True)
    files = [f for f in r.stdout.split("\0") if f]
    if r.returncode or not files:
        fail("cannot list the tracked files (a git checkout is needed)")
    packages = [f for f in files if PACKAGE_FILES.search(f)]
    if packages:
        fail("these files have a name that stands for packages, so the SBOM needs a scanner: " + ", ".join(packages[:10]))

    plugin = json.loads((ROOT / ".claude-plugin/plugin.json").read_text(encoding="utf-8"))
    name, version = plugin["name"], plugin["version"]
    heading = re.search(rf"^## \[?{re.escape(version)}\]? . (\d{{4}}-\d\d-\d\d)$",
                        (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    if not heading:
        fail(f"CHANGELOG.md has no dated heading for {version}")
    purl = f"pkg:generic/{name}@{version}"
    elements = [("supplier-name", f"{name} maintainers"), ("component-name", name), ("component-version", version),
                ("other-unique-identifier", purl),
                ("dependency-relationship", "none: the root component bundles no dependencies"),
                ("sbom-author", f"{name} maintainers"), ("timestamp", f"{heading[1]}T00:00:00Z")]
    return {
        "$schema": "http://cyclonedx.org/schema/bom-1.5.schema.json",
        "bomFormat": "CycloneDX",
        "specVersion": "1.5",
        "serialNumber": f"urn:uuid:{uuid.uuid5(uuid.NAMESPACE_URL, purl)}",
        "version": 1,
        "metadata": {
            "timestamp": f"{heading[1]}T00:00:00Z",
            "component": {
                "type": "library", "bom-ref": purl, "name": name, "version": version,
                "description": "Domain-agnostic orchestration kernel for multi-agent workflows in Claude Code "
                               "(a Claude Code plugin).",
                "licenses": [{"license": {"id": plugin["license"]}}],
                "purl": purl,
                "externalReferences": [
                    {"type": "vcs", "url": "https://github.com/BulletproofSoftwareAI/bulletproof-conductor-kernel"}],
            },
        },
        "components": [],
        "compositions": [{"aggregate": "complete", "assemblies": [purl]}],
        "dependencies": [{"ref": purl, "dependsOn": []}],
        "properties": [{"name": f"cyclonedx:cisa:minimum-elements:{k}", "value": v} for k, v in elements]
        + [{"name": f"{name}:sbom-generation-method", "value": "scripts/build-sbom.py; CI compares it, except for changes to docs/ and media/ only"},
           {"name": f"{name}:operator-provided-tools", "value": "not bundled, listed in docs/SBOM.md"}],
    }


def main():
    if sys.argv[1:] not in ([], ["--check"]):
        fail("usage: build-sbom.py [--check]")
    text = json.dumps(build(), indent=2) + "\n"
    if sys.argv[1:]:
        if not SBOM.is_file() or SBOM.read_text(encoding="utf-8") != text:
            fail("sbom.cdx.json is not what the repository gives; run scripts/build-sbom.py and commit the file")
        print("build-sbom: sbom.cdx.json matches the repository")
    else:
        SBOM.write_text(text, encoding="utf-8")
        print("build-sbom: wrote sbom.cdx.json")


if __name__ == "__main__":
    main()
