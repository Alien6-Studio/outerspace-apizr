"""Product prose routing must retain qualification for executable examples and tooling."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml
from qualification_scripts import implementation as qualification_script

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location(
    "ci_scope", str(qualification_script("ci_scope"))
)
assert spec and spec.loader
scope = importlib.util.module_from_spec(spec)
spec.loader.exec_module(scope)


def git(root, *args):
    return subprocess.check_output(
        [
            "git",
            "-c",
            "core.hooksPath=" + str(root / "no-hooks"),
            "-C",
            str(root),
            *args,
        ],
        text=True,
    ).strip()


def commit(root, name, content="content"):
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    git(root, "add", "--", name)
    git(root, "commit", "-qm", "fixture")
    return git(root, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path, monkeypatch):
    git(tmp_path, "init", "-q", "-b", "master")
    git(tmp_path, "config", "user.name", "CI fixture")
    git(tmp_path, "config", "user.email", "ci@example.invalid")
    git(tmp_path, "config", "commit.gpgsign", "false")
    commit(tmp_path, "src/product.py")
    monkeypatch.chdir(tmp_path)
    return tmp_path


def event(base, head):
    return {"ref": "refs/heads/master", "before": base, "after": head}


def pr_event(base, head):
    return {
        "pull_request": {"base": {"sha": base, "ref": "master"}, "head": {"sha": head}}
    }


@pytest.mark.parametrize(
    "name,examples",
    [
        ("README.md", "true"),
        ("CONTRIBUTING.md", "false"),
        ("CODE_OF_CONDUCT.md", "false"),
        ("SECURITY.md", "false"),
    ],
)
def test_product_prose_uses_only_relevant_checks(repo, name, examples):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, name)
    for kind, payload in (
        ("push", event(base, head)),
        ("pull_request", pr_event(base, head)),
    ):
        result = scope.classify(kind, payload)
        assert result["product"] == "false"
        assert result["examples"] == examples


@pytest.mark.parametrize(
    "name",
    [
        "LICENSE",
        "pyproject.toml",
        "uv.lock",
        "docs/hook.py",
        "docs/specs/apizr-capability-v1.schema.json",
        "overrides/hook.py",
        "scripts/ci_scope.py",
        "scripts/coordinated_distributions.py",
        "scripts/check_distribution.py",
        "scripts/security_mutations.py",
        "scripts/smoke_oci_registry.py",
        "tests/test_ci_scope.py",
        "tests/conftest.py",
        "tests/test_product.py",
        "src/product.py",
        "plugins/mcp/README.md",
        ".github/workflows/ci.yml",
        ".github/workflows/change-scope.yml",
        ".github/workflows/mkdocs.yaml",
        ".github/actions/install-attest/action.yml",
        "tools/docs/hook.py",
        "notes/tool.py",
        "notes/unknown.json",
        "notes/report with\na newline.md",
        "unknown.txt",
    ],
)
def test_mixed_pr_keeps_full_qualification_even_after_a_final_docs_commit(repo, name):
    base = git(repo, "rev-parse", "HEAD")
    commit(repo, name, "changed")
    head = commit(repo, "CONTRIBUTING.md")
    assert scope.classify("pull_request", pr_event(base, head))["product"] == "true"


def test_pr_uses_merge_base_not_unrelated_target_changes(repo):
    base = git(repo, "rev-parse", "HEAD")
    git(repo, "checkout", "-qb", "web")
    head = commit(repo, "CONTRIBUTING.md")
    git(repo, "checkout", "-q", "master")
    new_base = commit(repo, "src/product.py", "unrelated target change")
    assert new_base != base
    assert (
        scope.classify("pull_request", pr_event(new_base, head))["product"] == "false"
    )


def test_moving_product_into_docs_still_requires_product_checks(repo):
    base = git(repo, "rev-parse", "HEAD")
    (repo / "docs").mkdir()
    git(repo, "mv", "src/product.py", "docs/product.md")
    git(repo, "commit", "-qm", "move")
    assert (
        scope.classify("push", event(base, git(repo, "rev-parse", "HEAD")))["product"]
        == "true"
    )


def test_deleted_prose_can_use_focused_checks(repo):
    base = commit(repo, "CONTRIBUTING.md")
    git(repo, "rm", "-q", "CONTRIBUTING.md")
    git(repo, "commit", "-qm", "delete")
    assert (
        scope.classify("push", event(base, git(repo, "rev-parse", "HEAD")))["product"]
        == "false"
    )


@pytest.mark.parametrize("mode", ["symlink", "executable"])
@pytest.mark.parametrize(
    "name", ["CONTRIBUTING.md", "examples/fixture.py", "scripts/smoke_readme.py"]
)
def test_non_regular_prose_paths_require_full_checks(repo, mode, name):
    base = git(repo, "rev-parse", "HEAD")
    path = repo / name
    path.parent.mkdir(parents=True, exist_ok=True)
    if mode == "symlink":
        path.symlink_to("../src/product.py")
    else:
        path.write_text("executable")
        path.chmod(0o755)
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "special file")
    assert (
        scope.classify("push", event(base, git(repo, "rev-parse", "HEAD")))["product"]
        == "true"
    )


def test_no_api_file_limit_hides_product_changes(repo):
    base = git(repo, "rev-parse", "HEAD")
    (repo / "docs").mkdir()
    for i in range(350):
        (repo / f"docs/{i}.md").write_text("page")
    git(repo, "add", ".")
    git(repo, "commit", "-qm", "many pages")
    head = commit(repo, "src/product.py", "also changed")
    assert scope.classify("push", event(base, head))["product"] == "true"


def test_missing_empty_manual_and_release_comparisons_run_full_checks(repo):
    sha = git(repo, "rev-parse", "HEAD")
    cases = [
        ("push", event(sha, sha)),
        ("push", event("0" * 40, sha)),
        ("push", event("f" * 40, sha)),
        ("push", {}),
        ("push", event("--help", sha)),
        ("pull_request", {}),
        ("workflow_dispatch", {}),
        ("schedule", {}),
    ]
    head = commit(repo, "CONTRIBUTING.md")
    release_pr = pr_event(sha, head)
    release_pr["pull_request"]["base"]["ref"] = "release/0.5"
    cases += [
        ("pull_request", release_pr),
        ("push", event(sha, head) | {"ref": "refs/heads/release/0.5"}),
    ]
    for kind, payload in cases:
        result = scope.classify(kind, payload)
        assert result["product"] == result["examples"] == "true"


@pytest.mark.parametrize("branch_creation", [False, True])
def test_pushes_outside_master_qualify_even_prose_only_changes(repo, branch_creation):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "CONTRIBUTING.md")
    assert scope.classify("push", event(base, head))["product"] == "false"
    payload = event("0" * 40 if branch_creation else base, head)
    payload["ref"] = "refs/heads/release-candidate"
    assert scope.classify("push", payload) == {
        "product": "true",
        "examples": "true",
        "reason": "Full qualification",
    }


ALL_AREAS = {f"area_{name}" for name in scope.AREAS}


def areas(result):
    return {key for key in ALL_AREAS if result[key] == "true"}


@pytest.mark.parametrize(
    "name,expected",
    [
        ("plugins/mcp/src/apizr_mcp/server.py", {"area_mcp"}),
        ("plugins/attest/pyproject.toml", {"area_attest"}),
        ("plugins/oci/src/apizr_oci/plugin.py", {"area_oci_plugin"}),
        ("src/apizr/ci/gitlab.py", {"area_forge"}),
        ("src/apizr/governed/mapping.py", {"area_governed_rest"}),
        ("scripts/client_collection_tools/package.json", {"area_client_collections"}),
        ("policy/homebrew-build-inputs.json", {"area_homebrew"}),
        ("src/apizr/onboarding/flow.py", {"area_onboarding"}),
        # Extension runtime changes reach both extension areas and the MCP proofs.
        ("src/apizr/extension_runtime/probe.py", {"area_extensions", "area_mcp"}),
        ("src/apizr/oci/docker.py", {"area_oci_runtime", "area_oci_plugin"}),
        ("policy/vscode-source.json", {"area_editor"}),
        # Core code outside every area runs the product jobs, not the areas.
        ("src/apizr/graph/model.py", set()),
    ],
)
def test_pr_runs_only_touched_areas_on_reduced_matrices(repo, name, expected):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, name)
    result = scope.route("pull_request", pr_event(base, head))
    assert result["product"] == "true" and result["full"] == "false"
    assert areas(result) == expected
    builds = {"area_forge", "area_homebrew", "area_oci_runtime", "area_editor"}
    assert result["candidate"] == str(bool(expected & builds)).lower()
    assert json.loads(result["python_versions"]) == scope.PR_PYTHONS
    assert json.loads(result["macos_python_versions"]) == scope.PR_MACOS_PYTHONS
    assert json.loads(result["release_targets"]) == scope.PR_TARGETS
    assert json.loads(result["mcp_stdio_targets"]) == scope.PR_TARGETS


@pytest.mark.parametrize(
    "name", ["uv.lock", "pyproject.toml", ".github/workflows/ci.yml"]
)
def test_shared_inputs_select_every_area_on_full_matrices(repo, name):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, name)
    result = scope.route("pull_request", pr_event(base, head))
    assert result["full"] == "true" and areas(result) == ALL_AREAS
    assert json.loads(result["python_versions"]) == scope.FULL_PYTHONS
    assert json.loads(result["release_targets"]) == scope.FULL_RELEASE_TARGETS


def test_master_push_schedule_and_manual_runs_are_full(repo):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "plugins/mcp/README.md")
    for name, payload in (
        ("push", event(base, head)),
        ("schedule", {}),
        ("workflow_dispatch", {}),
    ):
        result = scope.route(name, payload)
        assert result["full"] == "true" and areas(result) == ALL_AREAS
        assert json.loads(result["mcp_stdio_targets"]) == scope.FULL_MCP_STDIO


def test_prose_and_unreadable_comparisons_route_safely(repo):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "CONTRIBUTING.md")
    prose = scope.route("pull_request", pr_event(base, head))
    assert prose["product"] == "false" and areas(prose) == set()
    assert prose["full"] == prose["candidate"] == "false"
    broken = scope.route("pull_request", pr_event("0" * 40, head))
    assert broken["full"] == "true" and areas(broken) == ALL_AREAS


def test_cli_invalid_event_defaults_to_full_checks(repo, monkeypatch):
    payload, output = repo / "event.json", repo / "output"
    payload.write_text("invalid JSON")
    monkeypatch.setenv("GITHUB_EVENT_PATH", str(payload))
    monkeypatch.setenv("GITHUB_OUTPUT", str(output))
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    scope.main()
    assert "product=true\nexamples=true\n" in output.read_text()


def test_required_matrix_checks_are_emitted_for_prose_changes():
    # A job-level false condition is evaluated before matrix expansion. Gate
    # steps instead, so prose changes still report every routed matrix job.
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    for name, output, condition in (
        ("compatibility", "python_versions", "${{ !cancelled() }}"),
        (
            "container",
            "python_versions",
            "${{ !cancelled() && needs.scope.outputs.full == 'true' }}",
        ),
        (
            "macos",
            "macos_python_versions",
            "${{ !cancelled() && needs.scope.outputs.full == 'true' }}",
        ),
    ):
        job = workflow["jobs"][name]
        assert job["if"] == condition
        assert job["strategy"]["matrix"]["python"] == (
            "${{ fromJSON(needs.scope.outputs." + output + ") }}"
        )
        assert job["env"]["PRODUCT_CHECKS"] == "${{ needs.scope.outputs.product }}"
        assert all("env.PRODUCT_CHECKS" in step["if"] for step in job["steps"])
    assert workflow["jobs"]["quality"]["if"] == "${{ !cancelled() }}"


def test_release_grade_jobs_leave_ordinary_pull_requests():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    assert "needs.scope.outputs.candidate == 'true'" in jobs["distributions"]["if"]
    for name in ("release-target", "release-delivery", "package", "security-mutations"):
        assert "needs.scope.outputs.full == 'true'" in jobs[name]["if"]
    assert "area_oci_runtime" in jobs["oci-isolation"]["if"]
    assert "area_editor" in jobs["vscode"]["if"]


def test_one_required_gate_covers_every_routed_job():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    gate = workflow["jobs"]["ci-ok"]
    assert gate["if"] == "${{ !cancelled() }}"
    assert set(gate["needs"]) == set(workflow["jobs"]) - {
        "ci-ok",
        "provenance",
        "release-assets",
    }
    script = gate["steps"][0]["run"]
    for results, ok in (
        ({"scope": "success", "a": "success", "b": "skipped"}, True),
        ({"scope": "success", "a": "failure"}, False),
        ({"scope": "success", "a": "cancelled"}, False),
        ({"scope": "skipped", "a": "success"}, False),
    ):
        payload = json.dumps({k: {"result": v} for k, v in results.items()})
        run = subprocess.run(
            ["bash", "-e", "-c", script],
            env={"RESULTS": payload, "PATH": "/usr/bin:/bin"},
            capture_output=True,
            timeout=30,
        )
        assert (run.returncode == 0) is ok


def test_area_routing_reaches_the_qualification_calls():
    jobs = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())["jobs"]
    routed = {
        name: job["if"]
        for name, job in jobs.items()
        if "needs.scope.outputs.area_" in job.get("if", "")
    }
    assert len(routed) == 13
    used = {
        condition.split("needs.scope.outputs.")[1].split(" ")[0]
        for condition in routed.values()
    }
    assert used == {f"area_{name}" for name in scope.AREAS}
    mcp = jobs["mcp-server-plugin-qualification"]
    assert (
        mcp["with"]["stdio_targets"] == "${{ needs.scope.outputs.mcp_stdio_targets }}"
    )


def test_prose_allowlist_excludes_published_implementation():
    # Textual root metadata may use the prose path; implementation,
    # package configuration, license and plugin sources still require product CI.
    import tomllib

    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    paths = project["tool"]["hatch"]["build"]["targets"]["sdist"]["include"]
    assert {
        path.lstrip("/") for path in paths if scope.prose_path(path.lstrip("/"))
    } == {"README.md"}


def test_site_paths_and_product_example_tools_cannot_use_the_prose_shortcut(repo):
    base = git(repo, "rev-parse", "HEAD")
    for name in (
        "README.md",
        "mkdocs.yml",
        "docs/architecture/index.md",
        "scripts/docs_build.py",
        "scripts/check_docs_html.py",
        "tests/test_site_refonte.py",
        "tests/fixtures/page-migration.json",
        "architecture/guide.md",
    ):
        commit(repo, name)
    head = git(repo, "rev-parse", "HEAD")
    result = scope.classify("pull_request", pr_event(base, head))
    assert result["product"] == result["examples"] == "true"


@pytest.mark.parametrize(
    "name",
    [
        "docs/index.md",
        "mkdocs.yml",
        "docs/assets/javascripts/video.js",
        "overrides/partials/source.html",
        "tools/docs/pyproject.toml",
        "scripts/qualification/docs/docs_build.py",
        "scripts/smoke_readme.py",
        "scripts/qualification/examples/smoke_examples.py",
        "examples/repository-shop/quote-service/src/api.py",
        "examples/data-science/fraud-detection/fraud_detection.ipynb",
        "specs/apizr-capability-v1.schema.json",
        "tests/fixtures/qualified-guides/getting-started/quickstart.md",
        "releases/0.4.6.md",
        "policy/vscode-source.json",
    ],
)
def test_website_paths_and_executable_product_inputs_require_full_checks(repo, name):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, name)
    for kind, payload in (
        ("push", event(base, head)),
        ("pull_request", pr_event(base, head)),
    ):
        result = scope.classify(kind, payload)
        assert result["product"] == result["examples"] == "true"


def test_all_pr_qualification_workflows_share_the_scope_gate():
    for path in (ROOT / ".github/workflows").glob("*.y*ml"):
        workflow = yaml.safe_load(path.read_text())
        events = workflow.get("on", workflow.get(True, {}))
        if (
            "pull_request" not in events
            or path.name == "governed-rest-qualification.yml"
        ):
            continue
        assert (
            workflow["jobs"]["scope"]["uses"] == "./.github/workflows/change-scope.yml"
        )
        assert not (events["pull_request"] or {}).get("paths-ignore")


def test_scope_summary_and_outputs(repo, monkeypatch):
    base = git(repo, "rev-parse", "HEAD")
    head = commit(repo, "CONTRIBUTING.md")
    payload, output, summary = repo / "event.json", repo / "output", repo / "summary"
    payload.write_text(json.dumps(event(base, head)))
    for key, value in {
        "GITHUB_EVENT_PATH": payload,
        "GITHUB_OUTPUT": output,
        "GITHUB_STEP_SUMMARY": summary,
        "GITHUB_EVENT_NAME": "push",
    }.items():
        monkeypatch.setenv(key, str(value))
    scope.main()
    assert "product=false\nexamples=false\n" in output.read_text()
    assert "Only product prose changed" in summary.read_text()


@pytest.mark.parametrize(
    "paths",
    [("src/product.py",), ("CONTRIBUTING.md",), ("CONTRIBUTING.md", "src/product.py")],
)
@pytest.mark.parametrize("prior_success", [False, True])
def test_bound_step_conditions_preserve_scope_and_failure_behavior(
    repo, paths, prior_success
):
    base = git(repo, "rev-parse", "HEAD")
    for name in paths:
        head = commit(repo, name, "changed")
    product = scope.classify("pull_request", pr_event(base, head))["product"]
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text())
    for name in ("quality", "compatibility", "macos", "container"):
        job = workflow["jobs"][name]
        assert job["env"]["PRODUCT_CHECKS"] == "${{ needs.scope.outputs.product }}"
        for step in job["steps"]:
            condition = step.get("if", "")
            assert "needs.scope.outputs.product" not in condition
            if "env.PRODUCT_CHECKS" not in condition:
                continue
            predicate = (
                product == "false" if " == " in condition else product != "false"
            )
            selected = predicate and ("always()" in condition or prior_success)
            web_placeholder = (
                step.get("name") == "Prose-only change; product tests are not needed"
            )
            should_run = product == "false" if web_placeholder else product != "false"
            is_upload = step.get("uses", "").startswith("actions/upload-artifact@")
            assert ("always()" in condition) == is_upload
            assert selected == (should_run and (is_upload or prior_success))


def test_website_and_product_release_qualification_are_separate():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/release-content.yml").read_text()
    )
    assert workflow["permissions"] == {"contents": "read"}
    assert "deploy" not in workflow["jobs"]
    assert not (ROOT / "mkdocs.yml").exists()
    assert not (ROOT / "docs").exists()
    assert not (ROOT / "overrides").exists()
    assert not (ROOT / "tools/docs").exists()
    assert not (ROOT / "scripts/qualification/docs").exists()
    assert not (ROOT / "editors").exists()
    for path in (ROOT / ".github/workflows").glob("*.y*ml"):
        product_workflow = yaml.safe_load(path.read_text())
        commands = "\n".join(
            step.get("run", "")
            for job in product_workflow["jobs"].values()
            for step in job.get("steps", [])
        )
        assert not any(
            retired in commands
            for retired in ("mkdocs", "ghp_import", "docs_build", "check_docs_")
        ), path
    content = json.dumps(workflow)
    assert "mkdocs build" not in content and "ghp_import" not in content
    assert "pages: write" not in content
    assert "check_release_metadata" in content
    assert "smoke_readme" in content
    assert "smoke_examples" in content


def test_reusable_scope_exposes_every_routing_output(repo):
    # A routing key missing here reaches callers as an empty string: areas
    # silently skip and fromJSON('') prevents the matrix jobs from starting.
    workflow = yaml.safe_load((ROOT / ".github/workflows/change-scope.yml").read_text())
    events = workflow.get("on", workflow.get(True, {}))
    declared = set(events["workflow_call"]["outputs"])
    job = set(workflow["jobs"]["classify"]["outputs"])
    produced = set(scope.route("schedule", {})) - {"reason"}
    assert declared == job == produced
