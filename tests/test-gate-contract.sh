#!/usr/bin/env bash
# Thin wrapper so CI and contributors can run the gate-contract behavioural
# suite the same way as every other *.sh check in this repo.
set -euo pipefail
exec python3 "$(dirname "$0")/test-gate-contract.py" "$@"
