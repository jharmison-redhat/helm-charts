# maas-models

MaaS payload for the **models release stage** of the RHOAI 3.5 + MaaS split flow (operators → DB standalone → platform →
models): the MaasTenantConfig configuration hook and the LLMInferenceService router-route config preset. This chart owns
no database and no platform wiring — those live with the platform release.

## Prerequisites

- The platform release (umbrella with `openshift-ai`) is installed and its DataScienceCluster is **Ready** with
  `aigateway.modelsAsAService: Managed`. The product has then created its MaaS machinery: the `models-as-a-service`
  namespace, and `MaasTenantConfig/default-tenant`. This ordering is the feature — it is what keeps the chart's RBAC
  ordinary and namespace-local.
- The `llminferenceserviceconfigs.serving.kserve.io` CRD is established (installed with the product's serving stack)
  before enabling the router-route preset.

## Placement

Release into **`redhat-ods-applications`** — the product's operand namespace, which exists by the time this chart
installs (see the prerequisite):

```sh
helm upgrade --install maas-models oci://ghcr.io/jharmison-redhat/helm-charts/maas-models \
  --namespace redhat-ods-applications
```

Mechanics that force the placement:

- The llmisvc config preset must live beside the product's shipped `LLMInferenceServiceConfig` presets in
  `redhat-ods-applications`, where the LLMInferenceService controller resolves `spec.baseRefs`.
- The hook Job, its ServiceAccount, and its script ConfigMap run in the release namespace.
- The Role and RoleBinding render into `models-as-a-service` (pinned by `maasTenantConfig.namespace`), binding the
  release-namespace ServiceAccount to the product's `MaasTenantConfig/default-tenant` singleton.

## Surfaces

### MaasTenantConfig configuration hook (`maasTenantConfig.enabled`)

Waits bounded for the product-created `MaasTenantConfig/default-tenant` singleton, then merge-patches the user-supplied
`maasTenantConfig.spec` onto it. Post-convergence the singleton already exists; the bounded wait
(`maasTenantConfig.waitTimeoutSeconds`, default 600) is the fail-loud backstop for installs that beat the platform, not
the expected path.

- The patch is a JSON merge-patch of `{spec: ...}` only — no chart-side defaults are merged, and enabling with an empty
  spec fails at render time.
- RBAC is minimal and name-scoped: `get`/`patch` on `maastenantconfigs`/`default-tenant` in `models-as-a-service` only.
- The hook runs `post-install,post-upgrade` with `before-hook-creation` deletion policy, so changed specs re-apply on
  upgrade; an unchanged spec re-patches by value (idempotent).

### llmisvc router-route config preset (`llmisvc.routerRoute.create`)

Renders `LLMInferenceServiceConfig` **`maas-models-router-route`** in `redhat-ods-applications` — deliberately distinct
from the product's shipped `v3-5-4-kserve-config-llm-router-route`, which ships **empty** in RHOAI 3.5.4 (so the
controller's defaults source has no route shape to merge, and a CR carrying only its gateway refs materializes no
HTTPRoute).

The preset is the default HTTPRoute shape: a catch-all rule routing `/{namespace}/{name}` prefixes to the CR's workload
Service (`<name>-kserve-workload-svc`, port 8000), with the per-CR parts carried as kserve Go-template actions the
controller executes at reconciliation.

A model CR uses it via `spec.baseRefs` and carries only its `spec.router.gateway.refs` — the controller derives the
route's parentRefs from them:

```yaml
apiVersion: serving.kserve.io/v1alpha2
kind: LLMInferenceService
metadata:
  name: my-model
spec:
  baseRefs:
    - name: maas-models-router-route
  router:
    gateway:
      refs:
        - name: openshift-ai-inference
          namespace: openshift-ingress
```

Hostnames stay per-CR (or derive from the product's `ingressDomain` configuration, which is the operator-configs
surface's concern — a shared preset cannot know the cluster's domain). Per-CR overrides remain possible: kserve merges
the CR's own spec over its referenced presets, and CRs may reference additional presets for workload-specific template
and resource shapes.

## Uninstall contract

`helm uninstall` deletes the release-owned objects: the hook Job, its ServiceAccount, the script ConfigMap (release
namespace), the Role and RoleBinding (`models-as-a-service`), and the llmisvc config preset. Uninstall **never removes
namespaces** (neither the release namespace nor the product namespaces).

What persists:

- `MaasTenantConfig/default-tenant` and its patched spec — product-owned; the hook patches it, it does not own it, and
  the patch is not reverted on uninstall.
- LLMInferenceService CRs that referenced the preset keep their merged configuration; removing the preset only affects
  future reconciliations of CRs still referencing it.
