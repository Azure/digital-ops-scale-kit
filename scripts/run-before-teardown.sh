#!/usr/bin/env bash
# Run one workflow step script until the pre-teardown deadline that the E2E job
# clock set, so the cleanup steps keep their window. The step is interrupted at
# the deadline and killed two minutes later if it still runs.
#
# A step that does not succeed may have sent an Azure request that Azure lists
# only later, for example a creation that the Azure CLI gave up on. Its marker
# under $RUNNER_TEMP/e2e-unfinished-steps then stays, so teardown and cleanup
# wait out Azure's visibility window. The marker goes only when the step exits 0
# by itself before the deadline.
#
# Usage, as a step shell: `shell: bash scripts/run-before-teardown.sh {0}`
set -euo pipefail

markers="$RUNNER_TEMP/e2e-unfinished-steps"
mkdir -p "$markers"
marker="$markers/step-$$-$(date +%s%N)"
: > "$marker"
remaining=$(( E2E_PRE_TEARDOWN_DEADLINE - $(date +%s) ))
if (( remaining <= 0 )); then
  echo "::error::No time is left for this step before teardown."
  exit 1
fi
# The deadline signal reaches the whole process group, so the middle shell records it as a stop.
exec timeout --signal=INT --kill-after=120 "$remaining" bash --noprofile --norc -c '
  trap stopped=1 INT TERM
  bash --noprofile --norc -eo pipefail "$1" && status=0 || status=$?
  if [[ -z "${stopped:-}" ]] && (( status == 0 && $(date +%s) < E2E_PRE_TEARDOWN_DEADLINE )); then rm -f "$2"; fi
  exit "$status"' bash "$1" "$marker"
