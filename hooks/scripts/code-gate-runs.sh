#!/usr/bin/env bash
# PreToolUse (--pre) and PostToolUse (Write|Edit|MultiEdit) launcher for the code-gate check (W4-9): a code gate set to a
# satisfying status in conductor-state.json / workflow-state.json must be backed by a
# recorded run of the project's declared checks. The logic is scripts/record-run.py hook;
# see docs/RECORDED-RUNS.md. With --dispatch (PreToolUse on Agent|Task) it judges the start of a
# builder; with --answer (PostToolUse on AskUserQuestion) it keeps the operator's
# `Drop <finding>`; see docs/DESIGN-GATE.md.
#
# Exit codes are the hook's: 0 allowed (or a system message), 2 blocked. Fails open, like
# post-state-write.sh, when no Python 3.9+ is found: it says so on stderr and passes.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
PLUGIN_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
RECORDER="$PLUGIN_ROOT/scripts/record-run.py"

PY=""
for c in python3 /usr/bin/python3 /usr/local/bin/python3 /opt/homebrew/bin/python3; do
    if command -v "$c" >/dev/null 2>&1 && \
       [ "$("$c" -I -c 'import sys; print("ok" if sys.version_info >= (3, 9) else "old")' 2>/dev/null)" = "ok" ]; then
        PY="$c"
        break
    fi
done
if [ -z "$PY" ] || [ ! -f "$RECORDER" ]; then
    printf '{"systemMessage": "CODE GATES NOT CHECKED (W4-9): no Python 3.9+ or no scripts/record-run.py"}\n'
    exit 0
fi
case "${1:-}" in
    --pre|--dispatch|--answer) exec "$PY" -I "$RECORDER" hook "$1" ;;
    *) exec "$PY" -I "$RECORDER" hook ;;
esac
