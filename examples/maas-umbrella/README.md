maas-umbrella
===

This is an example operand umbrella chart (not published) that composes the published charts of this repository as
subchart dependencies with values overlays. It is deliberately placed outside `charts/` so the version-gated publishing
script never discovers it.

Prerequisites
---

The operand charts require the following before the operand install:

- The RHBK and CloudNativePG operators are subscribed and their custom resource definitions are established. The
  operator install does this: `operator-values.yaml` in this example carries `rhbk-operator` and `cloudnative-pg`
  entries.
- cert-manager runs with a CA-capable ClusterIssuer named `ca-issuer`: the `postgres-cluster` chart renders a
  cert-manager `Certificate` whose issuerRef defaults to it, and the referenced Secret needs a `ca.crt`, which
  cert-manager only populates for CA-capable issuers. Verify a Ready, CA-capable ClusterIssuer (default name
  `ca-issuer`) exists before installing with `oc get clusterissuer ca-issuer`; a fresh cluster must create one, for
  example via this repository's cert-manager chart or an existing platform issuer. The cert-manager operator itself is
  subscribed by the operator install: `operator-values.yaml` carries an `openshift-cert-manager-operator` entry, and the
  `openshift-ai` chart's default surface (the DSC `aigateway` component and its Gateway `Certificate` plumbing) requires
  cert-manager. Keycloak itself uses the OpenShift service CA and needs no cert-manager.
- Namespace `keycloak` is ensured by the operator install: the `install-operators` chart creates it by hook when absent.

Two-install flow
---

OLM makes the custom resources required by the operand charts (`Keycloak`, `KeycloakRealmImport`, CloudNativePG
`Cluster`) available only after the operators are installed, and a helm-native install cannot order a Subscription and
its operand CR in one release. Deployment therefore uses two installs:

1. **Operator install** — the `install-operators` chart, one release covering all OLM operators via its `operators` map.
   `operator-values.yaml` in this example pairs with it for the operators required by the operand charts of this
   repository (RHBK, CloudNativePG, cert-manager, Red Hat Connectivity Link, LeaderWorkerSet, NFD, and NVIDIA GPU
   Operator): `rhods-operator` (channel `stable-3.5`) is also included, for the `charts/openshift-ai` chart:

   ```
   helm upgrade --install install-operators charts/install-operators \
       --values examples/maas-umbrella/operator-values.yaml -n install-operators --create-namespace
   ```

   The release namespace `install-operators` is dedicated to this release: it hosts the chart's subscription-management
   and namespace-ensure hook Jobs (the InstallPlan approval Job for the Manual-approval `rhcl-operator` entry runs in
   each operator namespace). Entries that declare a `namespace` pin it explicitly; CloudNativePG declares none and uses
   the chart's `openshift-operators` default.

2. **Operand install** — this umbrella chart, which deploys `keycloak` (with its `postgres-cluster` dependency) and
   `keycloak-auth`:

   ```
   helm dependency build examples/maas-umbrella
   helm upgrade --install maas-umbrella examples/maas-umbrella -n keycloak
   ```

   The RHBK OperatorGroup created by the operator install watches the `keycloak` namespace only, and the operator
   install ensures the namespace. The keycloak chart pins `namespace: keycloak` on every resource it renders, so the
   Keycloak CR, the KeycloakRealmImport, the postgres Cluster and its secrets all co-locate inside the operator's watch
   scope whatever the release namespace is — the operand release namespace is free (installing into `keycloak` remains
   the natural choice).

   Create `redhat-ai-gateway-infra` before this install: the maas-db Cluster and bootstrap Job render there, and neither
   this chart nor the `postgres-cluster` dependency renders a Namespace. The `maasTenantConfig` hook Job runs in the
   release namespace and waits for the product-created `models-as-a-service` namespace and
   `MaasTenantConfig/default-tenant` singleton; a missing namespace or singleton is expected startup absence, so no
   tenant-namespace precreation is required.

Wait for the operator deployments to be ready before the second install.

Two PostgreSQL Clusters
---

Both the keycloak and openshift-ai charts declare the `postgres-cluster` chart as an OCI dependency (aliased to
`postgres`). As subcharts, both transitive instances share the umbrella release name and would derive the same Cluster
fullname, so their Clusters/services/secrets would collide. `values.yaml` gives each instance a DISTINCT
`fullnameOverride` — `keycloak.postgres.fullnameOverride: keycloak-postgres` and
`openshift-ai.postgres.fullnameOverride: maas-postgres` — so one Cluster per parent backs the Keycloak CR and the
maas-db respectively. One Cluster per parent is the exact pattern CloudNativePG is intended to support.

Composing charts from this repository
---

Each chart in this repository is subchart-friendly: values are namespaced under the chart's own key, each chart gates
its surfaces through its own values flags (the umbrella's `Chart.yaml` dependencies define no `condition:` fields), and
`global.*` passthrough compatibility is preserved. An umbrella chart declares the published OCI charts as dependencies
in its `Chart.yaml` and configures them entirely through values, as `values.yaml` in this example demonstrates.
Additional charts published from this repository can be composed as dependencies the same way.

Shared OIDC values are set once in this chart under `global.oidc`: `keycloak-auth` reads
`global.oidc.{realm,clientId,secret}` directly, and the keycloak chart's realm client entry references
`global.oidc.secret` via a template string — changing the secret in one place updates both the realm client and the
openid-client-secret Secret. The realm name and client ID are structural in the keycloak chart (a map key and a client
name), so `global.oidc.realm`/`global.oidc.clientId` must match them — a mismatch silently points the issuer at a realm
that was never imported.

Identity flows through groups: `realms.sso.groups` in `values.yaml` defines the realm groups (including
`cluster-admins`), per-user memberships render into the Keycloak `groups` claim, the groups-claim sync populates the
OpenShift Group at login, and keycloak-auth's ClusterRoleBinding grants cluster-admin to that Group — admin user
access needs no username syncing between the charts (see the keycloak and keycloak-auth chart READMEs for the full
model).

Gateway hostnames are derived from two independent `global` conventions: the keycloak chart consumes
`global.wildcardDomain`, while `openshift-ai` derives its Gateway hostnames from `global.cluster.{name,baseDomain}`.
`values.yaml` sets both, and they must be kept consistent — a custom `wildcardDomain`-only override leaves
`openshift-ai` on its `global.cluster` defaults, pointing the Gateways at different hosts.

Running locally
---

Build the dependencies (Helm 3.8+ supports OCI dependencies; anonymous pulls work for public ghcr packages):

```
helm dependency build examples/maas-umbrella
```

Lint and render the example:

```
helm lint examples/maas-umbrella -n keycloak
helm template examples/maas-umbrella -n keycloak
```
