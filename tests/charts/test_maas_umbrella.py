"""Regression tests for the maas-umbrella example composition. The module
covers the umbrella-level wiring contract: the keycloak subchart reads
`realms` from the umbrella's top-level values (a `realms` block nested under
another subchart's key renders nothing), the ocp-idp client disables direct
access grants, the keycloak subchart pins namespace keycloak on every
resource so they co-locate inside the RHBK OperatorGroup's watch scope, and
the kuadrant subchart renders the Kuadrant/Authorino enforcement plane the
MaaS governance policy objects require.

Render tests copy the umbrella and the real keycloak and kuadrant charts
into a temp dir, stub the remaining subchart dependencies locally
(postgres-cluster nested inside keycloak is a bare stub, as is the umbrella's
top-level postgres-cluster; the common library
nested inside keycloak and kuadrant is the real chart, which supplies its
hook-payload named templates), and run ``helm template``. No real API or
network is contacted.
"""

import os
import shutil
import subprocess
import tempfile
import unittest

import yaml

TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
REPO_ROOT = os.path.abspath(os.path.join(TESTS_DIR, "..", ".."))
UMBRELLA = os.path.join(REPO_ROOT, "examples", "maas-umbrella")
KEYCLOAK = os.path.join(REPO_ROOT, "charts", "keycloak")

RELEASE_NS = "keycloak"


def docs(text):
    return [d for d in yaml.safe_load_all(text) if d is not None]


class UmbrellaFixture(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="umbrella-test-")
        self.addCleanup(shutil.rmtree, self.dir)
        self.umbrella = self.build_umbrella()

    def build_umbrella(self):
        """Copies the umbrella and its subchart dependencies into a local
        composition: the real keycloak and kuadrant charts with stubbed
        nested postgres-cluster, and bare stubs for keycloak-auth and
        openshift-ai."""
        umbrella = os.path.join(self.dir, "maas-umbrella")
        shutil.copytree(
            UMBRELLA, umbrella, dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("charts", "Chart.lock"))

        subcharts = os.path.join(umbrella, "charts")
        keycloak = os.path.join(subcharts, "keycloak")
        shutil.copytree(
            KEYCLOAK, keycloak, dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("charts", "Chart.lock"))
        self.stub_chart(os.path.join(keycloak, "charts", "postgres-cluster"))
        # The keycloak chart is hook-carrying and vendors the real common
        # library chart (its hook-preamble payload is a named template)
        shutil.copytree(
            os.path.join(REPO_ROOT, "charts", "common"),
            os.path.join(keycloak, "charts", "common"),
            dirs_exist_ok=True)

        # The kuadrant chart is hook-carrying the same way; vendoring the
        # real chart keeps its Kuadrant/Authorino CRs in the composition
        kuadrant = os.path.join(subcharts, "kuadrant")
        shutil.copytree(
            os.path.join(REPO_ROOT, "charts", "kuadrant"), kuadrant,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns("charts", "Chart.lock"))
        shutil.copytree(
            os.path.join(REPO_ROOT, "charts", "common"),
            os.path.join(kuadrant, "charts", "common"),
            dirs_exist_ok=True)

        for name in ("cert-manager", "keycloak-auth", "openshift-ai",
                     "postgres-cluster"):
            self.stub_chart(os.path.join(subcharts, name))

        self.rewrite_dependencies(umbrella, subcharts)
        self.run_cmd(["helm", "dependency", "build", umbrella])
        return umbrella

    @staticmethod
    def stub_chart(path):
        os.makedirs(os.path.join(path, "templates"))
        with open(os.path.join(path, "Chart.yaml"), "w") as f:
            f.write("apiVersion: v2\nname: %s\nversion: 0.0.0\n"
                    % os.path.basename(path))
        with open(os.path.join(path, "templates", "stub.yaml"), "w") as f:
            f.write("# stub: renders no objects\n")

    @staticmethod
    def rewrite_dependencies(chart_dir, subcharts):
        with open(os.path.join(chart_dir, "Chart.yaml")) as f:
            chart = yaml.safe_load(f)
        for dep in chart["dependencies"]:
            dep["repository"] = "file://" + os.path.join(subcharts, dep["name"])
            dep["version"] = "*"
        with open(os.path.join(chart_dir, "Chart.yaml"), "w") as f:
            yaml.safe_dump(chart, f, sort_keys=False)

    @staticmethod
    def run_cmd(cmd):
        result = subprocess.run(cmd, capture_output=True, text=True)
        if result.returncode != 0:
            raise AssertionError("%s failed: %s" % (cmd[0], result.stderr))

    def render(self, namespace=RELEASE_NS):
        result = subprocess.run(
            ["helm", "template", "maas-umbrella", self.umbrella,
             "--namespace", namespace],
            capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        return docs(result.stdout)


class RealmCompositionTests(UmbrellaFixture):
    def realm_import(self):
        rendered = [d for d in self.render()
                    if d["kind"] == "KeycloakRealmImport"]
        self.assertEqual(
            [d["metadata"]["name"] for d in rendered], ["sso"],
            "exactly the global.oidc.realm must render a KeycloakRealmImport")
        return rendered[0]

    def test_realm_sso_renders_from_top_level_values(self):
        realm = self.realm_import()["spec"]["realm"]
        self.assertEqual(realm["realm"], "sso")
        self.assertEqual(realm["id"], "sso")
        client = next(c for c in realm["clients"]
                      if c["clientId"] == "ocp-idp")
        self.assertIs(client["directAccessGrantsEnabled"], False)


class KeycloakNamespacePinningTests(UmbrellaFixture):
    def test_keycloak_resources_pin_the_keycloak_namespace(self):
        # The keycloak subchart pins namespace keycloak on every
        # Keycloak, KeycloakRealmImport, and Route it renders, so they
        # co-locate inside the RHBK OperatorGroup's watch scope whatever
        # namespace the umbrella release installs into — proven by
        # rendering the umbrella into a deliberately foreign release
        # namespace
        rendered = [d for d in self.render(namespace="foreign-ns")
                    if d["kind"] in ("Keycloak", "KeycloakRealmImport",
                                     "Route")]
        self.assertEqual(
            {d["kind"] for d in rendered},
            {"Keycloak", "KeycloakRealmImport", "Route"})
        for d in rendered:
            self.assertEqual(d["metadata"]["namespace"], "keycloak",
                             (d["kind"], d["metadata"]["name"]))


class KuadrantCompositionTests(UmbrellaFixture):
    def test_umbrella_renders_the_kuadrant_enforcement_plane(self):
        # The umbrella's composition must include the Kuadrant singleton and
        # the Authorino instance — the MaaS machinery's policy objects are
        # Kuadrant CRs and are inert without them
        rendered = [d for d in self.render()
                    if d["kind"] in ("Kuadrant", "Authorino")]
        self.assertEqual(
            {(d["kind"], d["metadata"]["name"]) for d in rendered},
            {("Kuadrant", "kuadrant"), ("Authorino", "authorino")})
        for d in rendered:
            self.assertEqual(d["metadata"]["namespace"], "kuadrant-system")


if __name__ == "__main__":
    unittest.main()
