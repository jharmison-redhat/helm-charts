#!/bin/bash
# Applies this chart's resource posture to the authorino-operator-created
# authorino Deployment — the resources object and the GOMEMLIMIT env entry
# of its `authorino` container — as a Helm post-install/post-upgrade hook.
# The Deployment is owned by the authorino-operator, so this release never
# owns the object and the hook takes over ONLY the fields it manages:
# spec.template.spec.containers[name=authorino].resources and the env entry
# named GOMEMLIMIT within that container.
#
# Record-and-restore contract: each managed field that differs from the
# desired value has its pre-change value recorded in the proof annotation
# (the record merges priors across runs and never overwrites an
# already-recorded prior — the earliest observed state wins, so re-patching
# after operator drift never loses the original prior), and our value is
# then set by value. Fields this hook does not manage (the container image,
# args, probes, every foreign env entry, every other container) are
# preserved in place, so the operator's Deployment shape coexists with this
# chart. The remove hook restores the recorded priors on uninstall; the
# Deployment itself is never created or deleted by this chart.
#
# The containers list carries no merge key under the plain JSON merge patch
# the shared conditional-write engine uses, so it is always modified as a
# whole-array read-modify-write carrying the live metadata.resourceVersion
# (a stale version is rejected with HTTP 409 and retried), rebuilding the
# array from the live object with only the managed fields changed.
set -euo pipefail

source "${BASH_SOURCE[0]%/*}/hook-preamble.sh"
source "${BASH_SOURCE[0]%/*}/wait-for.sh"

DEPLOYMENT="deployment.apps/authorino"
NAMESPACE="{{ .Values.operatorNamespace }}"
CONTAINER="authorino"
CONFIG_FILE="${CONFIG_FILE:-/app/authorino.json}"
PROOF_ANNOTATION="kuadrant/authorino-patch"

require_oc "cannot configure the authorino Deployment"

: "${PROOF_ANNOTATION:?PROOF_ANNOTATION must be set}"
export PROOF_ANNOTATION CONTAINER CONFIG_FILE
if [ ! -f "$CONFIG_FILE" ]; then
  echo "ERROR: the desired authorino container configuration is missing at ${CONFIG_FILE}; the hook ConfigMap delivery is broken" >&2
  exit 1
fi

# Bounded wait; the Job sources these from the chart's authorinoPatch values
# and the environment overrides exist for the smoke tests to keep them fast.
wait_timeout=${DEPLOYMENT_WAIT_TIMEOUT_SECONDS:-120}
poll_interval=${DEPLOYMENT_POLL_INTERVAL_SECONDS:-5}

# Retryable-absence check for wait_for: the authorino-operator must have
# created the Deployment from this release's Authorino custom resource, and
# it must carry the managed container.
deployment_present() {
  local containers
  if ! containers="$(oc get -n "$NAMESPACE" "$DEPLOYMENT" \
      -ojsonpath='{.spec.template.spec.containers[*].name}' \
      --request-timeout=10s 2>/dev/null)"; then
    WAIT_DETAIL="the authorino Deployment in ${NAMESPACE}"
    return 3
  fi
  case " ${containers} " in
    *" ${CONTAINER} "*) return 0 ;;
  esac
  WAIT_DETAIL="the ${CONTAINER} container in the authorino Deployment in ${NAMESPACE}"
  return 3
}

deadline=$(( $(date +%s) + wait_timeout ))
if ! wait_for "$deadline" "$poll_interval" \
    "waiting for %s...\n" deployment_present; then
  echo "Timed out after ${wait_timeout}s waiting for ${WAIT_DETAIL:-the authorino Deployment} — check the authorino-operator and the Authorino custom resource in ${NAMESPACE}" >&2
  exit 1
fi

# Computes the set merge patch from the live Deployment JSON in $1: the
# changed managed fields (whole containers array rebuilt from the live
# object) and the merged proof annotation. Emits nothing when every managed
# field already equals the desired value and the record needs no update;
# exits 4 after its own diagnostic on an unpatchable shape (the managed
# container absent) or a proof annotation this chart's hook could not have
# written (present but not a JSON object).
compute_set_patch() {
  jq -c --arg ann "$PROOF_ANNOTATION" --arg container "$CONTAINER" \
    --slurpfile cfg "$CONFIG_FILE" '
    . as $doc
    | ($cfg[0].resources // null) as $wantRes
    | ($cfg[0].env // []) as $wantEnv
    | ([($wantEnv[] | .name)]) as $managedNames
    | (($doc.spec.template.spec.containers // [])
       | map(select(.name == $container))[0]) as $cur
    | if $cur == null then
        ("the " + $container + " container is absent from the authorino "
         + "Deployment — refusing to patch an unknown container shape")
        | halt_error(4)
      else . end
    | (($doc.metadata.annotations[$ann] // "{}")
       | try fromjson catch null) as $proof
    | if ($proof | type) != "object" then
        ("the " + $ann + " annotation on the authorino Deployment is not "
         + "a JSON object — refusing to modify an object whose proof "
         + "state cannot be read")
        | halt_error(4)
      else . end
    | ($cur.resources // null) as $curRes
    | ($curRes != $wantRes) as $resChanged
    | ($cur.env // []) as $curEnv
    | (reduce $managedNames[] as $n ({};
        . + {($n): (($curEnv | map(select(.name == $n))[0]) // null)}))
        as $curEntries
    | (reduce $managedNames[] as $n ({};
        . + {($n): ($wantEnv | map(select(.name == $n))[0] // null)}))
        as $wantEntries
    | ([ $managedNames[]
         | select($curEntries[.] != $wantEntries[.]) ] | length > 0)
        as $envChanged
    | (reduce ($managedNames[]) as $n ({};
        . + (if ($curEntries[$n] != $wantEntries[$n])
                and (($proof.env // {} | has($n)) | not)
             then {($n): $curEntries[$n]} else {} end))) as $envPriors
    | ($proof
       + (if $resChanged and ($proof | has("resources") | not)
          then {resources: $curRes} else {} end)
       + (if $envChanged then {env: (($proof.env // {}) + $envPriors)}
          else {} end)) as $newProof
    | ([$curEnv[] | select((.name as $n
                            | $managedNames | index($n)) | not)]
       + $wantEnv) as $newEnv
    | ($doc.spec.template.spec.containers
       | map(if .name == $container
             then (. + (if $resChanged then {resources: $wantRes}
                        else {} end)
                  + (if $envChanged then {env: $newEnv} else {} end))
             else . end)) as $newContainers
    | if ($resChanged or $envChanged) or ($newProof != $proof) then
        {metadata:
           {resourceVersion: $doc.metadata.resourceVersion,
            annotations: {($ann): ($newProof | tojson)}},
         spec: {template: {spec: {containers: $newContainers}}}}
        | with_entries(select(.value != {}))
      else empty end' "$1"
}

write_rc=0
conditional_write "$DEPLOYMENT" compute_set_patch \
  "authorino container resources" "authorino Deployment" \
  "$NAMESPACE" || write_rc=$?
case $write_rc in
  0)
    echo "Configured this chart's managed authorino container fields; pre-existing values of the changed fields are recorded in the ${PROOF_ANNOTATION} annotation"
    ;;
  3)
    echo "The authorino Deployment already carries this chart's resource posture; no changes needed"
    ;;
  2)
    echo "ERROR: the authorino Deployment disappeared mid-run; re-running this hook re-waits and re-applies" >&2
    exit 1
    ;;
  *)
    exit 1
    ;;
esac
