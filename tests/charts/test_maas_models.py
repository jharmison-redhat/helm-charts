"""Tests for the maas-models chart: the default render gates every surface
off, the MaasTenantConfig hook renders its Job/ServiceAccount/ConfigMap in
the release namespace with a resourceName-scoped Role/RoleBinding in the
product's models-as-a-service namespace, the llmisvc router-route preset
renders the distinctly-named LLMInferenceServiceConfig with its kserve
template actions preserved literally, the governance surface renders a
MaaSSubscription per entry (each paired with a MaaSAuthPolicy) pinned to
models-as-a-service, and the configure-maas-tenant script
passes its smoke set against a fake oc binary."""

import json
import os
import shutil
import subprocess
import tempfile
import textwrap

import support

CHART = os.path.abspath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "charts", "maas-models"))

TENANT_HOOK_VALUES = {
    "maasTenantConfig": {
        "enabled": True,
        "spec": {"telemetry": {"metrics": {"captureUser": False}}},
    },
}

PRESET_VALUES = {"llmisvc": {"routerRoute": {"create": True}}}

GROUPED_SUBSCRIPTION_VALUES = {
    "subscriptions": [{
        "name": "agentic",
        "displayName": "Agentic workloads",
        "modelRefs": [
            {"name": "gemma-4", "namespace": "models",
             "tokenRateLimits": [{"limit": 50000, "window": "1m"}]},
            {"name": "llama-4-scout", "namespace": "models",
             "tokenRateLimits": [{"limit": 10000, "window": "30m"}]},
        ],
        "groups": [{"name": "system:authenticated:oauth"}],
        "priority": 0,
    }],
}

TENANT_HOOK_NAME = "test-release-maas-tenant-config"


class ChartFixture(support.ChartFixture):
    chart = CHART

    def setUp(self):
        super().setUp()
        # The hook Job renders common.hook-security-context, so the real
        # common library must be staged for the offline render.
        self.stage_real_dependency("common")


class DefaultRenderTests(ChartFixture):
    def test_default_render_is_empty(self):
        self.assertEqual(self.render(), [])


class TenantConfigHookTests(ChartFixture):
    def test_hook_surface_renders(self):
        by_kind = self.by_kind(self.render(TENANT_HOOK_VALUES))
        for kind in ("Job", "ServiceAccount", "ConfigMap", "Role",
                     "RoleBinding"):
            self.assertTrue(by_kind.get(kind), kind)
        # The llmisvc preset is an independent surface and stays gated off.
        self.assertNotIn("LLMInferenceServiceConfig", by_kind)
        # Job, ServiceAccount and script ConfigMap run in the release
        # namespace; the Role and RoleBinding render into the product's
        # models-as-a-service namespace.
        for kind in ("Job", "ServiceAccount", "ConfigMap"):
            self.assertEqual(by_kind[kind][0]["metadata"].get("namespace"),
                             "test-release-ns", kind)
        for kind in ("Role", "RoleBinding"):
            self.assertEqual(by_kind[kind][0]["metadata"].get("namespace"),
                             "models-as-a-service", kind)
        # The Role is scoped to the product's fixed singleton name.
        self.assertEqual(by_kind["Role"][0]["rules"], [{
            "apiGroups": ["maas.opendatahub.io"],
            "resources": ["maastenantconfigs"],
            "resourceNames": ["default-tenant"],
            "verbs": ["get", "patch"],
        }])
        # The binding's subject is the chart's ServiceAccount in the release
        # namespace (a cross-namespace subject reference).
        self.assertEqual(by_kind["RoleBinding"][0]["subjects"], [{
            "kind": "ServiceAccount",
            "name": TENANT_HOOK_NAME,
            "namespace": "test-release-ns",
        }])
        job = self.pick(by_kind, "Job", TENANT_HOOK_NAME)
        self.assertEqual(
            job["metadata"]["annotations"]["helm.sh/hook"],
            "post-install,post-upgrade")
        self.assertEqual(
            job["metadata"]["annotations"]["helm.sh/hook-delete-policy"],
            "before-hook-creation")
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 630)
        self.assertEqual(job["spec"]["template"]["spec"]["serviceAccountName"],
                         TENANT_HOOK_NAME)
        support.assert_guard_without_pin(
            self, job["spec"]["template"]["spec"])
        env = {e["name"]: e["value"] for e in
               job["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["MAAS_TENANT_NAMESPACE"], "models-as-a-service")
        self.assertEqual(env["MAAS_TENANT_WAIT_TIMEOUT"], "600")
        # The payload parses and carries the configured spec.
        configmap = self.pick(by_kind, "ConfigMap", TENANT_HOOK_NAME)
        payload = json.loads(configmap["data"]["patch.json"])
        self.assertEqual(payload["spec"]["telemetry"]["metrics"]["captureUser"],
                         False)

    def test_enabled_without_spec_fails(self):
        self.render_failure({"maasTenantConfig": {"enabled": True}})


class RouterRoutePresetTests(ChartFixture):
    def test_preset_renders(self):
        by_kind = self.by_kind(self.render(PRESET_VALUES))
        # The preset is the surface's only object, rendered in the release
        # namespace beside the product's shipped presets.
        self.assertEqual(list(by_kind), ["LLMInferenceServiceConfig"])
        cr = self.pick(by_kind, "LLMInferenceServiceConfig",
                       "maas-models-router-route")
        self.assertEqual(cr["apiVersion"], "serving.kserve.io/v1alpha2")
        self.assertEqual(cr["metadata"].get("namespace"), "test-release-ns")
        # The default route shape: one catch-all rule whose per-CR parts are
        # kserve Go-template actions preserved literally (the controller
        # executes them at reconciliation; Helm must not evaluate them).
        rule = cr["spec"]["router"]["route"]["http"]["spec"]["rules"][0]
        self.assertEqual(rule["matches"][0]["path"]["type"], "PathPrefix")
        self.assertEqual(rule["matches"][0]["path"]["value"],
                         "/{{ .ObjectMeta.Namespace }}/{{ .ObjectMeta.Name }}")
        self.assertEqual(rule["backendRefs"], [{
            "kind": "Service",
            "name": "{{ ChildName .ObjectMeta.Name `-kserve-workload-svc` }}",
            "port": 8000,
        }])
        # The catch-all rule rewrites the matched prefix to / (mirroring the
        # product's shipped preset): without it the gateway forwards the full
        # /ns/name/... path and the workload's OpenAI-compatible routes 404.
        self.assertEqual(rule["filters"], [{
            "type": "URLRewrite",
            "urlRewrite": {
                "path": {
                    "replacePrefixMatch": "/",
                    "type": "ReplacePrefixMatch",
                },
            },
        }])
        # The rule mirrors the product's catch-all verbatim, including its
        # no-timeout declaration.
        self.assertEqual(rule["timeouts"],
                         {"backendRequest": "0s", "request": "0s"})
        # Gateway parenting stays per-CR: the preset carries no parentRefs
        # (the controller derives them from the CR's router.gateway.refs).
        self.assertNotIn("parentRefs",
                         cr["spec"]["router"]["route"]["http"]["spec"])


class SubscriptionGovernanceTests(ChartFixture):
    def test_grouped_subscription_renders_subscription_and_policy(self):
        by_kind = self.by_kind(self.render(GROUPED_SUBSCRIPTION_VALUES))
        # The governance surface is plain release manifests: the two CRs are
        # its only objects (no RBAC, no hooks), pinned to the product's
        # models-as-a-service namespace.
        self.assertEqual(sorted(by_kind),
                         ["MaaSAuthPolicy", "MaaSSubscription"])
        self.pick(by_kind, "MaaSSubscription", "agentic",
                  "models-as-a-service")
        self.pick(by_kind, "MaaSAuthPolicy", "agentic-policy",
                  "models-as-a-service")


class ConfigureTenantScriptTests(ChartFixture):
    """Executes the rendered configure-maas-tenant.sh hook script against a
    fake oc binary (smoke set: one happy-path run plus the chart's fail-closed
    no-tool check). The script's oc surface is `oc get --raw` on the
    MaasTenantConfig singleton followed by a single `oc patch`."""

    def setUp(self):
        super().setUp()
        self.work = tempfile.mkdtemp(prefix="maas-models-script-")
        self.addCleanup(shutil.rmtree, self.work)

    def stage_scripts(self):
        data = self.pick(
            self.by_kind(self.render(TENANT_HOOK_VALUES)),
            "ConfigMap", TENANT_HOOK_NAME)["data"]
        for name, content in data.items():
            with open(os.path.join(self.work, name), "w") as f:
                f.write(content)

    def build_bin_dir(self, include_oc=True):
        bin_dir = os.path.join(self.work, "bin")
        os.makedirs(bin_dir)
        tools = ["date", "sleep"]
        if include_oc:
            tools.append("oc")
        for tool in tools:
            path = os.path.join(bin_dir, tool)
            if tool == "oc":
                with open(path, "w") as f:
                    f.write(textwrap.dedent("""\
                        #!/bin/bash
                        echo "$@" >> "$OC_LOG"
                        if [[ "$1" == "get" && "$2" == "--raw" ]]; then
                          echo '{"kind":"MaasTenantConfig"}'
                        else
                          echo 'maastenantconfig.maas.opendatahub.io/default-tenant patched'
                        fi
                        """))
            else:
                os.symlink(shutil.which(tool), path)
            if tool == "oc":
                os.chmod(path, 0o755)
        return bin_dir

    def run_script(self, include_oc=True, wait_timeout=10):
        self.stage_scripts()
        patch_file = os.path.join(self.work, "patch.json")
        env = {
            "PATH": self.build_bin_dir(include_oc=include_oc),
            "HOME": self.work,
            "MAAS_TENANT_NAMESPACE": "models-as-a-service",
            "MAAS_TENANT_WAIT_TIMEOUT": str(wait_timeout),
            "MAAS_TENANT_PATCH_FILE": patch_file,
            "OC_LOG": os.path.join(self.work, "commands.log"),
        }
        return subprocess.run(
            ["/bin/bash", os.path.join(self.work, "configure-maas-tenant.sh")],
            capture_output=True, text=True, env=env, timeout=30)

    def log(self):
        with open(os.path.join(self.work, "commands.log")) as f:
            return f.read()

    def test_happy_path_smoke(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        # One readiness read, then exactly one merge patch; the script
        # neither creates, adopts, nor deletes the operator-managed
        # singleton.
        self.assertEqual(self.log().count("--raw"), 1)
        patch_lines = [l for l in self.log().splitlines()
                       if l.startswith("patch ")]
        self.assertEqual(len(patch_lines), 1)
        argv = patch_lines[0].split()
        self.assertEqual(argv[0], "patch")
        self.assertEqual(argv[1], "maastenantconfig")
        self.assertEqual(argv[2], "default-tenant")
        self.assertIn("--namespace", argv)
        self.assertEqual(argv[argv.index("--namespace") + 1],
                         "models-as-a-service")
        self.assertIn("--type=merge", argv)
        self.assertEqual(argv[argv.index("--patch-file") + 1],
                         os.path.join(self.work, "patch.json"))
        self.assertNotRegex(self.log(), r"create|apply|adopt|replace|delete")

    def test_no_tools_fails_closed(self):
        # The chart's fail-closed no-tool check: without oc on the PATH the
        # readiness read fails immediately (not a 404), so the script exits
        # loudly before any mutation is attempted.
        result = self.run_script(include_oc=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("unexpected failure", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.work, "commands.log")))
