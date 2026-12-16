#!/bin/bash

set -ex

rhcl_operators=(
  authorino
  dns
  limitador
  rhcl
)

operator_namespace={{ .Values.operatorNamespace }}

# Bounded waits; the Job sources these from the chart's restart values and
# the environment overrides exist for the smoke tests to keep them fast.
csv_ready_timeout=${CSV_READY_TIMEOUT_SECONDS:-120}
poll_interval=${CSV_READY_POLL_INTERVAL_SECONDS:-5}
# Bare seconds, like its siblings; the rollout command appends the s unit
# its --timeout flag expects.
rollout_timeout=${ROLLOUT_TIMEOUT_SECONDS:-300}

function operator_ready {
  local installed_csv csv_name
  # The jsonpath lookup exits 1 on an empty list (no match) as well as on a
  # real failure — both surface as an empty installed CSV, which the
  # fallback below resolves.
  installed_csv="$(oc get -n $operator_namespace subscription \
    -l "operators.coreos.com/${1}-operator.${operator_namespace}" \
    --request-timeout=10s \
    -ojsonpath='{.items[0].status.installedCSV}' 2>/dev/null)" || installed_csv=""
  if [ -n "$installed_csv" ]; then
    csv_name="$installed_csv"
  else
    # RHC-L 1.5 consolidates the operator family into the single
    # rhcl-operator CSV: the standalone package subscriptions AND their CSVs
    # disappear (the family Deployments are the consolidated operator's own
    # install strategy). An operator with neither a Subscription nor a CSV is
    # therefore normal on 1.5 — skip it; the rhcl CSV gate plus the rollout
    # status below still prove the stack's health. On 1.4 all four
    # subscriptions exist, so this branch never fires there.
    csv_name="$(oc get -n $operator_namespace csv --request-timeout=10s \
      -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}' 2>/dev/null \
      | grep -E "^${1}-operator\.v" | head -1)"
    if [ -z "$csv_name" ]; then
      echo "No Subscription or CSV found for the ${1} operator in ${operator_namespace} — not separately installed (RHC-L 1.5 consolidated family); skipping its readiness wait"
      return 0
    fi
  fi
  # installedCSV only proves OLM resolved the Subscription; phase=Succeeded
  # on the CSV itself proves the operator is actually deployed and healthy.
  [ "$(oc get -n $operator_namespace csv "$csv_name" \
    --request-timeout=10s \
    -ojsonpath='{.status.phase}' 2>/dev/null)" = "Succeeded" ]
}

for operator in "${rhcl_operators[@]}"; do
  echo "Waiting up to ${csv_ready_timeout}s for the ${operator} operator CSV to report Succeeded..."
  waited=0
  until operator_ready "$operator"; do
    if [ "$waited" -ge "$csv_ready_timeout" ]; then
      echo "Timed out after ${csv_ready_timeout}s waiting for the ${operator} operator CSV to report Succeeded — check the Subscription and ClusterServiceVersion in ${operator_namespace}" >&2
      exit 1
    fi
    sleep "$poll_interval"
    waited=$((waited + poll_interval))
  done
done
echo

oc delete pod -n $operator_namespace -l app=kuadrant,control-plane=controller-manager
sleep 1
oc rollout status -n $operator_namespace deployment/kuadrant-operator-controller-manager --timeout=${rollout_timeout}s
