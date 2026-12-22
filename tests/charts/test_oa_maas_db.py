"""Render contracts for the maasDb wiring surface (both modes plus the
gated-off default), the render-time validations, the script-ConfigMap
scoping invariant, and the wiring script smoke set."""

import base64
import json
import os
import subprocess

import support

from oa_support import ChartFixture

DB_URI = "postgresql://maas:secret@pg-primary.db-ns.svc:5432/maas\n"


def external_values(fixture):
    """externalCluster wiring values against a stubbed CNPG Cluster."""
    values = fixture.managed_maas()
    values["maasDb"] = {
        "wiring": "externalCluster", "waitTimeoutSeconds": 240,
        "infraNamespace": "redhat-ai-gateway-infra",
        "externalCluster": {"namespace": "db-ns", "name": "pg"}}
    return values


class MaasDbRenderTests(ChartFixture):
    """One representative render per maasDb wiring mode, the gated-off
    default, and the mode-composition validations."""

    def connection_values(self, **overrides):
        values = self.managed_maas()
        conn = {"host": "pg.db-ns.svc", "port": 5432, "user": "maas",
                "password": "s3cret", "database": "maas",
                "sslmode": "require"}
        conn.update(overrides)
        values["maasDb"] = {"wiring": "connection", "connection": conn}
        return values

    def external_values(self, **overrides):
        values = self.managed_maas()
        db = {"wiring": "externalCluster", "waitTimeoutSeconds": 240,
              "infraNamespace": "redhat-ai-gateway-infra",
              "externalCluster": {"namespace": "db-ns", "name": "pg"}}
        db.update(overrides)
        values["maasDb"] = db
        return values

    def test_default_wiring_renders_nothing(self):
        by_kind = self.by_kind(self.render(self.managed_maas()))
        fragments = ("create-maas-db-config", "delete-maas-db-config",
                     "maas-db-config", "maas-db")
        for kind in ("Job", "Secret", "ServiceAccount", "ConfigMap",
                     "Role", "RoleBinding", "ClusterRole",
                     "ClusterRoleBinding"):
            for fragment in fragments:
                self.assertEqual(
                    self.docs_named(by_kind, kind, fragment), [],
                    (kind, fragment))

    def test_connection_secret_renders(self):
        by_kind = self.by_kind(self.render(self.connection_values()))
        secret = self.pick(by_kind, "Secret", "maas-db-config")
        self.assertEqual(secret["metadata"]["namespace"],
                         "redhat-ods-applications")
        self.assertEqual(
            secret["stringData"]["DB_CONNECTION_URL"],
            "postgresql://maas:s3cret@pg.db-ns.svc:5432/maas?sslmode=require")
        # Mode 1 renders the Secret alone: no wiring hook plumbing.
        for fragment in ("create-maas-db-config", "delete-maas-db-config"):
            self.assertEqual(
                self.docs_named(by_kind, "Job", fragment), [])

    def test_external_cluster_surface_renders(self):
        by_kind = self.by_kind(self.render(self.external_values()))
        job = self.pick(by_kind, "Job", "create-maas-db-config")
        self.assertEqual(job["metadata"]["namespace"],
                         "redhat-ods-applications")
        annotations = job["metadata"]["annotations"]
        self.assertEqual(annotations["helm.sh/hook"],
                         "post-install,post-upgrade")
        # The positive weight runs the wiring after every other
        # post-install hook (dsc-wait -5, the rest 0) — maximal slack for
        # the product-created infrastructure namespace to exist before the
        # bounded namespace-wait starts.
        self.assertEqual(annotations["helm.sh/hook-weight"], "5")
        self.assertEqual(annotations["helm.sh/hook-delete-policy"],
                         "before-hook-creation,hook-succeeded")
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 270)
        env = {e["name"]: e["value"] for e in
               job["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["DB_SOURCE_SECRET"], "pg-app")
        self.assertEqual(env["DB_NAMESPACE"], "db-ns")
        self.assertEqual(env["INFRA_NAMESPACE"], "redhat-ai-gateway-infra")
        self.assertEqual(env["WAIT_TIMEOUT"], "240")
        # The walk-back Job deletes the proof-annotated target on uninstall.
        delete = self.pick(by_kind, "Job", "delete-maas-db-config")
        self.assertEqual(
            delete["metadata"]["annotations"]["helm.sh/hook"], "pre-delete")
        denv = {e["name"]: e["value"] for e in
                delete["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(denv["RESOURCE"], "secret/maas-db-config")
        self.assertEqual(denv["OBJECT_NAME"], "maas-db-config")
        self.assertEqual(denv["OBJECT_NAMESPACE"], "redhat-ai-gateway-infra")
        # The grants are cluster-scoped (the target namespace is
        # product-created and may not exist at apply): the target secret
        # name-scoped get/patch/delete, the one unscoped create, the
        # name-scoped source read, and the name-scoped namespace read.
        crb = self.docs_named(by_kind, "ClusterRoleBinding", "maas-db")[0]
        role = self.docs_named(by_kind, "ClusterRole",
                               crb["roleRef"]["name"])[0]
        self.assertEqual(role["rules"], [
            {"apiGroups": [""], "resources": ["secrets"],
             "resourceNames": ["maas-db-config"],
             "verbs": ["get", "patch", "delete"]},
            {"apiGroups": [""], "resources": ["secrets"],
             "verbs": ["create"]},
            {"apiGroups": [""], "resources": ["secrets"],
             "resourceNames": ["pg-app"], "verbs": ["get"]},
            {"apiGroups": [""], "resources": ["namespaces"],
             "resourceNames": ["redhat-ai-gateway-infra"],
             "verbs": ["get"]}])
        self.assertEqual(crb["subjects"], [{
            "kind": "ServiceAccount", "name": "create-maas-db-config",
            "namespace": "redhat-ods-applications"}])
        self.pick(by_kind, "ServiceAccount", "create-maas-db-config",
                  namespace="redhat-ods-applications")
        # Only the cluster-scoped grant above renders — no namespace-local
        # Role/RoleBinding in either namespace the hook reads or writes.
        for kind in ("Role", "RoleBinding"):
            self.assertEqual(self.docs_named(by_kind, kind, "maas-db"), [])
        # Mode 2 renders no release-manifest Secret: the hook writes the
        # target, so uninstall walks it back under proof.
        self.assertEqual([d for d in by_kind.get("Secret", [])
                          if d["metadata"]["name"] == "maas-db-config"], [])

    def test_unknown_wiring_fails(self):
        values = self.managed_maas()
        values["maasDb"] = {"wiring": "typo"}
        self.render(values, expect_failure=True)

    def test_connection_mode_requires_fields(self):
        self.render(self.connection_values(host=""), expect_failure=True)

    def test_external_cluster_mode_requires_fields(self):
        values = self.external_values()
        values["maasDb"]["externalCluster"]["name"] = ""
        self.render(values, expect_failure=True)


class MaasDbConfigMapTests(ChartFixture):
    """The maas-db script ConfigMap carries exactly its own scripts — the
    shared preamble and wait helper, the wiring script, and the shared
    delete lib — and no sibling family's scripts (inclusion is by explicit
    include, never a glob, which is what keeps the no-leakage
    invariant)."""

    def test_configmap_cannot_absorb_sibling_scripts(self):
        by_kind = self.by_kind(self.render(external_values(self)))
        cm = self.pick(by_kind, "ConfigMap", "create-maas-db-config-script")
        self.assertEqual(sorted(cm["data"]),
                         ["create-maas-db-config.sh",
                          "delete-chart-created-cr.sh",
                          "hook-preamble.sh", "wait-for.sh"])
        serialized = str(cm["data"])
        for sibling in ("update-secret-minio", "set-chart-created-cr",
                        "converge-operator-configs", "wait-dsc-ready",
                        "enforce-replicas", "restore-replicas"):
            self.assertNotIn(sibling, serialized)


# Fake oc for the wiring smoke run: serves the source secret's name and
# data key, the product-created namespace, and a live target Secret with a
# stale URI for the convergence probe; records every invocation. Any
# non-get/patch invocation (a create would mean a wrong-path bug) fails
# loudly.
FAKE_OC_WIRE = """\
#!/bin/bash
echo "$@" >> "$OC_LOG"
if [[ "$1" == "get" ]]; then
  if [[ "$*" == *" -o json"* ]]; then
    cat "$OC_TARGET_OBJ"
    exit 0
  fi
  if [[ "$*" == *metadata.name* ]]; then
    echo "$OC_SECRET"
    exit 0
  fi
  key=""
  for k in $OC_KEYS; do
    if [[ "$*" == *data.${k}* ]]; then key="$k"; fi
  done
  if [ -n "$key" ]; then
    payload="$(cat "$OC_READ/$key")"
    printf '%s' "$(printf '%s' "$payload" | base64)"
  fi
  exit 0
fi
if [[ "$1" == "get" && "$2" == "namespace" ]]; then
  echo "$OC_NAMESPACE"
  exit 0
fi
if [[ "$1" == "patch" ]]; then
  exit 0
fi
echo "unexpected oc invocation: $*" >&2
exit 64
"""

# The patch-failing variant of the wiring fake: the patch subcommand fails
# with a non-Conflict error (fatal to the shared engine) instead of
# succeeding.
FAKE_OC_WIRE_PATCH_FAIL = FAKE_OC_WIRE.replace(
    'if [[ "$1" == "patch" ]]; then\n  exit 0\nfi',
    'if [[ "$1" == "patch" ]]; then\n'
    '  echo "Error from server: the patch could not be applied" >&2\n'
    '  exit 1\nfi')


class _WireFixture(ChartFixture, support.FakeOcScriptFixture):
    """Renders the maas-db family and stages its script ConfigMap beside
    the fake oc, running the wiring script with the rendered Job env on a
    jq tool path."""

    work_prefix = "oa-maasdb-"
    bin_tools = ["mktemp", "grep", "sleep", "rm", "cat", "date", "base64",
                 "jq"]
    fake_oc_script = FAKE_OC_WIRE

    def external_values(self):
        return external_values(self)

    def setUp(self):
        super().setUp()
        self.read = os.path.join(self.work, "read")
        os.makedirs(self.read)
        self.target_obj = os.path.join(self.work, "target.json")

    def stage_script(self):
        fam = self.by_kind(self.render(external_values(self)))
        data = self.pick(fam, "ConfigMap",
                         "create-maas-db-config-script")["data"]
        for name in ("hook-preamble.sh", "wait-for.sh",
                     "create-maas-db-config.sh"):
            with open(os.path.join(self.work, name), "w") as f:
                f.write(data[name])
        script = os.path.join(self.work, "create-maas-db-config.sh")
        os.chmod(script, 0o755)
        env = {e["name"]: e["value"] for e in
               self.pick(fam, "Job", "create-maas-db-config")["spec"]
               ["template"]["spec"]["containers"][0]["env"]}
        return script, env

    def run_script(self, env):
        with open(os.path.join(self.read, "fqdn-uri"), "w") as f:
            f.write(DB_URI.strip())
        # The live target carries a stale URI under a foreign metadata set —
        # no chart-created proof — so the happy path converges by value.
        stale = "postgresql://stale:old@pg-primary.db-ns.svc:5432/maas"
        with open(self.target_obj, "w") as f:
            json.dump({
                "apiVersion": "v1", "kind": "Secret",
                "metadata": {"name": "maas-db-config",
                             "namespace": "redhat-ai-gateway-infra",
                             "resourceVersion": "42"},
                "data": {"DB_CONNECTION_URL":
                         base64.b64encode(stale.encode()).decode()}}, f)
        run_env = {
            "PATH": self.build_bin_dir(),
            "HOME": self.work,
            "TMPDIR": self.work,
            "OC_LOG": os.path.join(self.work, "commands.log"),
            "OC_SECRET": "pg-app",
            "OC_KEYS": "fqdn-uri",
            "OC_NAMESPACE": "redhat-ai-gateway-infra",
            "OC_READ": self.read,
            "OC_TARGET_OBJ": self.target_obj,
        }
        run_env.update(env)
        # A stuck retry loop must end long before the subprocess timeout.
        run_env["WAIT_TIMEOUT"] = "2"
        run_env["POLL_INTERVAL"] = "1"
        return subprocess.run(["/bin/bash", os.path.join(self.work,
            "create-maas-db-config.sh")],
            capture_output=True, text=True, env=run_env, timeout=60)

    def log_lines(self):
        with open(os.path.join(self.work, "commands.log")) as f:
            return f.read().splitlines()


class MaasDbScriptTests(_WireFixture):
    """Happy-path smoke for the rendered maas-db wiring script (as mounted
    from its ConfigMap) against a fake oc: both waits pass and a
    pre-existing target with a stale URI converges through the shared
    conditional-write engine (the create-under-proof path reuses the shared
    create_object contract, proven by live deploys)."""

    def test_happy_path_smoke(self):
        script, env = self.stage_script()
        result = self.run_script(env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Converged secret maas-db-config", result.stdout)
        # One write: the engine's merge patch, carrying the new URI and the
        # live resourceVersion as an argv argument, and never the proof
        # annotation — a pre-existing target the chart did not create is
        # converged, never annotated.
        mutations = [l for l in self.log_lines()
                     if not l.startswith(("get ", "echo "))]
        self.assertEqual([m.split()[0] for m in mutations], ["patch"])
        patch_line = mutations[0]
        self.assertIn(DB_URI.strip(), patch_line)
        self.assertIn("resourceVersion", patch_line)
        self.assertNotIn("chart-created", patch_line)
        # Both waits ran (source secret and product-created namespace), and
        # the URI never reaches the diagnostics.
        self.assertIn("get namespace redhat-ai-gateway-infra",
                      " ".join(self.log_lines()))
        self.assertNotIn("postgresql://", result.stdout + result.stderr)


class MaasDbPatchFailureTests(_WireFixture):
    """The shared engine's fatal paths must fail the hook: with the patch
    subcommand failing (a non-Conflict error, fatal to the engine), the
    wiring script exits nonzero instead of reporting completion."""

    fake_oc_script = FAKE_OC_WIRE_PATCH_FAIL

    def test_patch_failure_fails_the_hook(self):
        script, env = self.stage_script()
        result = self.run_script(env)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("failed to write secret maas-db-config", result.stderr)
        self.assertNotIn("the MaaS database wiring is complete",
                         result.stdout + result.stderr)
