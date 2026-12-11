#!/bin/bash
set -o pipefail

: "${DB_SOURCE_SECRET:?DB_SOURCE_SECRET is required}"
: "${DB_NAMESPACE:?DB_NAMESPACE is required}"
: "${TARGET_NAMESPACE:?TARGET_NAMESPACE is required}"
: "${INFRA_NAMESPACE:?INFRA_NAMESPACE is required}"
: "${DB_WAIT_TIMEOUT:?DB_WAIT_TIMEOUT is required}"

umask 077
workdir="$(mktemp -d)"
cleanup() { rm -rf "$workdir"; }
trap cleanup EXIT

# One bounded wall-clock budget covers both waits: the source secret's
# appearance and the poll for the product's startup migration to publish the
# infrastructure-namespace copy.
deadline=$(( $(date +%s) + DB_WAIT_TIMEOUT ))

while true; do
  marker="$(oc get secret "$DB_SOURCE_SECRET" -n "$DB_NAMESPACE" \
    -ojsonpath='{.metadata.name}' --ignore-not-found --request-timeout=10s 2>"$workdir/readiness.err")" || {
    echo "Error: unexpected failure checking secret ${DB_SOURCE_SECRET} in namespace ${DB_NAMESPACE}" >&2
    exit 1
  }
  [ -n "$marker" ] && break
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "Error: timed out after ${DB_WAIT_TIMEOUT}s waiting for secret ${DB_SOURCE_SECRET} in namespace ${DB_NAMESPACE}" >&2
    exit 1
  fi
  sleep 2
done

read_uri() {
  oc get secret "$DB_SOURCE_SECRET" -n "$DB_NAMESPACE" \
    -ojsonpath="{.data.$1}" --request-timeout=10s 2>"$workdir/read.err"
}

# fqdn-uri is the absolute form, resolvable from any namespace; the plain uri
# is the short-name form, which only resolves inside the DB namespace. A
# missing fqdn-uri key falls back to uri with a logged warning.
uri_key="fqdn-uri"
uri="$(read_uri "$uri_key" || true)"
if [ -z "$uri" ]; then
  echo "Warning: secret ${DB_SOURCE_SECRET} in namespace ${DB_NAMESPACE} carries no fqdn-uri key — falling back to uri, the short-name form, which cross-namespace consumers may not resolve" >&2
  uri_key="uri"
  uri="$(read_uri "$uri_key")" || {
    echo "Error: failed to read the uri key from secret ${DB_SOURCE_SECRET} in namespace ${DB_NAMESPACE} — the error body was suppressed deliberately to avoid forwarding credential-bearing output" >&2
    exit 1
  }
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

if ! oc create secret generic maas-db-config -n "$TARGET_NAMESPACE" \
      --from-file=DB_CONNECTION_URL="$workdir/DB_CONNECTION_URL" \
      --dry-run=client -oyaml 2>"$workdir/create.err" \
   | oc apply -f- >/dev/null 2>"$workdir/apply.err"; then
  echo "Error: failed to apply the maas-db-config secret in namespace ${TARGET_NAMESPACE} (client dry-run create plus apply) — the error body was suppressed deliberately to avoid forwarding credential-bearing output" >&2
  exit 1
fi
echo "maas-db-config secret applied in namespace ${TARGET_NAMESPACE}"

# The maas-controller's startup migration copies this secret into the
# infrastructure namespace (FQDN-converted) on every maas-controller startup;
# the chart never writes into that product-created namespace, so poll bounded
# for the migration to publish the copy.
echo "waiting up to ${DB_WAIT_TIMEOUT}s for the maas-controller startup migration to publish maas-db-config in namespace ${INFRA_NAMESPACE}"
while true; do
  marker="$(oc get secret maas-db-config -n "$INFRA_NAMESPACE" \
    -ojsonpath='{.metadata.name}' --ignore-not-found --request-timeout=10s 2>"$workdir/poll.err")" || {
    echo "Error: unexpected failure checking secret maas-db-config in namespace ${INFRA_NAMESPACE}" >&2
    exit 1
  }
  if [ -n "$marker" ]; then
    echo "maas-db-config secret present in namespace ${INFRA_NAMESPACE} — the MaaS database wiring is complete"
    exit 0
  fi
  if [ "$(date +%s)" -ge "$deadline" ]; then
    echo "Error: timed out after ${DB_WAIT_TIMEOUT}s waiting for the maas-controller startup migration to publish maas-db-config in namespace ${INFRA_NAMESPACE}" >&2
    echo "The source secret was applied in ${TARGET_NAMESPACE}; the migration copy is created by the maas-controller at startup. Verify the DataScienceCluster's aigateway component reaches Ready, then complete the wiring manually per the RHOAI documentation section 1.5 (oc create secret in ${INFRA_NAMESPACE}, then oc rollout restart deployment/maas-api) or restart the maas-controller; re-running helm upgrade does not recover" >&2
    exit 1
  fi
  sleep 2
done
