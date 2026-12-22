#!/bin/bash
# Wires the MaaS database into RHOAI as a Helm post-install/post-upgrade
# hook, weighted last: waits bounded for the referenced CNPG Cluster's
# bootstrap secret, waits bounded for the product-created infrastructure
# namespace (MaasTenantConfig.status.infraNamespace), then creates or
# converges the maas-db-config Secret IN that namespace with the content
# shape the product expects — the FQDN connection URI under the
# DB_CONNECTION_URL key — recording the chart-created proof annotation at
# creation.
#
# The chart owns the target secret directly: this is the RHOAI-documented
# manual recovery (documentation section 1.5) automated. The product's
# startup migration (migrateMaaSDBSecretToInfraNamespace) fires only at
# maas-controller startup when the source secret exists and the target is
# absent, and never re-fires — with the chart owning the target the
# migration is a documented no-op, and re-running helm upgrade re-runs this
# hook, converging the target by value: the recovery path for a lost or
# stale target.
#
# A pre-existing target the chart did not create (for example a copy the
# product's startup migration delivered, or one from the RHOAI manual
# procedure) is converged by value but never annotated, so the pre-delete
# hook leaves it in place on uninstall.
#
# The convergence patch passes the login URI as an argv argument via the
# shared conditional-write engine — container-local, non-root, and no more
# visible to an observer than reading the secret itself.
set -euo pipefail

source "${BASH_SOURCE[0]%/*}/hook-preamble.sh"
source "${BASH_SOURCE[0]%/*}/wait-for.sh"

# The hook Job template sets these from the chart's values; there is no
# standalone run mode, so their absence is a delivery bug, not a default to
# paper over.
DB_SOURCE_SECRET="${DB_SOURCE_SECRET:?DB_SOURCE_SECRET must be set — the hook Job template derives it from maasDb.externalCluster}"
DB_NAMESPACE="${DB_NAMESPACE:?DB_NAMESPACE must be set — the hook Job template derives it from maasDb.externalCluster}"
INFRA_NAMESPACE="${INFRA_NAMESPACE:?INFRA_NAMESPACE must be set — the hook Job template derives it from maasDb.infraNamespace}"
TARGET_SECRET="maas-db-config"
WAIT_TIMEOUT="${WAIT_TIMEOUT:-300}"
POLL_INTERVAL="${POLL_INTERVAL:-5}"
export PROOF_ANNOTATION="${PROOF_ANNOTATION:-openshift-ai/chart-created}"

require_oc "cannot wire the MaaS database"

workdir=$(mktemp -d) || exit 1
trap 'rm -rf "$workdir"' EXIT

# One deadline shared by both waits — the source secret's appearance and
# the infrastructure namespace's — so their total stays within the budget
# (the Job's activeDeadlineSeconds is WAIT_TIMEOUT + 30).
DEADLINE=$(( $(date +%s) + WAIT_TIMEOUT ))

# The wait-for check contract: exit 0 when the awaited object exists, exit
# 3 for retryable absence (recorded in $WAIT_DETAIL), and any other read
# failure reported and exited outright — only a missing named object is
# retried; Forbidden, unauthorized, and transport errors fail immediately.
check_db_secret() {
  local marker
  marker=$(oc get secret "$DB_SOURCE_SECRET" -n "$DB_NAMESPACE" \
    -ojsonpath='{.metadata.name}' --ignore-not-found \
    --request-timeout="$REQUEST_TIMEOUT" 2>"$workdir/read.err") || {
    echo "Error: unexpected failure checking secret ${DB_SOURCE_SECRET} in namespace ${DB_NAMESPACE}" >&2
    exit 1
  }
  if [ -n "$marker" ]; then
    return 0
  fi
  WAIT_DETAIL="secret ${DB_SOURCE_SECRET} in namespace ${DB_NAMESPACE}"
  return 3
}

if ! wait_for "$DEADLINE" "$POLL_INTERVAL" \
      'waiting for %s; retrying\n' check_db_secret; then
  echo "Error: timed out after ${WAIT_TIMEOUT}s waiting for secret ${DB_SOURCE_SECRET} in namespace ${DB_NAMESPACE} — the referenced CNPG Cluster is absent or not yet provisioned; verify what maasDb.externalCluster points at" >&2
  exit 1
fi

# Reads one data key of the source secret: empty output for a missing or
# empty key, and a failed read (Forbidden, transport) is fatal with the
# server's error — only the key's absence reaches the fallback.
read_uri() {
  local value
  if ! value="$(oc get secret "$DB_SOURCE_SECRET" -n "$DB_NAMESPACE" \
      -ojsonpath="{.data.$1}" --request-timeout="$REQUEST_TIMEOUT" \
      2>"$workdir/read.err")"; then
    cat "$workdir/read.err" >&2
    exit 1
  fi
  printf '%s' "$value"
}

# fqdn-uri is the absolute form, resolvable from any namespace; the plain
# uri is the short-name form, which only resolves inside the DB namespace.
# A missing fqdn-uri key falls back to uri with a logged warning.
uri_key="fqdn-uri"
uri="$(read_uri "$uri_key")"
if [ -z "$uri" ]; then
  echo "Warning: secret ${DB_SOURCE_SECRET} in namespace ${DB_NAMESPACE} carries no fqdn-uri key — falling back to uri, the short-name form, which cross-namespace consumers may not resolve" >&2
  uri_key="uri"
  uri="$(read_uri "$uri_key")"
fi
printf '%s' "$uri" | base64 -d > "$workdir/DB_CONNECTION_URL" || {
  echo "Error: the ${uri_key} key of secret ${DB_SOURCE_SECRET} is not valid base64" >&2
  exit 1
}
if ! [ -s "$workdir/DB_CONNECTION_URL" ] || \
   ! grep -q '[^[:space:]]' "$workdir/DB_CONNECTION_URL"; then
  echo "Error: the ${uri_key} key of secret ${DB_SOURCE_SECRET} is empty" >&2
  exit 1
fi

check_infra_namespace() {
  local marker
  marker=$(oc get namespace "$INFRA_NAMESPACE" \
    -ojsonpath='{.metadata.name}' --ignore-not-found \
    --request-timeout="$REQUEST_TIMEOUT" 2>"$workdir/read.err") || {
    echo "Error: unexpected failure checking namespace ${INFRA_NAMESPACE}" >&2
    exit 1
  }
  if [ -n "$marker" ]; then
    return 0
  fi
  WAIT_DETAIL="namespace ${INFRA_NAMESPACE}"
  return 3
}

if ! wait_for "$DEADLINE" "$POLL_INTERVAL" \
      'waiting for %s; retrying\n' check_infra_namespace; then
  echo "Error: timed out after ${WAIT_TIMEOUT}s waiting for namespace ${INFRA_NAMESPACE} — the product creates it during the DataScienceCluster reconcile (it exists by DSC Ready); check the DSC state, then re-run helm upgrade, which re-runs this hook" >&2
  exit 1
fi

# The desired target as a create payload, proof annotation included.
jq -n --arg name "$TARGET_SECRET" --arg ns "$INFRA_NAMESPACE" \
      --arg ann "$PROOF_ANNOTATION" \
      --rawfile uri "$workdir/DB_CONNECTION_URL" \
  '{apiVersion: "v1", kind: "Secret",
    metadata: {name: $name, namespace: $ns,
               annotations: {($ann): "true"}},
    type: "Opaque",
    stringData: {DB_CONNECTION_URL: $uri}}' > "$workdir/desired.json"
if ! [ -s "$workdir/desired.json" ]; then
  echo "Error: failed to build the ${TARGET_SECRET} create payload" >&2
  exit 1
fi

# The compute function the shared conditional-write engine calls with the
# fetched live object JSON: prints the resourceVersion-carrying merge patch
# when the managed key differs from the desired URI, and prints nothing when
# the live secret already carries it (by-value idempotence — no patch, no
# rewrite). Only the managed key is compared and patched; unrelated live
# keys, labels, and annotations are preserved by the merge-patch semantics.
compute_target_patch() {
  jq -c --slurpfile desired "$workdir/desired.json" '
    ($desired[0].stringData.DB_CONNECTION_URL) as $uri
    | if ((.data.DB_CONNECTION_URL // "" | @base64d) == $uri)
      then empty
      else {metadata: {resourceVersion: .metadata.resourceVersion},
            stringData: {DB_CONNECTION_URL: $uri}}
      end' "$1"
}

wire_target() {
  write_rc=0
  conditional_write "secret/${TARGET_SECRET}" compute_target_patch \
    "${TARGET_SECRET} DB_CONNECTION_URL patch" "${TARGET_SECRET}" \
    "$INFRA_NAMESPACE" || write_rc=$?
  case $write_rc in
    0)
      echo "Converged secret ${TARGET_SECRET} in namespace ${INFRA_NAMESPACE} to the wired connection URI"
      ;;
    3)
      echo "secret ${TARGET_SECRET} in namespace ${INFRA_NAMESPACE} already carries the wired connection URI; no changes needed"
      ;;
    2)
      # The target is absent: create it under the chart-created proof
      # annotation so the pre-delete hook can mirror release ownership.
      create_rc=0
      create_object "$TARGET_SECRET" -f "$workdir/desired.json" \
        -n "$INFRA_NAMESPACE" || create_rc=$?
      if [ "$create_rc" -eq 0 ]; then
        echo "Created secret ${TARGET_SECRET} in namespace ${INFRA_NAMESPACE} (recorded in the ${PROOF_ANNOTATION} annotation)"
      else
        echo "secret ${TARGET_SECRET} was created concurrently; converging it by value"
        if ! conditional_write "secret/${TARGET_SECRET}" compute_target_patch \
            "${TARGET_SECRET} DB_CONNECTION_URL patch" "${TARGET_SECRET}" \
            "$INFRA_NAMESPACE"; then
          echo "Error: secret ${TARGET_SECRET} was created concurrently and did not converge (absent again); re-run this hook" >&2
          exit 1
        fi
      fi
      ;;
    *)
      echo "Error: failed to write secret ${TARGET_SECRET} in namespace ${INFRA_NAMESPACE} — the conditional-write engine's diagnostic above names the cause" >&2
      exit 1
      ;;
  esac
}

wire_target
echo "the MaaS database wiring is complete — secret ${TARGET_SECRET} in namespace ${INFRA_NAMESPACE} carries the DB_CONNECTION_URL key"
