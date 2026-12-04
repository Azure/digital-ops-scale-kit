#!/usr/bin/env bash
# Run one workflow step script until the pre-teardown deadline that the E2E job
# clock set, so the cleanup steps keep their window. The step is interrupted at
# the deadline and killed two minutes later if it still runs.
#
# Usage, as a step shell: `shell: bash scripts/run-before-teardown.sh {0}`
set -euo pipefail

remaining=$(( E2E_PRE_TEARDOWN_DEADLINE - $(date +%s) ))
if (( remaining <= 0 )); then
  echo "::error::No time is left for this step before teardown."
  exit 1
fi
exec timeout --signal=INT --kill-after=120 "$remaining" bash --noprofile --norc -eo pipefail "$1"
