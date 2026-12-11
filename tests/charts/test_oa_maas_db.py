"""Render contracts for the maasDb wiring surface (both modes plus the
gated-off default), the render-time validations, the ConfigMap-glob
no-leakage invariant, and the wiring script smoke set."""

import os

from oa_support import ChartFixture, HookScriptTests

DB_URI = "postgresql://maas:secret@pg-primary.db-ns.svc:5432/maas\n"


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
        fragments = ("create-maas-db-config", "maas-db-config", "maas-db")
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
        # Mode 1 renders the Secret alone: no mirror Job plumbing.
        self.assertEqual(
            self.docs_named(by_kind, "Job", "create-maas-db-config"), [])

    def test_external_cluster_surface_renders(self):
        by_kind = self.by_kind(self.render(self.external_values()))
        job = self.pick(by_kind, "Job", "create-maas-db-config")
        self.assertEqual(job["metadata"]["namespace"],
                         "redhat-ods-applications")
        annotations = job["metadata"]["annotations"]
        self.assertEqual(annotations["helm.sh/hook"],
                         "post-install,post-upgrade")
        self.assertEqual(annotations["helm.sh/hook-delete-policy"],
                         "before-hook-creation")
        self.assertEqual(job["spec"]["activeDeadlineSeconds"], 270)
        env = {e["name"]: e["value"] for e in
               job["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(env["DB_SOURCE_SECRET"], "pg-app")
        self.assertEqual(env["DB_NAMESPACE"], "db-ns")
        self.assertEqual(env["TARGET_NAMESPACE"], "redhat-ods-applications")
        self.assertEqual(env["INFRA_NAMESPACE"], "redhat-ai-gateway-infra")
        # The writer Role carries the one unscoped create (RBAC cannot scope
        # it by name) plus name-scoped get/patch on the target secret.
        writer = self.pick(by_kind, "Role", "create-maas-db-config",
                           namespace="redhat-ods-applications")
        self.assertEqual(writer["rules"], [
            {"apiGroups": [""], "resources": ["secrets"],
             "verbs": ["create"]},
            {"apiGroups": [""], "resources": ["secrets"],
             "resourceNames": ["maas-db-config"],
             "verbs": ["get", "patch"]}])
        # The source Role renders IN the referenced Cluster's namespace,
        # name-scoped to its bootstrap secret.
        source = self.pick(by_kind, "Role", "create-maas-db-config",
                           namespace="db-ns")
        self.assertEqual(source["rules"], [
            {"apiGroups": [""], "resources": ["secrets"],
             "resourceNames": ["pg-app"], "verbs": ["get"]}])
        # The poll grant is cluster-scoped (the infrastructure namespace may
        # not exist at apply) but read-only and name-scoped.
        crb = self.docs_named(by_kind, "ClusterRoleBinding", "maas-db")[0]
        poll = self.docs_named(by_kind, "ClusterRole",
                               crb["roleRef"]["name"])[0]
        self.assertEqual(poll["rules"], [
            {"apiGroups": [""], "resources": ["secrets"],
             "resourceNames": ["maas-db-config"], "verbs": ["get"]}])
        self.assertEqual(crb["subjects"], [{
            "kind": "ServiceAccount", "name": "create-maas-db-config",
            "namespace": "redhat-ods-applications"}])
        # Mode 2 renders no release-manifest Secret: the Job writes the
        # target secret, so uninstall leaves the wiring in place.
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


class MaasDbGlobTests(ChartFixture):
    """The maas-db script ConfigMap's files/* glob matches root-level files
    only, and every other script family lives in a subdirectory — the
    no-root-level-script-leakage invariant."""

    def test_glob_cannot_absorb_sibling_scripts(self):
        values = self.managed_maas()
        values["maasDb"] = {"wiring": "externalCluster",
                            "waitTimeoutSeconds": 240,
                            "externalCluster": {"namespace": "db-ns",
                                                "name": "pg"}}
        by_kind = self.by_kind(self.render(values))
        cm = self.pick(by_kind, "ConfigMap", "create-maas-db-config-script")
        self.assertEqual(sorted(cm["data"]),
                         ["create-maas-db-config.sh"])
        serialized = str(cm["data"])
        for sibling in ("update-secret-minio", "set-chart-created-cr",
                        "delete-chart-created-cr", "converge-operator-configs",
                        "enforce-replicas", "restore-replicas",
                        "hook-preamble", "wait-for"):
            self.assertNotIn(sibling, serialized)


class MaasDbScriptTests(HookScriptTests):
    """Happy-path smoke for the rendered maas-db wiring script (as mounted
    from its ConfigMap) against a fake oc binary."""

    secret_name = "src-secret"
    secret_keys = ("fqdn-uri",)

    def setUp(self):
        super().setUp()
        self.set_payload("fqdn-uri", DB_URI)

    def run_script(self, wait_timeout=10):
        values = self.managed_maas()
        values["maasDb"] = {
            "wiring": "externalCluster", "waitTimeoutSeconds": 240,
            "infraNamespace": "redhat-ai-gateway-infra",
            "externalCluster": {"namespace": "db-ns", "name": "pg"}}
        script = self.stage_rendered_script(
            values, "create-maas-db-config-script", "create-maas-db-config.sh")
        return self.execute(
            [script], wait_timeout, dict(
                DB_SOURCE_SECRET="pg-app",
                DB_NAMESPACE="db-ns",
                TARGET_NAMESPACE="redhat-ods-applications",
                INFRA_NAMESPACE="redhat-ai-gateway-infra",
                DB_WAIT_TIMEOUT=str(wait_timeout),
            ))

    def test_happy_path_smoke(self):
        result = self.run_script()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("applied", result.stdout)
        with open(os.path.join(self.target, "apply.yaml")) as f:
            target = f.read()
        # The URI reaches the target only through --from-file; the fake
        # apply-side capture carries the decoded payload
        self.assertIn(DB_URI.rstrip("\n"), target)
        argv = self.mutation_lines()
        self.assertEqual(len(argv), 2)
        self.assertIn("--from-file=DB_CONNECTION_URL=", " ".join(argv))
        self.assertNotIn("postgresql://", " ".join(argv))
        self.assert_absent(result, "postgresql://")
        # The bounded poll ran against the infrastructure namespace.
        self.assertIn("-n redhat-ai-gateway-infra", self.log())
