# llmisvc

A Helm chart that renders [LLMInferenceService](https://kserve.github.io/website/docs/modelserving/llm_d/serving) custom
resources (`serving.kserve.io/v1alpha2`) from a values-driven model list, for both MaaS-governed and direct-inference
consumption. One entry under `models` produces one `LLMInferenceService`; a MaaS-routed entry can additionally register
the model with the product's governance layer through a co-located `MaaSModelRef`.

## Prerequisites

- OpenShift AI with the llmisvc stack installed: the `LLMInferenceService` CRD (v1alpha2 is the stored version) and its
  controller.
- GPU nodes for the default workload placement (see `servingDefaults` below).
- For `routing: inference`: the `maas-models-router-route` preset (`LLMInferenceServiceConfig`) from the `maas-models`
  chart, which renders only when that release sets `llmisvc.routerRoute.create: true` (default `false`) — the product
  also ships populated version-named router-route presets (RHOAI 3.5.6: `v3-5-6-kserve-config-llm-router-route`, with
  the URLRewrite catch-all shape this preset mirrors), but a CR gets its route rules only from a preset referenced in
  its `spec.baseRefs`: the CR supplies none itself, and without a populated reference the HTTPRoute never becomes ready
  (`HTTPRoutesReady`). Every CR carries `spec.baseRefs` pointing at the populated one (both routing modes).
- For `routing: maas`: the MaaS stack (`maas-default-gateway`, maas-api) and, for governed access, the subscriptions
  surface of the `maas-models` chart — with the same `llmisvc.routerRoute.create: true` requirement as above, since
  without the populated preset no routing mode gets route rules.

## Placement

Release the chart into the models namespace — the namespace that also holds the model dashboard objects and, for
governed models, is targeted by name and namespace from the `maas-models` subscriptions surface:

```sh
helm install models oci://ghcr.io/jharmison-redhat/helm-charts/llmisvc --namespace models
```

Every rendered object — the `LLMInferenceService` CRs, their `MaaSModelRef` registrations, and the optional `HF_TOKEN`
Secret — lands in `.Release.Namespace`. The chart creates no namespaces and runs no hooks. The OpenShift AI console
lists models from namespaces carrying the dashboard label; labelling the namespace is the user's step:

```sh
oc label namespace models opendatahub.io/dashboard=true
```

The rendered HTTPRoutes attach to the platform's Gateways, and each Gateway authorizes attachment by namespace label —
the release namespace needs both `openshift-ai-inference-access=true` (the `openshift-ai-inference` Gateway, inference
routing) and `maas-gateway-access=true` (the `maas-default-gateway`, maas routing), or the Gateways reject the routes
with `NotAllowedByListeners`. See the "Namespace attachment" section of the `openshift-ai` chart README:

```sh
oc label namespace models openshift-ai-inference-access=true maas-gateway-access=true
```

The chart renders no serving image of its own: the preset chain referenced by `spec.baseRefs` supplies the product's
preferred (digest-pinned) serving image from `registry.redhat.io` through config merge, so the release namespace still
needs pull credentials for that registry — for example, copy the cluster pull secret from `openshift-config` into the
release namespace. The chart renders no pull-secret plumbing of its own.

## Surfaces

### `models[]` — one serving CR per entry

Each entry renders one `LLMInferenceService` named from the entry. The entry keys:

| Key                                                                                                                     | Default                  | Purpose                                                                                                                     |
| ----------------------------------------------------------------------------------------------------------------------- | ------------------------ | --------------------------------------------------------------------------------------------------------------------------- |
| `name`                                                                                                                  | required                 | The CR (and `MaaSModelRef`) name.                                                                                           |
| `model.uri`                                                                                                             | required                 | Passed through as-is — `hf://`, `pvc://`, `oci://`, any scheme the serving stack resolves; a `pvc://` URI is used verbatim. |
| `model.name`                                                                                                            | required                 | `spec.model.name`, the served model identifier.                                                                             |
| `model.args`                                                                                                            | `[]`                     | Rendered as the container's `VLLM_ADDITIONAL_ARGS` (space-joined).                                                          |
| `routing`                                                                                                               | `inference`              | `inference` or `maas` — selects the gateway and the governance registration.                                                |
| `maasModelRef`                                                                                                          | `false`                  | Renders a co-located `MaaSModelRef`; requires `routing: maas`.                                                              |
| `displayName`                                                                                                           | `model.name`, prettified | The `openshift.io/display-name` console annotation.                                                                         |
| `replicas`                                                                                                              | `1`                      | Fixed replica count; mutually exclusive with `scaling`.                                                                     |
| `scaling`                                                                                                               | —                        | `{minReplicas, maxReplicas, wva}` autoscaling block, rendered verbatim.                                                     |
| `image`                                                                                                                 | unset (preset supplies)  | Full image reference (tag or digest written inline); wins over the preset-supplied image.                                   |
| `resources`, `env`, `annotations`, `labels`, `nodeSelector`, `tolerations`, `modelType`, `gatewayNamespace`, `baseRefs` | see `servingDefaults`    | Per-model replacement of the chart-wide default.                                                                            |

Every `servingDefaults` key listed above can be replaced per model: a key present on the model entry replaces the
chart-wide default entirely (no merging). An empty per-model list or map is a real replacement (a CPU-only model sets
`tolerations: []` to drop the GPU toleration); an empty string falls back to the default.

### `servingDefaults` — chart-wide defaults

- `image` — unset by default: the preset chain (`spec.baseRefs`) supplies the product's preferred digest-pinned serving
  image through config merge. Set it (or a per-model `image`) to pin a specific image; the chart never couples it to its
  own `appVersion`.
- `resources: {requests: {nvidia.com/gpu: "1"}, limits: {nvidia.com/gpu: "1"}}` — device allocation only. The placement
  pair below puts the pod on a GPU node, and without the device request the container receives no GPU (CUDA
  initialization fails); the limit is required because GPU devices are non-overcommitable extended resources — the API
  server rejects a request without an equal limit. CPU/memory sizing is preset/user-owned — with no cpu/memory requests
  there is no scheduler fit-check to stall on. A per-model `resources` replaces this entirely (an explicit empty
  `resources` means BestEffort).
- `tolerations` and `nodeSelector` — the nvidia.com/gpu `NoSchedule` toleration and the `node-role.kubernetes.io/gpu`
  selector, rendered by default on every model: the product's workload template carries neither, and GPU scheduling
  fails without them.
- `gatewayNamespace: openshift-ingress` — the namespace of the Gateway the router attaches to.
- `baseRefs: [maas-models-router-route]` — name-only preset references rendered as `spec.baseRefs` on every model (both
  routing modes); they resolve across namespaces (the preset lives in `redhat-ods-applications`).
- `enableAuth: true` — drives `security.opendatahub.io/enable-auth` on inference-routed models (`"true"`/`"false"`); the
  annotation is absent in maas mode.
- `genaiAsset` — `enabled` adds the `opendatahub.io/genai-asset: "true"` label (maas routing adds it regardless) and,
  with `useCase`, the `opendatahub.io/genai-use-case` annotation.
- `hardwareProfile` — `enabled` adds the `opendatahub.io/hardware-profile-{name,namespace}` annotations.
- `router.createScheduler`/`router.scheduler` — renders a `scheduler: {}` stub (or the given scheduler map) on the CR.
- `huggingface.token` — when set, an `HF_TOKEN` Secret renders in the release namespace and models whose `model.uri`
  starts with `hf://` receive `HF_HUB_OFFLINE=0` and an `envFrom` reference to it.

CLI footgun: `helm --set` with quoted literals renders them as part of the value (`--set servingDefaults.image='""'`
sets a literal `""` string, not an empty value) — use `--set-string servingDefaults.image=` or `--set-json` to clear.
The `servingDefaults` GPU request/limit default cannot be removed via the CLI; the per-model `resources: {}` escape is
the documented path to a BestEffort pod.

### Routing modes

**`routing: inference`** (the default) serves the model through the `openshift-ai-inference` Gateway with no governance
layer:

```yaml
spec:
  baseRefs:
    - name: maas-models-router-route
  router:
    gateway:
      refs:
        - name: openshift-ai-inference
          namespace: openshift-ingress
```

**`routing: maas`** serves through the `maas-default-gateway` (same namespace pattern) and, when the entry sets
`maasModelRef: true`, renders a `MaaSModelRef` beside the CR. The CR carries the same `spec.baseRefs` preset reference
as inference mode — the MaaS layer's registration waits for the model's HTTPRoute, which only the populated preset
produces:

```yaml
---
apiVersion: maas.opendatahub.io/v1alpha1
kind: MaaSModelRef
spec:
  modelRef:
    kind: LLMInferenceService
    name: <model-name>
```

`spec.modelRef` has no namespace field, so the reference is name-only and the `MaaSModelRef` must co-locate with the CR
— which it does, in the release namespace.

**Targeting coordination**: the co-located `MaaSModelRef`'s `metadata.name` is the model entry's `name`, and its
`spec.modelRef.name` is the same — the `maas-models` chart's subscriptions target exactly that name (their
`modelRefs[].name`) plus the release namespace. `maasModelRef` defaults to `false`, so a maas-routed model that
subscriptions should govern **must** set `maasModelRef: true`; without it no `MaaSModelRef` exists for the targeting to
resolve. Note the two names on a model entry: `models[].name` is the `LLMInferenceService`/`MaaSModelRef` name — the
targeting key — while `model.name` (`spec.model.name`) identifies the served model; they diverge only when both are set.
A maas-routed entry without `maasModelRef` is still allowed for out-of-band governance wiring.

### Render-time validation

The render fails with an actionable message when a model entry omits `name` or `model` (`uri`/`name`), sets a `routing`
value other than `maas` or `inference`, sets both `replicas` and `scaling`, or sets `maasModelRef: true` without
`routing: maas` (a MaaSModelRef on an inference-gateway model is incoherent).

These rules guard the chart's own values contract — product CRD schemas are not mirrored here; the API server enforces
them at apply, and published chart versions are live-validated (RHOAI 3.5.x) before push per the repo's versioning
discipline.

## Deltas from the historical chart

This chart ports the single-model `llmisvc` chart from the historical all-in-one repository. The intentional
differences:

- `apiVersion: serving.kserve.io/v1alpha2` (the stored version) instead of v1alpha1.
- A `models[]` list instead of one model per release; the historical `fullnameOverride`/`displaynameOverride` keys are
  replaced by the per-model `displayName`.
- The PVC preload surface (`model.pvc`, the PVC, the populate Job and its hooks) is cut; a user `pvc://` URI passes
  through unchanged.
- The dashboard `connection-<model>` Secret (`dataScienceConnection`) is cut.
- The vestigial `maas.subjects` key is dropped (no template consumed it); per-model `routing`/`maasModelRef` replace
  `maas.enabled`.
- The historical `router.gateway` passthrough rendered the whole values tree under `spec.router.gateway` (`toYaml .` on
  the root context); the gateway choice now follows `routing`, and the route shape comes from the referenced preset.
- The historical `router.createRoute`/`router.route` values surface is cut — no per-release route values exist; the
  route shape is supplied by the `maas-models-router-route` preset from the `maas-models` chart (see the
  `servingDefaults.baseRefs` default).
- No serving-image default: the preset chain carries the product's preferred digest-pinned image, and the chart renders
  an image only when one is set. The historical chart hardcoded a tagless `rhaii/vllm-cuda-rhel9` reference that never
  worked without a deploy-time tag override.
- The resources default is the `nvidia.com/gpu: "1"` device request and its required equal limit — the historical
  cpu/memory requests/limits over-defaulted in both directions: the 12Gi memory request stalled scheduling on smaller
  GPU nodes, and with no GPU device request anywhere the container would have received no GPU device even after
  scheduling. The device request fixes that latent allocation bug; cpu/memory sizing belongs to the preset chain or
  per-model values.
- The `HF_TOKEN` Secret is an ordinary release manifest (no pre-install hook) and is named to match its own `envFrom`
  reference — the historical chart rendered `<release>-<model>-token` while pointing `envFrom` at a Secret named
  `HF_TOKEN` that it never created.

## Uninstall contract

Uninstalling the release deletes the release-owned `LLMInferenceService` CRs, their `MaaSModelRef` registrations, and
the `HF_TOKEN` Secret when one rendered. The namespace persists (the chart never owns it), as do the platform's own
migrated artifacts — gateway routes and presets the product controllers derived from the deleted CRs remain until the
product reconciles them away, and anything created out-of-band against the models (for example governance objects from a
separate release) is untouched.
