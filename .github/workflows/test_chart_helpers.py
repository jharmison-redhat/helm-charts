"""Regression tests for the Python chart CI helpers.

Network (urllib), subprocess, and sleep calls are mocked; no Helm or registry
token is required.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import chart_ci
import chart_metadata
import chart_versions


class ChartMetadataTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()

    def write_chart(self, text):
        with open(os.path.join(self.dir, chart_metadata.CHART_FILE), "w") as f:
            f.write(text)

    def test_loads_reordered_quoted_fields(self):
        self.write_chart('version: "1.2.3"\nname: ' + "'my-chart'\n")
        chart = chart_metadata.load_chart(self.dir)
        self.assertEqual(chart["name"], "my-chart")
        self.assertEqual(chart["version"], "1.2.3")

    def test_flow_dependencies_list(self):
        self.write_chart(
            "name: c\nversion: 1.0.0\ndependencies: [{name: dep, repository: oci://x}]\n")
        self.assertEqual(
            chart_metadata.dependencies(self.dir),
            [{"name": "dep", "repository": "oci://x"}])

    def test_missing_file_raises(self):
        with self.assertRaises(chart_metadata.ChartMetadataError):
            chart_metadata.load_chart(self.dir)

    def test_invalid_yaml_raises(self):
        self.write_chart("name: [unclosed\n")
        with self.assertRaises(chart_metadata.ChartMetadataError):
            chart_metadata.load_chart(self.dir)

    def test_missing_required_field_raises(self):
        self.write_chart("name: c\n")
        with self.assertRaises(chart_metadata.ChartMetadataError):
            chart_metadata.load_chart(self.dir)

    def test_dependency_without_name_raises(self):
        self.write_chart("name: c\nversion: 1\ndependencies:\n  - repository: oci://x\n")
        with self.assertRaises(chart_metadata.ChartMetadataError):
            chart_metadata.load_chart(self.dir)


class PreparerTest(unittest.TestCase):
    """Preparer tests build a tiny fake repo graph with stub helm."""

    def setUp(self):
        self.root_ctx = mock.patch.object(chart_ci, "REPO_ROOT", "/nonexistent")
        self.root_ctx.start()
        self.addCleanup(self.root_ctx.stop)
        real_run = subprocess.run
        self.helm_ctx = mock.patch.object(chart_ci.subprocess, "run")
        self.helm = self.helm_ctx.start()
        # Real filesystem commands (cp/rm) run; helm calls are stubbed.
        self.helm.side_effect = lambda args, **kw: (
            subprocess.CompletedProcess(args, 0)
            if args and args[0] == "helm" else real_run(args, **kw))
        self.addCleanup(self.helm_ctx.stop)

    def chart(self, name, deps=(), version="1.0.0"):
        d = tempfile.mkdtemp(prefix=name + "-")
        with open(os.path.join(d, chart_metadata.CHART_FILE), "w") as f:
            f.write(f"name: {name}\nversion: {version}\n")
            if deps:
                f.write("dependencies:\n")
                for dep_name, repo in deps:
                    f.write(f"  - name: {dep_name}\n    repository: {repo}\n")
                    f.write("    alias: pg\n    condition: pg.enabled\n")
        return d

    def prepared_chart(self, dest):
        with open(os.path.join(dest, chart_metadata.CHART_FILE)) as f:
            return chart_metadata.load_chart(dest)

    def test_self_cycle_fails(self):
        d = self.chart("selfy", deps=[("selfy", "oci://ghcr.io/o/helm-charts")])
        with self.assertRaises(SystemExit):
            chart_ci.prepare_local(d)

    def test_two_node_cycle_fails(self):
        a = self.chart("cyc-a", deps=[("cyc-b", "oci://ghcr.io/o/helm-charts")])
        b = self.chart("cyc-b", deps=[("cyc-a", "oci://ghcr.io/o/helm-charts")])
        self.assertTrue(os.path.isdir(b))
        with mock.patch.dict(os.environ, {}):
            with self.assertRaises(SystemExit):
                chart_ci.prepare_local(a, cache={}, stack=[])
        # Point REPO_ROOT at the scratch charts to form the real cycle.
        scratch = tempfile.mkdtemp()
        os.makedirs(os.path.join(scratch, "charts"))
        os.symlink(a, os.path.join(scratch, "charts", "cyc-a"))
        os.symlink(b, os.path.join(scratch, "charts", "cyc-b"))
        with mock.patch.object(chart_ci, "REPO_ROOT", scratch):
            with self.assertRaises(SystemExit):
                chart_ci.prepare_local(a, cache={}, stack=[])

    def test_diamond_prepares_shared_dep_once(self):
        a = self.chart("dia-a", version="1.0.0")
        b = self.chart("dia-b", version="1.0.0")
        scratch = tempfile.mkdtemp()
        os.makedirs(os.path.join(scratch, "charts"))
        for name, d in (("dia-a", a), ("dia-b", b)):
            os.symlink(d, os.path.join(scratch, "charts", name))
        left = self.chart("dia-left", deps=[("dia-a", "oci://ghcr.io/o/helm-charts")])
        right = self.chart("dia-right", deps=[("dia-a", "oci://ghcr.io/o/helm-charts")])
        top = self.chart(
            "dia-top",
            deps=[("dia-left", "oci://ghcr.io/o/helm-charts"),
                  ("dia-right", "oci://ghcr.io/o/helm-charts")])
        os.symlink(left, os.path.join(scratch, "charts", "dia-left"))
        os.symlink(right, os.path.join(scratch, "charts", "dia-right"))
        cache = {}
        with mock.patch.object(chart_ci, "REPO_ROOT", scratch):
            dest = chart_ci.prepare_local(top, cache=cache, stack=[])
        # dia-a was prepared once: its cached path appears in both siblings'
        # prepared Chart.yamls, and exactly one cache entry exists for it.
        self.assertEqual(sum(1 for k in cache if k == "dia-a"), 1)
        prepared = self.prepared_chart(dest)
        repos = [d["repository"] for d in prepared["dependencies"]]
        self.assertTrue(all(r.startswith("file://") for r in repos))
        for dep in prepared["dependencies"]:
            self.assertEqual(dep["alias"], "pg")
            self.assertEqual(dep["condition"], "pg.enabled")

    def test_external_dependency_fails(self):
        d = self.chart("ext", deps=[("other", "https://charts.example.com")])
        with self.assertRaises(SystemExit):
            chart_ci.prepare_local(d)

    def test_unmapped_intra_repo_dep_fails(self):
        d = self.chart("mapless", deps=[("missing", "oci://ghcr.io/o/helm-charts")])
        with self.assertRaises(SystemExit):
            chart_ci.prepare_local(d)

    def test_source_immutable_and_artifacts_excluded(self):
        src = self.chart("imm")
        chart_file = Path(src, chart_metadata.CHART_FILE)
        before = chart_file.read_text()
        dest = chart_ci.prepare_local(src, cache={}, stack=[])
        self.assertEqual(chart_file.read_text(), before)
        self.assertNotEqual(src, dest)
        self.assertFalse(os.path.exists(os.path.join(dest, "charts")))
        self.assertFalse(os.path.exists(os.path.join(dest, "Chart.lock")))

    def test_stdout_purity(self):
        d = self.chart("pure")
        with mock.patch("sys.stdout", new=io.StringIO()) as out:
            result = chart_ci.prepare_local(d, cache={}, stack=[])
        self.assertEqual(out.getvalue(), "")
        self.assertTrue(result)


class LintAndBuildTest(unittest.TestCase):
    def setUp(self):
        self.helm_ctx = mock.patch.object(chart_ci.subprocess, "run")
        self.helm = self.helm_ctx.start()
        # The template run's stdout is captured for the strict-parse gate.
        self.helm.return_value = subprocess.CompletedProcess(
            [], 0, stdout=b"---\napiVersion: v1\nkind: ConfigMap\n"
                          b"metadata:\n  name: stub\n")
        self.addCleanup(self.helm_ctx.stop)

    def chart(self, deps=None):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, chart_metadata.CHART_FILE), "w") as f:
            f.write("name: linty\nversion: 1.0.0\n")
            if deps:
                f.write("dependencies:\n  - name: dep\n    repository: oci://x\n")
        return d

    def test_lint_runs_lint_and_template(self):
        d = self.chart()
        chart_ci.lint(d)
        self.assertEqual(
            [call.args[0][1] for call in self.helm.call_args_list],
            ["lint", "template"])

    def test_lint_render_passes_ci_values_when_present(self):
        d = self.chart()
        ci_values = os.path.join(d, "ci-values.yaml")
        with open(ci_values, "w") as f:
            f.write("cluster:\n  infraID: ci\n")
        chart_ci.lint(d)
        render_args = self.helm.call_args_list[1].args[0][1:]
        self.assertEqual(render_args[0], "template")
        self.assertEqual(render_args[2:], ["-f", ci_values])

    def test_lint_render_omits_ci_values_when_absent(self):
        d = self.chart()
        chart_ci.lint(d)
        self.assertEqual(self.helm.call_args_list[1].args[0][1:],
                         ["template", d])

    def test_explicit_application_type_renders_itself(self):
        d = self.chart()
        with open(os.path.join(d, chart_metadata.CHART_FILE), "a") as f:
            f.write("type: application\n")
        chart_ci.lint(d)
        self.assertEqual(
            [call.args[0][1] for call in self.helm.call_args_list],
            ["lint", "template"])

    def test_build_registry_retries_then_fails(self):
        d = self.chart(deps=True)
        self.helm.side_effect = subprocess.CalledProcessError(1, "helm")
        with mock.patch.object(chart_ci.time, "sleep") as slept:
            with self.assertRaises(SystemExit):
                chart_ci.build_registry(d)
        self.assertEqual(self.helm.call_count, 3)
        self.assertEqual(slept.call_count, 2)

    def test_build_registry_skips_dependencyless(self):
        d = self.chart()
        chart_ci.build_registry(d)
        self.helm.assert_not_called()

    def test_lint_failure_propagates_before_package(self):
        d = self.chart()
        self.helm.side_effect = subprocess.CalledProcessError(1, "helm")
        with self.assertRaises(subprocess.CalledProcessError):
            chart_ci.lint(d)


class RenderedOutputGateTest(unittest.TestCase):
    """lint() strictly parses the captured helm template stdout."""

    def setUp(self):
        self.helm_ctx = mock.patch.object(chart_ci.subprocess, "run")
        self.helm = self.helm_ctx.start()
        self.addCleanup(self.helm_ctx.stop)
        self.stderr = io.StringIO()
        err_ctx = mock.patch("sys.stderr", new=self.stderr)
        err_ctx.start()
        self.addCleanup(err_ctx.stop)

    def run_lint(self, rendered):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, chart_metadata.CHART_FILE), "w") as f:
            f.write("name: linty\nversion: 1.0.0\n")

        def helm(args, **kwargs):
            if args and args[1] == "template":
                return subprocess.CompletedProcess(
                    args, 0, stdout=rendered.encode())
            return subprocess.CompletedProcess(args, 0)

        self.helm.side_effect = helm
        chart_ci.lint(d)

    def test_valid_multi_doc_passes(self):
        self.run_lint(
            "---\napiVersion: v1\nkind: ConfigMap\n"
            "metadata:\n  name: one\n"
            "---\napiVersion: v1\nkind: Secret\n"
            "metadata:\n  name: two\n")

    def test_invalid_document_fails_with_chart_name_and_line(self):
        with self.assertRaises(SystemExit):
            self.run_lint("kind: A\n  bad: indent\n")
        message = self.stderr.getvalue()
        self.assertIn("chart 'linty'", message)
        self.assertIn("document 1", message)
        self.assertIn("line 2", message)

    def test_duplicate_keys_fail(self):
        with self.assertRaises(SystemExit):
            self.run_lint("---\na: 1\na: 2\n")
        message = self.stderr.getvalue()
        self.assertIn("chart 'linty'", message)
        self.assertIn("duplicate key", message)

    def test_empty_output_fails(self):
        with self.assertRaises(SystemExit):
            self.run_lint("\n---\n")
        self.assertIn("contains no documents", self.stderr.getvalue())


class LibraryChartLintTest(unittest.TestCase):
    """type: library charts render through a synthesized consumer harness.

    helm lint still runs on the library itself; the strict render gate runs
    against a temp-dir harness application chart depending on the library
    via file://. Helm subprocesses are stubbed, but the harness files are
    written for real and inspected through the stub's captured arguments.
    """

    def setUp(self):
        self.helm_ctx = mock.patch.object(chart_ci.subprocess, "run")
        self.helm = self.helm_ctx.start()
        self.addCleanup(self.helm_ctx.stop)
        self.stderr = io.StringIO()
        err_ctx = mock.patch("sys.stderr", new=self.stderr)
        err_ctx.start()
        self.addCleanup(err_ctx.stop)

    def library(self, name="libby"):
        d = tempfile.mkdtemp()
        with open(os.path.join(d, chart_metadata.CHART_FILE), "w") as f:
            f.write(f"name: {name}\nversion: 1.0.0\ntype: library\n")
        os.makedirs(os.path.join(d, "templates"))
        with open(os.path.join(d, "templates", "_payload.tpl"), "w") as f:
            f.write('{{ define "libby.payload" }}\n'
                    "payload text\n"
                    "{{ end }}\n"
                    '{{ define "libby.other" }}\n'
                    "other text\n"
                    "{{ end }}\n")
        return d

    def run_lint(self, chart_dir, rendered=None, template_error=None):
        seen = {}

        def snapshot(harness_dir):
            with open(os.path.join(harness_dir,
                                   chart_metadata.CHART_FILE)) as f:
                seen["harness_chart"] = f.read()
            with open(os.path.join(harness_dir, "templates",
                                   "harness.yaml")) as f:
                seen["harness_template"] = f.read()

        def helm(args, **kwargs):
            if args[1] == "lint":
                seen["lint_target"] = args[2]
            elif args[1] == "dependency":
                seen["build_target"] = args[3]
                snapshot(args[3])
            elif args[1] == "template":
                seen["template_target"] = args[2]
                snapshot(args[2])
                if template_error is not None:
                    raise template_error
                return subprocess.CompletedProcess(
                    args, 0, stdout=(rendered or "").encode())
            return subprocess.CompletedProcess(args, 0)

        self.helm.side_effect = helm
        chart_ci.lint(chart_dir)
        return seen

    def test_library_lints_itself_and_renders_through_harness(self):
        d = self.library()
        rendered = ("---\napiVersion: v1\nkind: ConfigMap\n"
                    "metadata:\n  name: harness\n")
        seen = self.run_lint(d, rendered=rendered)
        self.assertEqual(seen["lint_target"], d)
        # The harness is the only render target, and its own dependency is
        # built first, pointing at the prepared library copy.
        self.assertEqual(seen["template_target"], seen["build_target"])
        self.assertIn("type: application", seen["harness_chart"])
        self.assertIn("name: libby", seen["harness_chart"])
        self.assertIn("version: 1.0.0", seen["harness_chart"])
        self.assertIn(f"repository: file://{d}", seen["harness_chart"])
        harness_template = seen["harness_template"]
        self.assertIn('include "libby.payload"', harness_template)
        self.assertIn('include "libby.other"', harness_template)

    def test_broken_library_render_fails_the_gate(self):
        # The library templates parse (helm lint succeeds), but the harness
        # render produces no documents: the strict-parse gate must fail with
        # the library's own name.
        d = self.library()
        with self.assertRaises(SystemExit):
            self.run_lint(d, rendered="\n---\n")
        message = self.stderr.getvalue()
        self.assertIn("chart 'libby'", message)
        self.assertIn("contains no documents", message)

    def test_library_render_failure_fails_lint(self):
        # A template that fails to resolve surfaces as a helm failure at
        # template time, propagating out of lint() so the gate fails.
        d = self.library()
        error = subprocess.CalledProcessError(1, "helm")
        with self.assertRaises(subprocess.CalledProcessError):
            self.run_lint(d, template_error=error)


class UrllibTransportTest(unittest.TestCase):
    """Drive fetch_token/probe_manifest through a mocked urlopen."""

    @staticmethod
    def response(status, payload=None):
        resp = mock.MagicMock()
        resp.status = status
        resp.read.return_value = json.dumps(payload).encode() if payload is not None else b""
        resp.__enter__.return_value = resp
        resp.__exit__.return_value = False
        return resp

    def setUp(self):
        self.urlopen_ctx = mock.patch.object(
            chart_versions.urllib.request, "urlopen")
        self.urlopen = self.urlopen_ctx.start()
        self.addCleanup(self.urlopen_ctx.stop)

    def test_token_200_with_token(self):
        self.urlopen.return_value = self.response(
            200, {"token": "tok-123"})
        self.assertEqual(chart_versions.fetch_token("r/x"), "tok-123")

    def test_token_401_403_denied(self):
        for status in (401, 403):
            self.urlopen.return_value = self.response(status)
            with self.assertRaises(chart_versions.PackageDenied):
                chart_versions.fetch_token("r/x")

    def test_token_other_status_fatal(self):
        for status in (400, 404, 500):
            self.urlopen.return_value = self.response(status)
            with self.assertRaises(chart_versions.RegistryError):
                chart_versions.fetch_token("r/x")

    def test_token_empty_and_malformed_fatal(self):
        for payload in ({}, {"token": ""}, {"token": None}, [], "x"):
            self.urlopen.return_value = self.response(200, payload)
            with self.assertRaises(chart_versions.RegistryError):
                chart_versions.fetch_token("r/x")
        import urllib.error
        self.urlopen.side_effect = urllib.error.URLError("boom")
        with self.assertRaises(chart_versions.RegistryError):
            chart_versions.fetch_token("r/x")

    def test_token_network_error_fatal(self):
        import urllib.error
        self.urlopen.side_effect = urllib.error.URLError("boom")
        with self.assertRaises(chart_versions.RegistryError):
            chart_versions.fetch_token("r/x")

    def test_token_basic_header_when_github_token(self):
        self.urlopen.return_value = self.response(200, {"token": "t"})
        with mock.patch.dict(chart_versions.os.environ,
                             {"GITHUB_TOKEN": "sekrit", "GITHUB_ACTOR": "bob"}):
            chart_versions.fetch_token("r/x")
        headers = self.urlopen.call_args.args[0].headers
        self.assertIn("Authorization", headers)
        self.assertNotIn("sekrit", str(headers))
        self.assertNotIn("sekrit", repr(self.urlopen.call_args))

    def test_token_no_header_anonymous(self):
        self.urlopen.return_value = self.response(200, {"token": "t"})
        with mock.patch.dict(chart_versions.os.environ, {}, clear=True):
            chart_versions.fetch_token("r/x")
        self.assertNotIn("Authorization", self.urlopen.call_args.args[0].headers)

    def test_manifest_200_exists_404_absent(self):
        self.urlopen.return_value = self.response(200)
        self.assertTrue(chart_versions.probe_manifest("r", "1.0.0", "t"))
        self.urlopen.return_value = self.response(404)
        self.assertFalse(chart_versions.probe_manifest("r", "1.0.0", "t"))
        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.headers["Accept"], chart_versions.ACCEPT)

    def test_manifest_other_status_fatal(self):
        for status in (401, 403, 500):
            self.urlopen.return_value = self.response(status)
            with self.assertRaises(chart_versions.RegistryError):
                chart_versions.probe_manifest("r", "1.0.0", "t")

    def test_manifest_network_error_fatal(self):
        import urllib.error
        self.urlopen.side_effect = urllib.error.URLError("boom")
        with self.assertRaises(chart_versions.RegistryError):
            chart_versions.probe_manifest("r", "1.0.0", "t")

    def test_digest_probe_200_returns_header_digest(self):
        self.urlopen.return_value = self.response(200)
        self.urlopen.return_value.headers = {
            "Docker-Content-Digest": "sha256:" + "a" * 64}
        digest = chart_versions.probe_manifest_digest("r", "1.0.0", "t")
        self.assertEqual(digest, "sha256:" + "a" * 64)
        request = self.urlopen.call_args.args[0]
        self.assertEqual(request.headers["Accept"], chart_versions.ACCEPT)

    def test_digest_probe_404_absent(self):
        self.urlopen.return_value = self.response(404)
        self.assertIsNone(chart_versions.probe_manifest_digest("r", "1.0.0", "t"))

    def test_digest_probe_missing_or_malformed_header_fatal(self):
        for headers in ({},
                        {"Docker-Content-Digest": "sha256:abc"},
                        {"Docker-Content-Digest": "sha256:" + "A" * 64}):
            self.urlopen.return_value = self.response(200)
            self.urlopen.return_value.headers = headers
            with self.assertRaises(chart_versions.RegistryError):
                chart_versions.probe_manifest_digest("r", "1.0.0", "t")

    def test_digest_probe_other_status_fatal(self):
        self.urlopen.return_value = self.response(500)
        with self.assertRaises(chart_versions.RegistryError):
            chart_versions.probe_manifest_digest("r", "1.0.0", "t")


class CanaryTest(unittest.TestCase):
    def setUp(self):
        self.urlopen_ctx = mock.patch.object(
            chart_versions.urllib.request, "urlopen")
        self.urlopen = self.urlopen_ctx.start()
        self.addCleanup(self.urlopen_ctx.stop)
        self.ok_response = UrllibTransportTest.response(
            200, {"token": "t"})
        self.urlopen.return_value = self.ok_response

    def test_canary_passes_on_readable_repo(self):
        # Token 200, tags list 200 with a tag, manifest 200.
        token_resp = UrllibTransportTest.response(200, {"token": "t"})
        tags_resp = UrllibTransportTest.response(200, {"tags": ["1.0.0"]})
        self.urlopen.side_effect = [token_resp, tags_resp]
        with mock.patch.object(chart_versions, "probe_manifest", return_value=True):
            self.assertTrue(chart_versions.canary_ok("ghcr.io/o/helm-charts", ["c"]))

    def test_canary_fails_when_nothing_readable(self):
        with mock.patch.object(chart_versions, "fetch_token",
                               side_effect=chart_versions.PackageDenied("x")):
            self.assertFalse(chart_versions.canary_ok("ghcr.io/o/helm-charts", ["c"]))

    def test_canary_fails_on_empty_tag_list(self):
        self.ok_response.read.return_value = json.dumps({"tags": []}).encode()
        self.assertFalse(chart_versions.canary_ok("ghcr.io/o/helm-charts", ["c"]))

    def test_canary_fails_when_manifest_absent(self):
        with mock.patch.object(chart_versions, "probe_manifest", return_value=False):
            self.assertFalse(chart_versions.canary_ok("ghcr.io/o/helm-charts", ["c"]))


class PublishSelectionTest(unittest.TestCase):
    def setUp(self):
        self.repo = tempfile.mkdtemp()
        self.charts = os.path.join(self.repo, "charts")
        os.makedirs(self.charts)
        self.urlopen_ctx = mock.patch.object(
            chart_versions.urllib.request, "urlopen")
        self.urlopen = self.urlopen_ctx.start()
        self.addCleanup(self.urlopen_ctx.stop)
        self.urlopen.return_value = UrllibTransportTest.response(
            200, {"token": "t"})
        self.canary_ctx = mock.patch.object(
            chart_versions, "canary_ok", return_value=True)
        self.canary_ctx.start()
        self.addCleanup(self.canary_ctx.stop)
        self.env = {
            "REGISTRY_OWNER": "test-org",
            "GITHUB_OUTPUT": os.path.join(self.repo, "out.txt"),
        }

    def add_chart(self, name, version, deps=()):
        d = os.path.join(self.charts, name)
        os.makedirs(d)
        with open(os.path.join(d, chart_metadata.CHART_FILE), "w") as f:
            f.write(f"name: {name}\nversion: {version}\n")
            if deps:
                f.write("dependencies:\n")
                for dep_name, repo in deps:
                    f.write(f"  - name: {dep_name}\n    repository: {repo}\n")

    def run_gate(self):
        prev_cwd = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, prev_cwd)
        with mock.patch.dict(chart_versions.os.environ, self.env, clear=True):
            with mock.patch("sys.stdout", new=io.StringIO()):
                code = chart_versions.main(["chart_versions.py"])
        # The output file is absent when the gate failed before writing.
        output = self.env["GITHUB_OUTPUT"]
        content = Path(output).read_text() if os.path.exists(output) else None
        return code, content

    def test_current_repo_publish_false_empty_matrix(self):
        self.add_chart("pub", "1.0.0")
        with mock.patch.object(chart_versions, "probe_manifest", return_value=True):
            code, out = self.run_gate()
        self.assertEqual(code, 0)
        self.assertIn("publish=false\n", out)
        self.assertIn("matrix=" + json.dumps({"include": []}), out)

    def test_bumped_chart_selects_only_it(self):
        self.add_chart("pub", "1.0.0")
        self.add_chart("bumped", "2.0.0")
        with mock.patch.object(chart_versions, "probe_manifest",
                               side_effect=lambda repo, tag, tok: repo.endswith("pub")):
            code, out = self.run_gate()
        self.assertEqual(code, 0)
        self.assertIn("publish=true\n", out)
        matrix = json.loads(out.split("matrix=", 1)[1].strip())
        self.assertEqual([e["name"] for e in matrix["include"]], ["bumped"])
        self.assertEqual(matrix["include"][0]["path"], os.path.join("charts", "bumped"))
        self.assertEqual(matrix["include"][0]["version"], "2.0.0")

    def test_persistent_denial_warns_and_selects(self):
        self.add_chart("denied", "1.0.0")
        def deny(*args):
            raise chart_versions.PackageDenied("denied")
        with mock.patch.object(chart_versions, "fetch_token", side_effect=deny):
            with mock.patch.object(chart_versions.time, "sleep") as slept:
                with mock.patch("sys.stderr", new=io.StringIO()) as err:
                    code, out = self.run_gate()
        self.assertEqual(code, 0)
        self.assertIn("publish=true\n", out)
        self.assertIn("treating chart as new", err.getvalue())
        self.assertEqual(slept.call_count, 3)

    def test_name_mismatch_fails(self):
        self.add_chart("wrong", "1.0.0")
        with open(os.path.join(self.charts, "wrong",
                               chart_metadata.CHART_FILE), "w") as f:
            f.write("name: other\nversion: 1.0.0\n")
        with mock.patch("sys.stderr", new=io.StringIO()) as err:
            with self.assertRaises(SystemExit):
                self.run_gate()
        self.assertIn("does not match directory basename 'wrong'", err.getvalue())

    def test_registry_failure_boundary_reports_clean_error(self):
        self.add_chart("pub", "1.0.0")

        def fail_token(*args):
            raise chart_versions.RegistryError("token request for r returned HTTP 500")
        self.env["GITHUB_TOKEN"] = "sekrit"
        self.env["GITHUB_ACTOR"] = "bob"
        # canary_ok is mocked True, so a failing fetch_token only reaches the
        # post-canary selection loop; asserting the HTTP-500 status info
        # distinguishes the new catch from the canary-fail path.
        with mock.patch.object(chart_versions, "fetch_token", side_effect=fail_token):
            with mock.patch("sys.stderr", new=io.StringIO()) as err:
                code = self.run_gate()[0]
        self.assertNotEqual(code, 0)
        self.assertIn("::error::token request for r returned HTTP 500", err.getvalue())
        self.assertNotIn("auth/registry unavailable", err.getvalue())
        self.assertNotIn("Traceback", err.getvalue())
        self.assertNotIn("sekrit", err.getvalue())
        self.assertFalse(os.path.exists(self.env["GITHUB_OUTPUT"]))

    def test_matrix_is_dependency_ordered(self):
        self.add_chart("common", "1.0.0")
        self.add_chart("zconsumer", "1.0.0",
                       deps=[("common", "oci://ghcr.io/test-org/helm-charts")])
        self.add_chart("aconsumer", "1.0.0",
                       deps=[("common", "oci://ghcr.io/test-org/helm-charts")])
        with mock.patch.object(chart_versions, "probe_manifest", return_value=False):
            code, out = self.run_gate()
        self.assertEqual(code, 0)
        matrix = json.loads(out.split("matrix=", 1)[1].strip())
        self.assertEqual([e["name"] for e in matrix["include"]],
                         ["common", "aconsumer", "zconsumer"])

    def test_dependency_cycle_fails_the_gate(self):
        repo = "oci://ghcr.io/test-org/helm-charts"
        self.add_chart("cyc-a", "1.0.0", deps=[("cyc-b", repo)])
        self.add_chart("cyc-b", "1.0.0", deps=[("cyc-a", repo)])
        with mock.patch.object(chart_versions, "probe_manifest", return_value=False):
            with mock.patch("sys.stderr", new=io.StringIO()) as err:
                with self.assertRaises(SystemExit):
                    self.run_gate()
        self.assertIn("::error::dependency cycle", err.getvalue())
        self.assertIn("cyc-a", err.getvalue())
        self.assertFalse(os.path.exists(self.env["GITHUB_OUTPUT"]))

    def test_matrix_json_escapes_special_chars(self):
        self.add_chart('q"uote', "1.0.0")
        with mock.patch.object(chart_versions, "probe_manifest", return_value=False):
            code, out = self.run_gate()
        self.assertEqual(code, 0)
        matrix = json.loads(out.split("matrix=", 1)[1].strip())
        self.assertEqual(matrix["include"][0]["name"], 'q"uote')


class PublishOrderTest(unittest.TestCase):
    """publish_order derives a deterministic order from Chart.yaml dependencies."""

    REGISTRY = "ghcr.io/o/helm-charts"
    REPO = f"oci://{REGISTRY}"

    def setUp(self):
        self.charts = tempfile.mkdtemp()

    def add_chart(self, name, deps=()):
        d = os.path.join(self.charts, name)
        os.makedirs(d)
        with open(os.path.join(d, chart_metadata.CHART_FILE), "w") as f:
            f.write(f"name: {name}\nversion: 1.0.0\n")
            if deps:
                f.write("dependencies:\n")
                for dep_name, repo in deps:
                    f.write(f"  - name: {dep_name}\n    repository: {repo}\n")

    def entry(self, name, version="1.0.0"):
        return {"name": name, "path": os.path.join(self.charts, name),
                "version": version}

    def order(self, names):
        selected = [self.entry(name) for name in names]
        return [e["name"] for e in
                chart_versions.publish_order(selected, self.REGISTRY)]

    def test_orders_dependencies_before_dependents(self):
        self.add_chart("common")
        self.add_chart("postgres-cluster")
        self.add_chart("keycloak", deps=[("common", self.REPO),
                                         ("postgres-cluster", self.REPO)])
        self.assertEqual(self.order(["keycloak", "common", "postgres-cluster"]),
                         ["common", "postgres-cluster", "keycloak"])

    def test_published_dependency_imposes_no_order(self):
        self.add_chart("common")
        self.add_chart("consumer", deps=[("common", self.REPO)])
        self.assertEqual(self.order(["consumer"]), ["consumer"])

    def test_foreign_repository_same_name_creates_no_edge(self):
        self.add_chart("common")
        self.add_chart("aaa-consumer",
                       deps=[("common", "oci://ghcr.io/someone-else/helm-charts")])
        # aaa-consumer sorts before common, so the expected order is the
        # alphabetical one; a wrongly inferred edge would publish common first.
        self.assertEqual(self.order(["aaa-consumer", "common"]),
                         ["aaa-consumer", "common"])

    def test_trailing_slash_repository_still_matches(self):
        self.add_chart("common")
        self.add_chart("aaa-consumer", deps=[("common", self.REPO + "/")])
        # aaa-consumer sorts before common, so only a correctly matched edge
        # (trailing slash normalized) yields dependency order over alphabetical.
        self.assertEqual(self.order(["aaa-consumer", "common"]),
                         ["common", "aaa-consumer"])

    def test_alphabetical_tie_break(self):
        self.add_chart("b-root")
        self.add_chart("a-root")
        self.assertEqual(self.order(["b-root", "a-root"]), ["a-root", "b-root"])

    def test_diamond_shares_dependency(self):
        self.add_chart("base")
        self.add_chart("left", deps=[("base", self.REPO)])
        self.add_chart("right", deps=[("base", self.REPO)])
        self.add_chart("top", deps=[("left", self.REPO), ("right", self.REPO)])
        self.assertEqual(self.order(["top", "left", "right", "base"]),
                         ["base", "left", "right", "top"])

    def test_cycle_fails(self):
        self.add_chart("cyc-a", deps=[("cyc-b", self.REPO)])
        self.add_chart("cyc-b", deps=[("cyc-a", self.REPO)])
        err = io.StringIO()
        with mock.patch("sys.stderr", new=err):
            with self.assertRaises(SystemExit):
                self.order(["cyc-a", "cyc-b"])
        self.assertIn("::error::dependency cycle", err.getvalue())
        self.assertIn("cyc-a", err.getvalue())
        self.assertIn("cyc-b", err.getvalue())


class PushRegistryTest(unittest.TestCase):
    """push_registry: same-archive retry, tag prechecks, and verification.

    Helm subprocesses and registry probes are stubbed, and sleeps are
    recorded rather than run; probe results are supplied exactly in the
    order the code must consume them so over-probing fails the test.
    """

    ARCHIVE = "c-1.0.0.tgz"
    DESTINATION = "oci://ghcr.io/o/helm-charts"
    REPO = "ghcr.io/o/helm-charts/c"
    TAG = "1.0.0"
    DIGEST_A = "sha256:" + "5e" * 32
    DIGEST_B = "sha256:" + "f7" * 32

    def tag_not_found(self, digest):
        return (f'Error: failed to perform "Tag" on destination: '
                f"{digest}: not found\n").encode()

    def push_success(self, digest):
        return (f"Pushed: {self.REPO}:{self.TAG}\nDigest: {digest}\n").encode()

    def setUp(self):
        self.push_results = []
        self.probe_results = []
        self.push_calls = []
        self.probe_calls = []
        self.helm_ctx = mock.patch.object(chart_ci.subprocess, "run")
        self.helm = self.helm_ctx.start()
        self.addCleanup(self.helm_ctx.stop)

        def helm(args, **kwargs):
            self.push_calls.append(args)
            code, output = self.push_results.pop(0)
            return subprocess.CompletedProcess(args, code, stdout=output)

        self.helm.side_effect = helm
        token_ctx = mock.patch.object(chart_versions, "fetch_token",
                                      return_value="tok")
        token_ctx.start()
        self.addCleanup(token_ctx.stop)
        self.probe_ctx = mock.patch.object(
            chart_versions, "probe_manifest_digest")
        self.probe = self.probe_ctx.start()
        self.addCleanup(self.probe_ctx.stop)

        def probe(repo, tag, token):
            self.probe_calls.append((repo, tag))
            return self.probe_results.pop(0)

        self.probe.side_effect = probe
        self.slept_ctx = mock.patch.object(chart_ci.time, "sleep")
        self.slept = self.slept_ctx.start()
        self.addCleanup(self.slept_ctx.stop)
        self.stderr = io.StringIO()
        err_ctx = mock.patch("sys.stderr", new=self.stderr)
        err_ctx.start()
        self.addCleanup(err_ctx.stop)

    def make_archive(self):
        path = os.path.join(tempfile.mkdtemp(), self.ARCHIVE)
        with open(path, "wb") as f:
            f.write(b"chart archive bytes")
        os.utime(path, (1700000000, 1700000000))
        return path

    def run_push(self, archive=None):
        chart_ci.push_registry(archive or self.ARCHIVE, self.DESTINATION,
                               "c", self.TAG)

    def backoffs(self):
        return [call.args[0] for call in self.slept.call_args_list]

    def test_retries_same_archive_then_succeeds(self):
        path = self.make_archive()
        before = (os.path.getmtime(path), Path(path).read_bytes())
        self.probe_results = [None, None, self.DIGEST_A]
        self.push_results = [
            (1, self.tag_not_found(self.DIGEST_A)),
            (0, self.push_success(self.DIGEST_A)),
        ]
        self.run_push(path)
        self.assertEqual(self.push_calls, [
            ["helm", "push", path, self.DESTINATION],
            ["helm", "push", path, self.DESTINATION],
        ])
        self.assertEqual(self.probe_calls, [(self.REPO, self.TAG)] * 3)
        self.assertEqual(self.backoffs(), [60])
        self.assertEqual((os.path.getmtime(path), Path(path).read_bytes()),
                         before)

    def test_bounded_exhaustion_fails_without_repackage(self):
        self.probe_results = [None] * 4
        self.push_results = [(1, self.tag_not_found(self.DIGEST_A))] * 4
        with self.assertRaises(SystemExit):
            self.run_push()
        self.assertEqual(len(self.push_calls), 4)
        self.assertEqual(len({tuple(call) for call in self.push_calls}), 1)
        self.assertEqual(self.backoffs(), [60, 120, 180])
        self.assertIn("still reported the Tag-not-found",
                      self.stderr.getvalue())

    def test_unexpected_error_fails_fast(self):
        self.probe_results = [None]
        self.push_results = [(1, b"Error: 401 unauthorized: bad credentials\n")]
        with self.assertRaises(SystemExit):
            self.run_push()
        self.assertEqual(len(self.push_calls), 1)
        self.slept.assert_not_called()
        self.assertIn("outside the bounded", self.stderr.getvalue())

    def test_near_miss_error_is_not_retried(self):
        # The retry class requires 64 lowercase hex digits and the not-found
        # tail; a similar-looking error still fails fast.
        self.probe_results = [None]
        self.push_results = [(1, self.tag_not_found(self.DIGEST_A.upper()))]
        with self.assertRaises(SystemExit):
            self.run_push()
        self.assertEqual(len(self.push_calls), 1)
        self.slept.assert_not_called()

    def test_foreign_tag_precheck_stops_before_any_push(self):
        self.probe_results = [self.DIGEST_B]
        with self.assertRaises(SystemExit):
            self.run_push()
        self.assertEqual(self.push_calls, [])
        self.assertIn("refusing to overwrite", self.stderr.getvalue())

    def test_matching_tag_after_failed_attempt_completes(self):
        self.probe_results = [None, self.DIGEST_A]
        self.push_results = [(1, self.tag_not_found(self.DIGEST_A))]
        self.run_push()
        self.assertEqual(len(self.push_calls), 1)
        self.assertEqual(self.backoffs(), [60])
        self.assertIn("push complete", self.stderr.getvalue())

    def test_foreign_tag_after_failure_stops_before_second_push(self):
        # The retry precheck re-proves tag state: a digest differing from the
        # recorded failure digest is foreign content, never overwritten.
        self.probe_results = [None, self.DIGEST_B]
        self.push_results = [(1, self.tag_not_found(self.DIGEST_A))]
        with self.assertRaises(SystemExit):
            self.run_push()
        self.assertEqual(len(self.push_calls), 1)
        self.assertEqual(self.backoffs(), [60])
        self.assertIn("foreign content", self.stderr.getvalue())

    def test_success_verifies_tag_digest_after_lag(self):
        self.probe_results = [None, None, self.DIGEST_A]
        self.push_results = [(0, self.push_success(self.DIGEST_A))]
        self.run_push()
        self.assertEqual(len(self.push_calls), 1)
        self.assertEqual(self.backoffs(), [15])

    def test_foreign_tag_digest_after_success_stops(self):
        self.probe_results = [None, self.DIGEST_B]
        self.push_results = [(0, self.push_success(self.DIGEST_A))]
        with self.assertRaises(SystemExit):
            self.run_push()
        self.assertEqual(len(self.push_calls), 1)
        self.slept.assert_not_called()
        self.assertIn("foreign content", self.stderr.getvalue())

    def test_verification_exhaustion_never_pushes_again(self):
        self.probe_results = [None] * 5
        self.push_results = [(0, self.push_success(self.DIGEST_A))]
        with self.assertRaises(SystemExit):
            self.run_push()
        self.assertEqual(len(self.push_calls), 1)
        self.assertEqual(self.backoffs(), [15, 15, 15])
        self.assertIn("no further push is made", self.stderr.getvalue())

    def test_success_digest_disagreeing_with_failure_stops(self):
        self.probe_results = [None, None]
        self.push_results = [
            (1, self.tag_not_found(self.DIGEST_A)),
            (0, self.push_success(self.DIGEST_B)),
        ]
        with self.assertRaises(SystemExit):
            self.run_push()
        self.assertEqual(len(self.push_calls), 2)
        self.assertEqual(self.backoffs(), [60])
        self.assertIn("recorded", self.stderr.getvalue())

    def test_changed_failure_digest_stops(self):
        self.probe_results = [None, None]
        self.push_results = [
            (1, self.tag_not_found(self.DIGEST_A)),
            (1, self.tag_not_found(self.DIGEST_B)),
        ]
        with self.assertRaises(SystemExit):
            self.run_push()
        self.assertEqual(len(self.push_calls), 2)
        self.assertEqual(self.backoffs(), [60])
        self.assertIn("recorded", self.stderr.getvalue())


if __name__ == "__main__":
    unittest.main()
