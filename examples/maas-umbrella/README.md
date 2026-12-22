maas-umbrella
===

This is an example operand umbrella chart (not published) that composes the published charts of this repository as
subchart dependencies with values overlays. It is deliberately placed outside `charts/` so the version-gated publishing
script never discovers it. It is the platform release of the three-install flow documented below: it provisions the MaaS
database itself through its `postgres-cluster` subchart and carries no models payload — the models chart
(`charts/maas-models`) is its own release with its own values, not a dependency of this umbrella.

Prerequisites
---

GPU nodes available in the cluster to run the models. This includes configuration with the NVIDIA GPU Operator, with
`nvidia.com/gpu` resources available for scheduling on the nodes. If you're on Amazon, then
`charts/aws-nvidia-gpu-machinesets` can provision these for you. No matter what platform you're on, if you have GPU
nodes in your cluster and need to configure the drivers, you can use `charts/nvidia-gpu-enablement` which has some
prerequisites documented in its `README.md`.

Three-install flow
---

OLM makes the custom resources required by the operand charts (`Keycloak`, `KeycloakRealmImport`, CloudNativePG
`Cluster`, and Kuadrant's `Kuadrant`/`Authorino`) available only after the operators are installed, and a helm-native
install cannot order a Subscription and its operand CR in one release. Deployment therefore uses three installs:

1. **Operator install** — the `install-operators` chart, one release covering all OLM operators via its `operators` map.
   `operator-values.yaml` in this example pairs with it for the operators required by the charts of this repository
   (RHBK, CloudNativePG, cert-manager, Red Hat Connectivity Link, and LeaderWorkerSet); `rhods-operator` (channel
   `stable-3.5`) is included for the `charts/openshift-ai` chart:

   ```
   helm upgrade --install install-operators oci://ghcr.io/jharmison-redhat/helm-charts/install-operators \
       --values examples/maas-umbrella/operator-values.yaml -n install-operators --create-namespace
   ```

   The release namespace `install-operators` is dedicated to this release: it hosts the chart's subscription-management
   and namespace-ensure hook Jobs (the InstallPlan approval Job for the Manual-approval `rhcl-operator` entry runs in
   each operator namespace). Entries that declare a `namespace` pin it explicitly; CloudNativePG declares none and uses
   the chart's `openshift-operators` default.

   Wait for the operator deployments to be ready before continuing.

2. **Platform install** — this umbrella chart, which deploys `keycloak` (with its `postgres-cluster` dependency),
   `keycloak-auth`, `openshift-ai` (the DataScienceCluster with MaaS enabled), `cert-manager` (the `ca-issuer`
   ClusterIssuer, the Let's Encrypt wildcard, and cluster trust), `kuadrant` (the `Kuadrant` singleton and the
   `Authorino` instance with listener TLS), and the MaaS database itself — the umbrella's own `postgres-cluster`
   subchart provisions the CNPG Cluster (`maas-postgres` in `redhat-ai-gateway-database`) that
   `openshift-ai.maasDb.wiring: externalCluster` points at. The database namespace needs no prerequisite step: the
   subchart's `createNamespace: true` renders `redhat-ai-gateway-database` as a release-managed Namespace, created by
   the install and removed with it:

   ```
   helm dependency update examples/maas-umbrella
   helm upgrade --install maas-umbrella examples/maas-umbrella -n platform --create-namespace --timeout 10m
   ```

   The umbrella installs from its local path: it is an example that composes the published subcharts, not a published
   artifact itself.

   The platform install blocks until the DataScienceCluster reports Ready: the `openshift-ai` chart's DSC-readiness hook
   polls `default-dsc` (bounded by `openshift-ai.dscWaitTimeoutSeconds`, default 300s — the wait window starts at the
   DSC's creation, since the release applies it before hooks run) before the chart's other post-install hooks run, and
   on timeout dumps the last-observed DSC snapshot to the failed Job's log
   (`oc logs job/<release>-dsc-wait-<hash> -n redhat-ods-applications`) and fails the release — re-running the install
   recreates the hook and waits again. The explicit `--timeout 10m` keeps the helm budget above the hook deadline (the
   hook's own timeout diagnostic never surfaces under a shorter helm timeout).

   The RHBK OperatorGroup created by the operator install watches the `keycloak` namespace only, and the operator
   install ensures the namespace. The keycloak chart pins `namespace: keycloak` on every resource it renders, so the
   Keycloak CR, the KeycloakRealmImport, the postgres Cluster and its secrets all co-locate inside the operator's watch
   scope. The release namespace is Helm bookkeeping only — the chart's objects are pinned to their component namespaces
   (`keycloak`, `cert-manager`, `redhat-ods-applications`, `openshift-ingress`, `kuadrant-system`, the database
   namespace), so nothing renders here; `--create-namespace` creates it, and uninstall leaves it behind (empty).

   The `kuadrant` subchart is a MaaS governance prerequisite, not an optional enforcement layer: the MaaS machinery's
   policy outputs are Kuadrant custom resources (the gateway and inference AuthPolicies, the gateway and model
   TokenRateLimitPolicies), which the Kuadrant singleton actuates. A platform install without that instance still
   renders the policy objects — they wait inert, and MaaS governance cannot function. The subchart renders the singleton
   and the hardened Authorino authorization instance (three replicas, cluster-wide configuration watch, 32MiB evaluator
   cache, listener TLS) into `kuadrant-system`, the namespace the RHC-L operator Subscription from install 1 watches, so
   the operator install (and its established CRDs) is the subchart's prerequisite; the subchart defaults match that
   install's namespace and need no overrides here. The subchart's resource posture for the operator-created authorino
   Deployment (memory limits/requests and `GOMEMLIMIT`) is applied by a conditional-write hook pair — proof-annotated,
   with a pre-delete walk-back that restores the recorded priors — never by a release manifest (see the
   `charts/kuadrant` README for the full takeover and uninstall contract). The umbrella expands that posture from the
   chart's conservative defaults to the gitops-reference sizing (limits 24Gi / requests 8Gi, `GOMEMLIMIT=21GiB`) — the
   beefy-cluster posture live-proven on this platform, carried as this example's `kuadrant.authorinoPatch` values.

   The MaaS wiring is chart-owned end to end: `values.yaml` sets `openshift-ai.maasDb.wiring: externalCluster` pointing
   at the `postgres-cluster` subchart's Cluster (provisioned by this same release), and the `create-maas-db-config`
   wiring Job runs in `redhat-ods-applications` — the product's operand namespace, created by the rhods-operator at CSV
   install, so it exists at apply. The Job reads the database's `maas-postgres-app` secret, waits bounded for the
   product-created infrastructure namespace (`MaasTenantConfig.status.infraNamespace`, default
   `redhat-ai-gateway-infra`), and writes `maas-db-config`/`DB_CONNECTION_URL` directly into it (proof-annotated,
   converging by value). The wiring hook is weighted after every other post-install hook (after the DSC-readiness wait).
   Credential rotation afterwards follows the product-documented manual procedure (update the infrastructure-namespace
   Secret, restart maas-api); re-running the platform install/upgrade re-runs the hook and re-converges the target,
   which is the recovery path for a lost or stale Secret. A fresh install reconciles the DSC for several minutes — the
   wiring hook's bounded budget (`openshift-ai.maasDb.waitTimeoutSeconds`, default 300) starts only after the DSC
   reports Ready (the positive hook weight places it after the readiness wait); longer configured waits need a matching
   helm `--timeout`.

   Label the routing namespaces explicitly for gateway access
   (`kubectl label ns <ns> maas-gateway-access=true openshift-ai-inference-access=true`) — the Gateway selectors
   authorize routing to labeled namespaces only.

3. **Models install** — the serving stack, a follow-on to the platform deployment: install it after the platform
   deployment completes and every install above is healthy — the platform install blocks until its DataScienceCluster
   reports Ready (the `openshift-ai` chart's DSC-readiness hook), which is the post-convergence placement that keeps the
   models chart's RBAC ordinary and namespace-local. Two releases, each with values staged in this example — `models`
   (the `llmisvc` chart, released into the `models` namespace) and `maas-models` (the `maas-models` chart, released into
   the product's operand namespace `redhat-ods-applications`, which the platform install already proved exists).

   **Prerequisites** — the `models` namespace and its labels. The chart creates no namespaces, and the OpenShift AI
   console lists models from namespaces carrying the dashboard label; the platform's Gateways authorize attachment by
   namespace label, so the release namespace needs both gateway labels (see the `llmisvc` chart README):

   ```
   oc new-project models
   oc label namespace models opendatahub.io/dashboard=true
   oc label namespace models openshift-ai-inference-access=true maas-gateway-access=true
   ```

   The serving image is the product's preferred digest-pinned one from `registry.redhat.io`, supplied by the preset
   chain — the release namespace still needs pull credentials for that registry, for example by copying the cluster pull
   secret from `openshift-config` into `models`. The chart renders no pull-secret plumbing of its own.

   **The installs, in order** — `llmisvc` first, then `maas-models`:

   ```
   helm upgrade --install models oci://ghcr.io/jharmison-redhat/helm-charts/llmisvc \
       --values examples/maas-umbrella/llmisvc-values.yaml -n models --timeout 10m
   helm upgrade --install maas-models oci://ghcr.io/jharmison-redhat/helm-charts/maas-models \
       --values examples/maas-umbrella/maas-models-values.yaml -n redhat-ods-applications --timeout 10m
   ```

   The explicit `--timeout 10m` matches the platform install's budget: the same explicit headroom applies flow-wide.

   The order is a convenience, not a dependency: the two charts reference each other's rendered objects — the llmisvc
   CRs resolve the router-route preset the maas-models release renders, and the subscription targets the `MaaSModelRef`
   the llmisvc release renders — so either chart may install first, with both controllers retrying until the referenced
   objects exist. Pending conditions for a few minutes after each install are expected, not broken.

   **Validation** — both `LLMInferenceService` CRs in `models` Ready: a False `MainWorkloadReady` means the workload
   does not fit memory or no GPU is allocatable — check `nvidia.com/gpu` in the nodes' allocatable. Governance converges
   with `MaaSModelRef/qwen-maas` marked `GovernanceAttached`, `MaaSSubscription/qwen-gov` Active, the paired
   `MaaSAuthPolicy/qwen-gov-policy` Ready, and the subscription's TokenRateLimitPolicy (`models/maas-trlp-qwen-maas`)
   Enforced. The serving path answers 200 pod-direct on `<name>-kserve-workload-svc:8000`; through the gateways,
   authorized callers get 200s and other callers 401/403.

   **Patience** — the first vLLM image pull on fresh nodes takes ~9-10 minutes, and loading the model through the
   `hf://` URI takes a few more minutes after the pod is up.

MaaS database wiring modes
---

The `openshift-ai` chart never provisions a database — it only wires one into RHOAI MaaS. Two consumption modes exist,
selected by `openshift-ai.maasDb.wiring`; both gate on the DSC's `aigateway.modelsAsAService` being `Managed` (the
umbrella's DSC values leave the chart default `Managed` in place):

- **`externalCluster` (this example's default)** — reference to a CNPG Cluster (`namespace` + `name`): in this example
  the one the umbrella's `postgres-cluster` subchart provisions; deployments bringing their own database disable that
  subchart (`postgres-cluster.enabled: false`) and point the values at their Cluster. The wiring hook reads the
  Cluster's `<name>-app` bootstrap secret (`fqdn-uri` preferred, `uri` as fallback), waits for the product-created
  infrastructure namespace, and writes `maas-db-config` directly into it — the chart owns the target.
- **`connection`** — the alternative for a non-CNPG PostgreSQL 14+ endpoint: the chart renders the `maas-db-config`
  Secret directly as a release manifest in `redhat-ods-applications`, composing
  `postgresql://<user>:<password>@<host>:<port>/<database>?sslmode=<sslmode>` from the `maasDb.connection` values
  (percent-encode special characters in the password). Mode `connection` delivers through the product's startup
  migration, which fires only at maas-controller startup: if MaaS was enabled earlier and the controller is already
  running, use the RHOAI documentation §1.5 manual procedure instead (or switch to `externalCluster`, which wires
  regardless of the controller's state).

See the `openshift-ai` chart README's "MaaS database wiring" section for the full contract (RBAC shape, the wiring
ownership model, recovery via `helm upgrade`, and uninstall behavior).

cert-manager values
---

The `cert-manager` section in `values.yaml` carries PLACEHOLDER environment values — fill them in per environment before
installing: the ACME account `email`, the Route53 solver credentials (`accessKeyID`, `hostedZoneID`,
`secretAccessKeySecretRef`, and the matching `secrets` entry), the `dnsZones` entry covering the cluster's ingress
domain, and the `operatorConfig.dns01RecursiveNameservers` resolvers (every listed resolver must actually serve the
zone's records). The rendered DNS names derive from `global.cluster` (the umbrella's global block propagates to the
subchart). `ca.enabled` renders the `ca-issuer` ClusterIssuer by default, which the postgres-cluster Certificates
reference; `certificates.clusterIssuer: letsencrypt` matches the `openshift-ai` Gateways' default issuer;
`certificates.router.managed: true` opts the platform router in — a post-install hook patches
IngressController/default's defaultCertificate with the rendered Let's Encrypt wildcard. The cert-manager operator
itself is subscribed by install 1.

Composing charts from this repository
---

Each chart in this repository is subchart-friendly: values are namespaced under the chart's own key, each chart gates
its surfaces through its own values flags, and `global.*` passthrough compatibility is preserved. An umbrella chart
declares the published OCI charts as dependencies in its `Chart.yaml` and configures them entirely through values, as
`values.yaml` in this example demonstrates. The umbrella's dependencies carry a single `condition:` — the
`postgres-cluster` subchart ships enabled (`postgres-cluster.enabled: true`, the proven workflow includes the database),
and deployments bringing their own database set it to `false`. Additional charts published from this repository can be
composed as dependencies the same way.

Shared OIDC values are set once in this chart under `global.oidc`: `keycloak-auth` reads
`global.oidc.{realm,clientId,secret}` directly, and the keycloak chart's realm client entry references
`global.oidc.secret` via a template string — changing the secret in one place updates both the realm client and the
openid-client-secret Secret. The realm name and client ID are structural in the keycloak chart (a map key and a client
name), so `global.oidc.realm`/`global.oidc.clientId` must match them — a mismatch silently points the issuer at a realm
that was never imported.

Identity flows through groups: `realms.sso.groups` in `values.yaml` defines the realm groups (including
`cluster-admins`), per-user memberships render into the Keycloak `groups` claim, the groups-claim sync populates the
OpenShift Group at login, and keycloak-auth's ClusterRoleBinding grants cluster-admin to that Group — admin user access
needs no username syncing between the charts (see the keycloak and keycloak-auth chart READMEs for the full model).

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
helm lint examples/maas-umbrella -n platform
helm template examples/maas-umbrella -n platform
```
