"""Reject implicit or expanded Homebrew qualification claims."""

import copy
import json
import runpy
import sys
from pathlib import Path

import pytest
import yaml
from qualification_scripts import implementation as qualification_script

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
tool = runpy.run_path(str(qualification_script("check_homebrew_qualification")))
inputs = runpy.run_path(str(qualification_script("prepare_homebrew_build_inputs")))


def policy_and_manifest():
    policy = json.loads((ROOT / "policy/homebrew-qualification.json").read_text())
    manifest = inputs["encoded"](
        inputs["manifest"](ROOT / "uv.lock", ROOT / "policy/homebrew-build-inputs.json")
    )
    return policy, manifest


def test_homebrew_boundary_is_explicit_deterministic_and_preserves_build_identity():
    policy, manifest = policy_and_manifest()
    result = tool["validate"](policy, manifest)
    assert policy["qualification"]["required"] == ["macos-arm64-tier1"]
    assert policy["qualification"]["not_qualified"] == [
        {"platform": "macos-x86_64", "reason": "homebrew-tier3"},
        {"platform": "linux", "reason": "runtime-not-qualified-in-0.4.3"},
    ]
    assert policy["build_inputs_manifest_sha256"] == (
        "3308da8c5225c3af5cf99ad940eb034f1a2434e2fd5014e715c56e4bf1a0ad4c"
    )
    reordered = dict(reversed(list(policy.items())))
    assert tool["encoded"](result) == tool["encoded"](
        tool["validate"](reordered, manifest)
    )
    assert str(ROOT).encode() not in tool["encoded"](result)


def test_development_build_refresh_preserves_frozen_publication_identity():
    _, current = policy_and_manifest()
    published = json.loads(
        (ROOT / "tests/fixtures/homebrew/published-0.4.5-build-inputs.json").read_text()
    )
    development = json.loads(current)
    assert inputs["digest"](inputs["encoded"](published)) == (
        "1f21f636f060559986521aed1a7b8255988add01fdba5febbd1d1381889153dd"
    )
    assert development["lock_sha256"] != published["lock_sha256"]
    assert development["policy_sha256"] != published["policy_sha256"]
    refreshed = {"lock_sha256", "policy_sha256", "distributions", "roots"}
    policy = json.loads((ROOT / "policy/homebrew-build-inputs.json").read_text())
    assert policy["python_formula"] == "python@3.15"
    assert {k: v for k, v in development.items() if k not in refreshed} == {
        k: v for k, v in published.items() if k not in refreshed
    }
    previous = {item["name"]: item for item in published["distributions"]}
    changed = [
        item for item in development["distributions"] if item != previous[item["name"]]
    ]
    assert len(development["distributions"]) == len(previous)
    refreshed_builds = {item["name"]: item for item in changed}
    assert set(refreshed_builds) == {"hatchling", "packaging", "pluggy"}
    assert previous["packaging"]["version"] == "26.3"
    assert refreshed_builds["packaging"]["version"] == "26.4"
    assert refreshed_builds["packaging"]["sha256"] == (
        "81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2"
    )
    assert previous["pluggy"]["version"] == "1.6.0"
    assert refreshed_builds["pluggy"]["version"] == "1.7.0"
    assert refreshed_builds["pluggy"]["sha256"] == (
        "7dd7b0d8832ba3cb632c306926ded123429211b83641b35dc5c41ad2d34f9bec"
    )
    assert previous["hatchling"]["version"] == "1.32.4"
    assert refreshed_builds["hatchling"]["version"] == "1.33.0"
    assert refreshed_builds["hatchling"]["sha256"] == (
        "415290b84f464d2884303fca8974d38e7b85579069fab02a15db0828fbb1446d"
    )


@pytest.mark.parametrize(
    "change",
    [
        "unknown",
        "duplicate-required",
        "duplicate-excluded",
        "conflict",
        "missing",
        "implicit-all",
        "wrong-reason",
        "extra-field",
    ],
)
def test_unreviewed_platform_classifications_are_rejected(change):
    policy, manifest = policy_and_manifest()
    qualification = policy["qualification"]
    if change == "unknown":
        qualification["required"].append("windows-arm64")
    elif change == "duplicate-required":
        qualification["required"] *= 2
    elif change == "duplicate-excluded":
        qualification["not_qualified"].append(
            copy.deepcopy(qualification["not_qualified"][0])
        )
    elif change == "conflict":
        qualification["required"].append("macos-x86_64")
    elif change == "missing":
        qualification["not_qualified"].pop()
    elif change == "implicit-all":
        policy["qualification"] = {}
    elif change == "wrong-reason":
        qualification["not_qualified"][0]["reason"] = "qualified"
    else:
        qualification["default"] = "qualified"
    with pytest.raises(ValueError, match="platform qualification"):
        tool["validate"](policy, manifest)


def test_vm_cannot_be_claimed_as_physical_tier1_evidence():
    policy, manifest = policy_and_manifest()
    policy["evidence"]["ci"]["host"] = "physical-apple-silicon"
    with pytest.raises(ValueError, match="evidence boundary"):
        tool["validate"](policy, manifest)
    policy, manifest = policy_and_manifest()
    policy["evidence"]["physical_mac"]["required"] = False
    with pytest.raises(ValueError, match="evidence boundary"):
        tool["validate"](policy, manifest)


def test_unversioned_policy_and_substituted_build_manifest_are_rejected():
    policy, manifest = policy_and_manifest()
    with pytest.raises(ValueError, match="identity changed"):
        tool["validate"](policy, manifest + b"\n")
    del policy["schema"]
    with pytest.raises(ValueError, match="schema"):
        tool["validate"](policy, manifest)


def test_required_workflow_matches_the_explicit_arm64_boundary():
    workflow = yaml.safe_load(
        (ROOT / ".github/workflows/homebrew-build-inputs.yml").read_text()
    )
    jobs = workflow["jobs"]
    assert set(jobs) == {"scope", "candidate", "offline-build-arm64"}
    assert jobs["scope"] == {
        "if": "${{ !inputs.scope_ready }}",
        "uses": "./.github/workflows/change-scope.yml",
    }
    assert jobs["candidate"]["needs"] == "scope"
    assert jobs["candidate"]["if"] == (
        "${{ !cancelled() && (inputs.scope_ready && format('{0}', inputs.product) || needs.scope.outputs.product) != 'false' }}"
    )
    job = jobs["offline-build-arm64"]
    assert job["needs"] == "candidate"
    policy, _ = policy_and_manifest()
    assert job["runs-on"] == policy["evidence"]["ci"]["runner"]
    assert "strategy" not in job
    assert "continue-on-error" not in json.dumps(workflow)
    assert any(
        "-m scripts.qualification.packaging.check_homebrew_qualification"
        in step.get("run", "")
        for step in jobs["candidate"]["steps"]
    )
