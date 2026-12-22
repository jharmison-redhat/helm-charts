openshift-ai
============

A chart to deploy OpenShift AI and manage `DataScienceCluster`/`DSCInitialization` configuration: the 14-component DSC
matrix (every component key the chart manages exists in the live `DataScienceCluster` v2 API; `aigateway` is the
RHOAI-downstream component that the upstream docs example omits), the dashboard and telemetry configuration, Gateway API
plumbing for MaaS and inference traffic, KEDA metrics-reader plumbing, MLflow/EvalHub operands, hardware profiles, and
MaaS database wiring.

The `rhods-operator` is NOT installed by this chart. It must already be installed before this chart is deployed — the
chart renders the `DataScienceCluster` resource directly, and its CRD exists only once the operator is installed (the
`DSCInitialization` configuration is converged by a hook — see "Operand configuration hooks" below). The chart's
remaining product objects are configured through conditional-write hook Jobs that wait for their custom resource
definitions to be established (see "Operand configuration hooks" below), so a fresh cluster installs cleanly in one shot
once the operators are in place. Use the `install-operators` chart for the operator installs (the umbrella example's
two-install flow works the same way — see the `examples/maas-umbrella` README):

```yaml
# install-operators values
operators:
  rhods-operator:
    channel: stable-3.5 # REQUIRED — the channel pin controls the RHOAI release line
    namespace: redhat-ods-operator
    operatorGroup:
      enabled: true
```

cert-manager is a prerequisite of the default surface: the DSC's `aigateway` component (`Managed` by default) reconciles
through cert-manager `Certificate` objects, and the chart's own Gateway plumbing renders cert-manager `Certificate`
release manifests when `gateways.<name>.certificate.create` is true (the default) — without cert-manager the component's
reconcile fails, and a Gateway-rendering install fails outright on the missing Certificate CRD. Install the cert-manager
operator through the same `install-operators` release (see the `cert-manager` chart README for the entry shape — the
umbrella example composes its operator installs this way):

```yaml
# install-operators values (in addition to the rhods-operator entry above)
operators:
  openshift-cert-manager-operator:
    channel: stable-v1
    namespace: cert-manager-operator
    operatorGroup:
      enabled: true # AllNamespaces scope — no targetNamespaces
```

Wait for the operator deployments (and therefore the CRDs) to be ready before the first install of this chart.

Install with `-n redhat-ods-operator` — the operator namespace, which the `install-operators` chart ensures before this
chart deploys — or any pre-existing namespace. The hook Jobs run as non-root — the platform's restricted SCCs assign the
namespace's range UID to the UID-less hook pods, which carry a restricted-compatible securityContext — so hardened
namespaces work, in the release namespace and in the hook destination namespaces (`redhat-ods-applications` for the
operand configuration, replica, maas-db wiring, and DSC-readiness hooks, each tenant namespace for the evalhub tenant
hooks) alike. The chart cannot be installed into the `default` namespace: that namespace's configuration assigns no SCC,
so the UID-less non-root proof falls through to the stock image's root user and the hook pods are rejected.

The operand configuration, replica, maas-db wiring, and DSC-readiness hook surfaces (operator-configs, dashboard-config,
mlflow, replicas, dsc-wait, and the `create-maas-db-config` Job) run in `redhat-ods-applications` — the product's
canonical operand namespace, where their targets live. The rhods-operator creates it at CSV install, so the documented
install order guarantees it exists before this chart applies. This placement is a chart-level constant: it does not
follow `.Release.Namespace` or umbrella wiring.

Deploy one release of this chart per cluster: the `DataScienceCluster` and KEDA `ClusterTriggerAuthentication` are
cluster-scoped fixed names, and the Gateways and their ConfigMaps are pinned to `openshift-ingress` with fixed names
that collide across any two releases, regardless of release namespace.

Usage
-----

The chart performs the following:

- Renders a `DataScienceCluster` (gated by `dataScienceCluster.create`) with `spec.components` passthrough over the full
  14-component matrix, and blocks the release until that DataScienceCluster reports Ready through a bounded
  `post-install,post-upgrade` wait hook — see "DataScienceCluster readiness wait" below. It also converges a
  `DSCInitialization`'s configured spec fields (the `dataScienceClusterInitialization` block) onto the operator-created
  `DSCInitialization/default-dsci` singleton through the operator-configs hook — never a release manifest (see "Operand
  configuration hooks" below)
- Configures the dashboard surface through conditional-write hook Jobs — `OdhDashboardConfig` (dashboard config incl.
  the 3.5 feature flags — `genAiStudio`, `modelAsService`, `disableLLMd`, `gpuaas`, and the rest), the operator-created
  `Auth` singleton (admin/allowed groups), the segment-key ConfigMap (telemetry enablement), and the notebook-culler
  ConfigMap; the first three are never release manifests (see "Operand configuration hooks" below). Also renders the
  `hardwareprofile-view` RoleBinding
- Renders `HardwareProfile` resources (one per `hardwareProfiles` entry)
- Renders the `maas-default-gateway` plumbing (ConfigMap, Certificate/Route, optional EnvoyFilter, Gateway) — gated on
  the DSC's `aigateway.modelsAsAService` being `Managed` (evaluates false when the components tree is unset)
- Renders the `openshift-ai-inference` Gateway plumbing (gated by `gateways.openshiftAiInference.create`)
- Renders the MaaS database wiring (gated by `maasDb.wiring` AND the `modelsAsAService == Managed` gate): either the
  `maas-db-config` Secret directly as a release manifest (`wiring: connection`) or the externalCluster wiring hook pair
  — ServiceAccount, ClusterRole/ClusterRoleBinding, script ConfigMap, and the wiring/walk-back Jobs in
  `redhat-ods-applications` (`wiring: externalCluster`). See "MaaS database wiring" below
- Renders the payload-processing `NetworkPolicy` (gated by `maasPayloadProcessingNetworkPolicy.create`)
- Renders the KEDA metrics-reader plumbing: ServiceAccount, ClusterRoleBinding, token Secret, and
  `ClusterTriggerAuthentication` in `openshift-keda` (gated by `kedaMetricsReader.create`)
- Configures the MLflow operand through a conditional-write hook pair — never a release manifest. The set hook is gated
  by `mlflow.create`; the proof-gated pre-delete plumbing renders unconditionally, so disabling management after a
  chart-created MLflow still walks the object back on uninstall instead of orphaning it. Renders EvalHub (gated by
  `evalhub.create`) with `spec` passthrough, plus the evalhub-tenant subtree (gated by `evalhub.create` AND
  `evalhub.tenant.create`)
- Optionally manages the replica counts of the rhods-operator-created `rhods-dashboard`/`rhods-operator` Deployments
  (gated by non-null `replicas.<component>` counts) through a conditional-write hook pair plus a durability layer — see
  the "Replica management" section below; the Deployments themselves are never chart-owned

Every hook Job (and the replicas drift-correction CronJob) runs on the configured cluster-local `openshift/tools:latest`
image (`global.toolsImage`), which must carry Bash, `jq`, OpenShift `oc`, and the standard utilities the scripts use
(`base64`, `date`, `sleep`, `mktemp`). The EvalHub credential Job additionally requires `oc set data --from-file`; the
maas-db wiring Job requires `oc` with create and patch support against secrets (`oc create -f`, `oc patch --patch`).

Replica management
------------------

The chart can enforce the replica counts of the two rhods-operator-created Deployments — `rhods-dashboard` in
`redhat-ods-applications` and `rhods-operator` in `redhat-ods-operator` — via the `replicas` values block:

```yaml
replicas:
  dashboard: null # null hands off; an explicit count (including 0) is enforced
  operator: null
  asCronJob: true # true: CronJob drift-corrector (default); false: partial manifests (Argo path)
  schedule: "*/15 * * * *"
  waitTimeoutSeconds: 240
```

Set-once enforcement (conditional-write hook pair). With at least one non-null count, a `post-install,post-upgrade` hook
Job waits a bounded time (`replicas.waitTimeoutSeconds`, `activeDeadlineSeconds` = wait + 30) for each managed
Deployment — the Deployments are operator-created operands that do not exist until the rhods-operator reconciles the
`DataScienceCluster` — then read-modify-writes `spec.replicas` to the configured count, carrying the live
`metadata.resourceVersion` with a bounded 409 retry. The first write records the Deployment's pre-existing count in a
proof annotation (`openshift-ai/replicas-prior`) on the Deployment itself; the recorded prior is never re-baselined
while the annotation survives, and writes are by-value idempotent. The operator's own reconciles and a CronJob
correction from this chart do not re-record (a restore always goes to the first recorded prior). A `pre-delete` hook
restores the recorded priors and clears the annotations: a prior recorded as `unset` (the Deployment carried no
`spec.replicas` field when the chart first managed it) removes the field again. Deployments without the proof annotation
are never touched, and the Deployments themselves are never release manifests — uninstall never deletes them. Removing a
count from management (`dashboard: 1` → `dashboard: null`) does not restore its prior: only uninstall walks the recorded
values back, so un-manage a component deliberately (restore the count manually first, or accept the persisted override).

First-install timing: setting counts on the first install of this chart is representable but racy — the hook waits only
`replicas.waitTimeoutSeconds` (default 240s, `activeDeadlineSeconds` wait + 30) for the operator to deploy the operands,
and a fresh `DataScienceCluster` reconcile can exceed that, failing the install. Prefer installing without managed
counts first and adding them on a follow-up upgrade, or raise both `waitTimeoutSeconds` and the Helm `--timeout`.

Durability modes (`replicas.asCronJob`). The operator's live-replicas-wins merge means in-place reconciles preserve an
externally patched replica count, but anything that RECREATES a Deployment — OLM CSV bumps recreating operands at
manifest defaults (dashboard 2, operator 3), Argo adoption churn — reverts the count until something re-asserts it. Two
enforcement mechanisms exist for the configured counts:

- `asCronJob: true` (default): the chart renders a release-owned CronJob drift-corrector (in `redhat-ods-applications`
  with the rest of the replicas surface, `concurrencyPolicy: Forbid`, `replicas.schedule` controls the interval) that
  runs the same enforcement script on a schedule. A recreate reverts the count and loses the proof annotation; the next
  scheduled run re-baselines the recreated Deployment's count as the new recorded prior and re-asserts the configured
  count, so a revert is corrected within one interval. The CronJob is an ordinary release manifest any GitOps tool can
  own and watch. Schedule runs skip Deployments that do not exist (a removed or not-yet-reconciled component) instead of
  failing every interval.
- `asCronJob: false`: the chart ships literal patch-shaped Deployment manifests (`metadata.annotations` +
  `spec.replicas` only) carrying `argocd.argoproj.io/sync-options: ServerSideApply=true` pre-set for ArgoCD adoption,
  for consumers whose GitOps manages the Deployments directly. This mode is hazardous under plain Helm and Flux, and the
  chart only renders it when at least one count is managed (the nothing-to-ship composition fails at render). Hazards,
  documented deliberately because the mode is opt-in:
  - Under plain Helm, installing a partial Deployment manifest ADOPTS the pre-existing operator-created Deployment into
    the release — ownership of the whole object, not just the patched field. `helm uninstall` then deletes the entire
    Deployment (and its rollout cascades), not just the replica override. The manifests therefore carry
    `helm.sh/resource-policy: keep`, which makes Helm skip deletion of the object on uninstall and on value removal —
    the object survives for Argo (or the operator's recreate) to own. Residual Helm ownership labels on the kept object
    are harmless but visible.
  - Flux/SSA does not adopt whole objects the way Helm does, but it also cannot own a single field of an object it does
    not fully manage; manage these manifests through Argo or not at all.
  - The hook pair renders and runs at install/upgrade in both modes — the `asCronJob` choice selects the durability
    layer, not whether the hooks exist. The partial manifests ADD the Argo/SSA path on top of the hooks, and both write
    the same field: under plain Helm, the set hook and a partial manifest patch one Deployment in turn (the hooks win on
    their schedule). When no GitOps tool manages the Deployments, the CronJob mode is the alternative durability layer —
    it re-asserts the counts on a schedule without rendering release-owned Deployment manifests.
  - Uninstall in this mode does not restore the recorded priors unless the `pre-delete` hook runs (it does — the hook
    pair still renders in this mode) — but the kept Deployment persists with whatever count it had at uninstall.

Reconcile-fight caveats. The rhods-operator's deploy action merges live `spec.replicas` into its desired state, so
in-place reconciles preserve an externally patched count ("live always wins") — EXCEPT for Deployments annotated
`opendatahub.io/managed-by-odh-operator: "true"`, for which the preservation branch is skipped. Whether a given RHOAI
release annotates the dashboard that way is release-specific; verify against the live Deployments before trusting either
durability mode on a real cluster. Recreate events (OLM CSV bumps, operator upgrades) revert counts to manifest defaults
regardless of that annotation — this is the observed behavior the durability layer exists to correct.

Uninstall contract. The Deployments are never chart-owned in either mode: with the CronJob mode, uninstall runs the
`pre-delete` restore hook (recorded priors restored under proof, annotations cleared, CronJob and hook plumbing removed)
and nothing else touches the Deployments; with the partial-manifests mode, `helm.sh/resource-policy: keep` leaves the
patched Deployments in place after the same restore.

DataScienceCluster readiness wait
---------------------------------

The chart blocks every install and upgrade on the readiness of the `DataScienceCluster` it renders: a `dsc-wait` hook
family renders one `post-install,post-upgrade` Job (in `redhat-ods-applications`, like the other hook surfaces) whose
script polls `DataScienceCluster/default-dsc` until its `status.phase` reads `Ready`, bounded by `dscWaitTimeoutSeconds`
(default 300; the Job's `activeDeadlineSeconds` is this + 30). The hook is a pure wait — it writes nothing and deletes
nothing; readiness is the operator's reconcile outcome, and RBAC is a single `get` on
`datascienceclusters.datasciencecluster.opendatahub.io` restricted to resourceName `default-dsc`. A negative
`helm.sh/hook-weight` runs it before the chart's other post-install hooks, so their own CRD-wait budgets start only
after the DataScienceCluster has converged instead of burning while it reconciles. The wait window starts at the
DataScienceCluster's creation (the release applies it before hooks run), so the deadline bounds the operator's
fresh-cluster reconcile; the helm `--timeout` must exceed the hook deadline (plus the other hooks' budgets) — an install
whose `--timeout` is shorter than a hook deadline fails on the helm timeout before the hook's own diagnostics can
surface. `--timeout 10m` covers the defaults with headroom (the umbrella example's install commands carry it).

On timeout the hook dumps the last-observed DataScienceCluster status snapshot (phase, conditions, component states) to
the Job log and exits 1, failing the release: the owner's automation then treats the deployment as not-deployed, and
re-running the install recreates the hook (`before-hook-creation`) and waits again. A failed Job persists — the
hook-succeeded delete policy removes the Job only when the wait succeeds — so the diagnostics survive the failure:
`oc logs job/<release>-dsc-wait-<hash> -n redhat-ods-applications`. The rendered NOTES carry the same guidance from a
render-time `lookup`: a not-yet-Ready DataScienceCluster is reported with its phase and failing conditions, anchored to
the start of the operation (the state is captured before hooks run, so a successful install has since converged — verify
with `oc get dsc default-dsc`); on a first install, where the object does not exist at render time, the NOTES state that
this release creates it and the wait then blocks until Ready; a Ready-at-render install prints nothing.

Operand configuration hooks
---------------------------

The `DataScienceCluster` is the counterpoint to the hook-converged objects below: the chart renders and owns it as
release content. The operator never creates the `DataScienceCluster` itself, so a release manifest of it collides with
nothing; it is a fixed-name cluster singleton, so exactly one release of this chart deploys per cluster; and release
ownership is what gives gitops consumers DSC health/status tracking.

Five product objects can never be release manifests of this chart: `OdhDashboardConfig`, `MLflow`, the `Auth` singleton,
the `DSCInitialization/default-dsci` singleton, and the `odh-segment-key-config` ConfigMap. The first four have custom
resource definitions that come into existence only after the rhods-operator reconciles the `DataScienceCluster` (and
some only after the owning component deploys), and the segment-key ConfigMap deploys with the dashboard; the operator
also creates `default-dsci` itself at startup, so a release manifest of it collides with the operator-created object on
every install. The chart configures them through conditional-write hook Jobs instead — bounded wait for the CRD to be
established (or the operator-created object to appear), then a read-modify-write merge patch carrying the live
`metadata.resourceVersion` with a bounded 409 retry. Three hook families render in `redhat-ods-applications`, the
product's canonical operand namespace where their targets live (see the install section's placement note):

- **dashboard-config** (`OdhDashboardConfig/odh-dashboard-config`): a `post-install,post-upgrade` set hook waits for the
  `odhdashboardconfigs.opendatahub.io` CRD, then creates the object — recording a chart-created proof annotation
  (`openshift-ai/chart-created`) — or converges the live object's spec by value when it already exists. The dashboard
  backend creates a default `OdhDashboardConfig` when absent, so a pre-existing object is normal: the hook converges it
  but never annotates it. A `pre-delete` hook deletes the object on uninstall only under the proof annotation.
- **mlflow** (`MLflow/mlflow`): the same create-or-converge pattern against the `mlflows.mlflow.opendatahub.io` CRD,
  which the `mlflowoperator` component establishes, plus the matching pre-delete proof-gated delete hook. Only the set
  hook is gated by `mlflow.create` — the delete Job and its supporting resources render unconditionally, so an upgrade
  that disables management (`--set mlflow.create=false`) after the chart created the operand still removes it on
  uninstall.
- **operator-configs** (`Auth/auth` + `DSCInitialization/default-dsci` + ConfigMap `odh-segment-key-config` + ConfigMap
  `workload-variant-autoscaler-saturation-scaling-config`): all four objects are operator-created — the rhods-operator's
  DSCInitialization controller creates the cluster-scoped `Auth` singleton (`auth`, no namespace), the operator creates
  the cluster-scoped `DSCInitialization/default-dsci` singleton at startup (before any `DataScienceCluster` exists), the
  segment-key ConfigMap deploys with the dashboard, and the WVA operator's bundle deploys the saturation-scaling
  ConfigMap — so the chart renders none of them as release manifests and uninstalls delete no operator-owned object. The
  only exception is proof-gated: when the hook itself creates the absent WVA ConfigMap under the chart-created proof
  annotation, the family's `pre-delete` hook deletes that chart-created instance on uninstall. Three surfaces (Auth,
  DSCInitialization, segment-key ConfigMap) converge by value only: the hook waits bounded for each object to appear,
  then patches the chart-managed fields — `spec.adminGroups`/`spec.allowedGroups` on the Auth singleton (adminGroups
  pinned to `rhods-admins`, allowedGroups from `userGroups`), the `dataScienceClusterInitialization` spec fields on the
  DSCInitialization singleton (whole-block passthrough — by default the `spec.monitoring` block), and
  `data.segmentKeyEnabled` from `enableUserTelemetry` on the segment-key ConfigMap. The WVA ConfigMap is the remaining
  outlier: it is not waited for, and an operator-deployed instance carries no proof and is only ever converged by value.
  When it is present, its `wvaOverrides` data keys are converged by value (each entry becomes a data key carrying the
  value as YAML text); the section is value-gated and skips entirely without configured overrides.

Patch semantics for all three families: fields the chart's payload carries are set by value on every install/upgrade;
fields it omits are left untouched; an explicit `null` inside the configured values (`dashboardConfig`, `mlflow.spec`,
`dataScienceClusterInitialization`) removes a field. Writes are by-value idempotent — a converged object produces no
patch.

RBAC is resource-name-scoped per object (get/patch; delete for the pre-delete hooks; CRD `get` for the bounded waits).
The one exception is `create` on `odhdashboardconfigs`, `mlflows`, and — when `wvaOverrides` is configured — core
`configmaps`: RBAC cannot scope `create` by name, so each of those grants lives in its own unscoped rule — broader than
the rest of the surface. They exist because the set hooks must create the objects when no default exists yet, and they
are called out here per the chart's ownership discipline; the core-`configmaps` grant renders only when the WVA section
is configured, so an install without `wvaOverrides` carries no unscoped create at all.

Reconcile-fight caveats. These are explicitly configured fields, so the chart converges them by value without the
foreign-value STOP other hook surfaces apply — and the operator can write the same fields back at any time: the platform
controllers reconcile the `Auth` singleton and the `DSCInitialization` singleton, and the dashboard's own
cluster-settings actions rewrite `data.segmentKeyEnabled` directly (the UI tracking toggle). Between hook runs the
operator's value wins; the chart's convergence re-runs on every install/upgrade.

Composition validation: a hook surface that waits for a component's custom resource definitions cannot succeed when the
`DataScienceCluster` config removes that component — the CRDs never establish and the Job burns its full wait budget
failing the install. The chart fails the render instead, naming both keys, when `mlflow.create` is enabled while
`dataScienceCluster.components.mlflowoperator.managementState` is explicitly not `Managed`, or when the
`dashboard-config` hook renders while `dataScienceCluster.components.dashboard.managementState` is explicitly not
`Managed`. An explicitly configured component entry whose `managementState` is anything but `Managed` fails; an absent
entry or a `DataScienceCluster` the chart does not render (`dataScienceCluster.create: false`) is left to the operator.

Uninstall contract:

- `OdhDashboardConfig` and `MLflow` are deleted on uninstall only when the chart-created proof annotation proves the set
  hook created them. An object the chart merely converged (dashboard-default or otherwise pre-existing) persists,
  retaining the last-converged spec values.
- The `Auth` singleton, the `DSCInitialization/default-dsci` singleton, and `odh-segment-key-config` are never deleted:
  the operator owns all three, and they persist with the last-converged values. The WVA saturation-scaling ConfigMap is
  the exception: the operator owns an instance it deployed itself (it carries no proof annotation and persists with the
  last-converged values), while an instance the set hook created (absent at hook-run time, under the proof annotation)
  is deleted on uninstall.
- The `DataScienceCluster` release manifest is deleted by Helm on uninstall; the operator's component teardown governs
  everything it created.

First-install timing: a fresh cluster's `DataScienceCluster` reconcile is bounded by the DSC-readiness wait hook
(`dscWaitTimeoutSeconds`, default 300), which runs before the chart's other hooks — so their bounded waits
(`operandHookWaitTimeoutSeconds`, default 240; each hook Job's `activeDeadlineSeconds` is this + 30) start only after
the operator has caught up. A failed hook fails the install — pass `--timeout 10m` on the first install of a fresh
cluster (the DSC-wait deadline plus the remaining hooks' budgets must fit inside it), or re-run `helm upgrade --install`
after the operator catches up. Upgrading a release installed by a pre-hook chart revision (which owned these objects as
release manifests) deletes the old release-manifest objects and lets the hooks recreate/converge them; the operator
reconciles through the transition.

Gateway classes
---------------

The chart does not render a `GatewayClass`. Both Gateways reference `data-science-gateway-class` by default — enabling
the OpenShift AI `aigateway` component installs that class (via its own `GatewayConfig` controller), so a fresh Helm
install of this chart simply references it. The class name stays configurable per gateway via
`gateways.<gateway>.gatewayClassName` for independent consumers; each Gateway's OpenShift Route backend Service is
derived as `<gateway-name>-<gatewayClassName>` to match the generated gateway Service, including class overrides.

Namespace attachment
--------------------

Each Gateway authorizes Route attachment with a `routeNamespaceSelector` LabelSelector (defaults in `values.yaml`:
`matchLabels: {maas-gateway-access: "true"}` for `maasDefaultGateway`, `{openshift-ai-inference-access: "true"}` for
`openshiftAiInference`). Administrators label the explicitly authorized routing namespaces — Helm does not render or
patch Namespaces, and a selector that resolves empty fails at render time because it would select all namespaces. Helm
coalescing makes the chart-defined default sticky: a user-supplied empty map (`{}`) coalesces back to the `values.yaml`
default rather than clearing it, and nulling the default `matchLabels` leaf deletes it, leaving a selector that fails at
render time. The selector is namespace-wide authorization: it does not isolate traffic from other route authors inside
an allowed namespace.

Gateway deployment settings
---------------------------

Each gateway accepts a `replicas` override (default `null`, which omits the field and keeps the operator default). The
override is applied through the release-verified ConfigMap deployment overlay (`spec.replicas` strategic-merge patch on
the generated gateway Deployment) — it is not written into the Gateway spec, and the chart does not manage the generated
Deployments. Actual runtime replica persistence is not validated by this chart's tests. The inference Gateway's
ConfigMap and its `infrastructure.parametersRef` render independently of `useRoute` (which controls Service/Route
behavior only).

MaaS database wiring
--------------------

**Breaking change in 0.5.0:** the `maasDb.create`/`maasDb.secretName` values are removed, and the chart no longer
declares the `postgres-cluster` dependency — the co-located CNPG mode is gone. The database is a standalone
`postgres-cluster` release (peer infrastructure, installed into its own namespace with `--create-namespace`, e.g.
`redhat-ai-gateway-database`) or any other PostgreSQL 14+ endpoint reachable from the cluster — the product never ships
a database. **An in-place upgrade of a release carrying `maasDb.create: true` (chart versions ≤0.3.3) destroys the MaaS
subscription database:** the upgrade deletes the co-located CNPG `Cluster` from the release manifest and CNPG
garbage-collects its PVCs. Before such an upgrade, either restore the data into the standalone `postgres-cluster`
release (a CNPG snapshot or `pg_dump`) or deliberately set `helm.sh/resource-policy: keep` on the `Cluster` to preserve
it. Re-express the wiring through one of the two modes below.

The chart never provisions a database. It only WIRES one into RHOAI MaaS: the Secret `maas-db-config` (key
`DB_CONNECTION_URL`) — rendered into `redhat-ods-applications` for `wiring: connection`, from which the product's
startup migration delivers it to where maas-api reads it; written directly into the product-created infrastructure
namespace for `wiring: externalCluster` (see "The wiring ownership model" below). Both wiring modes gate on the DSC's
`aigateway.modelsAsAService` being `Managed` AND `maasDb.wiring` differing from `none`. **`wiring: none` (the default)
renders nothing for maas-db: with MaaS Managed and no wiring, maas-api has no database connection and crash-loops until
the wiring is completed** — complete the wiring in the same install that enables MaaS. When wiring appears to do
nothing, check the DSC first: the wiring values are silently inert unless the DSC's `aigateway.modelsAsAService`
component is `Managed`.

Both mode blocks may be filled in simultaneously — `wiring` selects the one that renders, and the other block is inert.
Render-time validation enforces the selected mode's fields (an incomplete endpoint or Cluster reference fails the
render, as does an unknown `wiring` value) so an invalid composition fails loudly instead of reaching a cluster.

Mode 1 — explicit connection (`wiring: connection`)
---------------------------------------------------

The chart renders the `maas-db-config` Secret directly as a release manifest in `redhat-ods-applications`, composing
`DB_CONNECTION_URL` from the `maasDb.connection` values
(`postgresql://<user>:<password>@<host>:<port>/<database>?sslmode=<sslmode>`):

```yaml
maasDb:
  wiring: connection
  connection:
    host: pg.database-ns.svc
    port: 5432
    user: maas
    password: change-me
    database: maas
    sslmode: require
```

The values are used verbatim (no URL-encoding) — percent-encode special characters in the password if it carries any.
Mode 1 delivers through the product's startup migration: the release-manifest Secret applies before the
DataScienceCluster reconciles, so a starting maas-controller sees the source at its startup. If MaaS was enabled earlier
and the maas-controller is already running, that migration does not re-fire — use Mode 2 (which wires regardless of the
controller's state) or the RHOAI documentation §1.5 manual procedure instead.

Mode 2 — CNPG Cluster reference (`wiring: externalCluster`)
-----------------------------------------------------------

The chart renders the externalCluster wiring hook pair in `redhat-ods-applications`: the `create-maas-db-config` wiring
Job (a `post-install,post-upgrade` hook, recreated on re-runs via `before-hook-creation`) and the
`delete-maas-db-config` walk-back Job (a `pre-delete` hook), referencing a CNPG Cluster — for example one the
postgres-cluster chart deploys, standalone or as a subchart of a composing release:

```yaml
maasDb:
  wiring: externalCluster
  externalCluster:
    namespace: redhat-ai-gateway-database # the CNPG Cluster's namespace
    name: maas-postgres # the Cluster name → Secret <name>-app
```

The wiring Job reads the Cluster's `<name>-app` bootstrap secret from `externalCluster.namespace`, preferring the
**`fqdn-uri` key** — the absolute form, resolvable from any namespace; the plain `uri` key is the short-name form, which
only resolves inside the DB namespace, so an absent `fqdn-uri` falls back to `uri` with a logged warning. It then waits
bounded for the product-created infrastructure namespace and writes the target Secret directly into it — see "The wiring
ownership model" below. The URI is delivered through the create payload file, and the convergence patch carries it as an
argv argument via the shared conditional-write engine — container-local, non-root, and no more visible to an observer
than reading the secret itself; the Job validates the payload only (non-empty, decodable), not URI grammar or credential
validity. Only a missing named secret or namespace is retried — Forbidden, unauthorized, and transport errors fail
immediately.

The single bounded wait budget (`maasDb.waitTimeoutSeconds`, default 300; the Job's `activeDeadlineSeconds` is
this + 30) covers both waits together: the source secret's appearance and the infrastructure namespace's existence.
Longer configured waits need a matching Helm `--timeout`. On timeout the Job fails loudly and its log names the wait
that exhausted the budget. Re-running `helm upgrade` re-runs the hook — that IS the recovery path, both for a wait
timeout and for a lost or stale target Secret.

The wiring ownership model
--------------------------

The chart OWNS the target: it writes `maas-db-config` (`DB_CONNECTION_URL`, the same content shape the product expects)
into the infrastructure namespace (`MaasTenantConfig.status.infraNamespace`, default `redhat-ai-gateway-infra`) itself,
recording the chart-created proof annotation at creation and converging by value through the conditional-write engine's
contract (read-modify-write carrying `metadata.resourceVersion`, bounded 409 retry, by-value idempotence — a converged
target produces no patch on re-runs). This is the RHOAI-documented manual recovery (§1.5) automated. The product's
startup migration (`migrateMaaSDBSecretToInfraNamespace`) is a documented no-op: it fires only at maas-controller
startup when the source secret is present in `redhat-ods-applications` and the target is absent, and never re-fires —
with this model the source never exists there, so the controller skips with its "assuming fresh install" log and
maas-api self-heals (it re-reads the Secret on every retry loop) once the hook writes the target. A pre-existing target
the chart did not create (for example a copy the product's startup migration delivered, or one from the RHOAI manual
procedure) is converged by value but never annotated.

Ordering: the wiring Job carries a positive `helm.sh/hook-weight` (5) so it runs after every other post-install hook —
dsc-wait (weight −5) blocks the release until the DataScienceCluster reports Ready, the remaining hooks run at the
default 0, and the wiring runs last. The product creates the infrastructure namespace during the DSC reconcile, so by
DSC Ready it exists; the weight buys maximal slack before the bounded namespace-wait starts, and the wiring is
independent of every other hook in the chart, so last position is free.

RBAC is one ClusterRole/ClusterRoleBinding bound to the hook ServiceAccount — cluster-scoped, because neither namespace
is guaranteed to exist when this chart applies: the target namespace is product-created (a Role in it cannot be used),
and the source namespace is whatever `maasDb.externalCluster` points at:

- secrets `get`/`patch`/`delete` with `resourceNames: [maas-db-config]` — the target management (delete drives the
  pre-delete walk-back). A name-scoped secret rule matches the name in ANY namespace — the cross-namespace reach by name
  is what the product-created target requires
- secrets `create`, unscoped — **`create` is the one grant RBAC cannot scope by name** (the Kubernetes invariant), and
  server-side apply cannot narrow it either: the API server treats an apply to a missing object as a create and runs a
  separate `create` authorization check (see the Kubernetes Server-Side Apply documentation, "Access control and
  permissions"), so patch-only grants reject the create regardless of `resourceNames`. It cannot be namespace-scoped
  either, because the target namespace may not exist at apply — so this grant is cluster-wide on secrets. It is called
  out here per the chart's ownership discipline
- secrets `get` with `resourceNames: [<name>-app]` — the source read, name-scoped (cross-namespace by name)
- namespaces `get` with `resourceNames: [<infraNamespace>]` — the bounded namespace wait

Uninstall contract
------------------

- Mode 1: the `maas-db-config` Secret is a release manifest — `helm uninstall` deletes it. The product's
  infrastructure-namespace copy persists (the maas-controller created it), so the wiring SURVIVES the platform
  uninstall; a later re-install re-creates the release-owned Secret identically.
- Mode 2: the target Secret is written by the wiring hook, not rendered as a release manifest — uninstall runs the
  `delete-maas-db-config` pre-delete hook, which deletes the target ONLY when its chart-created proof annotation proves
  the chart created it (a product-migrated or otherwise foreign copy is left in place; a missing target is a no-op).
  Uninstall also removes the hook Jobs, the ServiceAccount, the script ConfigMap, and the
  ClusterRole/ClusterRoleBinding. Tearing down the platform itself (the DataScienceCluster) cascades the consumers: the
  product-created infrastructure namespace and the workloads in it go with the DSC.
- Disabling the wiring (`wiring: none`) before uninstalling leaves a chart-created target in place: the walk-back
  plumbing renders only with the surface. Re-enable the wiring for the uninstall to walk the target back.

EvalHub namespace layout
------------------------

The EvalHub operand renders in `redhat-ods-applications` by chart design. The tenant namespace (default
`evalhub-tenant`) carries two labels, each satisfying a separate contract:

- `evalhub.trustyai.opendatahub.io/tenant: "true"` — the TrustyAI Operator's tenant marker: its presence provisions the
  tenant's job ServiceAccounts, RoleBindings, and service-CA ConfigMap
- `opendatahub.io/generated-namespace: "true"` — the NetworkPolicy workaround the RHOAI 3.5 Evaluating AI systems
  documentation (§2.3 and §2.28) prescribes for an EvalHub server in `redhat-ods-applications`: that namespace carries
  NetworkPolicies restricting cross-namespace traffic, and the evaluation Job's sidecar can only reach the server from a
  namespace carrying this label (the documentation's preferred alternative is a dedicated server namespace, which this
  chart does not parameterize)

The Evaluating AI systems chapter of the RHOAI 3.5 documentation is the authority for this layout.

EvalHub tenant credential job
-----------------------------

With `evalhub.create: true` AND `evalhub.tenant.create: true`, the chart renders the `update-secret-minio` Job in the
tenant namespace as a `post-install,post-upgrade` Helm hook (recreated on re-runs via `before-hook-creation`); its
ServiceAccount, RoleBinding, script ConfigMap, Namespace, and DSPA stay ordinary release resources. A failed hook
affects release status. The Job waits up to `evalhub.tenant.waitTimeoutSeconds` of wall-clock time for the
product-created `ds-pipeline-s3-dspa` Secret to appear, then fails without mutating anything. Only a missing named
secret is retried — Forbidden, unauthorized, and transport errors fail immediately — and timeout diagnostics name both
the namespace and the secret. The Job reads the secret's `accesskey`/`secretkey` keys, rejects a missing key, invalid
base64, or empty/whitespace-only content before writing anything, and decodes them into private pod files (preserving
literal quotes, backslashes, and newlines) feeding the five `AWS_*` keys into
`oc set data secret/ds-pipeline-s3-dspa --from-file=<key>=<file>`. The CLI encodes the changed data map and patches only
those keys — unrelated Secret keys, labels/annotations, and ownership are preserved — and credentials never appear in
command arguments or diagnostics. This validates the payload only; it does not verify credential validity. The Job has
`backoffLimit: 3` and `activeDeadlineSeconds: waitTimeoutSeconds + 30`; longer configured waits need a matching Helm
`--timeout`.

Helm 4 note: a plain `helm upgrade` defaults to `hookOnly` waiting, whose deletion waiter is a no-op, so
`before-hook-creation` alone does not guarantee race-free Job name reuse while an old hook Job is still terminating.
Explicit `--wait=watcher` (or bare `--wait`) or `--wait=legacy` provides deletion waiting, but also waits for normal
release resources to become Ready before the post-hook executes. The installing identity — not the Job's `patch-secret`
ServiceAccount — needs Job delete/get/create rights in the tenant namespace, plus the relevant list/watch permissions
for watcher waits. `--no-hooks` skips credential configuration and is not an equivalent deployment mode. Helm does not
directly uninstall hook Jobs; tenant Namespace deletion collects them. Helm rollback does not revert Secret side
effects, and rollback to a pre-hook chart revision can encounter the existing hook Job. No invocation is promised
race-free; real-cluster upgrade timing, migration, and rollback behavior are not validated by this chart's tests.

Values
------

Real defaults live in `values.yaml` and are overridable by the consumer. Notable keys:

- `dataScienceCluster.components` — the full 14-component management-state matrix; pass an empty map to render a bare
  `spec: {}`. Kueue queue-name fields (`defaultClusterQueueName`/`defaultLocalQueueName`) are only effective when
  `kueue.managementState` is `Unmanaged`, so the default `Removed` entry carries no queue names
- `dashboardConfig` — free-form `OdhDashboardConfig` spec passthrough, converged by the dashboard-config hook (never a
  release manifest); representative commented examples in `values.yaml` cover `modelAsService`, `disableLLMd`, and
  `gpuaas` alongside the established flags
- `operandHookWaitTimeoutSeconds` — bounded wall-clock wait (default 240) shared by the operand configuration hook Jobs
  for CRD establishment and operator-created object appearance; each hook Job's `activeDeadlineSeconds` is this value
  plus 30. Must be a positive integer (validated at render time)
- `enableUserTelemetry` (default `false`) — converged by the operator-configs hook onto the operator-created
  `odh-segment-key-config` ConfigMap; must be a boolean (validated at render time, since the payload stringifies the
  value and a null or string would render invalid text); the dashboard's own tracking toggle rewrites the same key
  between hook runs
- `wvaOverrides` — optional data-key overrides converged by the operator-configs hook onto the operator-shipped
  `workload-variant-autoscaler-saturation-scaling-config` ConfigMap in `redhat-ods-applications` (never a release
  manifest): each entry becomes a data key carrying the value as YAML text. The section is value-gated — without
  configured overrides the hook skips it entirely; with them, an absent ConfigMap (WVA component not deployed yet) is
  created under the chart-created proof annotation and walked back on uninstall, while an operator-deployed instance is
  only ever converged. The WVA operator can rewrite the same keys between hook runs
- `userGroups` — allowed groups converged onto the operator-created `Auth` singleton by the operator-configs hook
- `genAiStudioConfig.aiAssetCustomEndpoints` — custom-endpoint config for the Gen AI Studio asset surface
  (`externalProviders`/`clusterDomains`); commented example in `values.yaml`
- `globalMLflowNamespaces` — DSC spec-level list of namespaces where MLflow deployments are allowed (Tech Preview);
  pairs with the `mlflowoperator` component. Commented example in `values.yaml`
- `dataScienceClusterInitialization` — spec fields converged onto the operator-created `DSCInitialization/default-dsci`
  singleton by the operator-configs hook (never a release manifest — the operator creates the singleton itself at
  startup). The commented example in `values.yaml` shows the optional `monitoring.traces` block (`exporters`,
  `sampleRatio`, `storage` — `storage.size` is required for traces) and `monitoring.alerting` alongside the metrics
  storage defaults
- `gateways.maasDefaultGateway` / `gateways.openshiftAiInference` — Gateway plumbing with `hostname` override support,
  certificate/Route selection (`useRoute` vs `certificate.create`), the referenced `gatewayClassName`, the
  `routeNamespaceSelector` namespace authorization, and the `replicas` deployment overlay (null omits the patch field)
- `maasDb` — MaaS database wiring (see the "MaaS database wiring" section above for both modes, the wiring ownership
  model, and the uninstall contract): `wiring` selects the mode — `none` (default, renders nothing — with MaaS Managed
  and no wiring, maas-api crash-loops until wired), `connection` (the explicit endpoint block `host`, `port` (default
  5432), `user`, `password`, `database`, `sslmode` (default `require`) composes the release-manifest Secret), or
  `externalCluster` (a CNPG Cluster reference by `namespace` and `name` — the wiring hook reads that Cluster's
  `<name>-app` secret). Both mode blocks may be filled in simultaneously; `wiring`
  selects the one that renders. The selected mode's fields are validated at render time, as is
  `maasDb.waitTimeoutSeconds` — the bounded wall-clock budget (default 300) shared by the externalCluster wiring hook's
  two waits, the source secret's appearance and the product-created infrastructure namespace's; the Job's
  `activeDeadlineSeconds` is this value plus 30. `maasDb.infraNamespace` (default `redhat-ai-gateway-infra`, the
  product's derived default) names the infrastructure namespace the wiring hook writes the target Secret into — override
  for deployments with a custom `MaasTenantConfig.status.infraNamespace`
- `kedaMetricsReader.create` — opt-in KEDA metrics-reader plumbing (default: `false`); only enable when WVA/KEDA is
  actually deployed
- `mlflow.create` / `evalhub.create` — `mlflow.create` defaults to `true`: the MLflow set hook manages the operand by
  default (the MLflow object is created/converged by a hook, never a release manifest), and setting it to `false` stops
  the set hook while the matching pre-delete proof-gated plumbing renders unconditionally; `evalhub.create` (default
  `false`) gates the EvalHub release manifest with free-form `spec` passthrough. The EvalHub surface needs TrustyAI CRDs
  that establish only after the same install's `DataScienceCluster` reconciles, so a fresh install with
  `evalhub.create: true` fails atomically: install first with `evalhub.create: false`, then enable it on a follow-up
  `helm upgrade --install` (the documented recovery for a failed install).
- `evalhub.tenant.waitTimeoutSeconds` — bounded wall-clock wait (default 240) for the product-created
  `ds-pipeline-s3-dspa` secret before the `update-secret-minio` credential Job fails; the Job's `activeDeadlineSeconds`
  is this value plus 30. Must be a positive integer (validated at render time)
- `hardwareProfiles` — one `HardwareProfile` per entry (CPU/Memory/GPU identifiers, Node or Queue scheduling). A
  Queue-type profile (`type: Queue`) must set `kueue.localQueueName` naming an existing LocalQueue in the profile's
  namespace (default: `redhat-ods-applications`); rendering fails otherwise, since a missing LocalQueue reference
  produces a non-functional profile that stalls workloads inadmissible
- `replicas` — replica management for the `rhods-dashboard`/`rhods-operator` Deployments (all components default `null`
  = hands-off): per-component counts (`dashboard`/`operator` — explicit 0 is managed, presence-aware), `asCronJob`
  (default `true`: CronJob drift-corrector; `false`: patch-shaped partial Deployment manifests with server-side-apply
  annotations for the Argo path — README-documented hazards, fails at render with no managed counts), `schedule`
  (default `*/15 * * * *`), and `waitTimeoutSeconds` (default 240; the set Job's `activeDeadlineSeconds` is this + 30;
  must be a positive integer, validated at render time). Requires the rhods-operator to be installed first — the managed
  Deployments do not exist before it deploys the operands. See the "Replica management" section above for the full
  enforcement, durability, and uninstall contract
