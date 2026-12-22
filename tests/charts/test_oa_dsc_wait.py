"""Render contract and smoke set for the openshift-ai DataScienceCluster
readiness-wait hook surface (dsc-wait): the RBAC and the Job's env derive
from the chart's own rendered DataScienceCluster identity, the rendered
script's happy path (a Ready DSC) exits 0 after a single read against a
fake oc on a jq-equipped restricted PATH, and the chart's fail-closed
no-tool check. The state-machine behavior (retry cadence, the timeout
snapshot dump) is proven by live-cluster validation, not fixtures."""

import json
import os
import subprocess

import support

from oa_support import ChartFixture


# Fake oc for the dsc-wait smoke runs: serves the canned DSC document (or
# NotFound under OC_OBJECT_ABSENT) and records every invocation.
FAKE_OC_DSC = """\
#!/bin/bash
echo "$@" >> "$OC_LOG"
if [[ "$1" == "get" ]]; then
  if [ -n "$OC_OBJECT_ABSENT" ]; then
    echo "Error from server (NotFound): $2 not found" >&2
    exit 1
  fi
  cat "$OC_OBJECT_FILE"
  exit 0
fi
echo "unexpected oc invocation: $*" >&2
exit 64
"""


class _DscWaitFixture(ChartFixture, support.FakeOcScriptFixture):
    """Renders the dsc-wait family and stages its script ConfigMap beside
    the fake oc, running the entry script with the rendered Job env."""

    work_prefix = "oa-dscwait-"
    bin_tools = ["mktemp", "grep", "sleep", "rm", "cat", "date", "jq"]
    fake_oc_script = FAKE_OC_DSC

    def setUp(self):
        super().setUp()
        self.object_file = os.path.join(self.work, "dsc.json")

    def family(self, values=None):
        by_kind = self.by_kind(self.render(values))
        return {
            kind: [d for d in by_kind.get(kind, [])
                   if "dsc-wait" in d["metadata"]["name"]]
            for kind in ("Job", "ServiceAccount", "ClusterRole",
                         "ClusterRoleBinding", "ConfigMap")
        }

    def stage_script(self, fam):
        """Stages the family's three script keys into the work dir and
        returns (script path, the rendered Job env map)."""
        self.assertEqual(len(fam["ConfigMap"]), 1)
        for name in ("hook-preamble.sh", "wait-for.sh", "wait-dsc-ready.sh"):
            with open(os.path.join(self.work, name), "w") as f:
                f.write(fam["ConfigMap"][0]["data"][name])
        script = os.path.join(self.work, "wait-dsc-ready.sh")
        os.chmod(script, 0o755)
        env = {e["name"]: e["value"] for e in
               fam["Job"][0]["spec"]["template"]["spec"]["containers"][0]
               ["env"]}
        return script, env

    def run_script(self, env_extra, include_oc=True):
        env = {
            "PATH": self.build_bin_dir(include_oc=include_oc),
            "HOME": self.work,
            "TMPDIR": self.work,
            "OC_LOG": os.path.join(self.work, "commands.log"),
            "OC_OBJECT_FILE": self.object_file,
        }
        env.update(env_extra)
        # A stuck retry loop must end long before the subprocess timeout.
        env["WAIT_TIMEOUT"] = "2"
        env["POLL_INTERVAL"] = "1"
        return subprocess.run(
            ["/bin/bash", os.path.join(self.work, "wait-dsc-ready.sh")],
            capture_output=True, text=True, env=env, timeout=60)

    def log_lines(self):
        with open(os.path.join(self.work, "commands.log")) as f:
            return f.read().splitlines()


class DscWaitScriptTests(_DscWaitFixture):
    """The dsc-wait surface against a fake oc: one happy-path smoke (the
    jq tool path) plus the chart's fail-closed no-tool check."""

    def ready_dsc(self):
        return {
            "apiVersion": "datasciencecluster.opendatahub.io/v2",
            "kind": "DataScienceCluster",
            "metadata": {"name": "default-dsc"},
            "status": {"phase": "Ready"},
        }

    def test_ready_happy_path_smoke(self):
        fam = self.family()
        # The surface is read-only and derives its identity from the chart's
        # own rendered DataScienceCluster: a single Job (weight -5, removed
        # on hook success, persistent on failure) whose RBAC and env name
        # exactly the rendered manifest's group/plural/name.
        (group, _version) = next(
            d for d in self.render()
            if d["kind"] == "DataScienceCluster")["apiVersion"].split("/")
        self.assertEqual(
            [len(fam[k]) for k in
             ("Job", "ServiceAccount", "ClusterRole", "ClusterRoleBinding",
              "ConfigMap")], [1, 1, 1, 1, 1])
        for kind in ("ServiceAccount", "ConfigMap", "Job"):
            self.assertEqual(fam[kind][0]["metadata"]["namespace"],
                             "redhat-ods-applications", kind)
        self.assertEqual(fam["ClusterRole"][0]["rules"], [
            {"apiGroups": [group],
             "resources": ["datascienceclusters"],
             "resourceNames": ["default-dsc"],
             "verbs": ["get"]}])
        annotations = fam["Job"][0]["metadata"]["annotations"]
        self.assertEqual(annotations["helm.sh/hook"],
                         "post-install,post-upgrade")
        self.assertEqual(annotations["helm.sh/hook-weight"], "-5")
        self.assertEqual(annotations["helm.sh/hook-delete-policy"],
                         "before-hook-creation,hook-succeeded")
        script, env = self.stage_script(fam)
        self.assertEqual(env["WAIT_TIMEOUT"], "300")
        self.assertEqual(env["DSC_OC_RESOURCE"],
                         "datascienceclusters"
                         ".datasciencecluster.opendatahub.io/default-dsc")
        with open(self.object_file, "w") as f:
            json.dump(self.ready_dsc(), f)
        result = self.run_script(env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("reported Ready", result.stdout)
        # The Ready read is a single get; the hook never writes anything.
        gets = [l for l in self.log_lines() if l.startswith("get ")]
        self.assertEqual(len(gets), 1)
        self.assertIn(env["DSC_OC_RESOURCE"], gets[0])
        self.assertNotIn(" patch ", " ".join(self.log_lines()))

    def test_no_oc_fails_closed(self):
        # The chart's fail-closed no-tool check: with no oc on PATH the wait
        # script exits before any wait or API call.
        script, env = self.stage_script(self.family())
        result = self.run_script(env, include_oc=False)
        self.assertEqual(result.returncode, 1)
        self.assertIn("oc CLI is not available", result.stderr)
