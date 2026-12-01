"""Exercise the governed controller with real local workers and durable evidence."""

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from textwrap import dedent

import pytest

from apizr.experiment_jobs import (
    RUN_HISTORY,
    JobError,
    LocalExperimentWorker,
    admit_job,
    cancel_job,
    controller,
    get_job,
    plan_job,
    reconcile_job,
    run_job,
)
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
from apizr.experiments.history import show_run
from apizr.experiments.inputs import InputDeclaration
from apizr.experiments.inspection import inspect_experiment
from apizr.experiments.outputs import OutputDeclaration
from apizr.experiments.planning import MetricBinding, RunOptions, derive_plan
from apizr.experiments.serialization import plan_digest
from apizr.experiments.store import StoreError, records
from apizr.scientific_providers.contracts.selection import ProviderSelection


@pytest.fixture
def paths(tmp_path):
    root = tmp_path / "workload"
    root.mkdir()
    return root, tmp_path / "jobs"


def plan_workload(
    paths, source, *, options=None, inputs=(), limits=None, data=True, providers=None
):
    root, store = paths
    script = root / "train.py"
    script.write_text(dedent(source))
    plan = derive_plan(
        inspect_experiment(script, root=root, declarations=inputs, providers=providers),
        execution=options,
    )
    code = ArtifactRef(reference=plan.subject.reference, digest=plan.subject.digest)
    artifacts = tuple(
        ArtifactRef(reference=item.reference, digest=item.digest)
        for item in plan.inputs
        if item.reference is not None and item.digest is not None
    )
    timeout = limits or Limits(timeout_seconds=60, network="egress")
    authority = ExperimentAuthorityV1(
        operator="operator",
        executors=("local-process",),
        code=(code,),
        data=artifacts,
        allow_network=True,
        enforceable=("timeout", "memory"),
        max_memory_bytes=2**20,
        max_timeout_seconds=60,
    )
    request = ExperimentRequestV1(
        proposer="learner",
        purpose="Evaluate a classification baseline",
        executor="local-process",
        code=code,
        data=artifacts if data else (),
        plan_digest=plan_digest(plan),
        limits=timeout,
    )
    approval = ExperimentApprovalV1(
        approver=authority.operator,
        authority_digest=authority_digest(authority),
        request_digest=request_digest(request),
        decision="granted",
    )
    job = plan_job(
        store, request_bytes(request), authority=authority, plan=plan, approval=approval
    )
    return job, {"authority": authority, "worker": LocalExperimentWorker(root)}


def cli_args(store, job, verb):
    return [
        sys.executable,
        "-I",
        "-m",
        "apizr.cli",
        "experiment",
        "job",
        verb,
        job.job_id,
        "--store",
        str(store),
    ]


@contextmanager
def active_controller(paths, job):
    root, store = paths
    authority = store.parent / "authority.json"
    authority.write_bytes(authority_bytes(job.authority))
    arguments = cli_args(store, job, "run") + [
        "--root",
        str(root),
        "--authority",
        str(authority),
    ]
    with subprocess.Popen(
        arguments, stdout=subprocess.PIPE, stderr=subprocess.PIPE
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
            process.communicate(timeout=10)


def wait_for_file(path: Path, process: subprocess.Popen):
    deadline = time.monotonic() + 15
    while not path.exists():
        if process.poll() is not None:
            pytest.fail(
                f"controller exited before workload startup: {process.communicate()}"
            )
        if time.monotonic() >= deadline:
            pytest.fail("workload startup timed out")
        time.sleep(0.02)


def test_real_training_with_approved_data_and_environment(paths, monkeypatch):
    root, store = paths
    monkeypatch.setenv("APIZR_TEST_REGION", "local")
    monkeypatch.setenv("APIZR_TEST_PRIVATE", "fixture only")
    (root / "train.csv").write_text("feature,label\n0,0\n2,0\n4,1\n6,1\n")
    job, operator = plan_workload(
        paths,
        r"""
        import csv
        import os
        from pathlib import Path

        assert os.environ["APIZR_TEST_REGION"] == "local"
        assert "APIZR_TEST_PRIVATE" not in os.environ
        with Path("train.csv").open() as dataset:
            samples = [(int(row["feature"]), int(row["label"])) for row in csv.DictReader(dataset)]
        largest_negative = max(feature for feature, label in samples if label == 0)
        smallest_positive = min(feature for feature, label in samples if label == 1)
        threshold = (largest_negative + smallest_positive) / 2
        validation = ((1, 0), (5, 1))
        accuracy = sum(int(feature >= threshold) == label for feature, label in validation) / len(validation)
        Path("trained.json").write_text(str(threshold))
        with Path("executions").open("a") as executions:
            executions.write("trained\n")
        """,
        inputs=(InputDeclaration(name="training", reference="train.csv"),),
        options=RunOptions(
            timeout_ms=10_000,
            environment_names=("APIZR_TEST_REGION",),
            metrics=(MetricBinding(name="accuracy", binding="accuracy"),),
            outputs=(OutputDeclaration(name="trained", reference="trained.json"),),
        ),
        providers=ProviderSelection(),
    )
    with pytest.raises(JobError, match="job_not_admitted"):
        run_job(store, job.job_id, **operator)
    admitted = admit_job(store, job.job_id, **operator)
    assert admitted.state == "admitted" and admitted.progress.admitted_at
    assert not (root / "executions").exists()
    complete = run_job(store, job.job_id, **operator)
    assert complete.state == "succeeded"
    assert complete.progress.started_at
    run_digest = complete.progress.run_digest
    assert run_digest is not None and complete.run is not None
    record = show_run(store / RUN_HISTORY, run_digest)
    assert record.run == complete.run
    assert record.plan == job.plan and record.run.metrics[0].value == 1.0
    assert record.run.observed_inputs[0].digest == job.request.data[0].digest
    assert record.run.outputs[0].reference == "trained.json"
    assert run_job(store, job.job_id, **operator) == complete
    assert (root / "executions").read_text() == "trained\n"
    shown = json.loads(
        subprocess.check_output(cli_args(store, job, "show"), timeout=15)
    )
    assert shown["state"] == "succeeded" and shown["run_digest"] == run_digest
    assert str(root) not in json.dumps(shown)


@pytest.mark.parametrize(
    "source,deadline,diagnostic",
    [
        ('raise RuntimeError("internal detail")', 10_000, "execution_exception"),
        (
            "import time\nfrom pathlib import Path\nPath('started').touch()\ntime.sleep(30)",
            2000,
            "execution_timeout",
        ),
    ],
)
def test_failed_execution_and_measured_timeout_have_canonical_run(
    paths, source, deadline, diagnostic
):
    root, store = paths
    job, operator = plan_workload(
        paths, source, options=RunOptions(timeout_ms=deadline)
    )
    admit_job(store, job.job_id, **operator)
    failed = run_job(store, job.job_id, **operator)
    assert failed.state == "failed"
    assert failed.run is not None and failed.run.timing is not None
    assert [item.code for item in failed.run.diagnostics] == [diagnostic]
    duration = failed.run.timing.duration_seconds
    assert duration is not None and duration < 10
    if diagnostic == "execution_timeout":
        assert duration >= deadline / 1000 - 0.1
        assert (root / "started").exists()
    assert [record.run for record in records(store / RUN_HISTORY)] == [failed.run]


def test_other_process_can_cancel_an_active_job(paths):
    root, store = paths
    job, operator = plan_workload(
        paths,
        """
        import time
        from pathlib import Path
        Path("started").touch()
        time.sleep(30)
        Path("unexpected").touch()
        """,
    )
    admit_job(store, job.job_id, **operator)
    with active_controller(paths, job) as process:
        wait_for_file(root / "started", process)
        assert run_job(store, job.job_id, **operator).state == "running"
        assert reconcile_job(store, job.job_id).state == "running"
        receipt = json.loads(
            subprocess.check_output(cli_args(store, job, "cancel"), timeout=10)
        )
        assert receipt["cancellation_requested"]
        stdout, stderr = process.communicate(timeout=10)
        assert process.returncode == 1, stderr
        assert json.loads(stdout)["state"] == "cancelled"
    cancelled = get_job(store, job.job_id)
    assert cancel_job(store, job.job_id) == cancelled
    assert cancelled.run is not None
    assert [item.code for item in cancelled.run.diagnostics] == ["execution_cancelled"]
    assert [record.run for record in records(store / RUN_HISTORY)] == [cancelled.run]
    assert not (root / "unexpected").exists()


def test_controller_death_stops_group_and_reconciles_without_reexecution(paths):
    root, store = paths
    job, operator = plan_workload(
        paths,
        r"""
        import subprocess
        import sys
        import time
        from pathlib import Path

        Path("started").touch()
        subprocess.Popen([sys.executable, "-c", (
            "from pathlib import Path; import time\n"
            "while True:\n Path('heartbeat').touch(); time.sleep(0.04)"
        )])
        time.sleep(30)
        """,
    )
    admit_job(store, job.job_id, **operator)
    heartbeat = root / "heartbeat"
    with active_controller(paths, job) as process:
        wait_for_file(heartbeat, process)
        assert get_job(store, job.job_id).state == "running"
        process.kill()
        process.communicate(timeout=10)
    observed = json.loads(
        subprocess.check_output(cli_args(store, job, "reconcile"), timeout=10)
    )
    assert observed["state"] == "unknown" and "run_digest" not in observed
    assert observed["diagnostic"] == "worker_outcome_unknown"
    time.sleep(0.15)
    last_write = heartbeat.stat().st_mtime_ns
    time.sleep(0.25)
    assert heartbeat.stat().st_mtime_ns == last_write
    with pytest.raises(JobError, match="job_reconciliation_required"):
        run_job(store, job.job_id, **operator)
    assert list(records(store / RUN_HISTORY)) == []


@pytest.mark.parametrize("published_first", [False, True])
def test_reconcile_staged_run_after_publication_interruption(
    paths, monkeypatch, published_first
):
    root, store = paths
    job, operator = plan_workload(
        paths,
        "from pathlib import Path\nwith Path('count').open('a') as log:\n    log.write('1')",
    )
    admit_job(store, job.job_id, **operator)
    publish = controller.publish

    def interrupt(*args):
        if published_first:
            publish(*args)
        raise StoreError("store_publish_failed")

    monkeypatch.setattr(controller, "publish", interrupt)
    with pytest.raises(JobError, match="job_history_unavailable"):
        run_job(store, job.job_id, **operator)
    assert get_job(store, job.job_id).state == "running"
    assert len(list(records(store / RUN_HISTORY))) == int(published_first)
    result = json.loads(
        subprocess.check_output(cli_args(store, job, "reconcile"), timeout=10)
    )
    assert result["state"] == "succeeded"
    assert len(list(records(store / RUN_HISTORY))) == 1
    assert (root / "count").read_text() == "1"


def test_admission_is_bound_to_current_authority_and_exact_workspace(paths):
    root, store = paths
    job, operator = plan_workload(paths, "print('trusted')")
    old_authority = job.authority.model_copy(update={"max_timeout_seconds": 59})
    with pytest.raises(JobError, match="job_authority_changed"):
        admit_job(store, job.job_id, authority=old_authority, worker=operator["worker"])
    admit_job(store, job.job_id, **operator)
    other = store.parent / "copy"
    shutil.copytree(root, other)
    with pytest.raises(JobError, match="job_worker_binding_changed"):
        run_job(
            store,
            job.job_id,
            authority=job.authority,
            worker=LocalExperimentWorker(other),
        )
    (root / "train.py").write_text("print('changed')")
    with pytest.raises(JobError, match="job_worker_plan_changed"):
        run_job(store, job.job_id, **operator)
    assert get_job(store, job.job_id).state == "admitted"


@pytest.mark.parametrize(
    "options,limits,diagnostic",
    [
        (RunOptions(), Limits(timeout_seconds=60), "job_worker_network_unsupported"),
        (
            RunOptions(),
            Limits(timeout_seconds=60, network="egress", memory_bytes=1024),
            "job_worker_resource_unsupported",
        ),
        (
            RunOptions(inherit_environment=True),
            Limits(timeout_seconds=60, network="egress"),
            "job_worker_environment_unsupported",
        ),
        (
            RunOptions(timeout_ms=1001),
            Limits(timeout_seconds=1, network="egress"),
            "job_worker_timeout_exceeds_request",
        ),
    ],
)
def test_qualification_refuses_unenforced_limits(paths, options, limits, diagnostic):
    _, store = paths
    job, operator = plan_workload(paths, "pass", options=options, limits=limits)
    with pytest.raises(JobError, match=diagnostic):
        admit_job(store, job.job_id, **operator)
    assert get_job(store, job.job_id).state == "planned"


def test_input_manifest_must_match_and_remain_current(paths):
    root, store = paths
    dataset = root / "data.csv"
    dataset.write_text("row\n1\n")
    declaration = InputDeclaration(name="data", reference="data.csv")
    job, operator = plan_workload(paths, "pass", inputs=(declaration,), data=False)
    with pytest.raises(JobError, match="job_worker_input_mismatch"):
        admit_job(store, job.job_id, **operator)
    job, operator = plan_workload(paths, "pass", inputs=(declaration,))
    admit_job(store, job.job_id, **operator)
    dataset.write_text("row\n2\n")
    with pytest.raises(JobError, match="job_worker_plan_changed"):
        run_job(store, job.job_id, **operator)


def test_existing_planning_database_migrates_on_first_admission(paths):
    _, store = paths
    job, operator = plan_workload(paths, "pass")
    path = store / "jobs-v1.sqlite3"
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("DROP TABLE job_progress")
        db.execute("PRAGMA user_version = 1")
    assert get_job(store, job.job_id) == job
    admitted = admit_job(store, job.job_id, **operator)
    assert admitted.submitted == job.submitted and admitted.decision == job.decision
    assert admitted.state == "admitted"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 2
