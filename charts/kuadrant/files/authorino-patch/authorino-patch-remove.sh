#!/bin/bash
# Walks back this chart's authorino Deployment footprint as a Helm
# pre-delete hook: restores the recorded pre-chart values of the fields the
# set hook changed — the `authorino` container's resources object and its
# managed env entries — and clears the proof annotation. The Deployment
# itself is never deleted (the authorino-operator owns it and GCs it when
# the Authorino custom resource goes). Objects are never modified without
# proof:
#
# - A Deployment without the proof annotation was never configured by this
#   chart — it is left exactly as it is.
# - A recorded prior replaces our env entry in place (or is appended when
#   the entry was removed by hand in the meantime); a recorded null removes
#   our entry; an unrecorded entry (it already equaled this chart's values
#   when first seen) leaves the env list untouched. A recorded null for
#   resources restores its absence (the key is removed); a recorded object
#   restores it wholesale; an unrecorded resources key — the set hook never
#   changed the resources object — leaves it exactly as it is.
# - The proof annotation is cleared once its state has been restored.
set -euo pipefail

source "${BASH_SOURCE[0]%/*}/hook-preamble.sh"

DEPLOYMENT="deployment.apps/authorino"
NAMESPACE="{{ .Values.operatorNamespace }}"
CONTAINER="authorino"
PROOF_ANNOTATION="kuadrant/authorino-patch"

require_oc "cannot walk back the authorino Deployment integration"

: "${PROOF_ANNOTATION:?PROOF_ANNOTATION must be set}"
export PROOF_ANNOTATION CONTAINER

workdir=$(mktemp -d) || exit 1
trap 'rm -rf "$workdir"' EXIT
DEPLOY_FILE="$workdir/deployment.json"
GET_ERR="$workdir/get.err"

present=1
if ! oc get -n "$NAMESPACE" "$DEPLOYMENT" -o json \
      --request-timeout="$REQUEST_TIMEOUT" \
      >"$DEPLOY_FILE" 2>"$GET_ERR"; then
  present=0
  if ! grep -q '(NotFound)' "$GET_ERR"; then
    cat "$GET_ERR" >&2
    exit 1
  fi
fi
if [ "$present" -eq 0 ]; then
  echo "The authorino Deployment in ${NAMESPACE} is absent; nothing to remove"
  exit 0
fi

ANNOTATION=$(jq -r --arg ann "$PROOF_ANNOTATION" \
  '.metadata.annotations[$ann] // ""' "$DEPLOY_FILE")
if [ -z "$ANNOTATION" ]; then
  echo "The authorino Deployment carries no ${PROOF_ANNOTATION} annotation — it was never configured by this chart; leaving it in place"
  exit 0
fi

# Computes the restore merge patch from the live Deployment JSON in $1: the
# recorded priors for the managed fields (a recorded null deletes the key or
# removes the env entry, restoring its absence), and the cleared proof
# annotation. Emits the annotation clear alone when nothing of this chart's
# remains to restore; exits 4 after its own diagnostic on a proof annotation
# this chart's hook could not have written (present but not a JSON object).
compute_restore_patch() {
  jq -c --arg ann "$PROOF_ANNOTATION" --arg container "$CONTAINER" '
    . as $doc
    | (($doc.metadata.annotations[$ann] // "{}")
       | try fromjson catch null) as $proof
    | if ($proof | type) != "object" then
        ("the " + $ann + " annotation on the authorino Deployment is not "
         + "a JSON object — refusing to modify an object whose proof "
         + "state cannot be read")
        | halt_error(4)
      else . end
    | (($doc.spec.template.spec.containers // [])
       | map(select(.name == $container))[0]) as $cur
    | ($proof | has("resources")) as $resRecorded
    | ($proof.resources) as $resPrior
    | ($cur.resources // null) as $curRes
    | ($proof.env // {}) as $envProof
    | ([$envProof | keys[]]) as $managedNames
    | ($cur.env // []) as $curEnv
    | (reduce $managedNames[] as $n ({};
        . + {($n): (($curEnv | map(select(.name == $n))[0]) // null)}))
        as $curEntries
    | (if $cur == null then []
       else [$managedNames[] | select($curEntries[.] != $envProof[.])]
       end) as $fixNames
    | (if $cur != null and $resRecorded and ($resPrior != $curRes)
       then {resources: $resPrior} else {} end) as $resFix
    | (if ($fixNames | length) > 0 then
         {env: (($curEnv
                 | map(.name as $n
                       | select(($fixNames | index($n)) | not)))
                + ([$fixNames[] | $envProof[.] | select(. != null)]))}
       else {} end) as $envFix
    | if $cur == null or ($resFix == {} and $envFix == {}) then
        {metadata:
           {resourceVersion: $doc.metadata.resourceVersion,
            annotations: {($ann): null}}}
      else
        {metadata:
           {resourceVersion: $doc.metadata.resourceVersion,
            annotations: {($ann): null}},
         spec: {template: {spec: {containers:
           ($doc.spec.template.spec.containers
            | map(if .name == $container
                  then (. + $resFix + $envFix) else . end))}}}}
      end' "$1"
}

write_rc=0
conditional_write "$DEPLOYMENT" compute_restore_patch \
  "authorino container recorded priors" "authorino Deployment" \
  "$NAMESPACE" || write_rc=$?
case $write_rc in
  0)
    echo "Restored the recorded pre-chart values of this chart's managed authorino container fields and cleared the ${PROOF_ANNOTATION} annotation"
    ;;
  3)
    echo "Nothing of this chart's remains on the authorino Deployment beyond the proof annotation; cleared it"
    ;;
  2)
    echo "The authorino Deployment disappeared mid-run; nothing to restore"
    ;;
  *)
    exit 1
    ;;
esac
