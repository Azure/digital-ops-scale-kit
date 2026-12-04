#!/usr/bin/env bash
# Write the whole minutes left before the pre-teardown deadline that the E2E job
# clock set, capped at the given limit, as the `minutes` step output. A `uses:`
# step cannot run under run-before-teardown.sh, so it takes this value as its
# `timeout-minutes` and ends by the deadline. Less than one minute left fails.
#
# Usage, as a step: `run: bash scripts/minutes-before-teardown.sh <cap>`
set -euo pipefail

cap="$1"
remaining=$(( E2E_PRE_TEARDOWN_DEADLINE - $(date +%s) ))
if (( remaining < 60 )); then
  echo "::error::No time is left for the next step before teardown."
  exit 1
fi
minutes=$(( remaining / 60 ))
echo "minutes=$(( minutes < cap ? minutes : cap ))" >> "$GITHUB_OUTPUT"
