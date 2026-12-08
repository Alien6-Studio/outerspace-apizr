"""Shared scope/candidates must preserve routing, source identity and check failures."""

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
WORKFLOWS = ROOT / ".github/workflows"


def load(name):
    return yaml.safe_load((WORKFLOWS / name).read_text())


def allows(
    condition,
    *,
    product,
    examples,
    distribution,
    scope="success",
    event="pull_request",
):
    """Evaluate the actual bounded routing expression, using synthetic job results."""
    expression = condition.removeprefix("${{").removesuffix("}}").strip()
    expression = (
        expression.replace("!cancelled()", "True")
        .replace("&&", "and")
        .replace("||", "or")
    )
    needs = SimpleNamespace(
        scope=SimpleNamespace(
            result=scope, outputs=SimpleNamespace(product=product, examples=examples)
        ),
        distributions=SimpleNamespace(result=distribution),
    )
    return eval(
        expression,
        {"__builtins__": {}},
        {"needs": needs, "github": SimpleNamespace(event_name=event)},
    )


def test_reusable_groups_cannot_cancel_the_caller_or_each_other():
    ci = load("ci.yml")
    calls = [
        job for job in ci["jobs"].values() if job.get("with", {}).get("scope_ready")
    ]
    assert len(calls) == 13
    groups = []
    for job in calls:
        child = load(Path(job["uses"]).name)
        events = child.get("on", child.get(True, {}))
        assert "pull_request" not in events
        assert "0.4.6" not in events.get("push", {}).get("branches", [])
        assert set(events) >= {"workflow_call", "workflow_dispatch"}
        group = child["concurrency"]["group"]
        assert "github.workflow" not in group
        assert (
            child["concurrency"]["cancel-in-progress"]
            == "${{ github.event_name == 'pull_request' }}"
        )
        groups.append(group)
        if "scope" in child["jobs"]:
            assert child["jobs"]["scope"]["if"] == "${{ !inputs.scope_ready }}"
    assert len(set(groups)) == len(groups)


@pytest.mark.parametrize(
    "product,examples,distribution,expected",
    [
        ("false", "false", "skipped", True),
        ("false", "true", "skipped", True),
        ("true", "true", "success", True),
        ("true", "true", "failure", False),
        ("true", "true", "skipped", False),
        ("false", "false", "failure", False),
    ],
)
def test_documentation_examples_survive_web_only_routing_without_product_build(
    product, examples, distribution, expected
):
    job = load("ci.yml")["jobs"]["metadata-qualification"]
    assert (
        allows(job["if"], product=product, examples=examples, distribution=distribution)
        is expected
    )
    assert not allows(
        job["if"],
        product=product,
        examples=examples,
        distribution=distribution,
        scope="failure",
    )
    assert not allows(
        job["if"],
        product=product,
        examples=examples,
        distribution=distribution,
        event="push",
    )


def test_legacy_aggregate_contexts_are_replaced_by_ci_ok():
    jobs = load("ci.yml")["jobs"]
    assert not {"dependencies", "codeql", "build"} & set(jobs)
    assert {"security-qualification", "metadata-qualification", "vscode"} <= set(
        jobs["ci-ok"]["needs"]
    )


def test_shared_candidates_stay_in_the_same_run_and_bind_to_the_checkout():
    ci = load("ci.yml")
    for key in (
        "forge-integrations-qualification",
        "homebrew-formula-qualification",
        "homebrew-build-inputs-qualification",
        "metadata-qualification",
    ):
        caller = ci["jobs"][key]
        assert "distributions" in caller["needs"]
        assert "needs.distributions.result == 'success'" in caller["if"]
        assert "release-candidate" in caller["with"]["candidate_artifact"]
        assert (
            "qualification_layout != 'independent'"
            in caller["with"]["candidate_artifact"]
        )
        child = load(Path(caller["uses"]).name)
        for job in child["jobs"].values():
            for step in job.get("steps", []):
                if step.get("uses", "").startswith("actions/download-artifact@"):
                    assert not (
                        {"run-id", "github-token", "repository"} & step["with"].keys()
                    )
                if step.get("uses", "").startswith(
                    "actions/checkout@"
                ) and "ref" in step.get("with", {}):
                    assert "inputs.scope_ready && github.sha" in step["with"]["ref"]


def test_master_security_publication_and_development_read_permissions_stay_separate():
    docs = load("release-content.yml")
    security = load("security.yml")
    for workflow in (docs, security):
        events = workflow.get("on", workflow.get(True, {}))
        assert events["push"] == {"branches": ["master"]}
    assert "schedule" in security.get("on", security.get(True, {}))
    assert docs["jobs"]["build"]["permissions"] == {"contents": "read"}
    assert "deploy" not in docs["jobs"]
    assert docs["permissions"] == {"contents": "read"}


@pytest.mark.parametrize(
    "candidate,cancelled,expected",
    [
        ("success", False, True),
        ("failure", False, False),
        ("skipped", False, False),
        ("cancelled", False, False),
        ("success", True, False),
    ],
)
def test_offline_homebrew_proof_survives_the_intentionally_skipped_local_scope(
    candidate, cancelled, expected
):
    job = load("homebrew-build-inputs.yml")["jobs"]["offline-build-arm64"]
    assert job["needs"] == "candidate"
    # GitHub otherwise propagates the skipped scope through candidate's needs.
    assert "!cancelled()" in job["if"]
    condition = (
        job["if"]
        .removeprefix("${{")
        .removesuffix("}}")
        .strip()
        .replace("!cancelled()", str(not cancelled))
        .replace("&&", "and")
    )
    needs = SimpleNamespace(candidate=SimpleNamespace(result=candidate))
    assert eval(condition, {"__builtins__": {}}, {"needs": needs}) is expected
