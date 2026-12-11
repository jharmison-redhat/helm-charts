keycloak-auth
=============

A chart to configure OpenShift authentication against a Keycloak instance deployed by the Red Hat Build of Keycloak
operator. It configures the platform's cluster-scoped OAuth object with an `OpenID` identity provider, manages the
`openid-client-secret` Secret in `openshift-config`, grants cluster-admin to the `cluster-admins` OpenShift Group plus
optional direct users through a ClusterRoleBinding, wires the web console's logout redirect so a console logout ends
the Keycloak SSO session, and can remove the `kubeadmin` Secret when explicitly opted in.

This chart has no user-facing chart dependencies and renders standalone, with its hook-script payloads delivered from
the repository's `common` library chart (no values surface). It is designed to be consumed alongside the `keycloak`
chart (which deploys the Keycloak instance and realm import): an umbrella consumer composes both and provides the OIDC
values once under `global.oidc` — both charts read `global.oidc.{realm,clientId,secret}` through global propagation.
Standalone consumers set `global.oidc.*` directly: `realm` must match a keycloak chart `realms` map key and `clientId`
must match a client name within it, and `keycloak.name` must match the Keycloak CR name.

Install with `-n keycloak` (co-located with the Keycloak stack, matching the `examples/maas-umbrella` composition) or
any other namespace. Placement is chart-determined, not a property of the release namespace: the hook Jobs, their
ServiceAccounts, and their script ConfigMaps run in the `keycloak` namespace — the component home they serve, matching
the keycloak chart's serving-cert pin — and the release namespace is free (no chart object renders into it). The
`keycloak` namespace must pre-exist — no chart in the flow renders Namespace objects, and it comes into existence
through the operator install (the `install-operators` chart ensures it). The hook Jobs run as non-root — the platform's
restricted SCCs assign the `keycloak` namespace's range UID to the UID-less hook
pods, which carry a restricted-compatible securityContext — so hardened namespaces work (the opt-in kubeadmin-removal
hook, which runs in `kube-system`, is the exception described under Kubeadmin removal).

Usage
-----

The chart performs the following:

- Configures the platform's existing cluster OAuth object (`oauths.config.openshift.io/cluster`) with an OpenID identity
  provider pointing at the Keycloak realm's issuer URL, mapping the `email`, `name`, `preferred_username`, and `groups`
  claims — through `post-install,post-upgrade` hook Jobs that upsert only this chart's named entry and preserve all
  other identity providers (see OAuth configuration below)
- Creates the `openid-client-secret` Secret in the `openshift-config` namespace from values (`global.oidc.secret` is
  required — no default is provided)
- Renders a ClusterRoleBinding granting `cluster-admin` to the `clusterAdmins` Group subject (default `cluster-admins`,
  created and maintained by the Keycloak groups-claim sync at login — the chart never renders the Group object) plus
  direct User subjects from `clusterAdmins.users` (see Cluster-admin binding below)
- Removes the `kubeadmin` Secret via a Job that runs as a Helm `post-install,post-upgrade` hook (recreated on re-runs
  via `before-hook-creation`); disabled by default — opt in with `removeKubeAdmin: true` only after exercising a
  replacement administrator login (see `removeKubeAdmin` under Values)
- Optionally renders a `router-ca` trust ConfigMap in `openshift-config` as the identity provider's CA (set `ingressCA`
  to enable it)
- Sets the web console's logout redirect (see Console logout redirect below)

An example `values.yaml` you could use to actuate some of these features would look like this:

```yaml
global:
  wildcardDomain: apps.cluster.example.com
  toolsImage: image-registry.openshift-image-registry.svc:5000/openshift/tools:latest
  oidc:
    realm: sso
    clientId: ocp-idp
    secret: <client-secret>

keycloak:
  name: keycloak

clusterAdmins:
  group: cluster-admins
  users: []

removeKubeAdmin: false
```

Values
------

Real defaults live in `values.yaml` and are overridable by the consumer. Notable keys:

- `global.wildcardDomain` — wildcard domain under which the Keycloak instance is exposed (default:
  `apps.cluster.example.com`)
- `global.toolsImage` — image for the hook Job containers (kubeadmin removal and OAuth identity provider upsert/remove;
  requires the `oc` CLI plus jq or python3) (default: the in-cluster OpenShift tools image)
- `global.oidc.realm` / `global.oidc.clientId` / `global.oidc.secret` — the OIDC issuer realm, client identity, and
  client secret (defaults: `sso`, `ocp-idp`, empty). The realm must match a `realms` map key and the client ID a client
  name in the `keycloak` chart; setting the realm to a name with no matching realm makes the issuer point at a realm
  that was never imported (no fail-fast). The secret is required and must match the corresponding realm client secret in
  the `keycloak` chart. Leaving the secret empty skips rendering the identity-provider hook Jobs, their `oauth-idp`
  ServiceAccount/ClusterRole/ClusterRoleBinding, the `oauth-idp-config` ConfigMap, and the `openid-client-secret`
  Secret. The optional `consoleHost` override names the OpenShift web console host for the logout-redirect wiring
  (default: derived — see Console logout redirect below)
- `keycloak.name` — the Keycloak CR name for the issuer URL (default: `keycloak`, matching the keycloak chart's
  chart-name-based CR name)
- `oauth.idpName` — the identity provider entry name the hook Jobs manage in the cluster OAuth resource (default:
  `rhbk`)
- `logoutRedirect.enabled` — sets the web console's `spec.authentication.logoutRedirect` to the Keycloak RP-initiated
  logout URL, ending the SSO session on console logout (default: `true`; requires `global.oidc.secret` to be set — see
  Console logout redirect below)
- `ingressCA` — optional CA bundle; when set, the `router-ca` ConfigMap is rendered and the identity provider uses it —
  only needed when the identity provider's TLS is issued by private enterprise PKI (a CA that is neither publicly
  trusted nor the cluster's own, whose CA the OAuth server already trusts)
- `clusterAdmins.group` — the OpenShift Group granted cluster-admin through the chart's ClusterRoleBinding (default:
  `cluster-admins`; set empty to drop the Group subject). The keycloak chart's groups map supplies the group and its
  memberships, and the groups-claim sync creates the Group at login — no username syncing between the charts
- `clusterAdmins.users` — direct User subjects on the ClusterRoleBinding, as exceptions for users who are not members
  of the group (default: `[]`)
- `removeKubeAdmin` — set to `true` to remove the kubeadmin Secret (default: `false`)

Secrets are never defaulted: the OIDC client secret must be provided through values.

OAuth configuration
-------------------

The OpenShift platform always creates the cluster-scoped OAuth object (`oauths.config.openshift.io/cluster`), so this
chart never owns or deletes it — it configures it. On `helm install` and `helm upgrade`, `post-install,post-upgrade`
hook Jobs upsert this chart's named identity provider entry (from `oauth.idpName`) into the object's
`spec.identityProviders` list, preserving every other entry. The write is resourceVersion-conditional:
`spec.identityProviders` is an atomic list that cannot be patched entry-by-entry, so each Job reads the live object,
computes the merged list, and patches it with the current `metadata.resourceVersion` — a concurrent change is rejected
with a conflict and retried a bounded number of times. The chart's entry is looked up by name: if it is already present
and exactly equal, the Job exits successfully without writing; if an entry with the same name differs, it is replaced in
place, preserving its position in the list; if it is absent, it is appended. If the OAuth object is absent (not a real
OpenShift cluster), the upsert Job fails with a clear prerequisite message.

On `helm uninstall`, a `pre-delete` hook Job removes the named entry from the list with the same
resourceVersion-conditional mechanism, before the release deletes the `openid-client-secret` Secret — so the identity
provider never references a Secret that no longer exists. If the named entry is already absent, or the OAuth object
itself is gone, the removal is a successful no-op. The OAuth object itself is never owned or deleted by this release.

Clearing `global.oidc.secret` on an upgrade does not remove the `openid-client-secret` Secret or the identity provider
entry: Helm does not prune manifests that a release stops rendering, and the uninstall removal hook itself only exists
while the secret is set.

The identity provider entry contains no secret material — the client secret is referenced by name through the
`openid-client-secret` Secret this chart creates. Verifying that a replacement administrator can log in through the
configured identity provider remains the operator's responsibility; the presence of the identity provider entry is not
proof that anyone can authenticate.

Cluster-admin binding
---------------------

The default cluster-admin path is groups-based: put users in the `cluster-admins` group in the keycloak chart's
`groups` map (with `users.<name>.groups` or `generated.groups` memberships), and the Keycloak `groups` claim sync
creates and populates the OpenShift Group `cluster-admins` at login. The chart's ClusterRoleBinding targets that Group
(`clusterAdmins.group`) — no usernames are synced between the charts, and the Group object itself is never a release
manifest: the IdP owns its creation and membership, so a rendered Group would be helm-deleted on uninstall and would
fight the IdP-written membership on upgrade.

`clusterAdmins.users` renders direct User subjects as exceptions — users who need cluster-admin without being members
of the IdP-managed group. `clusterAdmins.group` set empty drops the Group subject, leaving a User-only binding; at
least one subject (Group or User) must remain, or the render fails.

Uninstall contract: the ClusterRoleBinding is removed with the release, so cluster-admin privileges end immediately;
the IdP-created Group persists with its memberships, and the IdP re-creates it at the next login. Upgrade: a release
that rendered the Group as a manifest has it deleted by helm on upgrade, and the IdP re-creates it with synced
memberships at the first login afterwards — cluster-admin access through group membership is unavailable between the
upgrade and that first subsequent login (direct `clusterAdmins.users` subjects are unaffected). The default aligns
with the keycloak chart's group name convention: a realm group named `cluster-admins` is purely conventional, not
chart-linked.

Console logout redirect
-----------------------

Logging out of the OpenShift web console does not end the Keycloak SSO session by itself — the platform OAuth server
cannot propagate logout to identity providers (a documented OpenShift limitation). The documented single-logout (SLO)
surface is console-side: `Console.config.openshift.io/cluster` `spec.authentication.logoutRedirect` sends the browser to
a URL of the operator's choosing after the console clears its own session. With `logoutRedirect.enabled` (default
`true`) and the OIDC IdP configured, `post-install,post-upgrade` hook Jobs set that field to the Keycloak RP-initiated
logout endpoint
(`https://<keycloak.name>.<wildcardDomain>/realms/<realm>/protocol/openid-connect/logout?client_id=<clientId>&post_logout_redirect_uri=...`),
so a console logout ends the Keycloak SSO session too. The client side of the flow — the Keycloak client attribute that
authorizes the `post_logout_redirect_uri` — is provided by the `keycloak` chart. Both charts derive the console host
from the same single source: `global.oidc.consoleHost` when set, else
`console-openshift-console.<global.wildcardDomain>`. The redirect URL is templated at render time and not validated
against a live Keycloak or console route (consistent with this chart's no-validation issuer stance), so a standalone
consumer that does not match `keycloak.name` and `global.wildcardDomain` to a real Keycloak points the redirect at a
host that does not resolve.

The write is resourceVersion-conditional with bounded conflict retries, and it is conditional on the field's current
value: if `logoutRedirect` is unset, it is set; if it already equals this chart's derived URL, the Job is a successful
no-op; if it holds a foreign value (a redirect something else configured), the Job fails loudly rather than overwriting
it. On `helm uninstall`, a `pre-delete` hook Job restores the field to unset when it equals this chart's URL, and is a
successful no-op when the field is unset, foreign, or the Console object itself is gone.

Clearing `logoutRedirect.enabled` or `global.oidc.secret` on an upgrade does not restore the console's `logoutRedirect`:
Helm does not prune manifests a release stops rendering, pre-delete hooks do not run on upgrade, and the unset hook
itself only exists while the feature and secret are set. The field must be restored manually
(`oc patch console.config.openshift.io/cluster --type=merge -p '{"spec":{"authentication":{"logoutRedirect":null}}}'`)
if the feature is later disabled while the chart stays installed.

Changing any input of the derived URL (`global.oidc.consoleHost`, `global.wildcardDomain`, `keycloak.name`,
`global.oidc.realm`, or `global.oidc.clientId`) changes the URL the set hook writes, so the previously chart-set value
then reads as foreign on the next upgrade: the set Job fails loudly until `spec.authentication.logoutRedirect` is
cleared manually (or the release is uninstalled with the old values still set, which runs the unset hook against a
matching revision).

Kubeadmin removal
-----------------

The `kubeadmin` Secret is the break-glass administrator credential created by the OpenShift installer. Deleting it is
irreversible: Helm rollback and `helm uninstall` do not recreate it, and this chart does not verify that a replacement
administrator login works — configured resources (the OAuth identity provider, the `cluster-admins` ClusterRoleBinding
against the IdP-created Group, or anything else this chart manages) are not proof that anyone can authenticate. Before
setting `removeKubeAdmin: true`, log in as a replacement administrator and confirm that access works. The removal Job
deletes only the `kubeadmin` Secret in
`kube-system` with a delete-only Role; a successful run means the API accepted the deletion request, not that a login
was verified. This hook runs in `kube-system`, which is PSA-privileged and bypasses SCC assignment — so unlike the
`keycloak`-namespace hook Jobs, it carries no restricted-pod securityContext and runs as the image's default user by
design. The hook Job survives `helm uninstall` because hook resources are tracked outside the release manifest; its
RBAC is ordinary release content and is removed with the release.
