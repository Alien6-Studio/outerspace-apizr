"""Verify durable operator planning, concurrent retries and clean-process readback."""

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from hashlib import sha256

import pytest

from apizr.experiment_jobs import JobError, JobRefused, get_job, plan_job
from apizr.experiment_requests import (
    ArtifactRef,
    ExperimentApprovalV1,
    ExperimentAuthorityV1,
    ExperimentRequestV1,
    Limits,
    authority_bytes,
    authority_digest,
    request_bytes,
    request_digest,
)
from apizr.experiments.inspection import inspect_experiment
from apizr.experiments.planning import derive_plan
from apizr.experiments.serialization import plan_bytes, plan_digest


@pytest.fixture
def workload(tmp_path):
    source = tmp_path / "train.py"
    # Execution would leave a marker. Planning and opening the job only inspect evidence.
    source.write_text("from pathlib import Path\nPath('ran').touch()\n")
    plan = derive_plan(inspect_experiment(source, root=tmp_path))
    code = ArtifactRef(reference=plan.subject.reference, digest=plan.subject.digest)
    authority = ExperimentAuthorityV1(
        operator="operator",
        executors=("local-process",),
        code=(code,),
        max_timeout_seconds=60,
    )
    request = ExperimentRequestV1(
        proposer="agent",
        purpose="Evaluate the fixture",
        plan_digest=plan_digest(plan),
        code=code,
        executor="local-process",
        limits=Limits(timeout_seconds=30),
    )
    approval = ExperimentApprovalV1(
        approver=authority.operator,
        decision="granted",
        request_digest=request_digest(request),
        authority_digest=authority_digest(authority),
    )
    return request_bytes(request), {
        "authority": authority,
        "plan": plan,
        "approval": approval,
    }


def test_reopen_in_fresh_process_and_cli_retry_preserves_original_submission(
    tmp_path, workload
):
    raw, inputs = workload
    store = tmp_path / "job store?#"
    reformatted = json.dumps(json.loads(raw), indent=2).encode()
    files = {
        "request": reformatted,
        "plan": plan_bytes(inputs["plan"]),
        "authority": authority_bytes(inputs["authority"]),
        "approval": inputs["approval"].model_dump_json().encode(),
    }
    flags = []
    for name, data in files.items():
        path = tmp_path / f"{name}.json"
        path.write_bytes(data)
        flags.extend([f"--{name}", str(path)])

    def cli(*args):
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "apizr.cli",
                "experiment",
                "job",
                *args,
                "--store",
                str(store),
            ],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            timeout=30,
        )

    key = "training-client-replay-9c43d2"
    planned = cli("plan", *flags, "--idempotency-key", key)
    assert planned.returncode == 0, planned.stderr
    assert key.encode() not in planned.stdout
    assert key.encode() not in (store / "jobs-v1.sqlite3").read_bytes()
    receipt = json.loads(planned.stdout)
    assert receipt["state"] == "planned"
    assert receipt["decision"]["stage"] == "approved"
    assert receipt["decision"]["submitted_sha256"] == sha256(reformatted).hexdigest()
    shown = cli("show", receipt["job_id"])
    assert shown.returncode == 0 and shown.stdout == planned.stdout
    (tmp_path / "request.json").write_bytes(raw)
    assert cli("plan", *flags, "--idempotency-key", key).stdout == planned.stdout
    assert (
        cli("plan", *flags, "--idempotency-key", "another-client").stdout
        == planned.stdout
    )
    assert cli("plan", *flags).stdout == planned.stdout
    job = get_job(store, receipt["job_id"])
    assert job.submitted == reformatted
    assert (job.plan, job.authority, job.approval) == (
        inputs["plan"],
        inputs["authority"],
        inputs["approval"],
    )
    assert not (tmp_path / "ran").exists()
    bad = cli("show", "../invalid")
    assert bad.returncode and b"job_id_invalid" in bad.stderr and not bad.stdout
    (tmp_path / "approval.json").write_text(
        inputs["approval"].model_copy(update={"decision": "denied"}).model_dump_json()
    )
    denied = cli("plan", *flags)
    assert denied.returncode and json.loads(denied.stderr)["refusals"] == [
        "approval_denied"
    ]
    (tmp_path / "authority.json").write_text('{"private":"must never be echoed"}')
    bad = cli("plan", *flags)
    assert (
        bad.returncode
        and b"job_input_invalid" in bad.stderr
        and b"echoed" not in bad.stderr
    )


@pytest.mark.parametrize(
    "case,refusal",
    [
        ("unknown", "request_unknown_field"),
        ("operator", "approver_not_authorized"),
        ("deny", "approval_denied"),
        ("authority", "approval_binding_mismatch"),
        ("digest", "plan_mismatch"),
    ],
)
def test_refusals_create_no_job_or_store(tmp_path, workload, case, refusal):
    raw, inputs = workload
    if case == "unknown":
        raw = json.dumps(json.loads(raw) | {"operator_policy": "other"}).encode()
    elif case == "digest":
        raw = json.dumps(json.loads(raw) | {"plan_digest": "0" * 64}).encode()
    elif case == "authority":
        inputs["authority"] = inputs["authority"].model_copy(
            update={"max_timeout_seconds": 55}
        )
    else:
        update = {"approver": "other"} if case == "operator" else {"decision": "denied"}
        inputs["approval"] = inputs["approval"].model_copy(update=update)
    store = tmp_path / "jobs"
    with pytest.raises(JobRefused) as refused:
        plan_job(store, raw, **inputs)
    assert refusal in refused.value.decision.refusals
    assert not store.exists()


def test_concurrent_first_submissions_keep_one_approval_and_wire_hash(
    tmp_path, workload
):
    raw, inputs = workload
    store = tmp_path / "jobs"
    submissions = [b" " * length + raw for length in range(8)]
    with ThreadPoolExecutor(max_workers=8) as pool:
        result = list(
            pool.map(
                lambda data: plan_job(
                    store, data, **inputs, idempotency_key="same-key"
                ),
                submissions,
            )
        )
    assert all(job == result[0] for job in result)
    assert result[0].decision.submitted_sha256 in {
        sha256(raw).hexdigest() for raw in submissions
    }
    changed = inputs["authority"].model_copy(update={"max_timeout_seconds": 59})
    updated = inputs["approval"].model_copy(
        update={"authority_digest": authority_digest(changed)}
    )
    new_inputs = inputs | {"authority": changed, "approval": updated}
    with pytest.raises(JobError, match="job_idempotency_conflict"):
        plan_job(store, raw, **new_inputs, idempotency_key="same-key")
    new = plan_job(store, raw, **new_inputs)
    assert new.job_id != result[0].job_id and get_job(store, new.job_id) == new


def test_competing_agents_cannot_rebind_an_operator_key(tmp_path, workload):
    raw, inputs = workload
    store = tmp_path / "jobs"
    other_request = ExperimentRequestV1.model_validate_json(raw).model_copy(
        update={"proposer": "another-agent"}
    )
    updated = inputs["approval"].model_copy(
        update={"request_digest": request_digest(other_request)}
    )
    candidates = (
        (raw, inputs),
        (request_bytes(other_request), inputs | {"approval": updated}),
    )

    def submit(candidate):
        body, approved = candidate
        try:
            return plan_job(
                store, body, **approved, idempotency_key="workflow-42"
            ).job_id
        except JobError as error:
            return str(error)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(submit, candidates))
    assert results.count("job_idempotency_conflict") == 1
    winner = results.index(next(result for result in results if len(result) == 64))
    assert submit(candidates[winner]) == results[winner]
    with closing(sqlite3.connect(store / "jobs-v1.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM job_plans").fetchone()[0] == 1
        assert db.execute("SELECT COUNT(*) FROM job_keys").fetchone()[0] == 1
    with pytest.raises(JobRefused, match="approval_binding_mismatch"):
        plan_job(
            store, request_bytes(other_request), **inputs, idempotency_key="unapproved"
        )


def test_idempotency_key_is_scoped_to_operator(tmp_path, workload):
    raw, inputs = workload
    store = tmp_path / "jobs"
    first = plan_job(store, raw, **inputs, idempotency_key="workflow-42")
    other_authority = inputs["authority"].model_copy(
        update={"operator": "second-operator"}
    )
    other_approval = inputs["approval"].model_copy(
        update={
            "approver": other_authority.operator,
            "authority_digest": authority_digest(other_authority),
        }
    )
    second = plan_job(
        store,
        raw,
        plan=inputs["plan"],
        authority=other_authority,
        approval=other_approval,
        idempotency_key="workflow-42",
    )
    assert second.job_id != first.job_id
    assert second.request == first.request and second.authority != first.authority


def test_invalid_key_leaves_no_store_and_leaks_no_input(tmp_path, workload):
    raw, inputs = workload
    store = tmp_path / "jobs"
    key = "private token with spaces"
    with pytest.raises(JobError, match=r"^job_idempotency_key_invalid$"):
        plan_job(store, raw, **inputs, idempotency_key=key)
    assert not store.exists()


@pytest.mark.parametrize(
    "field,value",
    [
        ("submitted_sha256", "0" * 64),
        ("submission", b"{}"),
        ("authority", b"{}"),
        ("plan", b"{}"),
        ("approval", b"{}"),
        ("approval", "invalid-type"),
    ],
)
def test_mutated_evidence_refused_on_reopen_and_retry(tmp_path, workload, field, value):
    raw, inputs = workload
    store = tmp_path / "jobs"
    job = plan_job(store, raw, **inputs)
    with closing(sqlite3.connect(store / "jobs-v1.sqlite3")) as db, db:
        db.execute(f"UPDATE job_plans SET {field} = ?", (value,))
    with pytest.raises(JobError, match="job_store_corrupt"):
        get_job(store, job.job_id)
    with pytest.raises(JobError, match="job_store_corrupt"):
        plan_job(store, raw, **inputs)


def test_missing_unknown_and_foreign_databases(tmp_path, workload):
    raw, inputs = workload
    store = tmp_path / "jobs"
    with pytest.raises(JobError, match="job_store_not_found"):
        get_job(store, "0" * 64)
    assert not store.exists()
    store.mkdir(mode=0o700)
    with closing(sqlite3.connect(store / "jobs-v1.sqlite3")) as db, db:
        db.execute("CREATE TABLE unrelated (id INTEGER)")
    with pytest.raises(JobError, match="job_store_format_unsupported"):
        plan_job(store, raw, **inputs)
    with closing(sqlite3.connect(store / "jobs-v1.sqlite3")) as db:
        assert db.execute("SELECT name FROM sqlite_schema").fetchall() == [
            ("unrelated",)
        ]
    other = tmp_path / "other"
    plan_job(other, raw, **inputs)
    with pytest.raises(JobError, match="job_not_found"):
        get_job(other, "0" * 64)


def test_unsafe_ledger_and_symlink_are_refused(tmp_path, workload):
    raw, inputs = workload
    store = tmp_path / "jobs"
    store.mkdir()
    store.chmod(0o755)
    with pytest.raises(JobError, match="job_store_directory_unsafe"):
        plan_job(store, raw, **inputs)
    store.chmod(0o700)
    unrelated = tmp_path / "unrelated"
    unrelated.write_bytes(b"untouched")
    os.symlink(unrelated, store / "jobs-v1.sqlite3")
    with pytest.raises(JobError, match="job_store_file_unsafe"):
        plan_job(store, raw, **inputs)
    assert unrelated.read_bytes() == b"untouched"
