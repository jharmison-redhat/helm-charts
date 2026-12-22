kuadrant
========

A chart to install and configure a basic Red Hat Connectivity Link deployment: the `Kuadrant` custom resource, a
hardened `Authorino` instance (three replicas, cluster-wide configuration watch, a 32MiB evaluator cache, listener TLS),
the OpenShift serving-certificate-backed authorization Service, a restart Job that waits for the Kuadrant operator's
CSVs and restarts the operator pods so the operand controllers pick up their configuration, and a conditional-write hook
pair that applies the chart's resource posture (memory limits/requests and `GOMEMLIMIT`) to the operator-created
authorino Deployment.

The Red Hat Connectivity Link operator is NOT installed by this chart. It must already be installed before this chart is
deployed — it renders the `Kuadrant` and `Authorino` custom resources directly, and a plain `helm install` fails on the
missing CRDs otherwise. Use the `install-operators` chart for the operator install (see the `examples/maas-umbrella`
README for the full two-install flow).

Usage
-----

The chart performs the following:

- Renders a `Kuadrant` custom resource (gated by `kuadrant.create`) with free-form `spec` passthrough
- Renders an `Authorino` custom resource (gated by `authorino.overwrite`) with the hardened posture — `replicas: 3`,
  `clusterWide: true`, `evaluatorCacheSize: 32` — plus listener TLS backed by the `authorino-server-cert` secret and
  `oidcServer.tls.enabled: false` — the authorino-operator CRD requires both spec surfaces, while the RHOAI MaaS
  platform configuration enables TLS for the Authorino listener only (the Kuadrant operator's own auto-created Authorino
  CR disables the oidcServer TLS the same way; an empty `tls` object defaults enabled and fails reconcile without an
  OIDC certificate secret)
- Renders the full `authorino-authorino-authorization` Service (grpc 50051, http 5001) annotated for an OpenShift
  serving certificate (gated by `authorino.serviceTls`). The authorino operator would otherwise create this Service
  without the annotation, then tear the authorino Deployment down because the serving-certificate secret it needs can
  never appear; pre-creating the annotated Service breaks that cycle. The Service carries no selector — the operator
  adds its own (and its owner references) when it adopts the pre-existing Service on reconcile
- Renders a Namespace for the operand namespace when it differs from `operatorNamespace`
- Renders the restart plumbing: a ServiceAccount in the operand namespace, RoleBindings to `aggregate-olm-view` and
  `edit` in the operator namespace, the restart script as a ConfigMap, and the restart Job
- Renders the authorino-patch plumbing (gated by `authorino.overwrite` like the Authorino custom resource): a
  ServiceAccount in the operand namespace, a `Role` in the operator namespace scoped to `get`/`patch` on the `authorino`
  Deployment by resource name, the patch scripts as a ConfigMap, and the set/remove hook Jobs

The authorino Deployment is created and owned by the authorino-operator from the `Authorino` custom resource — it is
never a release manifest and outlives the release, so the chart's resource posture for it (the `resources` object and
`GOMEMLIMIT` on the `authorino` container, from `authorinoPatch` values — conservative by default, see the sizing
guidance below) is applied by a conditional-write hook pair on the repo's platform-object ownership rules:

- The set Job (`post-install,post-upgrade`) waits bounded for the Deployment to exist, then patches only the managed
  field surfaces by value. Each changed field's pre-existing value is recorded in the `kuadrant/authorino-patch` proof
  annotation on the Deployment — the earliest observed state wins, so re-patching after operator drift never loses the
  original prior. Foreign fields (image, args, probes, foreign env entries, other containers) are preserved in place;
  re-runs patch nothing unless the live values drifted from the chart's.
- The remove Job (`pre-delete`) restores the recorded priors and clears the proof annotation. A Deployment without the
  proof annotation was never configured by this chart and is left untouched; a surface without a recorded prior (the set
  hook never changed it) is likewise left untouched on the walk-back — objects are never modified without proof. The
  Deployment itself is never created or deleted by this chart — uninstalling the release deletes the `Authorino` custom
  resource, and the operator GCs the Deployment with it (the walk-back then finds nothing to restore). Uninstall leaves
  no annotation residue on any surviving object.

Sizing
------

The default authorino posture is deliberately conservative — memory limit 2Gi, request 1Gi, `GOMEMLIMIT=1800MiB` — to
fit general-purpose clusters. These numbers are first-principles sizing, not observed usage: no metrics-server ran in
the validation environment. They are anchored on the mechanism instead — the evaluator cache is fixed at 32 MB (the
thrash source the reference gitops deployment diagnosed) and Go's soft memory limit (`GOMEMLIMIT`) is what actually
controls the footprint, so `GOMEMLIMIT` sits just under the limit — 1800MiB of the 2048MiB limit, ≈87.9% — mirroring the
live-proven posture's 21GiB of 24Gi (exactly 87.5%), letting the GC trip before the hard cgroup limit. For multi-user
production scale, expand the posture via `authorinoPatch` values to the gitops-reference sizing — limits 24Gi, requests
8Gi, `GOMEMLIMIT=21GiB`. That reference deployment diagnosed chronic OOM at its own default posture under multi-user
load and hardened exactly these surfaces (`replicas`, `evaluatorCacheSize`, resources, `GOMEMLIMIT`), and the expanded
sizing is the posture live-proven on a real cluster (10/10 gateway completions; see Tested versions).
`examples/maas-umbrella/values.yaml` carries the expanded posture as the umbrella's values for its beefy-cluster target.

The restart Job runs as a `post-install,post-upgrade` Helm hook (recreated on re-runs via `before-hook-creation`), so it
re-runs on upgrades the way the source GitOps sync-wave behavior did. Its waits are bounded: each operator's CSV must
report `phase=Succeeded` within 120 seconds, and the operator Deployment's rollout must complete within 300 seconds — a
timed-out wait fails the Job. Operator readiness resolves through the package Subscription when one exists (the 1.4
shape); on RHC-L 1.5 the operator family consolidates into the single `rhcl-operator` CSV and the standalone package
Subscriptions and CSVs disappear, so an operator with neither is skipped as not separately installed, with the rhcl CSV
gate and the operator Deployment's rollout status carrying the health proof.

The release namespace is free — all resources, including the hook Jobs, live in the `kuadrant.namespace` operand
namespace (default `kuadrant-system`). Co-locating the release
(`helm install <name> charts/kuadrant -n kuadrant-system`) is tidy; the operand namespace must admit the root-running
restart Job. With default values the chart does not render the operand namespace — the `install-operators` ensure hook
creates it. The hook Jobs run as non-root — the platform's restricted SCCs assign the namespace's range UID to the
UID-less hook pods, which carry a restricted-compatible securityContext — so hardened namespaces work. The chart cannot
be installed into the `default` namespace: that namespace's configuration assigns no SCC, so the UID-less non-root proof
falls through to the stock image's root user and the hook pods are rejected.

Values
------

Real defaults live in `values.yaml` and are overridable by the consumer. Notable keys:

- `operatorNamespace` — namespace the restart Job's RBAC is bound in; must match the namespace the `rhcl-operator`
  Subscription was installed into (default: `kuadrant-system`)
- `kuadrant.create` — render the `Kuadrant` custom resource and the restart plumbing (default: `true`)
- `kuadrant.namespace` — namespace for the `Kuadrant`/`Authorino` resources and the restart Job (default:
  `kuadrant-system`)
- `kuadrant.spec` — free-form `Kuadrant` spec passthrough (default enables observability)
- `authorino.overwrite` — render the `Authorino` custom resource (default: `true`); only applies when `kuadrant.create`
  is also true — a hands-off chart never overwrites the Authorino resource of an existing RHCL deployment
- `authorino.serviceTls` — render the full `authorino-authorino-authorization` Service with the serving-cert annotation
  (default: `true`); like the Authorino custom resource, it also depends on `kuadrant.create` and `authorino.overwrite`
  — a hands-off chart renders neither. The Service is release content and is removed with the release at uninstall; the
  authorino operator GCs it regardless when the Authorino custom resource is deleted, so uninstall leaves no
  serving-certificate residue either way
- `authorino.spec` — free-form `Authorino` spec passthrough (defaults carry the hardened posture — `replicas: 3`,
  `clusterWide: true`, `evaluatorCacheSize: 32` — enable listener TLS against `authorino-server-cert`, and carry the
  CRD-required `oidcServer` surface with its TLS disabled, as the Kuadrant operator's auto-created CR does; the CRD
  requires both surfaces. Helm merges `spec` maps recursively, so an override only drops a surface by setting it to
  explicit `null` — such overrides fail at apply against the operator's CRD)
- `authorinoPatch.deploymentWaitTimeoutSeconds` / `authorinoPatch.deploymentPollIntervalSeconds` — bounded wait for the
  authorino-operator to create the authorino Deployment from the rendered custom resource, in seconds: the deadline and
  the poll interval between checks (defaults: 120, 5). The set Job's `activeDeadlineSeconds` covers the wait plus a 60s
  margin for the conditional write's bounded conflict-retry rounds — 180s at the defaults
- `authorinoPatch.resources` — the container `resources` object the set hook applies by value to the `authorino`
  container (default: limits 2Gi, requests 1Gi — conservative first-principles sizing, see the sizing guidance above).
  The whole object is one managed surface: its pre-existing value is recorded in the proof annotation and restored
  wholesale on uninstall
- `authorinoPatch.env` — env entries the set hook applies to the container's `env` list, matched by `name` (default:
  `GOMEMLIMIT=1800MiB`). Each managed name's pre-existing entry is recorded in the proof annotation; foreign entries are
  preserved in place, and a recorded prior (or a recorded absence) is restored on uninstall
- `restart.csvReadyTimeoutSeconds` / `restart.csvReadyPollIntervalSeconds` / `restart.rolloutTimeoutSeconds` — bounded
  waits for the restart hook, in seconds: the per-operator CSV readiness deadline, the poll interval between readiness
  probes, and the `oc rollout status` timeout for the operator deployment (defaults: 120, 5, 300). The restart Job's
  `activeDeadlineSeconds` covers the hook's worst case: four operators waiting up to the CSV deadline each (4×120s), the
  rollout timeout, plus a 30s margin — 810s at the defaults
- `global.toolsImage` — image for the hook Job containers (must carry the `oc` CLI and `jq`)

Tested versions
---------------

Chart 0.1.4 was live-validated on 2026-12-15 against the Red Hat Connectivity Link v1.4.3 operator family (the
`rhcl-operator` and authorino-operator CSVs installed by the `install-operators` chart into `kuadrant-system`). The
install reconciled both custom resources — the `Authorino` instance reached `Ready`/`Provisioned` and the
`authorino-server-cert` serving certificate was issued about a minute after install — and enforcement verified end to
end: the MaaS gateway's AuthPolicy flipped to `Enforced=True` and the platform's `MaaSAuthPolicy` and
TokenRateLimitPolicy objects reached `Ready` seconds after install, with the authorino operator adopting the pre-created
annotated Service (no `FailedCreate` events, no duplicate Service). Chart 0.1.4 is content-identical to 0.1.3 apart from
the version and README bump: the enforcement flips, the serving-certificate issuance, and the Service adoption above
were gathered on the standalone 0.1.3 install, and the umbrella's revision-2 upgrade exercised the 0.1.4 content live —
re-creating the custom resources under umbrella ownership with enforcement re-flipped and purely-additive drift.

Chart 0.2.0's hardened posture was live-validated on 2026-12-16 against the Red Hat Connectivity Link v1.5.1 operator
family (`rhcl-operator.v1.5.1` via the `stable-1.5` channel; the 1.5 operator family consolidates into the single
`rhcl-operator` CSV, so the standalone authorino/dns/limitador Subscriptions and CSVs disappear — the restart hook skips
their readiness waits and gates on the rhcl CSV instead). The hardened `Authorino` custom resource applied (three
replicas, `clusterWide: true`, `evaluatorCacheSize: 32`), and the authorino-patch set hook completed on the first run —
the operator-created `authorino` Deployment received the 24Gi/8Gi memory resources and `GOMEMLIMIT=21GiB` (the expanded
gitops-reference sizing, applied as deployment values because the chart's defaults are conservative) with the
`kuadrant/authorino-patch` proof annotation recording the true priors (empty resources, no GOMEMLIMIT). The
post-hardening completion sample through the MaaS gateway returned 10/10 HTTP 200 (zero bare-503s, baseline 4/10) with
zero `wasm_fail_stream` occurrences on the serving gateway pods, and the authorino hardening survived the operator churn
of the operator-family upgrade intact. One 1.5-era gateway failure mode was observed and is operator-side: the gateways
fetch the wasm shim remotely from the operator's `kuadrant-operator-wasm` service, and a gateway pod that starts while
that service is unreachable exhausts its fetch retries and serves `wasm_fail_stream` bare-503s for its whole lifetime
until recreated. The remove hook's walk-back is not live-validated in this pass (no uninstall was run).
