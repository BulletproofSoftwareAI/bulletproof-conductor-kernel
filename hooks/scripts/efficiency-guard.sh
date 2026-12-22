#!/usr/bin/env bash
# PreToolUse launcher for scripts/efficiency-guard.py: no sleep-and-look turns, foreground
# dispatch in headless runs, and a context cap, inside a conductor workflow only
# (docs/EFFICIENCY.md).
#
# Exit code: always 0. Fails open: with no Python 3.9+ it says so once per call and allows it.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
GUARD="$(cd "$SCRIPT_DIR/../.." && pwd)/scripts/efficiency-guard.py"

for c in python3 /usr/bin/python3 /usr/local/bin/python3 /opt/homebrew/bin/python3; do
    if command -v "$c" >/dev/null 2>&1 && \
       "$c" -I -c 'import sys; sys.exit(0 if sys.version_info >= (3, 9) else 1)' 2>/dev/null; then
        "$c" -I "$GUARD"
        exit 0
    fi
done
echo "efficiency-guard: not checked: no Python 3.9+" >&2
exit 0
