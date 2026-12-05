#!/usr/bin/env bash
# Write the whole minutes left before the pre-teardown deadline that the E2E job
# clock set, capped at the given limit, as the `minutes` step output. A `uses:`
# step cannot run under run-before-teardown.sh, so it takes this value as its
# `timeout-minutes` and ends by the deadline. Less than one minute left fails.
#
# A refusal leaves a marker under $RUNNER_TEMP/e2e-unfinished-steps, as
# run-before-teardown.sh does. With a marker name, a pending marker is written
# for the bounded step, and a later step removes it when that step succeeded.
#
# Usage, as a step: `run: bash scripts/minutes-before-teardown.sh <cap> [marker]`
set -euo pipefail

cap="$1"
markers="$RUNNER_TEMP/e2e-unfinished-steps"
mkdir -p "$markers"
remaining=$(( E2E_PRE_TEARDOWN_DEADLINE - $(date +%s) ))
if (( remaining < 60 )); then
  : > "$markers/refused-$$-$(date +%s%N)"
  echo "::error::No time is left for the next step before teardown."
  exit 1
fi
if [[ -n "${2:-}" ]]; then
  : > "$markers/$2"
fi
minutes=$(( remaining / 60 ))
echo "minutes=$(( minutes < cap ? minutes : cap ))" >> "$GITHUB_OUTPUT"
