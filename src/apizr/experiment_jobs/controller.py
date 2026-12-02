"""Admission, execution, cancellation and reconciliation of governed jobs."""

import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from apizr.experiment_jobs.backend import PreparedWorkload, WorkerBackend
from apizr.experiment_jobs.progress import TERMINAL, JobProgress, result_state
from apizr.experiment_jobs.store import (
    JobError,
    PlannedJob,
    _execution_lease,
    _ledger,
    _load,
    _progress,
    _read_result,
    _reserve_attempt,
    _write_progress,
    get_job,
)
from apizr.experiment_requests import ExperimentAuthorityV1, authority_digest
from apizr.experiments.serialization import run_bytes
from apizr.experiments.store import StoreError, prepare_store, publish

RUN_HISTORY = "history"


def _verify_authority(job: PlannedJob, authority: ExperimentAuthorityV1) -> None:
    if job.decision.authority_digest != authority_digest(authority):
        raise JobError("job_authority_changed")


def _prepare(job: PlannedJob, worker: WorkerBackend) -> tuple[PreparedWorkload, int]:
    if worker.executor != job.request.executor:
        raise JobError("job_worker_mismatch")
    prepared = worker.prepare(job)
    limits = job.request.limits
    if any(
        value is not None
        for value in (
            limits.cpu_seconds,
            limits.memory_bytes,
            limits.gpu_count,
            limits.cost_units,
        )
    ):
        raise JobError("job_worker_resource_unsupported")
    timeout = prepared.timeout_ms
    if type(timeout) is not int or timeout < 1:
        raise JobError("job_budget_unenforceable")
    if timeout > 1000 * limits.timeout_seconds:
        raise JobError("job_worker_timeout_exceeds_request")
    return prepared, timeout


def admit_job(
    store: Path, job_id: str, *, authority: ExperimentAuthorityV1, worker: WorkerBackend
) -> PlannedJob:
    """Qualify the exact workload against the current operator authority."""
    job = get_job(store, job_id)
    _verify_authority(job, authority)
    if job.state in TERMINAL:
        return job
    if job.state not in ("planned", "admitted"):
        raise JobError("job_admission_state_invalid")
    prepared, timeout = _prepare(job, worker)
    with _ledger(store, write=True) as db:
        progress, _ = _progress(db, job_id)
        if progress.state == "planned":
            now = datetime.now(UTC)
            _write_progress(
                db,
                job_id,
                JobProgress(
                    state="admitted",
                    worker_binding=prepared.binding,
                    admitted_at=now,
                    updated_at=now,
                    timeout_ms=timeout,
                ),
            )
        elif progress.worker_binding != prepared.binding or progress.timeout_ms not in (
            None,
            timeout,
        ):
            raise JobError("job_worker_binding_changed")
        elif progress.state == "admitted" and progress.timeout_ms is None:
            _write_progress(
                db, job_id, progress.model_copy(update={"timeout_ms": timeout})
            )
    return get_job(store, job_id)


def _cancel_requested(store: Path, job_id: str) -> bool:
    try:
        with _ledger(store, write=False, timeout=0.01) as db:
            progress, _ = _progress(db, job_id)
            return progress.cancellation_requested
    except JobError as error:
        if str(error) == "job_store_busy":
            # The worker checks again on its next supervision cycle.
            return False
        raise


def cancel_job(store: Path, job_id: str) -> PlannedJob:
    """Request cancellation of a running job; the worker records the outcome."""
    get_job(store, job_id)
    with _ledger(store, write=True) as db:
        job = _load(db, job_id)
        if job.state in TERMINAL:
            return job
        if job.state != "running":
            raise JobError("job_not_running")
        if job.progress.run_digest is None and not job.progress.cancellation_requested:
            progress = job.progress.model_copy(
                update={
                    "cancellation_requested": True,
                    "updated_at": datetime.now(UTC),
                }
            )
            _write_progress(db, job_id, progress)
    return get_job(store, job_id)


def _finish(store: Path, job: PlannedJob, payload: bytes) -> PlannedJob:
    """Publish a staged Run through the canonical history, then link it atomically."""
    run = _read_result(job, payload)
    try:
        record = publish(store / RUN_HISTORY, job.plan, run)
    except StoreError:
        raise JobError("job_history_unavailable") from None
    with _ledger(store, write=True) as db:
        progress, staged = _progress(db, job.job_id)
        if (
            progress.state != "running"
            or staged != payload
            or progress.run_digest != record.run_digest
        ):
            raise JobError("job_result_conflict")
        final = progress.model_copy(
            update={
                "state": result_state(run),
                "updated_at": datetime.now(UTC),
            }
        )
        _write_progress(db, job.job_id, final, payload)
    return get_job(store, job.job_id)


def _mark_unknown(store: Path, job_id: str) -> PlannedJob:
    with _ledger(store, write=True) as db:
        progress, payload = _progress(db, job_id)
        if progress.state != "running" or payload is not None:
            raise JobError("job_result_conflict")
        unknown = progress.model_copy(
            update={
                "state": "unknown",
                "diagnostic": "worker_outcome_unknown",
                "updated_at": datetime.now(UTC),
            }
        )
        _write_progress(db, job_id, unknown)
    return get_job(store, job_id)


def run_job(
    store: Path,
    job_id: str,
    *,
    authority: ExperimentAuthorityV1,
    worker: WorkerBackend,
    cancel: Callable[[], bool] | None = None,
) -> PlannedJob:
    """Run one admitted job under a process lease and retain the actual Run."""
    _verify_authority(get_job(store, job_id), authority)
    with _execution_lease(store, job_id) as acquired:
        job = get_job(store, job_id)
        if not acquired or job.state in TERMINAL:
            return job
        if job.state in ("running", "unknown"):
            raise JobError("job_reconciliation_required")
        if job.state != "admitted":
            raise JobError("job_not_admitted")
        prepared, timeout = _prepare(job, worker)
        if (
            job.progress.worker_binding != prepared.binding
            or job.progress.timeout_ms not in (None, timeout)
        ):
            raise JobError("job_worker_binding_changed")
        if cancel is not None and cancel():
            raise JobError("job_operation_cancelled")
        try:
            prepare_store(store / RUN_HISTORY)
        except StoreError:
            raise JobError("job_history_unavailable") from None
        with _ledger(store, write=True) as db:
            progress, _ = _progress(db, job_id)
            if (
                progress.state != "admitted"
                or progress.worker_binding != prepared.binding
                or progress.timeout_ms not in (None, timeout)
            ):
                raise JobError("job_admission_state_changed")
            now = datetime.now(UTC)
            deadline = time.monotonic() + timeout / 1000
            running = progress.model_copy(
                update={
                    "state": "running",
                    "started_at": now,
                    "updated_at": now,
                    "timeout_ms": timeout,
                    "deadline_at": now + timedelta(milliseconds=timeout),
                }
            )
            _reserve_attempt(db, job_id, running)
            _write_progress(db, job_id, running)
        try:
            run = prepared.execute(
                lambda: (
                    (cancel is not None and cancel())
                    or _cancel_requested(store, job_id)
                ),
                deadline,
            )
            payload = run_bytes(run)
            _read_result(job, payload)
        except (OSError, ValueError, RecursionError, KeyboardInterrupt):
            return _mark_unknown(store, job_id)
        with _ledger(store, write=True) as db:
            progress, _ = _progress(db, job_id)
            observed = progress.model_copy(
                update={
                    "run_digest": sha256(payload).hexdigest(),
                    "updated_at": datetime.now(UTC),
                }
            )
            _write_progress(db, job_id, observed, payload)
        return _finish(store, job, payload)


def reconcile_job(store: Path, job_id: str) -> PlannedJob:
    """Recover a recorded Run after interruption, or leave an uncertain job unknown."""
    with _execution_lease(store, job_id) as acquired:
        if not acquired:
            return get_job(store, job_id)
        # A writer can recover a hot SQLite journal left by a dead controller.
        with _ledger(store, write=True) as db:
            job = _load(db, job_id)
            if job.state != "running":
                return job
            _, payload = _progress(db, job_id)
        if payload is None:
            return _mark_unknown(store, job_id)
        return _finish(store, job, payload)
