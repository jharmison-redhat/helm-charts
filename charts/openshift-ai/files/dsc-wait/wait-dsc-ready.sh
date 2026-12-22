#!/bin/bash
# Waits for the DataScienceCluster this chart renders to report Ready, as a
# Helm post-install/post-upgrade hook: the release applies the object before
# hooks run, so the wait window starts at its creation. A pure wait — on
# timeout it dumps the last-observed object and exits nonzero, failing the
# release; the failed Job persists for `oc logs`, and a re-run recreates the
# hook and waits again.
set -euo pipefail

source "${BASH_SOURCE[0]%/*}/hook-preamble.sh"
source "${BASH_SOURCE[0]%/*}/wait-for.sh"

DSC_OC_RESOURCE="${DSC_OC_RESOURCE:?DSC_OC_RESOURCE must be set — the hook Job template derives it from the chart DataScienceCluster identity}"
WAIT_TIMEOUT="${WAIT_TIMEOUT:-300}"
POLL_INTERVAL="${POLL_INTERVAL:-5}"

require_oc "cannot wait for the DataScienceCluster to report Ready"

workdir=$(mktemp -d) || exit 1
trap 'rm -rf "$workdir"' EXIT

# wait_for check contract: 0 = Ready, 3 = retryable (absent or not Ready),
# anything else fatal.
check_dsc_ready() {
  if ! oc get "$DSC_OC_RESOURCE" -o json --request-timeout="$REQUEST_TIMEOUT" \
      >"$workdir/dsc.json" 2>"$workdir/err"; then
    grep -q '(NotFound)' "$workdir/err" && return 3
    cat "$workdir/err" >&2
    return 1
  fi
  jq -e '.status.phase == "Ready"' "$workdir/dsc.json" >/dev/null && return 0
  return 3
}

DEADLINE=$(( $(date +%s) + WAIT_TIMEOUT ))

if ! wait_for "$DEADLINE" "$POLL_INTERVAL" 'not Ready yet; retrying\n' \
    check_dsc_ready; then
  echo "ERROR: timed out after ${WAIT_TIMEOUT}s waiting for $DSC_OC_RESOURCE to report Ready; last-observed state:" >&2
  oc get "$DSC_OC_RESOURCE" -o yaml --request-timeout="$REQUEST_TIMEOUT" >&2 || true
  exit 1
fi

echo "$DSC_OC_RESOURCE reported Ready"
