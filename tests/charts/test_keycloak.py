"""Focused tests for the keycloak chart: the default render's contract
(apiVersion pins, keycloak namespace pinning, the default-true boolean
contract, the single-logout client-attribute injection, and the proxy
header surface), the serving-certificate hook surface (the operator-created
Service is never a release manifest; the conditional-write hook Jobs render
with guard-without-pin pods and resourceName-scoped RBAC), the standard
client-scope set with its Keycloak 26.2 mapper shapes and the matched-
client union attachment, and the hook-script smoke set (one happy-path run
per script plus the chart's fail-closed no-tool check).

Render tests run the rendered chart through ``helm template`` against a
local stub of the postgres-cluster dependency and the real ``common``
library chart (which supplies the shared hook-preamble payload) — no
registry access. State-machine hook behavior (bounded waits, foreign-value
STOP, walk-back) is proven by live-cluster validation, not fixtures.
"""

import json
import os
import unittest

import support

CHART = os.path.abspath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "..", "..", "charts", "keycloak"))

CLIENT = "test-client"
USER = "alice"

# The conventional realm default client-scope set: every scope the chart's
# matched-client defaultClientScopes rendering references, each rendered by
# the chart (or replaced by name through the consumer's clientScopes
# passthrough)
STANDARD_SCOPES = ["groups", "profile", "email", "basic", "acr", "roles",
                   "service_account", "web-origins"]

# The serving-cert annotation the hook surface manages, and the secret name
# it sets by default
SERVING_CERT_ANNOTATION = "service.beta.openshift.io/serving-cert-secret-name"
SERVING_CERT_SECRET = "keycloak-internal-tls"

DEFAULT_TRUE_FIELDS = [
    ("realm", "loginWithEmailAllowed"),
    ("realm", "bruteForceProtected"),
    ("client", "enabled"),
    ("client", "standardFlowEnabled"),
    ("client", "directAccessGrantsEnabled"),
    ("client", "serviceAccountsEnabled"),
    ("user", "enabled"),
    ("user", "emailVerified"),
]


class ChartFixture(support.ChartFixture):
    chart = CHART
    tmp_prefix = "kc-test-"
    values_prefix = "kc-values-"

    def setUp(self):
        super().setUp()
        # The chart is hook-carrying: the common library supplies the
        # shared hook-preamble and hook-security-context named templates
        self.stage_real_dependency("common")

    def helm_template(self, values=None, namespace=None):
        self.stub_dependency()
        return super().helm_template(values, namespace)

    def base_realm(self):
        # Fixture users carry passwords so the render-failure paths for
        # passwordless users are only exercised deliberately
        return {"clients": {CLIENT: {}}, "users": {USER: {"password": "test-password"}}}

    def render_realm(self, realm):
        """Renders a single-realm values set; returns the realm spec of the
        rendered KeycloakRealmImport."""
        for d in self.render({"realms": {"test": realm}}):
            if (d["kind"] == "KeycloakRealmImport"
                    and d["metadata"]["name"] == "test"):
                return d["spec"]["realm"]
        self.fail("KeycloakRealmImport 'test' not rendered")

    def rendered_client(self, values, realm_name, client_id):
        """Renders arbitrary values; returns the realm client with the
        given clientId from the named KeycloakRealmImport."""
        for d in self.render(values):
            if (d["kind"] == "KeycloakRealmImport"
                    and d["metadata"]["name"] == realm_name):
                return next(c for c in d["spec"]["realm"]["clients"]
                            if c["clientId"] == client_id)
        self.fail(f"KeycloakRealmImport '{realm_name}' not rendered")

    @staticmethod
    def get_field(realm, scope, field):
        if scope == "realm":
            return realm[field]
        if scope == "client":
            return realm["clients"][0][field]
        return next(u for u in realm["users"]
                    if u["username"] == USER)[field]


class DefaultRenderTests(ChartFixture):
    def test_default_render_matches_contract(self):
        docs = self.render({"realms": {"test": self.base_realm()}})
        # Pinned to v2alpha1 because operators at least as old as 26.2.16
        # (the target cluster's version) reject v2beta1; later releases
        # (26.6+) still serve v2alpha1, deprecated but with identical schema.
        kinds = {d["kind"]: d["apiVersion"] for d in docs}
        for kind in ("Keycloak", "KeycloakRealmImport"):
            self.assertEqual(kinds[kind], "k8s.keycloak.org/v2alpha1", kind)
        # The RHBK OperatorGroup watches the keycloak namespace only, so
        # every template pins it outright — the release namespace is free
        # (the fixture renders into test-release-ns)
        for d in docs:
            self.assertEqual(d["metadata"]["namespace"], "keycloak", d)
        # The operator-created Service is never a release manifest — a
        # rendered metadata-only copy SSA-applies an invalid portless
        # Service on fresh installs. The serving-certificate annotation it
        # needs is set by the serving-cert hook surface instead
        self.assertNotIn("Service", {d["kind"] for d in docs})
        # The Keycloak CR carries the proxy-header surface so the issuer
        # URL derives from the reencrypt Route's forwarded host rather
        # than the container port
        keycloak = next(d for d in docs if d["kind"] == "Keycloak")
        self.assertEqual(keycloak["spec"]["proxy"], {"headers": "xforwarded"})
        # No boolean field set anywhere: the eight default-true fields render
        # true and fullScopeAllowed is absent.
        realm = self.render_realm(self.base_realm())
        for scope, field in DEFAULT_TRUE_FIELDS:
            self.assertIs(self.get_field(realm, scope, field), True,
                          (scope, field))
        self.assertNotIn("fullScopeAllowed", realm["clients"][0])

    def test_identity_model_renders_explicit_groups(self):
        # The groups map is the only group source; memberships render
        # per-user (generated users default to [user]); no role management
        # renders anywhere.
        realm = {
            "clients": {CLIENT: {}},
            "groups": {"user": {},
                       "cluster-admins": {"attributes": {"tier": "admin"}}},
            "generated": {"prefix": "user", "count": 2,
                          "password": "gen-password"},
            "users": {USER: {"password": "test-password",
                             "groups": ["cluster-admins"]}},
        }
        realm_spec = self.render_realm(realm)
        self.assertEqual(
            [g["name"] for g in realm_spec["groups"]],
            ["cluster-admins", "user"])
        self.assertEqual(
            realm_spec["groups"][0]["attributes"], {"tier": "admin"})
        users = {u["username"]: u for u in realm_spec["users"]}
        self.assertEqual(users["user1"]["groups"], ["user"])
        self.assertEqual(users["user2"]["groups"], ["user"])
        self.assertEqual(users[USER]["groups"], ["cluster-admins"])
        self.assertNotIn("roles", realm_spec)
        self.assertNotIn("defaultRoles", realm_spec)
        for user in realm_spec["users"]:
            self.assertNotIn("realmRoles", user)

    def test_groups_claim_scope_and_client_wiring(self):
        # The groups client scope carrying the group-membership mapper
        # renders unconditionally, the full standard client-scope set
        # renders around it, and the client matched by
        # global.oidc.realm/clientId (which defines no defaultClientScopes)
        # renders the conventional realm default set including groups. The
        # realm is named sso to match global.oidc.realm and exercise the
        # client match.
        realm = {
            "clients": {"ocp-idp": {}},
            "groups": {"user": {}},
            "generated": {"count": 1, "password": "gen-password"},
        }
        docs = self.render({"realms": {"sso": realm}})
        realm_spec = next(d["spec"]["realm"] for d in docs
                          if d["kind"] == "KeycloakRealmImport"
                          and d["metadata"]["name"] == "sso")
        self.assertEqual(sorted(s["name"] for s in realm_spec["clientScopes"]),
                         sorted(STANDARD_SCOPES))
        scope = next(s for s in realm_spec["clientScopes"]
                     if s["name"] == "groups")
        mapper = scope["protocolMappers"][0]
        self.assertEqual(mapper["protocolMapper"],
                         "oidc-group-membership-mapper")
        self.assertEqual(mapper["config"]["claim.name"], "groups")
        self.assertEqual(mapper["config"]["full.path"], "false")
        self.assertEqual(scope["attributes"]["include.in.token.scope"],
                         "false")
        client = next(c for c in realm_spec["clients"]
                      if c["clientId"] == "ocp-idp")
        self.assertEqual(client["defaultClientScopes"],
                         ["acr", "basic", "email", "groups", "profile",
                          "roles", "service_account", "web-origins"])

    def test_standard_scopes_carry_keycloak_26_2_mappers(self):
        # The rendered standard scopes carry their standard Keycloak 26.2
        # mapper shapes (grounded against upstream
        # OIDCLoginProtocolFactory): the profile scope maps
        # username -> preferred_username through the usermodel attribute
        # mapper, and the email scope maps the email property and the
        # email_verified boolean property.
        realm_spec = self.render_realm(self.base_realm())
        scopes = {s["name"]: s for s in realm_spec["clientScopes"]}
        profile_mappers = {m["name"]: m for m in scopes["profile"]["protocolMappers"]}
        self.assertEqual(
            profile_mappers["username"]["config"],
            {"user.attribute": "username",
             "claim.name": "preferred_username",
             "jsonType.label": "String",
             "access.token.claim": "true",
             "id.token.claim": "true",
             "userinfo.token.claim": "true",
             "introspection.token.claim": "true"})
        self.assertEqual(
            profile_mappers["username"]["protocolMapper"],
            "oidc-usermodel-attribute-mapper")
        self.assertEqual(
            profile_mappers["full name"]["protocolMapper"],
            "oidc-full-name-mapper")
        email_mappers = {m["name"]: m for m in scopes["email"]["protocolMappers"]}
        # The email claim maps through the usermodel attribute mapper per
        # the upstream 26.2 shape, not the property mapper
        self.assertEqual(
            email_mappers["email"]["protocolMapper"],
            "oidc-usermodel-attribute-mapper")
        self.assertEqual(
            email_mappers["email verified"]["config"],
            {"user.attribute": "emailVerified",
             "claim.name": "email_verified",
             "jsonType.label": "boolean",
             "access.token.claim": "true",
             "id.token.claim": "true",
             "userinfo.token.claim": "true",
             "introspection.token.claim": "true"})
        # The basic scope carries the standard sub + auth_time pair
        basic_mappers = {m["name"]: m for m in scopes["basic"]["protocolMappers"]}
        self.assertEqual(
            {m["protocolMapper"] for m in basic_mappers.values()},
            {"oidc-sub-mapper", "oidc-usersessionmodel-note-mapper"})
        self.assertEqual(
            basic_mappers["auth_time"]["config"]["user.session.note"],
            "AUTH_TIME")

    def test_consumer_scopes_win_on_collision(self):
        # A consumer clientScopes passthrough entry replaces the chart's
        # rendering of the same-named standard scope; the chart fills only
        # the names the consumer does not define.
        realm = {
            "clients": {CLIENT: {}},
            "clientScopes": [{
                "name": "basic",
                "description": "consumer basic",
                "protocol": "openid-connect",
            }],
        }
        realm_spec = self.render_realm(realm)
        basic_scopes = [s for s in realm_spec["clientScopes"]
                        if s["name"] == "basic"]
        self.assertEqual(len(basic_scopes), 1)
        self.assertEqual(basic_scopes[0]["description"], "consumer basic")
        self.assertEqual(sorted(s["name"] for s in realm_spec["clientScopes"]),
                         sorted(STANDARD_SCOPES))

    def test_matched_client_union_and_non_matched_verbatim(self):
        # The matched client's rendered defaultClientScopes is the union of
        # the consumer list and the conventional set (consumer entries win,
        # omitted conventional entries append); a non-matched client's list
        # renders verbatim.
        values = {"realms": {
            "sso": {"clients": {"ocp-idp": {
                "defaultClientScopes": ["profile", "email"]}}},
            "test": {"clients": {CLIENT: {
                "defaultClientScopes": ["profile"]}}},
        }}
        docs = self.render(values)
        realms = {d["metadata"]["name"]: d["spec"]["realm"] for d in docs
                  if d["kind"] == "KeycloakRealmImport"}
        matched = next(c for c in realms["sso"]["clients"]
                       if c["clientId"] == "ocp-idp")
        self.assertEqual(
            matched["defaultClientScopes"],
            ["profile", "email", "acr", "basic", "groups", "roles",
             "service_account", "web-origins"])
        unmatched = next(c for c in realms["test"]["clients"]
                         if c["clientId"] == CLIENT)
        self.assertEqual(unmatched["defaultClientScopes"], ["profile"])

    def test_matching_client_receives_logout_redirect_attribute(self):
        # The single-logout client-attribute injection: the client named by
        # global.oidc.clientId rendering in the realm named by
        # global.oidc.realm receives post.logout.redirect.uris pointing at
        # the derived console host.
        values = {"realms": {"sso": {"clients": {"ocp-idp": {}}}}}
        client = self.rendered_client(values, "sso", "ocp-idp")
        self.assertEqual(client["attributes"], {
            "post.logout.redirect.uris":
                "https://console-openshift-console.apps.cluster.example.com",
        })


class PostgresNamespaceGuardTests(ChartFixture):
    """The postgres namespace pin is render-enforced: the Keycloak CR pins
    the keycloak namespace and the db host defaults to same-namespace
    short-name DNS, so a Cluster anywhere else silently breaks the database
    connection — the render fails instead."""

    def test_foreign_postgres_namespace_fails_render(self):
        self.render_failure(
            {"postgres": {"enabled": True, "namespace": "database"}})


class IdentityValidationGuardTests(ChartFixture):
    """The identity contract is render-enforced: a user referencing a group
    the realm's groups map does not define fails the render."""

    def test_dangling_group_reference_fails_render(self):
        realm = {
            "clients": {CLIENT: {}},
            "groups": {"user": {}},
            "users": {USER: {"password": "test-password",
                             "groups": ["cluster-admins"]}},
        }
        self.render_failure({"realms": {"test": realm}})


class ServingCertSurfaceTests(ChartFixture):
    """The always-on serving-cert hook surface renders the set (post-install,
    post-upgrade) and remove (pre-delete) hook Jobs, the script ConfigMap,
    and a ServiceAccount/Role/RoleBinding whose grants are
    resourceName-scoped to exactly the operator-created Service — no create
    or delete verb, because the Jobs wait for the operator to create it."""

    def test_serving_cert_surface_renders(self):
        by_kind = self.by_kind(self.render())
        set_job = self.pick(by_kind, "Job", "serving-cert-set")
        self.assertEqual(
            set_job["metadata"]["annotations"]["helm.sh/hook"],
            "post-install,post-upgrade")
        remove_job = self.pick(by_kind, "Job", "serving-cert-remove")
        self.assertEqual(
            remove_job["metadata"]["annotations"]["helm.sh/hook"],
            "pre-delete")
        for job in (set_job, remove_job):
            # Weight -5 runs the serving-cert surface before every weight-0
            # hook in a multi-chart release, where a failing same-weight hook
            # sorting earlier aborts the whole hook sequence
            self.assertEqual(
                job["metadata"]["annotations"]["helm.sh/hook-weight"], "-5")
            self.assertEqual(job["metadata"]["namespace"], "keycloak")
            self.assertEqual(
                job["spec"]["template"]["spec"]["serviceAccountName"],
                "serving-cert")
        # The RBAC surface is resourceName-scoped get/patch on exactly the
        # operator-created Service
        role = self.pick(by_kind, "Role", "serving-cert")
        self.assertEqual(role["metadata"]["namespace"], "keycloak")
        self.assertEqual(role["rules"], [{
            "apiGroups": [""],
            "resources": ["services"],
            "resourceNames": ["keycloak-service"],
            "verbs": ["get", "patch"],
        }])
        # The RoleBinding subject must pin the same namespace as the
        # ServiceAccount it binds — the hook Jobs run in the keycloak
        # namespace, and a subject in the release namespace would leave
        # them Unauthorized there
        service_account = self.pick(by_kind, "ServiceAccount", "serving-cert")
        binding = self.pick(by_kind, "RoleBinding", "serving-cert")
        self.assertEqual(binding["subjects"], [{
            "kind": "ServiceAccount",
            "name": "serving-cert",
            "namespace": service_account["metadata"]["namespace"],
        }])
        self.assertEqual(service_account["metadata"]["namespace"], "keycloak")
        # The script ConfigMap carries both scripts and the shared preamble
        cm = self.pick(by_kind, "ConfigMap", "serving-cert-config")
        for key in ("hook-preamble.sh", "serving-cert-set.sh",
                    "serving-cert-remove.sh"):
            self.assertIn(key, cm["data"])


class HookGuardTests(ChartFixture):
    """Every hook Job container carries the guard-without-pin
    securityContext: the four restricted-pod guards and no
    runAsUser/runAsGroup anywhere in the pod — restricted SCCs assign the
    namespace range UID to UID-less pods, and a pin would fight that
    platform assignment."""

    def test_every_hook_job_is_guarded_without_pin(self):
        jobs = support.hook_jobs(self.render())
        self.assertEqual(
            sorted(j["metadata"]["name"] for j in jobs),
            ["serving-cert-remove", "serving-cert-set"])
        for job in jobs:
            support.assert_guard_without_pin(
                self, job["spec"]["template"]["spec"])


# Fake oc for the hook-script smoke runs: serves a canned Service object for
# get (bumping the served metadata.resourceVersion on every get, so a retry
# could only patch successfully with a version from a fresh read) and
# records every --patch= payload. Every invocation is logged.
FAKE_OC_SCRIPT = """\
#!/bin/bash
echo "$@" >> "$OC_LOG"
if [[ "$1" == "get" ]]; then
  rv_file="$OC_GET_FILE.rv"
  if [[ -f "$rv_file" ]]; then
    next_rv=$(($(cat "$rv_file") + 1))
  else
    next_rv=$(grep -oE '"resourceVersion": *"[0-9]+"' "$OC_GET_FILE" | grep -oE '[0-9]+')
  fi
  echo "$next_rv" > "$rv_file"
  sed "s/\\"resourceVersion\\": *\\"[0-9]*\\"/\\"resourceVersion\\": \\"$next_rv\\"/" "$OC_GET_FILE"
elif [[ "$1" == "patch" ]]; then
  for arg in "$@"; do
    if [[ "$arg" == --patch=* ]]; then
      printf '%s\\n' "${arg#--patch=}" >> "$OC_PATCH_LOG"
    fi
  done
  exit 0
else
  echo "unexpected oc invocation: $*" >&2
  exit 64
fi
"""


class FakeOcScriptFixture(ChartFixture, support.FakeOcScriptFixture):
    """Restricted-PATH harness for the keycloak hook scripts; the canned oc
    program (rv-bumping get, --patch= capture) is this module's
    FAKE_OC_SCRIPT."""

    work_prefix = "kc-script-"
    bin_tools = ["mktemp", "grep", "cat", "sed", "sleep", "rm", "env", "sort",
                 "date"]
    fake_oc_script = FAKE_OC_SCRIPT
    get_file_name = "service.json"

    def setUp(self):
        super().setUp()
        cm = self.pick(self.by_kind(self.render()),
                       "ConfigMap", "serving-cert-config")
        self.scripts = {name: cm["data"][name]
                        for name in ("hook-preamble.sh", "serving-cert-set.sh",
                                     "serving-cert-remove.sh")}

    def service_doc(self, annotations=None, resource_version="1597"):
        doc = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "keycloak-service",
                         "namespace": "keycloak",
                         "resourceVersion": resource_version},
            "spec": {"ports": [{"port": 8443}]},
        }
        if annotations:
            doc["metadata"]["annotations"] = annotations
        return doc

    def canned_doc(self):
        return self.service_doc()

    def script_env(self):
        return {
            "SERVICE_NAME": "keycloak-service",
            "SERVING_CERT_SECRET_NAME": SERVING_CERT_SECRET,
            "WAIT_TIMEOUT": "2",
            "POLL_INTERVAL": "0",
        }


class ServingCertScriptTests(FakeOcScriptFixture):
    """Smoke set for the rendered serving-cert hook scripts: one happy-path
    run per script plus the chart's fail-closed no-tool check."""

    def test_set_success_on_absent_annotation(self):
        result = self.run_script("serving-cert-set.sh", self.service_doc())
        self.assertEqual(result.returncode, 0, result.stderr)
        patches = self.patches()
        self.assertEqual(len(patches), 1)
        patch = patches[0]
        # The fake bumps the served resourceVersion on every get: the
        # bounded wait's get served 1597, the conditional write's fresh
        # read served 1598
        self.assertEqual(patch["metadata"]["resourceVersion"], "1598")
        annotations = patch["metadata"]["annotations"]
        self.assertEqual(annotations[SERVING_CERT_ANNOTATION],
                         SERVING_CERT_SECRET)
        # The proof annotation records what the set hook set
        self.assertEqual(
            json.loads(annotations["keycloak/proof"]),
            {"servingCertSecretName": SERVING_CERT_SECRET})
        # Only the annotation surface is patched — never the operator-owned
        # Service spec
        self.assertEqual(list(patch.keys()), ["metadata"])
        self.assertNotIn("spec", patch)

    def test_remove_success_under_proof(self):
        proof = json.dumps({"servingCertSecretName": SERVING_CERT_SECRET})
        result = self.run_script(
            "serving-cert-remove.sh",
            self.service_doc({SERVING_CERT_ANNOTATION: SERVING_CERT_SECRET,
                              "keycloak/proof": proof}))
        self.assertEqual(result.returncode, 0, result.stderr)
        patches = self.patches()
        self.assertEqual(len(patches), 1)
        # The pre-read get served 1597, the conditional write's fresh read
        # served 1598
        self.assertEqual(patches[0], {
            "metadata": {"resourceVersion": "1598",
                         "annotations": {SERVING_CERT_ANNOTATION: None,
                                         "keycloak/proof": None}},
        })

    def test_missing_json_tool_fails_before_any_cluster_call(self):
        # The chart's fail-closed no-tool check.
        result = self.run_script("serving-cert-set.sh", self.service_doc(),
                                 include_python=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(self.patches(), [])
        self.assertFalse(
            os.path.exists(os.path.join(self.work, "commands.log")),
            "oc must not be invoked when no JSON tool is available")


if __name__ == "__main__":
    unittest.main()
