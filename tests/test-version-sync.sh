#!/usr/bin/env bash
# test-version-sync.sh — the plugin's version is declared in three manifests.
# .claude-plugin/plugin.json is the single source of truth (Claude Code reads it
# and only offers `/plugin update` when it changes); plugin.json and
# .claude-plugin/marketplace.json must carry the same value, or a release ships
# with a marketplace entry that advertises a different version than it installs.
set -euo pipefail
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
command -v jq >/dev/null 2>&1 || { echo "FAIL: jq is required"; exit 1; }
src="$(jq -r '.version' "$ROOT/.claude-plugin/plugin.json")"
fail=0
check() {
  local label="$1" got="$2"
  if [ "$got" = "$src" ]; then echo "PASS: $label = $got"; else echo "FAIL: $label = $got, expected $src (.claude-plugin/plugin.json)"; fail=1; fi
}
case "$src" in
  [0-9]*.[0-9]*.[0-9]*) echo "PASS: .claude-plugin/plugin.json version $src is semver" ;;
  *) echo "FAIL: .claude-plugin/plugin.json version '$src' is not semver"; fail=1 ;;
esac
check "plugin.json version" "$(jq -r '.version' "$ROOT/plugin.json")"
check "marketplace.json plugins[conductor-kernel].version" \
  "$(jq -r '.plugins[] | select(.name=="conductor-kernel") | .version' "$ROOT/.claude-plugin/marketplace.json")"
for f in .claude-plugin/plugin.json plugin.json; do
  lic="$(jq -r '.license' "$ROOT/$f")"
  if [ "$lic" = "Apache-2.0" ]; then echo "PASS: $f license Apache-2.0"; else echo "FAIL: $f license '$lic', expected Apache-2.0"; fail=1; fi
done
if grep -qE "^## \[?${src//./\\.}\]? " "$ROOT/CHANGELOG.md"; then echo "PASS: CHANGELOG.md has a '## $src' entry"; else echo "FAIL: CHANGELOG.md has no '## $src' entry"; fail=1; fi
[ "$fail" = 0 ] && echo "version-sync: ALL PASS" || echo "version-sync: FAIL"
exit "$fail"
