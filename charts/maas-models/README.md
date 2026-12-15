# maas-models

MaaS payload for the **models release stage** of the RHOAI 3.5 + MaaS split flow (operators → DB standalone → platform →
models): the MaasTenantConfig configuration hook, the LLMInferenceService router-route config preset, and the governance
surface (MaaSSubscription + MaaSAuthPolicy CRs targeting models by reference). This chart owns no database and no
platform wiring — those live with the platform release.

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
from the product's shipped version-named presets (e.g. `v3-5-6-kserve-config-llm-router-route` in RHOAI 3.5.6), whose
catch-all rule this preset mirrors verbatim (the product's publisher/model-routing rules are not mirrored): the CRs
rendered by the `llmisvc` chart carry `spec.baseRefs` naming this preset, so it — not the product's version-named preset
— is the route-shape defaults source the controller merges for them.

Set `llmisvc.routerRoute.create: true` whenever serving models through the `llmisvc` chart: every CR that chart renders
carries `spec.baseRefs` naming this preset (both routing modes), so with the default `false` no model gets route rules
in either mode.

The preset is the default HTTPRoute shape: a catch-all rule routing `/{namespace}/{name}` prefixes to the CR's workload
Service (`<name>-kserve-workload-svc`, port 8000), rewriting the matched prefix to `/` via a URLRewrite filter (the
product preset's behavior — without it the gateway forwards the full path and the workload's OpenAI-compatible routes
404). The per-CR parts are carried as kserve Go-template actions the controller executes at reconciliation.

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

### Governance surface (`subscriptions`)

Renders `MaaSSubscription` CRs into the product's **`models-as-a-service`** namespace — the pin is hardcoded (the
product's subscription namespace, where its controller watches), and the release namespace carries no subscription
objects. Each entry of the `subscriptions` list becomes one CR.

**Targeting contract**: a subscription's `modelRefs[].name` names the **`MaaSModelRef`** object (per the CRD's schema
description), not the `LLMInferenceService` directly. The `llmisvc` chart names its `MaaSModelRef` after the model
entry's `name` and points its `spec.modelRef.name` at the same, so `modelRefs[].name` is the `llmisvc` model entry
`name` — and that entry must set `maasModelRef: true` (the default is `false`) for a `MaaSModelRef` to exist at all.
`modelRefs[].namespace` is required (the schema has no default namespace) and is the namespace the `llmisvc` release
rendered the model into. Governance never redefines the model — no image, resources, or routing fields live here; the
model is defined once in `llmisvc`.

```yaml
subscriptions:
  - name: agentic
    displayName: Agentic workloads # optional; defaults to the name, title-cased
    modelRefs:
      - name: gemma-4 # the MaaSModelRef name = the llmisvc model entry name
        namespace: models # where the llmisvc release rendered the model
        tokenRateLimits: # rate limits for the targeted model
          - limit: 50000 # integer tokens per window
            window: 1m # e.g. 1h, 30m, 600s
    groups: # owner groups — the paired MaaSAuthPolicy's subjects
      - name: system:authenticated:oauth
    priority: 0 # default 0
```

Every subscription also renders its paired **`MaaSAuthPolicy`**, named `<subscription>-policy` in `models-as-a-service`
— mirroring the same `modelRefs` (without their `tokenRateLimits`; rate limiting is subscription-side) with
`spec.subjects.groups` from the subscription's `groups`. Every subscription auto-pairs its auth policy.

The pairing is what activates a model's governance: the MaaS controller marks a targeted model **`GovernanceAttached`**
when both a subscription and an auth policy reference it.

The CRD schemas of these CRs are not mirrored by chart-side validation — the API server enforces them at apply, and
published chart versions are live-validated (RHOAI 3.5.x) before push per the repo's versioning discipline.

These are plain release manifests — no RBAC and no hooks — and `helm uninstall` deletes them with the release.

## Uninstall contract

`helm uninstall` deletes the release-owned objects: the hook Job, its ServiceAccount, the script ConfigMap (release
namespace), the Role and RoleBinding (`models-as-a-service`), the llmisvc config preset, and the MaaSSubscription and
MaaSAuthPolicy CRs (`models-as-a-service`). Uninstall **never removes namespaces** (neither the release namespace nor
the product namespaces).

What persists:

- `MaasTenantConfig/default-tenant` and its patched spec — product-owned; the hook patches it, it does not own it, and
  the patch is not reverted on uninstall.
- LLMInferenceService CRs that referenced the preset keep their merged configuration; removing the preset only affects
  future reconciliations of CRs still referencing it.
