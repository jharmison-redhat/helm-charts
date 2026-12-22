#!/usr/bin/env python3
"""Shared Helm chart CI helper: dependency resolution + lint/render + push.

Modes:
  prepare-local <chart-dir>  Copy the chart offline, rewrite intra-repo OCI deps
                             to prepared file:// dep copies, build bottom-up.
                             Prints ONLY the prepared copy's path on stdout.
  lint-local <chart-dir>     prepare-local, then helm lint + template on the
                             prepared path.
  build-registry <chart-dir> In-place helm dependency build with retry (only
                             when the chart declares dependencies).
  lint <chart-dir>           helm lint + template on the given directory.
  push-registry <archive> <oci-repository> <name> <tag>
                             Push the packaged chart archive with bounded
                             same-archive retry on the exact Tag-not-found
                             read-back error, then verify the registry tag
                             digest.
"""

import os
import re
import subprocess
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import chart_metadata
import chart_versions
import yaml

USAGE = ("usage: {prog} {{prepare-local|lint-local|build-registry|lint}} <chart-dir>\n"
         "       {prog} push-registry <chart-archive> <oci-repository> <name> <tag>")
RETRY_ATTEMPTS = 3
RETRY_DELAY_SECONDS = 30
PUSH_ATTEMPTS = 4
PUSH_BACKOFF_SECONDS = (60, 120, 180)
VERIFY_READS = 4
VERIFY_READ_DELAY_SECONDS = 15

_TAG_NOT_FOUND_RE = re.compile(
    r'Error: failed to perform "Tag" on destination: (sha256:[0-9a-f]{64}): not found')
_PUSH_DIGEST_RE = re.compile(r"Digest: (sha256:[0-9a-f]{64})")

REPO_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", ".."))


def run_helm(args, env_overrides=None, cwd=None, capture_stdout=False):
    """Run helm with check=True; helm stdout goes to stderr, except a
    capturing run whose decoded stdout is returned."""
    env = os.environ.copy()
    if env_overrides:
        env.update(env_overrides)
    if capture_stdout:
        result = subprocess.run(["helm", *args], check=True, env=env, cwd=cwd,
                                stdout=subprocess.PIPE)
        return result.stdout.decode()
    subprocess.run(["helm", *args], check=True, env=env, cwd=cwd,
                   stdout=sys.stderr)


class _StrictLoader(yaml.SafeLoader):
    """Safe loader that rejects duplicate mapping keys."""


def _no_duplicate_keys(loader, node, deep=False):
    mapping = {}
    for k_node, v_node in node.value:
        key = loader.construct_object(k_node, deep=True)
        if key in mapping:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r}", k_node.start_mark)
        mapping[key] = loader.construct_object(v_node, deep=True)
    return mapping


_StrictLoader.add_constructor(
    yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _no_duplicate_keys)


def _parse_rendered_docs(chart_name, rendered):
    """Strictly parse ``helm template`` output into YAML documents.

    Rejects unparseable documents and duplicate mapping keys with a
    chart-named diagnostic carrying the failing document and line; a render
    producing no documents is a defect.
    """
    docs = []
    try:
        for doc in yaml.load_all(rendered, Loader=_StrictLoader):
            docs.append(doc)
    except yaml.YAMLError as exc:
        index = len(docs) + 1
        mark = getattr(exc, "problem_mark", None) or getattr(exc, "context_mark",
                                                             None)
        where = f"document {index}"
        if mark is not None:
            where += f", line {mark.line + 1}"
        print(f"chart_ci: ERROR: rendered output of chart '{chart_name}' is "
              f"not valid YAML ({where}): {exc}", file=sys.stderr)
        raise SystemExit(1)
    docs = [doc for doc in docs if doc is not None]
    if not docs:
        print(f"chart_ci: ERROR: rendered output of chart '{chart_name}' "
              f"contains no documents; a chart that renders nothing is a "
              f"defect", file=sys.stderr)
        raise SystemExit(1)
    return docs


def prepare_local(chart_dir, cache=None, stack=None):
    """Recursively prepare an offline copy of ``chart_dir``.

    Rewrites intra-repo OCI dependencies to file:// paths pointing at the
    prepared dependency copies, and builds them bottom-up. Returns the
    prepared copy's path. ``cache`` and ``stack`` carry recursion state; a
    dependency cycle raises SystemExit.
    """
    cache = {} if cache is None else cache
    stack = [] if stack is None else stack

    chart = chart_metadata.load_chart(chart_dir)
    name = chart["name"]

    if name in cache:
        return cache[name]
    if name in stack:
        print(f"chart_ci: ERROR: dependency cycle detected at '{name}': "
              f"{' -> '.join(stack)} -> {name}", file=sys.stderr)
        raise SystemExit(1)

    stack.append(name)
    try:
        dest = tempfile.mkdtemp(prefix="chart-ci.",
                                dir=_work_root())
        # Working-tree copy excluding gitignored vendored artifacts; they
        # would mask missing-dependency failures. Realpath dereferences
        # symlinked chart directories, which `cp -a src/.` would not copy.
        chart_dir = os.path.realpath(chart_dir)
        subprocess.run(["cp", "-a", f"{chart_dir}/.", dest], check=True)
        for artifact in ("charts", "Chart.lock"):
            artifact_path = os.path.join(dest, artifact)
            if os.path.isdir(artifact_path):
                subprocess.run(["rm", "-rf", artifact_path], check=True)
            elif os.path.exists(artifact_path):
                os.remove(artifact_path)

        file_urls = {}
        for dep in chart_metadata.dependencies(chart_dir):
            dep_name = dep["name"]
            dep_repo = dep.get("repository")
            if dep_repo is None:
                continue
            if not (dep_repo.startswith("oci://ghcr.io/")
                    and dep_repo.endswith("/helm-charts")):
                print(f"chart_ci: ERROR: external dependency repository "
                      f"'{dep_repo}' (chart '{dep_name}') is unsupported in "
                      f"local lint; the lint workflow carries no registry auth",
                      file=sys.stderr)
                raise SystemExit(1)
            dep_src = os.path.join(REPO_ROOT, "charts", dep_name)
            if not os.path.isfile(f"{dep_src}/{chart_metadata.CHART_FILE}"):
                if dep_name == name:
                    print(f"chart_ci: ERROR: dependency cycle detected at "
                          f"'{name}': {' -> '.join(stack)} -> {name}",
                          file=sys.stderr)
                else:
                    print(f"chart_ci: ERROR: intra-repo dependency "
                          f"'{dep_name}' has no chart under charts/ in {REPO_ROOT}",
                          file=sys.stderr)
                raise SystemExit(1)
            file_urls[dep_name] = f"file://{prepare_local(dep_src, cache, stack)}"

        if file_urls:
            prepared_chart = chart_metadata.load_chart(dest)
            for dep in prepared_chart.get("dependencies") or []:
                if dep["name"] in file_urls:
                    dep["repository"] = file_urls[dep["name"]]
            with open(f"{dest}/{chart_metadata.CHART_FILE}", "w") as f:
                yaml.safe_dump(prepared_chart, f, sort_keys=False)
            run_helm(["dependency", "build", dest], env_overrides={
                "HELM_REPOSITORY_CONFIG": _empty_repo_config(),
                "HELM_REPOSITORY_CACHE": tempfile.mkdtemp(
                    prefix="chart-ci-cache.", dir=_work_root()),
            }, cwd=REPO_ROOT)
    finally:
        stack.pop()

    cache[name] = dest
    return dest


def lint_local(chart_dir):
    """prepare-local, then lint and render the prepared copy."""
    prepared = prepare_local(chart_dir)
    print(f"chart_ci: linting prepared copy: {prepared}", file=sys.stderr)
    lint(prepared)


def build_registry(chart_dir):
    """In-place helm dependency build with bounded retry; skips when the chart
    declares no dependencies."""
    deps = chart_metadata.dependencies(chart_dir)
    if not deps:
        print("chart_ci: no dependencies: block; skipping helm dependency build",
              file=sys.stderr)
        return
    for attempt in range(1, RETRY_ATTEMPTS + 1):
        try:
            run_helm(["dependency", "build", chart_dir], cwd=REPO_ROOT)
            return
        except subprocess.CalledProcessError:
            if attempt >= RETRY_ATTEMPTS:
                print(f"chart_ci: ERROR: helm dependency build failed after "
                      f"{attempt} attempts", file=sys.stderr)
                raise SystemExit(1)
            print(f"chart_ci: helm dependency build failed (attempt {attempt}/"
                  f"{RETRY_ATTEMPTS}); retrying in {RETRY_DELAY_SECONDS}s",
                  file=sys.stderr)
            time.sleep(RETRY_DELAY_SECONDS)


def push_registry(archive, destination, name, tag):
    """Push a packaged chart archive with bounded same-archive retry.

    Every attempt reuses the archive exactly as the caller's single
    ``helm package`` run produced it: same bytes and mtime reproduce the
    same OCI manifest digest, so a failed attempt's digest remains the
    expectation for the whole push. Only helm's exact Tag-not-found
    read-back error is retried, after rechecking the version tag through
    the registry probe primitives; any other error fails fast. A tag
    holding the expected digest from an earlier failed attempt counts as
    complete; foreign or unattributable content stops the run instead of
    being overwritten. After a successful push the registry's tag digest is
    verified against the pushed digest with bounded read-only retries;
    verification never pushes again.
    """
    repo = f"{destination.removeprefix('oci://')}/{name}"
    print(f"chart_ci: pushing {archive} to {repo}:{tag}", file=sys.stderr)
    expected = None
    for attempt in range(1, PUSH_ATTEMPTS + 1):
        if attempt > 1:
            delay = PUSH_BACKOFF_SECONDS[attempt - 2]
            print(f"chart_ci: retrying push in {delay}s (attempt "
                  f"{attempt}/{PUSH_ATTEMPTS})", file=sys.stderr)
            time.sleep(delay)
        token = chart_versions.fetch_token(repo)
        present = chart_versions.probe_manifest_digest(repo, tag, token)
        if present is not None:
            if present == expected:
                print(f"chart_ci: {repo}:{tag} already carries the expected "
                      f"manifest digest {present}; push complete",
                      file=sys.stderr)
                return
            if expected is None:
                _stop(f"{repo}:{tag} already exists with digest {present} and "
                      f"no attempt of this archive has recorded a digest; "
                      f"refusing to overwrite")
            _stop(f"{repo}:{tag} holds foreign content ({present}, expected "
                  f"{expected}); refusing to overwrite")
        code, output = _run_helm_captured(["push", archive, destination])
        if code == 0:
            digests = _push_digests(output)
            if len(digests) != 1:
                _stop(f"helm push reported success without exactly one "
                      f"manifest digest; refusing to continue without "
                      f"verified artifact identity")
            digest = digests.pop()
            if expected is not None and digest != expected:
                _stop(f"helm push reported digest {digest} but the failed "
                      f"attempts of this archive recorded {expected}")
            _verify_push(repo, tag, digest)
            return
        failed = _tag_not_found_digest(output)
        if failed is None:
            _stop(f"helm push failed with an error outside the bounded "
                  f"Tag-not-found recovery class (attempt {attempt}/"
                  f"{PUSH_ATTEMPTS}); helm output above")
        if expected is not None and failed != expected:
            _stop(f"helm push failed for manifest {failed} but earlier "
                  f"attempts of this archive recorded {expected}")
        expected = failed
        print(f"chart_ci: helm push read back {failed} not found for "
              f"{repo}:{tag} (attempt {attempt}/{PUSH_ATTEMPTS})",
              file=sys.stderr)
    _stop(f"{repo}:{tag} still reported the Tag-not-found read-back error "
          f"after {PUSH_ATTEMPTS} attempts with the same archive")


def _verify_push(repo, tag, digest):
    """Verify a successfully pushed tag reads back as ``digest``.

    An absent tag may be registry visibility lag, so reads retry up to
    VERIFY_READS with a fixed delay; a foreign digest or any auth/transport
    failure stops immediately. Exhausted reads stop loudly: helm already
    reported success, so verification never pushes again.
    """
    for read in range(1, VERIFY_READS + 1):
        if read > 1:
            time.sleep(VERIFY_READ_DELAY_SECONDS)
        token = chart_versions.fetch_token(repo)
        present = chart_versions.probe_manifest_digest(repo, tag, token)
        if present == digest:
            print(f"chart_ci: verified {repo}:{tag} reads back {digest}",
                  file=sys.stderr)
            return
        if present is None:
            print(f"chart_ci: {repo}:{tag} not readable yet (read {read}/"
                  f"{VERIFY_READS})", file=sys.stderr)
            continue
        _stop(f"{repo}:{tag} reads back foreign content ({present}, pushed "
              f"{digest})")
    _stop(f"{repo}:{tag} did not read back {digest} after {VERIFY_READS} "
          f"reads; no further push is made after helm's success")


def _run_helm_captured(args):
    """Run helm capturing both output streams; returns (returncode, output).

    The combined output is replayed to this process's stderr so the CI log
    keeps helm's full transcript; the push retry matches error and digest
    lines that helm may write on either stream.
    """
    result = subprocess.run(["helm", *args], stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT)
    output = result.stdout.decode(errors="replace")
    sys.stderr.write(output)
    return result.returncode, output


def _tag_not_found_digest(output):
    """The digest from the exact helm Tag-not-found error line, else None."""
    for line in output.splitlines():
        match = _TAG_NOT_FOUND_RE.fullmatch(line)
        if match:
            return match.group(1)
    return None


def _push_digests(output):
    """The distinct sha256 digests on the push output's ``Digest:`` lines."""
    digests = set()
    for line in output.splitlines():
        match = _PUSH_DIGEST_RE.fullmatch(line)
        if match:
            digests.add(match.group(1))
    return digests


def _stop(message):
    """Report a fatal error and exit 1."""
    print(f"chart_ci: ERROR: {message}", file=sys.stderr)
    raise SystemExit(1)


_LIBRARY_DEFINE_RE = re.compile(r'\{\{-?\s*define\s+"([^"]+)"\s*-?\}\}')


def _library_template_names(chart_dir):
    """Every named template the library's templates/ defines."""
    names = []
    templates = os.path.join(chart_dir, "templates")
    if not os.path.isdir(templates):
        return names
    for filename in sorted(os.listdir(templates)):
        path = os.path.join(templates, filename)
        if not os.path.isfile(path):
            continue
        with open(path) as f:
            names.extend(_LIBRARY_DEFINE_RE.findall(f.read()))
    return names


def _render_library_harness(chart_dir, chart):
    """Render a library chart through a synthesized consumer harness.

    ``helm template`` rejects ``type: library`` charts as non-installable,
    so the strict render gate runs against a throwaway application chart
    that depends on the library via file:// and includes every named
    template the library defines into one ConfigMap document.
    """
    lib_name = chart["name"]
    template_names = _library_template_names(chart_dir)
    with tempfile.TemporaryDirectory(prefix="chart-ci-lib.",
                                     dir=_work_root()) as harness_dir:
        harness_chart = {
            "apiVersion": "v2",
            "name": f"{lib_name}-harness",
            "version": "0.1.0",
            "type": "application",
            "dependencies": [{
                "name": lib_name,
                "version": chart["version"],
                "repository": f"file://{os.path.abspath(chart_dir)}",
            }],
        }
        with open(os.path.join(harness_dir, chart_metadata.CHART_FILE),
                  "w") as f:
            yaml.safe_dump(harness_chart, f, sort_keys=False)
        os.makedirs(os.path.join(harness_dir, "templates"))
        # Each include renders as a block scalar (`| indent 4`), mirroring
        # the consumers' delivery shape, so arbitrary payload text stays
        # valid YAML in the rendered document.
        lines = ["apiVersion: v1", "kind: ConfigMap", "metadata:",
                 f"  name: {lib_name}-harness", "data:"]
        for name in template_names:
            lines.append(f'  {name.replace(".", "-")}: |')
            lines.append(f'{{{{ include "{name}" $ | indent 4 }}}}')
        harness_template = os.path.join(harness_dir, "templates",
                                        "harness.yaml")
        with open(harness_template, "w") as f:
            f.write("\n".join(lines) + "\n")
        run_helm(["dependency", "build", harness_dir], env_overrides={
            "HELM_REPOSITORY_CONFIG": _empty_repo_config(),
            "HELM_REPOSITORY_CACHE": tempfile.mkdtemp(
                prefix="chart-ci-cache.", dir=_work_root()),
        }, cwd=REPO_ROOT)
        return run_helm(["template", harness_dir], cwd=REPO_ROOT,
                        capture_stdout=True)


def lint(chart_dir):
    """helm lint plus a render check on the given directory, then a strict
    parse of the rendered output.

    Library charts cannot render themselves (`helm template` rejects them
    as non-installable), so their render check runs through a synthesized
    consumer harness instead of skipping the gate.
    """
    chart = chart_metadata.load_chart(chart_dir)
    run_helm(["lint", chart_dir], cwd=REPO_ROOT)
    if chart.get("type") == "library":
        rendered = _render_library_harness(chart_dir, chart)
    else:
        render_args = ["template", chart_dir]
        # A chart-local ci-values.yaml exists solely so this default-values CI
        # render succeeds for charts whose real values are required per cluster
        # (missing values fail the render with diagnostics); installs never
        # reference it.
        ci_values = os.path.join(chart_dir, "ci-values.yaml")
        if os.path.isfile(ci_values):
            render_args.extend(["-f", ci_values])
        rendered = run_helm(render_args, cwd=REPO_ROOT, capture_stdout=True)
    _parse_rendered_docs(chart["name"], rendered)


def _work_root():
    root = os.environ.get("CHART_CI_TMPDIR") or os.environ.get("RUNNER_TEMP") or "/tmp"
    os.makedirs(root, exist_ok=True)
    return root


def _empty_repo_config():
    path = os.path.join(_work_root(), "chart-ci-empty-repos.txt")
    open(path, "a").close()
    return path


def main(argv):
    """CLI entrypoint; returns a process exit code."""
    if len(argv) == 3 and argv[1] in ("prepare-local", "lint-local",
                                      "build-registry", "lint"):
        mode, chart_dir = argv[1], argv[2]
        if mode == "prepare-local":
            print(prepare_local(chart_dir))
        elif mode == "lint-local":
            lint_local(chart_dir)
        elif mode == "build-registry":
            build_registry(chart_dir)
        else:
            lint(chart_dir)
        return 0
    if len(argv) == 6 and argv[1] == "push-registry":
        try:
            push_registry(argv[2], argv[3], argv[4], argv[5])
        except (chart_versions.RegistryError,
                chart_versions.PackageDenied) as exc:
            # Probe failures carry no credentials; report them as a clean
            # fatal error instead of a traceback.
            print(f"chart_ci: ERROR: registry probe failed: {exc}",
                  file=sys.stderr)
            return 1
        return 0
    print(USAGE.format(prog=os.path.basename(argv[0])), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
