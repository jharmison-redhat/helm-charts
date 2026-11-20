#!/bin/bash
# Sets the service.beta.openshift.io/serving-cert-secret-name annotation on
# the operator-created Service <cr-name>-service (v1, namespace "keycloak")
# as a Helm post-install/post-upgrade hook, so the platform's service-ca
# controller provisions the serving-certificate Secret the Keycloak CR
# mounts as spec.http.tlsSecret. The Red Hat Build of Keycloak operator
# creates the Service itself — the chart never renders it as a release
# manifest — so the Job waits bounded for it to appear, then merge-patches
# ONLY the serving-certificate annotation through a read-modify-write
# carrying the live metadata.resourceVersion (a stale version is rejected
# with HTTP 409 and retried):
#
# - annotation absent -> set to this chart's secret name and record the
#   proof annotation marking the set
# - annotation carries a foreign value (a secret name this release did not
#   choose) -> stop loudly instead of overwriting it
# - annotation already carries this chart's value -> nothing to do
#
# The Service spec is never touched, and the Service itself is never
# created or deleted.
set -euo pipefail

source "${BASH_SOURCE[0]%/*}/hook-preamble.sh"

: "${SERVICE_NAME:?SERVICE_NAME must be set}"
: "${SERVING_CERT_SECRET_NAME:?SERVING_CERT_SECRET_NAME must be set}"
SERVING_CERT_ANNOTATION="service.beta.openshift.io/serving-cert-secret-name"
PROOF_ANNOTATION="keycloak/proof"
PROOF_PAYLOAD='{"servingCertSecretName":"'"${SERVING_CERT_SECRET_NAME}"'"}'
export SERVING_CERT_ANNOTATION PROOF_ANNOTATION PROOF_PAYLOAD \
  SERVING_CERT_SECRET_NAME

require_oc "cannot configure the Keycloak service serving certificate"
select_json_tool "cannot manipulate the Service annotations"

workdir=$(mktemp -d) || exit 1
trap 'rm -rf "$workdir"' EXIT

WAIT_TIMEOUT="${WAIT_TIMEOUT:-120}"
POLL_INTERVAL="${POLL_INTERVAL:-5}"
# One deadline shared by the wait phase and the write: the Job's
# activeDeadlineSeconds covers WAIT_TIMEOUT plus headroom, so sequential
# phases draw from one budget rather than each starting a full
# WAIT_TIMEOUT of its own.
DEADLINE=$(( $(date +%s) + WAIT_TIMEOUT ))

# Waits until the operator-created Service exists, against the script-wide
# deadline computed above. Only absence is retried; every other read
# failure exits immediately.
wait_for_service() {
  while :; do
    if oc get -n keycloak "service/$SERVICE_NAME" -o json \
        --request-timeout="$REQUEST_TIMEOUT" 2>"$workdir/oc.err"; then
      return 0
    fi
    if ! grep -q '(NotFound)' "$workdir/oc.err"; then
      cat "$workdir/oc.err" >&2
      exit 1
    fi
    if [ "$(date +%s)" -ge "$DEADLINE" ]; then
      echo "ERROR: timed out after ${WAIT_TIMEOUT}s waiting for the operator-created Service/$SERVICE_NAME in the keycloak namespace; the Red Hat Build of Keycloak operator must create it first (check the operator state, then re-run this hook)" >&2
      exit 1
    fi
    echo "Service/$SERVICE_NAME not created yet; retrying" >&2
    sleep "$POLL_INTERVAL"
  done
}

# Computes the merge patch from the live Service JSON in $1 per the
# conditional_write compute-function contract: nothing to change when the
# annotation already carries this chart's secret name, a fatal condition
# (reported here) when it carries a foreign value, and the patch setting
# the annotation plus the proof annotation once the field is verified
# absent.
compute_set_patch() {
  case "$JSON_TOOL" in
    jq)
      jq -c --arg cert_ann "$SERVING_CERT_ANNOTATION" \
            --arg proof_ann "$PROOF_ANNOTATION" \
            --arg secret "$SERVING_CERT_SECRET_NAME" \
            --argjson proof "$PROOF_PAYLOAD" '
        . as $doc
        | (($doc.metadata.annotations // {})) as $annotations
        | ($annotations[$cert_ann] // "") as $current
        | if $current == $secret then empty
          elif $current != "" then
            ("the " + $cert_ann + " annotation on Service/"
             + $ENV.SERVICE_NAME + " is set to a foreign value [" + $current
             + "] that this release did not set; refusing to overwrite it"
             + " — remove the annotation manually (or set it to this release"
             + " secret name " + $secret + ") and re-run")
            | halt_error(4)
          else
            {metadata: {resourceVersion: $doc.metadata.resourceVersion,
                        annotations:
                          {($cert_ann): $secret,
                           ($proof_ann): ($proof | tojson)}}}
          end' "$1"
      ;;
    python3)
      python3 - "$1" <<'PYEOF'
import json, os, sys

with open(sys.argv[1]) as f:
    doc = json.load(f)
annotations = doc.get("metadata", {}).get("annotations") or {}
current = annotations.get(os.environ["SERVING_CERT_ANNOTATION"]) or ""
secret = os.environ["SERVING_CERT_SECRET_NAME"]
if current == secret:
    raise SystemExit(0)
if current:
    sys.stderr.write(
        "the " + os.environ["SERVING_CERT_ANNOTATION"]
        + " annotation on Service/" + os.environ["SERVICE_NAME"]
        + " is set to a foreign value '" + current
        + "' that this release did not set; refusing to overwrite it"
        + " — remove the annotation manually (or set it to this release's"
        + " secret name " + secret + ") and re-run\n")
    sys.exit(4)
print(json.dumps({
    "metadata": {
        "resourceVersion": doc["metadata"]["resourceVersion"],
        "annotations": {
            os.environ["SERVING_CERT_ANNOTATION"]: secret,
            os.environ["PROOF_ANNOTATION"]: os.environ["PROOF_PAYLOAD"],
        },
    },
}))
PYEOF
      ;;
  esac
}

wait_for_service

write_rc=0
conditional_write "service/$SERVICE_NAME" compute_set_patch \
  "serving-certificate annotation" "Service" "keycloak" || write_rc=$?
case $write_rc in
  0)
    echo "Service/$SERVICE_NAME now carries the serving-certificate annotation (secret ${SERVING_CERT_SECRET_NAME}); recorded in the ${PROOF_ANNOTATION} annotation"
    ;;
  3)
    echo "Service/$SERVICE_NAME already carries this chart's serving-certificate annotation; no changes needed"
    ;;
  2)
    echo "ERROR: Service/$SERVICE_NAME disappeared mid-run; re-run this hook" >&2
    exit 1
    ;;
  *)
    exit 1
    ;;
esac
