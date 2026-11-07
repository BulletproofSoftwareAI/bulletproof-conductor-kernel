#!/usr/bin/env bash
# test-gate-contract-ci-layout.sh — scripts/check-gate-contract.sh must work in a
# CI layout: the checkout is not named after the repo (a pinned kernel lives at
# `.kernel-pinned`), HOME is empty, so the manifest's ~/Code roots are absent,
# and the run is STRICT=1.
#
#   1. kernel at .kernel-pinned, empty HOME, STRICT=1 -> exit 0; every absent
#      optional root is named in a ::notice:: line.
#   2. CONDUCTOR_REQUIRED_ROOTS="kernel dev" with dev absent -> exit 1 (a
#      required root still fails under STRICT=1).
#   3. CONDUCTOR_REQUIRED_ROOTS naming an undeclared root -> exit 1.
#   4. Repos are identified by plugin.json content, not directory name: two
#      copies at `.kernel-pinned` and `zz-mirror` -> F compares 2 repos, PASS.
#   5. ...and a one-byte change in the mirror's gate-contract.json -> exit 1,
#      DIVERGES.
#
# Works on a scratch copy of only the files the checker reads. Run:
#   bash tests/test-gate-contract-ci-layout.sh   (exit 0 = all pass)

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
command -v jq >/dev/null 2>&1 || { echo "FAIL: jq is required"; exit 1; }

TMP="$(mktemp -d "${TMPDIR:-/tmp}/cgc-ci.XXXXXX")"
trap 'rm -rf "$TMP"' EXIT
mkdir -p "$TMP/home"

PASS=0
FAIL=0
ok()  { echo "PASS $*"; PASS=$((PASS + 1)); }
bad() { echo "FAIL $*"; FAIL=$((FAIL + 1)); }

# copy_kernel <dest>: the files check-gate-contract.sh reads, nothing else.
copy_kernel() {
    mkdir -p "$1"
    ( cd "$ROOT" && tar -cf - .claude-plugin plugin.json API.md schemas scripts hooks lib ) | tar -C "$1" -xf -
}

# run_check <checkout> <log> [VAR=value ...] — empty HOME, minimal env, like a runner.
run_check() {
    local dir="$1" log="$2"; shift 2
    ( cd "$dir" && env -i HOME="$TMP/home" PATH="$PATH" "$@" bash scripts/check-gate-contract.sh ) >"$log" 2>&1
    RC=$?
}

# 1. kernel at .kernel-pinned, no sibling roots, STRICT=1.
W="$TMP/w1/work/repo/.kernel-pinned"
copy_kernel "$W"
run_check "$W" "$TMP/1.log" CONDUCTOR_KERNEL_ROOT="$W" STRICT=1
if [ "$RC" -eq 0 ] && grep -q '^GATE CONTRACT CHECK: OK$' "$TMP/1.log"; then
    ok "CI layout (.kernel-pinned, empty HOME, STRICT=1) passes"
else
    bad "CI layout: rc=$RC"; grep -E '^FAIL|^GATE' "$TMP/1.log" | sed 's/^/      /'
fi
missing_notice=""
for r in dev clue_soc bp_kernel bp_dev; do
    grep -q "^::notice::  - root '$r' .* is optional for this run and absent" "$TMP/1.log" || missing_notice="$missing_notice $r"
done
[ -z "$missing_notice" ] && ok "every absent optional root is named in a notice" \
    || bad "no notice for absent optional root(s):$missing_notice"

# 2. a REQUIRED root that is absent still fails under STRICT=1.
run_check "$W" "$TMP/2.log" CONDUCTOR_KERNEL_ROOT="$W" STRICT=1 CONDUCTOR_REQUIRED_ROOTS="kernel dev"
if [ "$RC" -eq 1 ] && grep -q "^FAIL: root 'dev' is REQUIRED for this run but is MISSING" "$TMP/2.log"; then
    ok "required-but-absent root fails under STRICT=1"
else
    bad "required-but-absent: rc=$RC"; grep -E '^FAIL|^GATE' "$TMP/2.log" | sed 's/^/      /'
fi

# 3. an undeclared name in CONDUCTOR_REQUIRED_ROOTS is an error, not a no-op.
run_check "$W" "$TMP/3.log" CONDUCTOR_KERNEL_ROOT="$W" CONDUCTOR_REQUIRED_ROOTS="kernel nosuchroot"
if [ "$RC" -eq 1 ] && grep -q "CONDUCTOR_REQUIRED_ROOTS names 'nosuchroot'" "$TMP/3.log"; then
    ok "undeclared required root is rejected"
else
    bad "undeclared required root: rc=$RC"
fi

# 4. identity by content: neither directory is named after the repo.
A="$TMP/w4/.kernel-pinned"; B="$TMP/w4/zz-mirror"
copy_kernel "$A"; copy_kernel "$B"
run_check "$A" "$TMP/4.log" CONDUCTOR_KERNEL_ROOT="$A" CONDUCTOR_BP_KERNEL_ROOT="$B" STRICT=1
if [ "$RC" -eq 0 ] && grep -q '^PASS: F: schemas/gate-contract.json is byte-identical across 2 repos' "$TMP/4.log" \
   && grep -q '^PASS: F: scripts/check-gate-contract.sh is byte-identical across 2 repos' "$TMP/4.log"; then
    ok "F identifies both copies by plugin.json and compares them"
else
    bad "F by content: rc=$RC"; grep -E '^FAIL|^PASS: F|^GATE' "$TMP/4.log" | sed 's/^/      /'
fi

# 5. ...and catches a divergent mirror.
printf ' ' >> "$B/schemas/gate-contract.json"
run_check "$A" "$TMP/5.log" CONDUCTOR_KERNEL_ROOT="$A" CONDUCTOR_BP_KERNEL_ROOT="$B" STRICT=1
if [ "$RC" -eq 1 ] && grep -q '^FAIL: F: schemas/gate-contract.json DIVERGES across repos' "$TMP/5.log"; then
    ok "F reports a divergent copy found by content"
else
    bad "F divergence: rc=$RC"; grep -E '^FAIL|^GATE' "$TMP/5.log" | sed 's/^/      /'
fi

echo "gate-contract CI layout: $PASS passed, $FAIL failed"
[ "$FAIL" -eq 0 ]
