"""Qualify identity, evidence projection, isolation and atomic index updates."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator

from apizr.capabilities.types import Evidence
from apizr.capability_catalog import (
    CapabilityDescriptor,
    License,
    RepositoryRevision,
    SearchQuery,
    admitted_repositories,
    project_descriptors,
    refresh,
    remove,
    search,
)
from apizr.contracts.analysis import LocalTarget
from apizr.graph import graph_repository
from apizr.repository_readiness import assess_repository
from apizr.workspace.operator_policy import (
    AnalysisGrant,
    AuthorizationDenied,
    OperatorPolicy,
)

ROOT = Path(__file__).resolve().parents[2]
LOCAL_ID = "python:client:fetch"


def authority(*targets):
    return OperatorPolicy(
        schema="apizr.operator-policy/v1",
        grants=tuple(
            AnalysisGrant(
                adapter="repository",
                operation="analyze",
                target=target,
                permissions=("source.analyze",),
            )
            for target in targets
        ),
    )


@pytest.fixture(scope="module")
def repositories(tmp_path_factory):
    results = []
    for label, digest, text in (
        ("one", "a", "Download a document over HTTP."),
        ("two", "b", "Retrieve a stored record by its key."),
    ):
        root = tmp_path_factory.mktemp(label).resolve()
        (root / "client.py").write_text(
            "import math\n"
            'raise RuntimeError("static analysis imported this source")\n'
            "def fetch(size: int) -> int:\n"
            f'    """{text}"""\n'
            "    return math.isqrt(size)\n"
        )
        observed = graph_repository(
            root, operator_policy=authority(LocalTarget(root=str(root)))
        )
        revision = RepositoryRevision(
            repository=f"https://example.com/{label}.git", commit=digest * 40
        )
        snapshot = project_descriptors(
            revision,
            observed.catalog,
            observed.graph,
            license=License(expression="MIT"),
        )
        results.append((snapshot, observed))
    return results


def test_descriptor_retains_bound_evidence_and_namespaces(repositories):
    (first, observed), (second, _) = repositories
    (item,) = first.descriptors
    (other,) = second.descriptors
    assert item.local_id == other.local_id == LOCAL_ID and item.id != other.id
    assert item.span.symbol == "fetch" and item.span.line == 3
    assert item.description == "Download a document over HTTP."
    assert item.declaration_evidence == Evidence.OBSERVED
    assert item.license is not None and item.license.evidence == Evidence.DECLARED
    assert (
        item.signature
        == observed.catalog.sources[0]
        .inspection.capability_ir.capabilities[0]
        .signature
    )
    assert any(
        edge.resolution_evidence == Evidence.INFERRED
        for edge in item.dependency_evidence.relationships
    )
    schema = json.loads(
        (ROOT / "specs/apizr-capability-descriptor-v1.schema.json").read_bytes()
    )
    assert schema == CapabilityDescriptor.model_json_schema()
    Draft202012Validator(schema).validate(item.model_dump(mode="json"))


def test_projection_refuses_detached_readiness(repositories):
    (first, observed), (_, other) = repositories
    unrelated = assess_repository(other.catalog, other.graph)
    with pytest.raises(ValueError, match="disagrees with bound artifacts"):
        project_descriptors(first.revision, observed.catalog, observed.graph, unrelated)


def test_refresh_search_and_remove_apply_exact_scope(repositories, tmp_path):
    first, second = (values[0] for values in repositories)
    allowed = authority(
        first.revision.analysis_target(), second.revision.analysis_target()
    )
    first_only = authority(first.revision.analysis_target())
    index = tmp_path / "index"
    assert refresh(index, first, policy=allowed)
    assert refresh(index, second, policy=allowed)
    state = (index / "index.json").read_bytes()
    assert not refresh(index, first, policy=allowed)
    assert (index / "index.json").read_bytes() == state
    assert admitted_repositories(index, policy=first_only) == (first,)
    both = admitted_repositories(index, policy=allowed)
    assert [
        hit.descriptor.id for hit in search(both, SearchQuery(local_id=LOCAL_ID))
    ] == [first.descriptors[0].id, second.descriptors[0].id]
    assert [
        hit.descriptor.id for hit in search(both, SearchQuery(text="stored record"))
    ] == [second.descriptors[0].id]
    assert (
        search(both, SearchQuery(commit=first.revision.commit, limit=1))[
            0
        ].descriptor.revision
        == first.revision
    )
    assert not search(
        admitted_repositories(index, policy=first_only),
        SearchQuery(text="stored record"),
    )
    with pytest.raises(AuthorizationDenied):
        remove(index, second.revision, policy=first_only)
    assert remove(index, second.revision, policy=allowed)
    assert not remove(index, second.revision, policy=allowed)
    assert admitted_repositories(index, policy=allowed) == (first,)


def test_revision_replacement_requires_both_grants(repositories, tmp_path):
    first, observed = repositories[0]
    revision = RepositoryRevision(repository=first.revision.repository, commit="c" * 40)
    replacement = project_descriptors(revision, observed.catalog, observed.graph)
    both = authority(first.revision.analysis_target(), revision.analysis_target())
    index = tmp_path / "catalog"
    assert refresh(index, first, policy=both)
    with pytest.raises(AuthorizationDenied):
        refresh(index, replacement, policy=authority(revision.analysis_target()))
    assert admitted_repositories(index, policy=both) == (first,)
    assert refresh(index, replacement, policy=both)
    assert not remove(index, first.revision, policy=both)
    assert admitted_repositories(index, policy=both) == (replacement,)


def test_concurrent_refresh_is_deterministic(repositories, tmp_path):
    snapshots = tuple(values[0] for values in repositories)
    allowed = authority(*(item.revision.analysis_target() for item in snapshots))
    index = tmp_path / "catalog"
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(refresh, index, item, policy=allowed) for item in snapshots
        ]
        assert all(future.result(timeout=10) for future in futures)
    reverse = tmp_path / "reversed"
    for item in reversed(snapshots):
        refresh(reverse, item, policy=allowed)
    assert (index / "index.json").read_bytes() == (reverse / "index.json").read_bytes()


def test_index_refuses_corruption_and_symlinks(repositories, tmp_path):
    first, _ = repositories[0]
    allowed = authority(first.revision.analysis_target())
    index = tmp_path / "catalog"
    refresh(index, first, policy=allowed)
    artifact = index / "index.json"
    original = artifact.read_bytes()
    artifact.write_bytes(original + b"\n")
    with pytest.raises(ValueError, match="catalog_index_corrupt"):
        admitted_repositories(index, policy=allowed)
    payload = original.split(b"\n", 1)[1].replace(
        first.descriptors[0].id.value.encode(), b"0" * 64
    )
    artifact.write_bytes(sha256(payload).hexdigest().encode() + b"\n" + payload)
    with pytest.raises(ValueError, match="catalog_descriptor_identity_mismatch"):
        refresh(index, first, policy=allowed)
    assert artifact.read_bytes().endswith(payload)
    linked = tmp_path / "link"
    linked.symlink_to(index, target_is_directory=True)
    with pytest.raises(OSError):
        admitted_repositories(linked, policy=allowed)
    artifact.unlink()
    target = tmp_path / "elsewhere"
    target.write_bytes(original)
    artifact.symlink_to(target)
    with pytest.raises(OSError):
        admitted_repositories(index, policy=allowed)


def test_cli_search_is_available_without_git_and_requires_pinned_inputs(
    repositories, tmp_path
):
    first, _ = repositories[0]
    allowed = authority(first.revision.analysis_target())
    index = tmp_path / "catalog"
    refresh(index, first, policy=allowed)
    grant = tmp_path / "policy.json"
    grant.write_text(allowed.model_dump_json())
    common = [str(index), "--operator-policy", str(grant)]

    def cli(*args):
        return subprocess.run(
            [sys.executable, "-I", "-m", "apizr.cli", "catalog", *args],
            env={**os.environ, "PATH": "/does-not-exist"},
            capture_output=True,
            timeout=15,
        )

    result = cli("search", *common, "--query", "download document", "--limit", "1")
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["hits"][0]["descriptor"]["local_id"] == LOCAL_ID
    result = cli(
        "refresh", *common, "--git", first.revision.repository, "--ref", "main"
    )
    assert result.returncode == 2
    result = cli(
        "refresh",
        *common,
        "--git",
        first.revision.repository,
        "--ref",
        first.revision.commit,
    )
    assert result.returncode == 2 and b"operator_operation_denied" in result.stderr
