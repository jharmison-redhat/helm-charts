#!/bin/bash
# Upserts this chart's OpenID identity provider entry into the platform-owned
# OAuth cluster object (config.openshift.io/v1, name "cluster"). The object
# itself is never owned or deleted by this release. spec.identityProviders is
# an atomic list, so the only correct upsert is a read-modify-write carrying
# the live metadata.resourceVersion: a stale version is rejected with HTTP 409
# and retried. Other identity providers are preserved untouched.
set -euo pipefail

source "${BASH_SOURCE[0]%/*}/hook-preamble.sh"

OAUTH="oauths.config.openshift.io/cluster"

: "${IDP_NAME:?IDP_NAME must be set}"
ENTRY_FILE="${ENTRY_FILE:-/mnt/idp-entry.json}"

require_oc "cannot configure the OAuth identity provider"

# Reads the live OAuth object JSON from $1 and prints the merge patch carrying
# the current resourceVersion and the upserted list. The named entry is looked
# up by name: an exactly equal entry prints nothing (no-op), a different entry
# is replaced in place preserving its position, and an absent entry is
# appended.
compute_patch() {
  jq -c --arg name "$IDP_NAME" --slurpfile entry "$ENTRY_FILE" '
    . as $doc
    | ($entry[0]) as $entry
    | ($doc.spec.identityProviders // []) as $have
    | ($have | to_entries | map(select(.value.name == $name)) | .[0].key) as $idx
    | if $idx != null and $have[$idx] == $entry then empty
      else
        (if $idx == null
         then $have + [$entry]
         else $have[:$idx] + [$entry]
              + ($have[($idx + 1):] | map(select(.name != $name)))
         end) as $want
        | {metadata: {resourceVersion: $doc.metadata.resourceVersion},
           spec: {identityProviders: $want}}
      end' "$1"
}

write_rc=0
conditional_write "$OAUTH" compute_patch "identity provider" "OAuth object" || write_rc=$?
case $write_rc in
  0)
    echo "OAuth identity provider '$IDP_NAME' upserted"
    ;;
  3)
    echo "OAuth identity provider '$IDP_NAME' is already up to date; no changes needed"
    ;;
  2)
    echo "ERROR: prerequisite missing: the platform OAuth object ($OAUTH) does not exist on this cluster; install OpenShift's default authentication before applying this chart" >&2
    exit 1
    ;;
  *)
    exit 1
    ;;
esac
