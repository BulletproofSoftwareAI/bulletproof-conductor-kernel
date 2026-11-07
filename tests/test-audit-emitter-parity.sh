#!/usr/bin/env bash
# Thin wrapper so CI and contributors can run the F2 audit-emitter parity
# regression the same way as every other *.sh check in this repo.
set -euo pipefail
exec python3 "$(dirname "$0")/test-audit-emitter-parity.py" "$@"
