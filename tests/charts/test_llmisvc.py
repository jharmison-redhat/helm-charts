"""Tests for the llmisvc chart: the default render is empty (no models
declared), an inference-mode render carries the GPU placement defaults for a
model with no overrides while a per-model empty list replaces them entirely,
a maas-routed entry with maasModelRef renders a co-located name-only
MaaSModelRef, and the incoherent maasModelRef/routing combination fails the
render."""

import os

import support

CHART = os.path.abspath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "charts", "llmisvc"))

HF_TOKEN = "hf-test-token"

INFERENCE_VALUES = {
    "servingDefaults": {"huggingface": {"token": HF_TOKEN}},
    "models": [
        {"name": "gpu-model",
         "model": {"uri": "hf://Qwen/Qwen2.5-0.5B-Instruct",
                   "name": "qwen2-5-0-5b-instruct"}},
        {"name": "cpu-model",
         "model": {"uri": "pvc://my-pvc/models/foo", "name": "foo"},
         "tolerations": []},
    ],
}

MAAS_VALUES = {
    "models": [{
        "name": "gemma-4",
        "model": {"uri": "hf://google/gemma-4-26B-A4B-it", "name": "gemma-4"},
        "routing": "maas",
        "maasModelRef": True,
    }],
}

DEFAULT_TOLERATIONS = [{
    "key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"}]


class ChartFixture(support.ChartFixture):
    chart = CHART


class DefaultRenderTests(ChartFixture):
    def test_default_render_is_empty(self):
        self.assertEqual(self.render(), [])


class InferenceModeTests(ChartFixture):
    def test_inference_mode_renders(self):
        by_kind = self.by_kind(self.render(INFERENCE_VALUES))
        # One CR per model plus the HF token Secret, all in the release
        # namespace.
        self.assertEqual(sorted(by_kind), ["LLMInferenceService", "Secret"])
        cr = self.pick(by_kind, "LLMInferenceService", "gpu-model",
                       "test-release-ns")
        self.assertEqual(cr["apiVersion"], "serving.kserve.io/v1alpha2")
        # A model with no overrides carries the GPU placement defaults.
        self.assertEqual(cr["spec"]["template"]["tolerations"],
                         DEFAULT_TOLERATIONS)
        self.assertEqual(cr["spec"]["template"]["nodeSelector"],
                         {"node-role.kubernetes.io/gpu": ""})
        self.assertEqual(cr["spec"]["router"]["gateway"]["refs"],
                         [{"name": "openshift-ai-inference",
                           "namespace": "openshift-ingress"}])
        self.assertEqual(cr["spec"]["baseRefs"],
                         [{"name": "maas-models-router-route"}])
        # An empty per-model list replaces the GPU toleration default
        # entirely (replace-never-merge): the block is omitted, not merged.
        cpu = self.pick(by_kind, "LLMInferenceService", "cpu-model",
                        "test-release-ns")
        self.assertNotIn("tolerations", cpu["spec"]["template"])
        self.pick(by_kind, "Secret", "HF_TOKEN", "test-release-ns")


class MaasModeTests(ChartFixture):
    def test_maas_mode_renders(self):
        by_kind = self.by_kind(self.render(MAAS_VALUES))
        self.assertEqual(sorted(by_kind),
                         ["LLMInferenceService", "MaaSModelRef"])
        cr = self.pick(by_kind, "LLMInferenceService", "gemma-4",
                       "test-release-ns")
        self.assertEqual(cr["spec"]["router"]["gateway"]["refs"],
                         [{"name": "maas-default-gateway",
                           "namespace": "openshift-ingress"}])
        # Both routing modes reference the populated router-route preset —
        # without it the controller materializes no HTTPRoute (the product
        # ships its own router-route preset empty) and the MaaS layer cannot
        # register the model.
        self.assertEqual(cr["spec"]["baseRefs"],
                         [{"name": "maas-models-router-route"}])
        self.assertNotIn("security.opendatahub.io/enable-auth",
                         cr["metadata"]["annotations"])
        # The MaaSModelRef co-locates with the CR (name-only modelRef).
        ref = self.pick(by_kind, "MaaSModelRef", "gemma-4",
                        "test-release-ns")
        self.assertEqual(ref["spec"]["modelRef"],
                         {"kind": "LLMInferenceService", "name": "gemma-4"})


class ValidationTests(ChartFixture):
    def test_maas_model_ref_with_inference_routing_fails(self):
        stderr = self.render_failure({"models": [{
            "name": "m",
            "model": {"uri": "hf://x", "name": "m"},
            "routing": "inference",
            "maasModelRef": True,
        }]})
        self.assertIn("models[0]", stderr)
        self.assertIn("maasModelRef", stderr)
