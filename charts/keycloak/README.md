keycloak
========

A chart to deploy a Keycloak instance using the Red Hat Build of Keycloak operator, deploying a PostgreSQL cluster
through the `postgres-cluster` chart dependency, and rendering a multi-realm map-driven `KeycloakRealmImport`.

The Red Hat Build of Keycloak and CloudNativePG operators are NOT installed by this chart. They must already be
installed before this chart is deployed — it renders the `Keycloak` and `KeycloakRealmImport` custom resources directly,
and a plain `helm install` fails on the missing CRDs otherwise. Use the `install-operators` chart for the operator
install (see the `examples/maas-umbrella` README for the full two-install flow).

Keycloak resources must land in the `keycloak` namespace: the RHBK OperatorGroup created by the operator install watches
that namespace only, so resources in any other namespace fall outside the operator's watch scope and are silently
ignored. The release namespace is free — every template pins `namespace: keycloak` outright, so any release namespace
works, and `helm install <name> charts/keycloak -n keycloak` remains the natural choice. The namespace comes into
existence through the operator install (the `install-operators` chart ensures it).

The chart declares an OCI dependency on the published `postgres-cluster` chart of this repository
(`oci://ghcr.io/jharmison-redhat/helm-charts`), pinned `>=0.1.0 <0.2.0`, aliased to `postgres` (which moves the values
key — see below), and condition-gated. Run `helm dependency build` before installing, or set `postgres.enabled: false`
and supply external `db:` overrides.

This chart is designed to be consumed alongside the `keycloak-auth` chart (which configures OpenShift authentication
against the deployed Keycloak instance): an umbrella consumer composes both and provides the OIDC values once under
`global.oidc` — both charts read `global.oidc.{realm,clientId,secret}` through global propagation.

Usage
-----

The chart performs the following:

- Deploys a `Keycloak` custom resource backed by PostgreSQL, wired by convention to the dependency's Cluster (see the
  `keycloak.pg.fullname` helper in `templates/_helpers.tpl`)
- Deploys a CloudNativePG `Cluster` through the `postgres-cluster` chart dependency (aliased to `postgres`, gated by
  `postgres.enabled`, default `true`); with it disabled, the database connection must be overridden with the `db` values
  (host, database, credentialsSecret — all required)
- Renders a `KeycloakRealmImport` per entry in the `realms` map, with per-realm clients, generated and explicit users,
  explicit realm groups with per-user memberships, and `clientScopes` passthrough. The `groups` client scope carrying
  the group-membership claim mapper renders unconditionally (a consumer-defined scope named `groups` replaces it)
- Wires the client side of OpenShift console single logout (see `oidcLogoutRedirect` under Single logout below)
- Exposes Keycloak through a reencrypt `Route` at `<name>.<wildcardDomain>`

An example `values.yaml` you could use to actuate some of these features would look like this:

```yaml
global:
  wildcardDomain: apps.cluster.example.com
  oidc:
    realm: sso
    clientId: ocp-idp
    secret: <client-secret>

replicas: 1

postgres:
  enabled: true

realms:
  sso:
    groups:
      user: {}
      cluster-admins: {}
    generated:
      prefix: user
      count: 5
      password: <user-password>
      groups:
        - user
    users:
      admin:
        password: <admin-password>
        groups:
          - cluster-admins
    clients:
      ocp-idp:
        # Client entry string values may reference global.oidc.* via a
        # template string
        secret: "{{ .Values.global.oidc.secret }}"
```

Values
------

Real defaults live in `values.yaml` and are overridable by the consumer. Notable keys:

- `global.wildcardDomain` — wildcard domain under which Keycloak is exposed (`<name>.<wildcardDomain>`; default:
  `apps.cluster.example.com`)
- `global.oidc` — single-source OIDC settings shared with the `keycloak-auth` chart through global propagation; `realm`
  must match a `realms` map key and `clientId` must match a client name within it (defaults: `sso`, `ocp-idp`, empty
  secret). Setting `realm` to a name with no matching `realms` entry makes the issuer point at a realm that was never
  imported (no fail-fast). The optional `consoleHost` override names the OpenShift web console host for the
  single-logout wiring (default: derived — see Single logout below)
- `replicas` — number of Keycloak instances (default: `1`)
- `emailDomain` — domain used for realm-user email defaults (default: `example.com`)
- `postgres` — the backing PostgreSQL `Cluster` via the postgres-cluster dependency (aliased to `postgres`, enabled by
  default; named `keycloak-postgres` via `fullnameOverride`, pinned to `keycloak` via `postgres.namespace`, 1 instance,
  2Gi storage, modest resource requests/limits — the pin is render-enforced: any other value fails the render, because
  the Keycloak CR pins `keycloak` and the `db` host defaults to same-namespace short-name DNS). The cluster uses the
  CloudNativePG default bootstrap — see the `keycloak.pg.fullname` helper in `templates/_helpers.tpl` for the naming
  convention the `db` block defaults rely on
- `db.host` / `db.database` / `db.credentialsSecret` — external database overrides used when the `postgres` dependency
  is disabled (all three are then required; by default they derive from the dependency's cluster)
- `realms` — map of realm definitions (see the commented example for clients, users, groups, and a representative
  `clientScopes` passthrough). Client entry string values may reference `global.oidc.*` via a template string, rendered
  through tpl by the chart; realm map keys and client names stay literal
- `oidcLogoutRedirect.enabled` — adds the `post.logout.redirect.uris` client attribute (pointing at the web console) to
  the client named by `global.oidc.clientId` in the realm named by `global.oidc.realm` (default: `true`; see Single
  logout below)

Secrets are never defaulted: realm user passwords and realm client secrets must be provided through values. Render
validation requires a password for every realm user: explicit users carry a `password` or `credentials`, while
generated users take only `generated.password` — required when `generated.count > 0`, with no per-generated-user
credentials override. A realm that would import passwordless fails the render. Render validation also fails on group
references (`generated.groups`, `users.<name>.groups`) that the realm's `groups` map does not define.

Identity model
--------------

The chart manages no roles. Groups are the explicit entrypoint: the realm's `groups` map renders real Keycloak realm
groups (the map key is the group name; the value is an optional GroupRepresentation passthrough such as `attributes` or
`subGroups`), and per-user `groups` lists — on generated users through `generated.groups` (default `[user]`) and on
explicit users through `users.<name>.groups` — render the memberships. Nothing is invented by defaults: a group that a
user references must exist in the map, or the render fails.

The chart-rendered `groups` client scope carries an `oidc-group-membership-mapper` producing a multivalued bare group
name claim (`full.path: false`, no leading slash) in the access token, ID token, userinfo, and introspection responses.
The scope is a default client scope, so a consumer requesting only `openid` still receives the claim: the client
matched by `global.oidc.realm`/`global.oidc.clientId` automatically carries `groups` in its `defaultClientScopes`
(appended when absent), and a matched client with no `defaultClientScopes` list renders the conventional realm default
set (`acr`, `basic`, `email`, `groups`, `profile`, `roles`, `service_account`, `web-origins` — mirroring Keycloak's
realm defaults) rather than a bare list, because an explicit list replaces the realm's default scope assignment. A
consumer overriding that list owns its contents. A consumer-defined client scope named `groups` suppresses the chart's
rendered scope entirely.

On OpenShift, the `groups` claim syncs at login: the platform OAuth server creates Group objects for unknown claim
values, prunes memberships the claim no longer carries for IdP-managed groups, and uses `mappingMethod: claim`. Group
names pass verbatim, so the keycloak-auth chart's default Group subject `cluster-admins` aligns with a group of the
same name in the `groups` map — a purely conventional alignment, not a chart-linked one. Put a user in
`cluster-admins` in the keycloak chart and that user lands as cluster-admin once synced; no username syncing across
charts is required.

Existing realms pick none of this up on upgrade: `KeycloakRealmImport` imports are create-only — the import Job does
not re-run for a changed custom resource, so the whole realm body (users, groups, client scopes) is fresh-install-only.
A realm that already exists needs realm recreation (or manual configuration through the Keycloak admin API, using the
operator's master-realm bootstrap admin credentials) to gain the groups claim.

Single logout
-------------

The OpenShift web console's logout does not end the Keycloak SSO session by itself — the platform OAuth server cannot
propagate logout to identity providers. The documented single-logout (SLO) surface is console-side:
`Console.config.openshift.io/cluster` `spec.authentication.logoutRedirect` sends the browser to a URL of the operator's
choosing after the console clears its own session. When that URL is the Keycloak RP-initiated logout endpoint
(`/realms/<realm>/protocol/openid-connect/logout?client_id=<clientId>&post_logout_redirect_uri=...`), the Keycloak SSO
session is ended too. The console side of that wiring is provided by the `keycloak-auth` chart; this chart provides the
client side.

With `oidcLogoutRedirect.enabled` (default `true`), the client named by `global.oidc.clientId` rendering in the realm
named by `global.oidc.realm` automatically receives the client attribute
`post.logout.redirect.uris: https://<consoleHost>`, which explicitly registers the console URL as an allowed
`post_logout_redirect_uri`. Without it, Keycloak falls back to the client's valid redirect URIs as the allowed
post-logout targets (defaulting to `*` in this chart, which accepts any value). Registering the URL explicitly is the
correct contract: it constrains the redirect to the actual console host and keeps working once redirect URIs are
restricted. Both this chart and `keycloak-auth` derive the console host from the same single source:
`global.oidc.consoleHost` when set, else `console-openshift-console.<global.wildcardDomain>`. There is no per-chart
parallel knob to keep in sync. Setting the attribute key explicitly on the client in `realms` overrides the injection,
and `oidcLogoutRedirect.enabled: false` suppresses it.

Existing realms do not pick the attribute up on upgrade — like the rest of the realm body, client attributes are
create-only (see Identity model above): fresh installs get the attribute automatically, but a realm that already exists
needs a one-time manual client-attributes patch through the Keycloak admin API (using the operator's master-realm
bootstrap admin credentials) or realm recreation.

Upgrades
--------

Realms upgraded from a release that managed roles keep their previously imported realm roles — nothing removes them,
and they are inert for the `groups` claim because no role mapper exists. The role-management value surfaces (`roles`,
per-user `realmRoles`, the `realm.admin` block, `defaultRoles`) no longer render; realm recreation is the way to drop
the stale roles. The `groups` claim itself also requires realm recreation on an existing deployment, because the
KeycloakRealmImport is create-only (see Identity model above).

Render validation fails on upgrade for realms whose users reference groups the `groups` map does not define, or whose
users carry no `password`/`credentials` — resolve the values before re-running the upgrade; a failed render leaves the
release untouched.

On a chart version bump, Helm 4's server-side apply can reject the upgrade with a field-manager conflict against the Red
Hat Build of Keycloak operator: the operator claims the release's bookkeeping labels (`app.kubernetes.io/version`,
`helm.sh/chart`) on the `Keycloak` custom resource when it reconciles it, and the bumped chart then applies different
values for those labels. Re-run the upgrade with `helm upgrade --force-conflicts` to resolve it in Helm's favor; the
operator reconciles around the ownership change. The conflict recurs on each subsequent chart version bump.
