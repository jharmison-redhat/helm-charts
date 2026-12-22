"""Render contracts for the kuadrant chart plus the hook scripts' smoke set.

Render tests run the chart through ``helm template``; the ``common``
dependency is staged from the real tracked chart so its named templates
resolve offline. The restart hook Job renders when ``kuadrant.create`` is
true (the default); the authorino-patch hook pair renders when the Authorino
custom resource does (``kuadrant.create`` and ``authorino.overwrite``).

Per the repo's unit-test policy the script-execution layer is a minimal
smoke set: one happy-path run per hook script plus the chart's missing-jq
check, against a fake ``oc`` on a restricted PATH — state-machine
behavior is proven by live deploys, not fixture simulation.
"""

import json
import os
import unittest

import support

CHART = os.path.abspath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "charts",
    "kuadrant"))

PROOF_ANNOTATION = "kuadrant/authorino-patch"

HARDENED_AUTHORINO_SPEC = {
    "replicas": 3,
    "clusterWide": True,
    "evaluatorCacheSize": 32,
    "listener": {
        "tls": {"certSecretRef": {"name": "authorino-server-cert"},
                "enabled": True}},
    "oidcServer": {"tls": {"enabled": False}},
}

# The expanded gitops-reference authorino-patch sizing (limits 24Gi /
# requests 8Gi, GOMEMLIMIT=21GiB) — the live-proven posture, deployed as
# values on beefy clusters; the chart's own defaults are conservative.
EXPANDED_SIZING_VALUES = {
    "authorinoPatch": {
        "resources": {"limits": {"memory": "24Gi"},
                      "requests": {"memory": "8Gi"}},
        "env": [{"name": "GOMEMLIMIT", "value": "21GiB"}],
    },
}


class ChartFixture(support.ChartFixture):
    chart = CHART
    tmp_prefix = "kuadrant-test-"
    values_prefix = "kuadrant-values-"

    def setUp(self):
        super().setUp()
        self.stage_real_dependency("common")


class DefaultRenderTests(ChartFixture):
    """The default render's object inventory: the hardened Authorino CR
    carrying the chart's posture keys and the listener TLS config, the
    serving-cert-annotated authorization Service with its ports, both hook
    surfaces (the restart Job and the authorino-patch set/remove pair), and
    every hook Job container carrying the guard-without-pin securityContext
    — the four restricted-pod guards and no runAsUser/runAsGroup anywhere in
    the pod. Restricted SCCs assign the namespace range UID to UID-less pods,
    and a pin would fight that platform assignment."""

    def test_default_render_inventory(self):
        by_kind = self.by_kind(self.render())
        services = self.pick(by_kind, "Service", "authorino-authorino-authorization")
        self.assertEqual(
            services["spec"]["ports"],
            [
                {"name": "grpc", "port": 50051, "protocol": "TCP",
                 "targetPort": 50051},
                {"name": "http", "port": 5001, "protocol": "TCP",
                 "targetPort": 5001},
            ])
        self.assertEqual(
            services["metadata"]["annotations"],
            {"service.beta.openshift.io/serving-cert-secret-name":
             "authorino-server-cert"})

        authorino = self.pick(by_kind, "Authorino", "authorino")
        # The hardened posture keys are values-overridable chart defaults;
        # listener TLS is chart-configured; oidcServer is disabled exactly
        # as the Kuadrant operator's own auto-created CR carries it (the
        # MaaS guide enables listener TLS only).
        self.assertEqual(authorino["spec"], HARDENED_AUTHORINO_SPEC)

        jobs = support.hook_jobs(self.render())
        self.assertEqual(
            sorted(j["metadata"]["name"] for j in jobs),
            ["authorino-patch-remove", "authorino-patch-set",
             "restart-kuadrant-operator"])
        for job in jobs:
            support.assert_guard_without_pin(
                self, job["spec"]["template"]["spec"])

    def test_patch_rbac_is_resource_name_scoped(self):
        # The authorino-patch write surface is scoped to exactly the
        # operator-created Deployment, and the chart never creates or
        # deletes it — no create/delete grant exists to be unscoped.
        by_kind = self.by_kind(self.render())
        role = self.pick(by_kind, "Role", "authorino-patch",
                         namespace="kuadrant-system")
        self.assertEqual(role["rules"], [{
            "apiGroups": ["apps"],
            "resources": ["deployments"],
            "resourceNames": ["authorino"],
            "verbs": ["get", "patch"],
        }])
        binding = self.pick(by_kind, "RoleBinding", "authorino-patch",
                            namespace="kuadrant-system")
        self.assertEqual(binding["subjects"], [{
            "kind": "ServiceAccount",
            "name": "authorino-patch",
            "namespace": "kuadrant-system",
        }])

    def test_script_globs_cannot_absorb_sibling_families(self):
        # The restart surface's root-level files/* glob must not absorb the
        # authorino-patch scripts (the no-root-level-script-leakage
        # invariant): each surface's ConfigMap carries exactly its own
        # scripts, and the patch surface adds the shared preamble and
        # wait-for payloads plus the desired-config JSON.
        by_kind = self.by_kind(self.render())
        restart = self.pick(by_kind, "ConfigMap",
                            "restart-kuadrant-operator-script")
        self.assertEqual(sorted(restart["data"]),
                         ["restart-kuadrant-operator.sh"])
        patch = self.pick(by_kind, "ConfigMap", "authorino-patch-config")
        self.assertEqual(
            sorted(patch["data"]),
            ["authorino-patch-remove.sh", "authorino-patch-set.sh",
             "authorino.json", "hook-preamble.sh", "wait-for.sh"])
        config = json.loads(patch["data"]["authorino.json"])
        self.assertEqual(config["env"],
                         [{"name": "GOMEMLIMIT", "value": "1800MiB"}])
        self.assertEqual(config["resources"],
                         {"limits": {"memory": "2Gi"},
                          "requests": {"memory": "1Gi"}})

    def test_authorino_patch_sizing_is_values_overridable(self):
        # The expanded gitops-reference sizing — the live-proven posture —
        # renders through a values override: what the umbrella example's
        # beefy-cluster values carry (examples/maas-umbrella/values.yaml).
        patch = self.pick(
            self.by_kind(self.render(EXPANDED_SIZING_VALUES)),
            "ConfigMap", "authorino-patch-config")
        config = json.loads(patch["data"]["authorino.json"])
        self.assertEqual(config["env"],
                         [{"name": "GOMEMLIMIT", "value": "21GiB"}])
        self.assertEqual(config["resources"],
                         {"limits": {"memory": "24Gi"},
                          "requests": {"memory": "8Gi"}})


# Fake oc for the restart-script smoke run: serves the canned
# installedCSV for a Subscription get and the canned phase for a CSV get,
# and records every invocation so tests can assert the exact oc call
# surface (including the rollout --timeout).
FAKE_OC_RESTART = """\
#!/bin/bash
echo "$@" >> "$OC_LOG"
case "$1" in
  get)
    if [[ "$*" == *subscription* ]]; then
      printf '%s' "$OC_INSTALLED_CSV"
    else
      printf '%s' "$OC_CSV_PHASE"
    fi
    ;;
  delete) exit 0 ;;
  rollout) exit 0 ;;
  *)
    echo "unexpected oc invocation: $*" >&2
    exit 64
    ;;
esac
"""


class RestartScriptSmokeTests(ChartFixture, support.FakeOcScriptFixture):
    """Executes the rendered restart script against a fake oc: a restricted
    PATH built solely from symlinks in an isolated bin directory (sleep and
    the fake oc), the rendered ConfigMap staged as the entry script
    (mirroring the single ConfigMap mount), and an explicit minimal child
    environment. Timeouts are shrunk via the script's environment overrides
    so the bounded-wait failure path is cheap to exercise."""

    work_prefix = "kuadrant-smoke-"
    bin_tools = ["sleep"]
    fake_oc_script = FAKE_OC_RESTART
    scripts = {}

    def stage_rendered_script(self, values=None):
        by_kind = self.by_kind(self.render(values))
        restart = self.pick(by_kind, "ConfigMap",
                            "restart-kuadrant-operator-script")
        self.scripts = restart["data"]
        self.stage_scripts()

    def run_script(self, installed_csv="rhcl-operator.v1.2.3",
                   csv_phase="Succeeded", env_extra=None):
        env = {
            "PATH": self.build_bin_dir(include_jq=False),
            "HOME": self.work,
            "TMPDIR": self.work,
            "OC_LOG": os.path.join(self.work, "commands.log"),
            "OC_INSTALLED_CSV": installed_csv,
            "OC_CSV_PHASE": csv_phase,
            "CSV_READY_TIMEOUT_SECONDS": "2",
            "CSV_READY_POLL_INTERVAL_SECONDS": "1",
        }
        if env_extra:
            env.update(env_extra)
        return self.run_child(
            os.path.join(self.work, "restart-kuadrant-operator.sh"), env)

    def test_happy_path_smoke(self):
        self.stage_rendered_script()
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        log = self.log()
        # Every operator's readiness is probed on the actual installedCSV of
        # its Subscription, then confirmed on the CSV's own phase.
        for operator in ("authorino", "dns", "limitador", "rhcl"):
            self.assertIn(
                "-ojsonpath={.items[0].status.installedCSV}", log)
            self.assertIn(
                f"operators.coreos.com/{operator}-operator.kuadrant-system",
                log)
        self.assertIn(
            "delete pod -n kuadrant-system "
            "-l app=kuadrant,control-plane=controller-manager", log)
        # The rollout status carries a bounded --timeout.
        self.assertIn(
            "rollout status -n kuadrant-system "
            "deployment/kuadrant-operator-controller-manager "
            "--timeout=300s", log)

    def test_no_oc_fails_closed(self):
        # The chart's fail-closed no-oc check.
        self.stage_rendered_script()
        bin_dir = self.build_bin_dir(include_jq=False, include_oc=False)
        env = {
            "PATH": bin_dir,
            "HOME": self.work,
            "TMPDIR": self.work,
            "OC_LOG": os.path.join(self.work, "commands.log"),
            "CSV_READY_TIMEOUT_SECONDS": "1",
            "CSV_READY_POLL_INTERVAL_SECONDS": "1",
        }
        result = self.run_child(
            os.path.join(self.work, "restart-kuadrant-operator.sh"), env)
        self.assertNotEqual(result.returncode, 0)
        # No oc on PATH means oc was never invoked, so no call log exists
        # and the pod delete / rollout never ran.
        self.assertFalse(
            os.path.exists(os.path.join(self.work, "commands.log")))


# Fake oc for the authorino-patch smoke runs: serves the canned Deployment
# for get (the container-names probe for the set hook's bounded wait, the
# whole object for the conditional write) and records every patch payload.
FAKE_OC_PATCH = """\
#!/bin/bash
echo "$@" >> "$OC_LOG"
case "$1" in
  get)
    if [[ "$*" == *jsonpath* ]]; then
      printf '%s' "$OC_CONTAINER_NAMES"
    else
      cat "$OC_GET_FILE"
    fi
    ;;
  patch)
    for arg in "$@"; do
      if [[ "$arg" == --patch=* ]]; then
        printf '%s\\n' "${arg#--patch=}" >> "$OC_PATCH_LOG"
      fi
    done
    exit 0
    ;;
  *)
    echo "unexpected oc invocation: $*" >&2
    exit 64
    ;;
esac
"""

FOREIGN_ENV = [{"name": "RELATED_IMAGE_OTHER", "value": "kept"}]
FOREIGN_CONTAINER = {"name": "sidecar", "image": "example.invalid/sidecar"}


class PatchScriptSmokeTests(ChartFixture, support.FakeOcScriptFixture):
    """Executes the rendered authorino-patch scripts against a fake oc on
    the jq-only tool path (the shared preamble's conditional-write engine
    and the bounded wait are exercised; retry and conflict state-machine
    behavior is proven by live deploys, not here)."""

    work_prefix = "kuadrant-patch-smoke-"
    # date: the shared wait-for helper budgets its deadline in epoch seconds
    bin_tools = ["mktemp", "grep", "cat", "sleep", "date", "rm"]
    fake_oc_script = FAKE_OC_PATCH
    scripts = {}

    def setUp(self):
        super().setUp()
        cm = self.pick(self.by_kind(self.render()), "ConfigMap",
                       "authorino-patch-config")
        self.scripts = {name: cm["data"][name]
                        for name in ("hook-preamble.sh", "wait-for.sh",
                                     "authorino-patch-set.sh",
                                     "authorino-patch-remove.sh")}
        self.config = json.loads(cm["data"]["authorino.json"])

    def deployment_doc(self, containers, annotations=None):
        metadata = {"name": "authorino", "resourceVersion": "1597"}
        if annotations:
            metadata["annotations"] = annotations
        return {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": metadata,
            "spec": {"template": {"spec": {"containers": containers}}},
        }

    def run_script(self, script_name, doc, env_extra=None, include_jq=True):
        bin_dir = self.build_bin_dir(include_jq=include_jq)
        self.stage_scripts()
        with open(os.path.join(self.work, "authorino.json"), "w") as f:
            json.dump(self.config, f)
        deploy_file = os.path.join(self.work, "deployment.json")
        with open(deploy_file, "w") as f:
            json.dump(doc, f)
        self.clear_run_state()
        env = {
            "PATH": bin_dir,
            "HOME": self.work,
            "OC_LOG": os.path.join(self.work, "commands.log"),
            "OC_GET_FILE": deploy_file,
            "OC_PATCH_LOG": os.path.join(self.work, "patches.log"),
            "OC_CONTAINER_NAMES": "authorino sidecar",
            "CONFIG_FILE": os.path.join(self.work, "authorino.json"),
            "DEPLOYMENT_WAIT_TIMEOUT_SECONDS": "2",
            "DEPLOYMENT_POLL_INTERVAL_SECONDS": "1",
        }
        if env_extra:
            env.update(env_extra)
        return self.run_child(os.path.join(self.work, script_name), env)

    def test_set_success_records_priors_and_sets_values(self):
        # The operator's Deployment as first seen: empty resources, no env,
        # plus a foreign container the patch must preserve untouched.
        doc = self.deployment_doc(
            [{"name": "authorino", "resources": {}}, FOREIGN_CONTAINER])
        result = self.run_script("authorino-patch-set.sh", doc)
        self.assertEqual(result.returncode, 0, result.stderr)
        patches = self.patches()
        self.assertEqual(len(patches), 1)
        patch = patches[0]
        self.assertEqual(patch["metadata"]["resourceVersion"], "1597")
        self.assertEqual(
            json.loads(patch["metadata"]["annotations"][PROOF_ANNOTATION]),
            {"resources": {}, "env": {"GOMEMLIMIT": None}})
        container = next(c for c in
                         patch["spec"]["template"]["spec"]["containers"]
                         if c["name"] == "authorino")
        self.assertEqual(container["resources"],
                         {"limits": {"memory": "2Gi"},
                          "requests": {"memory": "1Gi"}})
        self.assertEqual(container["env"],
                         [{"name": "GOMEMLIMIT", "value": "1800MiB"}])
        # Unmanaged containers are never touched
        self.assertIn(FOREIGN_CONTAINER,
                      patch["spec"]["template"]["spec"]["containers"])

    def test_remove_success_restores_recorded_priors(self):
        annotations = {
            PROOF_ANNOTATION: json.dumps(
                {"resources": {}, "env": {"GOMEMLIMIT": None}})}
        doc = self.deployment_doc(
            [{"name": "authorino",
              "resources": {"limits": {"memory": "24Gi"},
                            "requests": {"memory": "8Gi"}},
              "env": FOREIGN_ENV + [{"name": "GOMEMLIMIT",
                                     "value": "21GiB"}]},
             FOREIGN_CONTAINER],
            annotations=annotations)
        result = self.run_script("authorino-patch-remove.sh", doc)
        self.assertEqual(result.returncode, 0, result.stderr)
        patches = self.patches()
        self.assertEqual(len(patches), 1)
        patch = patches[0]
        # The recorded priors come back: the empty resources object and the
        # absent GOMEMLIMIT entry (the foreign env entry is preserved); the
        # proof annotation is cleared.
        self.assertEqual(patch["metadata"]["annotations"],
                         {PROOF_ANNOTATION: None})
        container = next(c for c in
                         patch["spec"]["template"]["spec"]["containers"]
                         if c["name"] == "authorino")
        self.assertEqual(container["resources"], {})
        self.assertEqual(container["env"], FOREIGN_ENV)
        # Unmanaged containers are never touched
        self.assertIn(FOREIGN_CONTAINER,
                      patch["spec"]["template"]["spec"]["containers"])

    def test_remove_with_unrecorded_resources_leaves_them(self):
        # The fix-1 guard: a proof annotation that records no prior for the
        # resources object (an empty proof — the set hook never changed it)
        # leaves the operator's resources object untouched on the walk-back;
        # only the proof annotation clears. Objects are never modified
        # without proof.
        doc = self.deployment_doc(
            [{"name": "authorino",
              "resources": {"limits": {"memory": "24Gi"},
                            "requests": {"memory": "8Gi"}}},
             FOREIGN_CONTAINER],
            annotations={PROOF_ANNOTATION: "{}"})
        result = self.run_script("authorino-patch-remove.sh", doc)
        self.assertEqual(result.returncode, 0, result.stderr)
        patches = self.patches()
        self.assertEqual(len(patches), 1)
        patch = patches[0]
        self.assertEqual(patch["metadata"]["annotations"],
                         {PROOF_ANNOTATION: None})
        self.assertNotIn("spec", patch)

    def test_missing_jq_fails_before_any_write(self):
        # The chart's missing-jq check: the jq patch computation follows the
        # bounded Deployment wait, and the failure must surface before any
        # patch.
        doc = self.deployment_doc(
            [{"name": "authorino", "resources": {}}, FOREIGN_CONTAINER])
        result = self.run_script("authorino-patch-set.sh", doc,
                                 include_jq=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.patches(), [])


if __name__ == "__main__":
    unittest.main()
