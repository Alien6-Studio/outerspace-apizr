"""Exercise the governed controller with real local workers and durable evidence."""

import json
import shutil
import sqlite3
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from dataclasses import replace
from datetime import timedelta
from pathlib import Path
from textwrap import dedent

import pytest

from apizr.experiment_jobs import (
    RUN_HISTORY,
    JobError,
    JobUsage,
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
        enforceable=("timeout", "memory", "gpu"),
        max_memory_bytes=2**20,
        max_gpu_count=1,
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
    assert admitted.progress.timeout_ms == 10_000
    assert admitted.progress.deadline_at is None
    assert admitted.usage.wall_time_state == "not_started"
    assert not (root / "executions").exists()
    complete = run_job(store, job.job_id, **operator)
    assert complete.state == "succeeded"
    assert complete.progress.started_at
    assert complete.progress.deadline_at == complete.progress.started_at + timedelta(
        seconds=10
    )
    run_digest = complete.progress.run_digest
    assert run_digest is not None and complete.run is not None
    record = show_run(store / RUN_HISTORY, run_digest)
    assert record.run == complete.run
    assert record.plan == job.plan and record.run.metrics[0].value == 1.0
    assert record.run.observed_inputs[0].digest == job.request.data[0].digest
    assert record.run.outputs[0].reference == "trained.json"
    assert complete.usage.wall_time_state == "measured"
    assert complete.usage.wall_time_seconds == record.run.timing.duration_seconds
    assert run_job(store, job.job_id, **operator) == complete
    assert (root / "executions").read_text() == "trained\n"
    shown = json.loads(
        subprocess.check_output(cli_args(store, job, "show"), timeout=15)
    )
    assert shown["state"] == "succeeded" and shown["run_digest"] == run_digest
    assert shown["approved_timeout_ms"] == 60_000 and shown["timeout_ms"] == 10_000
    assert shown["usage"]["wall_time_seconds"] == complete.usage.wall_time_seconds
    assert shown["usage"]["memory_bytes"] == "unsupported"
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
    assert failed.usage.wall_time_seconds == duration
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
        running = run_job(store, job.job_id, **operator)
        assert running.state == "running" and running.usage.wall_time_state == "pending"
        assert running.progress.deadline_at is not None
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
    assert cancelled.usage.wall_time_state == "measured"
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
    assert observed["usage"]["wall_time_state"] == "unknown"
    assert "wall_time_seconds" not in observed["usage"]
    assert observed["deadline_at"]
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
    staged = get_job(store, job.job_id)
    assert staged.state == "running"
    assert staged.usage.wall_time_state == "measured"
    assert len(list(records(store / RUN_HISTORY))) == int(published_first)
    result = json.loads(
        subprocess.check_output(cli_args(store, job, "reconcile"), timeout=10)
    )
    assert result["state"] == "succeeded"
    assert result["usage"]["wall_time_seconds"] == staged.usage.wall_time_seconds
    assert len(list(records(store / RUN_HISTORY))) == 1
    assert (root / "count").read_text() == "1"
    with closing(sqlite3.connect(store / "jobs-v1.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM job_attempts").fetchone()[0] == 1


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
            RunOptions(),
            Limits(timeout_seconds=60, network="egress", gpu_count=1),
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
    ids=["offline-policy", "memory-quota", "gpu-quota", "environment", "wall-budget"],
)
def test_qualification_refuses_unenforced_limits(paths, options, limits, diagnostic):
    _, store = paths
    job, operator = plan_workload(paths, "pass", options=options, limits=limits)
    with pytest.raises(JobError, match=diagnostic):
        operator["worker"].prepare(job)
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
        db.execute("DROP TABLE job_attempts")
        db.execute("DROP TABLE job_keys")
        db.execute("DROP TABLE job_progress")
        db.execute("PRAGMA user_version = 1")
    assert get_job(store, job.job_id) == job
    admitted = admit_job(store, job.job_id, **operator)
    assert admitted.submitted == job.submitted and admitted.decision == job.decision
    assert admitted.state == "admitted"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == 3


@pytest.mark.parametrize("already_ran", [False, True])
def test_v2_migration_preserves_admission_and_existing_attempt(paths, already_ran):
    root, store = paths
    job, operator = plan_workload(
        paths,
        "from pathlib import Path\nwith Path('count').open('a') as log:\n    log.write('1')",
    )
    saved = admit_job(store, job.job_id, **operator)
    if already_ran:
        saved = run_job(store, job.job_id, **operator)
    database = store / "jobs-v1.sqlite3"
    with closing(sqlite3.connect(database)) as db, db:
        legacy = saved.progress.model_dump_json(exclude={"timeout_ms", "deadline_at"})
        db.execute("UPDATE job_progress SET progress = ?", (legacy.encode(),))
        db.execute("DROP TABLE job_attempts")
        db.execute("DROP TABLE job_keys")
        db.execute("PRAGMA user_version = 2")
    legacy_job = get_job(store, job.job_id)
    assert legacy_job.state == saved.state and legacy_job.run == saved.run
    assert legacy_job.progress.deadline_at is None
    replay = plan_job(
        store,
        job.submitted,
        authority=job.authority,
        plan=job.plan,
        approval=job.approval,
        idempotency_key="upgrade-replay",
    )
    assert replay == legacy_job
    complete = run_job(store, job.job_id, **operator)
    assert complete.state == "succeeded"
    if already_ran:
        assert complete == legacy_job
    else:
        assert complete.progress.deadline_at is not None
    assert (root / "count").read_text() == "1"
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT COUNT(*) FROM job_attempts").fetchone()[0] == 1


@pytest.mark.parametrize(
    "limit,error",
    [
        (None, "job_budget_unenforceable"),
        (0, "job_budget_unenforceable"),
        (60_001, "job_worker_timeout_exceeds_request"),
    ],
)
def test_worker_must_qualify_the_wall_budget(paths, monkeypatch, limit, error):
    _, store = paths
    job, operator = plan_workload(paths, "pass")
    prepare = LocalExperimentWorker.prepare

    def unqualified(self, job):
        return replace(prepare(self, job), timeout_ms=limit)

    monkeypatch.setattr(LocalExperimentWorker, "prepare", unqualified)
    with pytest.raises(JobError, match=error):
        admit_job(store, job.job_id, **operator)
    assert get_job(store, job.job_id).state == "planned"


def test_reserved_deadline_expires_before_worker_launch(paths, monkeypatch):
    root, store = paths
    job, operator = plan_workload(
        paths,
        "from pathlib import Path\nPath('ran').touch()",
        options=RunOptions(timeout_ms=20),
    )
    prepare = LocalExperimentWorker.prepare

    def delayed(self, job):
        qualified = prepare(self, job)

        def execute(cancel, deadline):
            running = get_job(store, job.job_id)
            assert running.state == "running" and running.progress.timeout_ms == 20
            assert (
                running.progress.deadline_at
                == running.progress.started_at + timedelta(milliseconds=20)
            )
            time.sleep(max(0, deadline - time.monotonic()) + 0.02)
            return qualified.execute(cancel, deadline)

        return replace(qualified, execute=execute)

    monkeypatch.setattr(LocalExperimentWorker, "prepare", delayed)
    admit_job(store, job.job_id, **operator)
    failed = run_job(store, job.job_id, **operator)
    assert failed.state == "failed"
    assert failed.run is not None and failed.run.environment is None
    assert [item.code for item in failed.run.diagnostics] == ["execution_timeout"]
    assert not (root / "ran").exists()
    assert run_job(store, job.job_id, **operator) == failed


def test_reservation_and_progress_roll_back_together(paths, monkeypatch):
    root, store = paths
    job, operator = plan_workload(
        paths, "from pathlib import Path\nPath('ran').touch()"
    )
    admitted = admit_job(store, job.job_id, **operator)

    def refused(*args):
        raise JobError("injected_write_failure")

    with monkeypatch.context() as patch:
        patch.setattr(controller, "_write_progress", refused)
        with pytest.raises(JobError, match="injected_write_failure"):
            run_job(store, job.job_id, **operator)
    assert get_job(store, job.job_id) == admitted and not (root / "ran").exists()
    with closing(sqlite3.connect(store / "jobs-v1.sqlite3")) as db:
        assert db.execute("SELECT COUNT(*) FROM job_attempts").fetchone()[0] == 0
    assert run_job(store, job.job_id, **operator).state == "succeeded"


@pytest.mark.parametrize(
    "damage", ["missing_progress", "rewound_progress", "missing_attempt", "bad_run"]
)
def test_corrupt_ledger_cannot_replay_or_reaccount_an_execution(paths, damage):
    root, store = paths
    job, operator = plan_workload(
        paths,
        "from pathlib import Path\nwith Path('count').open('a') as log:\n    log.write('1')",
    )
    admitted = admit_job(store, job.job_id, **operator)
    finished = run_job(store, job.job_id, **operator)
    assert finished.state == "succeeded"
    replay = plan_job(
        store,
        job.submitted,
        authority=job.authority,
        plan=job.plan,
        approval=job.approval,
        idempotency_key="new-key-same-approval",
    )
    assert replay == finished and run_job(store, job.job_id, **operator) == finished
    with closing(sqlite3.connect(store / "jobs-v1.sqlite3")) as db, db:
        assert db.execute("SELECT COUNT(*) FROM job_attempts").fetchone()[0] == 1
        if damage == "missing_progress":
            db.execute("DELETE FROM job_progress")
        elif damage == "missing_attempt":
            db.execute("DELETE FROM job_attempts")
        elif damage == "rewound_progress":
            db.execute(
                "UPDATE job_progress SET progress = ?, run = NULL",
                (admitted.progress.model_dump_json().encode(),),
            )
        else:
            db.execute("UPDATE job_progress SET run = ?", (b"{}",))
    with pytest.raises(JobError, match="job_store_corrupt"):
        run_job(store, job.job_id, **operator)
    with pytest.raises(JobError, match="job_store_corrupt"):
        reconcile_job(store, job.job_id)
    with pytest.raises(JobError, match="job_store_corrupt"):
        plan_job(
            store,
            job.submitted,
            authority=job.authority,
            plan=job.plan,
            approval=job.approval,
            idempotency_key="newer-key-same-approval",
        )
    assert (root / "count").read_text() == "1"
    assert len(list(records(store / RUN_HISTORY))) == 1


def test_run_without_timing_reports_unknown_usage(paths):
    _, store = paths
    job, operator = plan_workload(paths, "pass")
    admit_job(store, job.job_id, **operator)
    finished = run_job(store, job.job_id, **operator)
    without_timing = finished.run.model_copy(update={"timing": None})
    usage = JobUsage.from_run(finished.progress, without_timing)
    assert usage.wall_time_state == "unknown" and usage.wall_time_seconds is None
