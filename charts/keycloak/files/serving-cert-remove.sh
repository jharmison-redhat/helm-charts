#!/bin/bash
# Removes the serving-certificate annotation this chart's serving-cert hook
# set on the operator-created Service <cr-name>-service (v1, namespace
# "keycloak") as a Helm pre-delete hook, so the platform's service-ca
# controller stops managing the serving-certificate Secret the Keycloak CR
# referenced. The Service itself is operator-owned and never touched, and
# only the annotation this release set is removed — objects are never
# modified without proof:
#
# - a Service without the proof annotation was never configured by this
#   chart (or was already walked back) — it is left exactly as it is
# - a proof annotation this chart's hook could not have written (present
#   but not a JSON object) stops the hook loudly — an unreadable proof
#   state never authorizes writes
# - otherwise the serving-certificate annotation is removed when it still
#   carries this chart's value, and the proof annotation is cleared. A
#   serving-certificate annotation holding a foreign value (changed by
#   hand after the set hook ran) is left untouched; only the stale proof
#   is cleared.
#
# If the Service is already absent, there is nothing to remove and the
# hook succeeds.
set -euo pipefail

source "${BASH_SOURCE[0]%/*}/hook-preamble.sh"

: "${SERVICE_NAME:?SERVICE_NAME must be set}"
: "${SERVING_CERT_SECRET_NAME:?SERVING_CERT_SECRET_NAME must be set}"
SERVING_CERT_ANNOTATION="service.beta.openshift.io/serving-cert-secret-name"
PROOF_ANNOTATION="keycloak/proof"
export SERVING_CERT_ANNOTATION PROOF_ANNOTATION SERVING_CERT_SECRET_NAME

require_oc "cannot remove the Keycloak service serving-certificate annotation"
select_json_tool "cannot manipulate the Service annotations"

workdir=$(mktemp -d) || exit 1
trap 'rm -rf "$workdir"' EXIT
SERVICE_FILE="$workdir/service.json"
GET_ERR="$workdir/get.err"

if ! oc get -n keycloak "service/$SERVICE_NAME" -o json \
    --request-timeout="$REQUEST_TIMEOUT" >"$SERVICE_FILE" 2>"$GET_ERR"; then
  if grep -q '(NotFound)' "$GET_ERR"; then
    echo "Service/$SERVICE_NAME is absent; no serving-certificate annotation to remove"
    exit 0
  fi
  cat "$GET_ERR" >&2
  exit 1
fi

# Prints the value of annotation $2 from the Service JSON in $1, or an
# empty string when it is absent.
annotation_value() {
  case "$JSON_TOOL" in
    jq)
      jq -r --arg ann "$2" '.metadata.annotations[$ann] // ""' "$1"
      ;;
    python3)
      python3 - "$1" "$2" <<'PYEOF'
import json, sys

with open(sys.argv[1]) as f:
    doc = json.load(f)
print((doc.get("metadata", {}).get("annotations") or {}).get(sys.argv[2]) or "")
PYEOF
      ;;
  esac
}

# Fails closed when the proof annotation is present but not the JSON object
# the set hook writes (fail-closed: an unreadable proof state never
# authorizes writes).
require_readable_proof() {
  if [ -n "$1" ]; then
    case "$JSON_TOOL" in
      jq)
        printf '%s' "$1" | jq -e 'type == "object"' >/dev/null 2>&1 || {
          echo "ERROR: the ${PROOF_ANNOTATION} annotation on Service/$SERVICE_NAME is not a JSON object — refusing to modify a Service whose proof state cannot be read" >&2
          exit 1
        }
        ;;
      python3)
        python3 -c 'import json, sys

try:
    proof = json.load(sys.stdin)
except ValueError:
    proof = None
if not isinstance(proof, dict):
    sys.stderr.write(
        "the " + sys.argv[1] + " annotation on Service/" + sys.argv[2]
        + " is not a JSON object — refusing to modify a Service whose proof "
        + "state cannot be read\n")
    sys.exit(1)' "$PROOF_ANNOTATION" "$SERVICE_NAME" <<<"$1"
        ;;
    esac
  fi
}

PROOF=$(annotation_value "$SERVICE_FILE" "$PROOF_ANNOTATION")
if [ -z "$PROOF" ]; then
  echo "Service/$SERVICE_NAME carries no ${PROOF_ANNOTATION} annotation — its serving-certificate annotation was never set by this chart; leaving it untouched"
  exit 0
fi
require_readable_proof "$PROOF"
# The pre-write state of the managed annotation drives the success message:
# the walk-back removes it only when it still carries this chart's value
CERT_VALUE=$(annotation_value "$SERVICE_FILE" "$SERVING_CERT_ANNOTATION")

# Computes the walk-back merge patch from the live Service JSON in $1 per
# the conditional_write compute-function contract: the serving-certificate
# annotation set to null (removed) when it still carries this chart's
# value, only the proof annotation cleared otherwise, and nothing to
# change when the proof is already gone.
compute_restore_patch() {
  case "$JSON_TOOL" in
    jq)
      jq -c --arg cert_ann "$SERVING_CERT_ANNOTATION" \
            --arg proof_ann "$PROOF_ANNOTATION" \
            --arg secret "$SERVING_CERT_SECRET_NAME" '
        . as $doc
        | (($doc.metadata.annotations // {})) as $annotations
        | ($annotations[$cert_ann] // "") as $current
        | if ($annotations[$proof_ann] // "") == "" then empty
          elif $current == $secret then
            {metadata: {resourceVersion: $doc.metadata.resourceVersion,
                        annotations: {($cert_ann): null,
                                      ($proof_ann): null}}}
          else
            {metadata: {resourceVersion: $doc.metadata.resourceVersion,
                        annotations: {($proof_ann): null}}}
          end' "$1"
      ;;
    python3)
      python3 - "$1" <<'PYEOF'
import json, os, sys

with open(sys.argv[1]) as f:
    doc = json.load(f)
annotations = doc.get("metadata", {}).get("annotations") or {}
proof_key = os.environ["PROOF_ANNOTATION"]
if not (annotations.get(proof_key) or ""):
    raise SystemExit(0)
patch = {"metadata": {
    "resourceVersion": doc["metadata"]["resourceVersion"],
    "annotations": {proof_key: None},
}}
cert_key = os.environ["SERVING_CERT_ANNOTATION"]
if (annotations.get(cert_key) or "") == os.environ["SERVING_CERT_SECRET_NAME"]:
    patch["metadata"]["annotations"][cert_key] = None
print(json.dumps(patch))
PYEOF
      ;;
  esac
}

write_rc=0
conditional_write "service/$SERVICE_NAME" compute_restore_patch \
  "serving-certificate annotation walk-back" "Service" "keycloak" \
  || write_rc=$?
case $write_rc in
  0)
    if [ "$CERT_VALUE" = "$SERVING_CERT_SECRET_NAME" ]; then
      echo "Removed the serving-certificate annotation this chart set on Service/$SERVICE_NAME and cleared the ${PROOF_ANNOTATION} annotation"
    elif [ -z "$CERT_VALUE" ]; then
      echo "Cleared the stale ${PROOF_ANNOTATION} annotation on Service/$SERVICE_NAME — its serving-certificate annotation was already absent"
    else
      echo "Cleared the stale ${PROOF_ANNOTATION} annotation on Service/$SERVICE_NAME — the serving-certificate annotation carries a foreign value [$CERT_VALUE] and was left untouched"
    fi
    ;;
  3)
    echo "The ${PROOF_ANNOTATION} annotation on Service/$SERVICE_NAME was already cleared; nothing to remove"
    ;;
  2)
    echo "Service/$SERVICE_NAME disappeared mid-run; nothing to walk back"
    ;;
  *)
    exit 1
    ;;
esac
