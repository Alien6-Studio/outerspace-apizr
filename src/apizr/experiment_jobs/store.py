"""Persist approved workload plans in an operator-selected SQLite database."""

import os
import re
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import closing, contextmanager, suppress
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path

from apizr.contracts.json import encode
from apizr.experiment_jobs.progress import (
    TERMINAL,
    JobProgress,
    JobState,
    JobUsage,
    result_state,
)
from apizr.experiment_requests import (
    MAX_REQUEST_BYTES,
    ExperimentApprovalV1,
    ExperimentAuthorityV1,
    ExperimentDecisionV1,
    ExperimentRequestV1,
    approve_request,
    authority_bytes,
    validate_request,
)
from apizr.experiments.capture_model import Plan, Run
from apizr.experiments.serialization import (
    MAX_ARTIFACT_BYTES,
    check_run_binding,
    plan_bytes,
    read_plan,
    read_run,
    run_bytes,
)
from apizr.workspace.files import absolute_path, directory_fd

# SQLite header identifiers for the job ledger. A Run history has its own format.
_APPLICATION_ID = 0x41505A4A
_VERSION = 3
_PLANS_VERSION = 1
_PROGRESS_VERSION = 2
_MAX_PROGRESS_BYTES = 4096
_CREATE = """CREATE TABLE job_plans (
    job_id TEXT PRIMARY KEY NOT NULL,
    submitted_sha256 TEXT NOT NULL,
    submission BLOB NOT NULL,
    authority BLOB NOT NULL,
    plan BLOB NOT NULL,
    approval BLOB NOT NULL
)"""
_CREATE_PROGRESS = """CREATE TABLE job_progress (
    job_id TEXT PRIMARY KEY NOT NULL REFERENCES job_plans (job_id),
    progress BLOB NOT NULL,
    run BLOB
)"""
_CREATE_ATTEMPTS = """CREATE TABLE job_attempts (
    job_id TEXT PRIMARY KEY NOT NULL REFERENCES job_plans (job_id),
    digest TEXT NOT NULL
)"""
_CREATE_KEYS = """CREATE TABLE job_keys (
    digest TEXT PRIMARY KEY NOT NULL,
    job_id TEXT NOT NULL REFERENCES job_plans (job_id)
)"""


class JobError(ValueError):
    """A stable controller diagnostic suitable for presentation."""


class JobRefused(JobError):
    """Retain the structured validation or approval refusal for the caller."""

    def __init__(self, decision: ExperimentDecisionV1) -> None:
        self.decision = decision
        super().__init__(", ".join(decision.refusals))


@dataclass(frozen=True)
class PlannedJob:
    """The first recorded submission and the exact evidence needed after restart."""

    job_id: str
    submitted: bytes
    request: ExperimentRequestV1
    authority: ExperimentAuthorityV1
    plan: Plan
    approval: ExperimentApprovalV1
    decision: ExperimentDecisionV1
    progress: JobProgress = JobProgress()
    run: Run | None = None
    usage: JobUsage = JobUsage()

    @property
    def state(self) -> JobState:
        return self.progress.state


def _review(
    submitted: bytes,
    authority: ExperimentAuthorityV1,
    plan: Plan,
    approval: ExperimentApprovalV1,
) -> PlannedJob:
    validated = validate_request(submitted, authority, plan)
    if validated.stage != "validated":
        raise JobRefused(validated)
    request = ExperimentRequestV1.model_validate_json(submitted)
    approval = ExperimentApprovalV1.model_validate(approval)
    decision = approve_request(validated, approval, request, authority)
    if decision.stage != "approved":
        raise JobRefused(decision)
    # One planned workload per canonical request and authority. The first
    # submission's wire digest remains available even on a reformatted retry.
    identity = [
        "apizr.experiment-job/v1",
        decision.request_digest,
        decision.authority_digest,
    ]
    job_id = sha256(encode(identity, 1024)).hexdigest()
    return PlannedJob(job_id, submitted, request, authority, plan, approval, decision)


def _progress_bytes(progress: JobProgress) -> bytes:
    return encode(
        JobProgress.model_validate(progress).model_dump(mode="json"),
        _MAX_PROGRESS_BYTES,
    )


def _decode_progress(raw: object) -> JobProgress:
    try:
        if not isinstance(raw, bytes) or len(raw) > _MAX_PROGRESS_BYTES:
            raise ValueError
        return JobProgress.model_validate_json(raw)
    except (ValueError, OverflowError):
        raise JobError("job_store_corrupt") from None


def _attempt_digest(job_id: str, progress: JobProgress) -> str | None:
    if progress.started_at is None:
        return None
    reservation = progress.model_dump(
        mode="json",
        include={"worker_binding", "started_at", "timeout_ms", "deadline_at"},
    )
    return sha256(
        encode(
            ["apizr.experiment-attempt/v1", job_id, reservation], _MAX_PROGRESS_BYTES
        )
    ).hexdigest()


def _upgrade(db: sqlite3.Connection, version: int) -> None:
    """Retain old job IDs and reserve every attempt already recorded in v2."""
    if version == _PLANS_VERSION:
        db.execute(_CREATE_PROGRESS)
    db.execute(_CREATE_ATTEMPTS)
    db.execute(_CREATE_KEYS)
    for job_id, raw in db.execute("SELECT job_id, progress FROM job_progress"):
        progress = _decode_progress(raw)
        digest = _attempt_digest(job_id, progress)
        if digest is not None:
            db.execute("INSERT INTO job_attempts VALUES (?, ?)", (job_id, digest))
    db.execute(
        "INSERT INTO job_progress (job_id, progress) "
        "SELECT job_id, ? FROM job_plans WHERE job_id NOT IN "
        "(SELECT job_id FROM job_progress)",
        (_progress_bytes(JobProgress()),),
    )
    db.execute(f"PRAGMA user_version = {_VERSION}")


@contextmanager
def _ledger(
    path: Path, *, write: bool, timeout: float = 5.0
) -> Iterator[sqlite3.Connection]:
    if os.name != "posix":
        raise JobError("job_store_requires_posix")
    path = absolute_path(path)
    try:
        if write:
            with directory_fd(path.parent) as parent, suppress(FileExistsError):
                os.mkdir(path.name, mode=0o700, dir_fd=parent)
                os.fsync(parent)
        # SQLite manages its journal by filename. Keep the whole ledger in a
        # private operator directory, including SQLite's temporary files.
        with directory_fd(path) as root:
            owner = os.fstat(root)
            if owner.st_uid != os.getuid() or owner.st_mode & 0o077:
                raise JobError("job_store_directory_unsafe")
            filename = "jobs-v1.sqlite3"
            try:
                info = os.stat(filename, dir_fd=root, follow_symlinks=False)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o022
                    or info.st_nlink != 1
                ):
                    raise JobError("job_store_file_unsafe")
            except FileNotFoundError:
                if not write:
                    raise
            mode = "rwc" if write else "ro"
            uri = f"{(path / filename).as_uri()}?mode={mode}"
            with closing(sqlite3.connect(uri, uri=True, timeout=timeout)) as db, db:
                db.setlimit(sqlite3.SQLITE_LIMIT_LENGTH, 2 * MAX_ARTIFACT_BYTES)
                db.execute("PRAGMA trusted_schema = OFF")
                db.execute("PRAGMA foreign_keys = ON")
                db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
                application = db.execute("PRAGMA application_id").fetchone()[0]
                version = db.execute("PRAGMA user_version").fetchone()[0]
                if (
                    write
                    and (application, version) == (0, 0)
                    and not db.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone()
                ):
                    db.execute(_CREATE)
                    db.execute(f"PRAGMA application_id = {_APPLICATION_ID}")
                    application, version = _APPLICATION_ID, _PLANS_VERSION
                if application != _APPLICATION_ID or version not in (
                    _PLANS_VERSION,
                    _PROGRESS_VERSION,
                    _VERSION,
                ):
                    raise JobError("job_store_format_unsupported")
                if write and version < _VERSION:
                    _upgrade(db, version)
                yield db
            if write:
                os.fsync(root)
    except FileNotFoundError:
        raise JobError("job_store_not_found") from None
    except sqlite3.Error as error:
        code = getattr(error, "sqlite_errorcode", None)
        if code is not None and (code & 0xFF) in (
            sqlite3.SQLITE_BUSY,
            sqlite3.SQLITE_LOCKED,
        ):
            raise JobError("job_store_busy") from None
        raise JobError("job_store_unavailable") from None
    except OSError:
        raise JobError("job_store_unavailable") from None


def _progress(db: sqlite3.Connection, job_id: str) -> tuple[JobProgress, bytes | None]:
    version = db.execute("PRAGMA user_version").fetchone()[0]
    if version == _PLANS_VERSION:
        return JobProgress(), None
    query = "SELECT progress, run, NULL FROM job_progress WHERE job_id = ?"
    if version == _VERSION:
        query = (
            "SELECT p.progress, p.run, a.digest FROM job_progress p "
            "LEFT JOIN job_attempts a ON p.job_id = a.job_id WHERE p.job_id = ?"
        )
    row = db.execute(query, (job_id,)).fetchone()
    if row is None:
        if version == _VERSION:
            raise JobError("job_store_corrupt")
        return JobProgress(), None
    raw, run, attempt = row
    progress = _decode_progress(raw)
    if (
        (version == _VERSION and attempt != _attempt_digest(job_id, progress))
        or (progress.run_digest is not None) != (run is not None)
        or (
            run is not None
            and (
                not isinstance(run, bytes)
                or len(run) > MAX_ARTIFACT_BYTES
                or sha256(run).hexdigest() != progress.run_digest
            )
        )
    ):
        raise JobError("job_store_corrupt")
    return progress, run


def _reserve_attempt(
    db: sqlite3.Connection, job_id: str, progress: JobProgress
) -> None:
    digest = _attempt_digest(job_id, progress)
    if digest is None:
        raise JobError("job_attempt_invalid")
    inserted = db.execute(
        "INSERT INTO job_attempts VALUES (?, ?) ON CONFLICT(job_id) DO NOTHING",
        (job_id, digest),
    ).rowcount
    if inserted != 1:
        raise JobError("job_attempt_already_reserved")


def _write_progress(
    db: sqlite3.Connection,
    job_id: str,
    progress: JobProgress,
    run: bytes | None = None,
) -> None:
    updated = db.execute(
        "UPDATE job_progress SET progress = ?, run = ? WHERE job_id = ?",
        (_progress_bytes(progress), run, job_id),
    ).rowcount
    if updated != 1:
        raise JobError("job_store_corrupt")


def _read_result(job: PlannedJob, payload: bytes) -> Run:
    try:
        run = read_run(payload)
        if run_bytes(run) != payload:
            raise ValueError
        check_run_binding(run, job.plan, job.request.plan_digest)
        # Also validate the correspondence of Plan/Run version and subject.
        if job.state in TERMINAL and result_state(run) != job.state:
            raise ValueError
        return run
    except (ValueError, RecursionError):
        raise JobError("job_store_corrupt") from None


def _load(db: sqlite3.Connection, job_id: str) -> PlannedJob:
    row = db.execute(
        "SELECT submitted_sha256, submission, authority, plan, approval FROM job_plans WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if row is None:
        raise JobError("job_not_found")
    wire_hash, submitted, authority, plan, approval = row
    try:
        if not all(
            isinstance(value, bytes) for value in (submitted, authority, plan, approval)
        ):
            raise ValueError
        if max(map(len, (submitted, authority, approval))) > MAX_REQUEST_BYTES:
            raise ValueError
        job = _review(
            submitted,
            ExperimentAuthorityV1.model_validate_json(authority),
            read_plan(plan),
            ExperimentApprovalV1.model_validate_json(approval),
        )
        if (
            job.decision.submitted_sha256 != wire_hash
            or job.job_id != job_id
            or authority_bytes(job.authority) != authority
            or plan_bytes(job.plan) != plan
            or encode(job.approval.model_dump(mode="json"), MAX_REQUEST_BYTES)
            != approval
        ):
            raise ValueError
    except (ValueError, RecursionError):
        raise JobError("job_store_corrupt") from None
    progress, payload = _progress(db, job_id)
    if progress.state == "planned":
        return job
    if (
        progress.timeout_ms is not None
        and progress.timeout_ms > 1000 * job.request.limits.timeout_seconds
    ):
        raise JobError("job_store_corrupt")
    job = replace(job, progress=progress)
    observed = _read_result(job, payload) if payload is not None else None
    return replace(
        job,
        run=observed if progress.state in TERMINAL else None,
        usage=JobUsage.from_run(progress, observed),
    )


def _key_digest(operator: str, key: str) -> str:
    if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9._-]{1,128}", key):
        raise JobError("job_idempotency_key_invalid")
    return sha256(
        encode(["apizr.experiment-idempotency/v1", operator, key], 2048)
    ).hexdigest()


def plan_job(
    store: Path,
    submitted: bytes,
    *,
    authority: ExperimentAuthorityV1,
    plan: Plan,
    approval: ExperimentApprovalV1,
    idempotency_key: str | None = None,
) -> PlannedJob:
    """Plan a workload from an untrusted request and separately supplied operator inputs.

    The store is a private directory selected by the operator.
    Validation and approval must both succeed before the store is opened.
    A key binds one operator's replay token to the exact approved request in this store.
    """
    authority = ExperimentAuthorityV1.model_validate(authority)
    job = _review(submitted, authority, plan, approval)
    key = (
        _key_digest(authority.operator, idempotency_key)
        if idempotency_key is not None
        else None
    )
    with _ledger(store, write=True) as db:
        if key is not None:
            assigned = db.execute(
                "SELECT job_id FROM job_keys WHERE digest = ?", (key,)
            ).fetchone()
            if assigned is not None and assigned[0] != job.job_id:
                raise JobError("job_idempotency_conflict")
        inserted = db.execute(
            "INSERT INTO job_plans (job_id, submitted_sha256, submission, authority, plan, approval) "
            "VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT(job_id) DO NOTHING",
            (
                job.job_id,
                job.decision.submitted_sha256,
                submitted,
                authority_bytes(authority),
                plan_bytes(job.plan),
                encode(job.approval.model_dump(mode="json"), MAX_REQUEST_BYTES),
            ),
        ).rowcount
        if inserted == 1:
            db.execute(
                "INSERT INTO job_progress (job_id, progress) VALUES (?, ?)",
                (job.job_id, _progress_bytes(JobProgress())),
            )
        if key is not None:
            db.execute(
                "INSERT INTO job_keys VALUES (?, ?) ON CONFLICT(digest) DO NOTHING",
                (key, job.job_id),
            )
        return _load(db, job.job_id)


def get_job(store: Path, job_id: str) -> PlannedJob:
    """Reopen a job and verify its retained approval and any final Run."""
    _check_id(job_id)
    with _ledger(store, write=False) as db:
        return _load(db, job_id)


def _check_id(job_id: str) -> None:
    if not re.fullmatch(r"[a-f0-9]{64}", job_id):
        raise JobError("job_id_invalid")


@contextmanager
def _execution_lease(store: Path, job_id: str) -> Iterator[bool]:
    """Hold ownership across process supervision, publication and reconciliation."""
    if os.name != "posix":
        raise JobError("job_store_requires_posix")
    import fcntl

    _check_id(job_id)
    try:
        with directory_fd(store) as root:
            owner = os.fstat(root)
            if owner.st_uid != os.getuid() or owner.st_mode & 0o077:
                raise JobError("job_store_directory_unsafe")
            descriptor = os.open(
                f"{job_id}.lock",
                os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK,
                0o600,
                dir_fd=root,
            )
            try:
                info = os.fstat(descriptor)
                if (
                    not stat.S_ISREG(info.st_mode)
                    or info.st_uid != os.getuid()
                    or info.st_mode & 0o077
                    or info.st_nlink != 1
                ):
                    raise JobError("job_store_file_unsafe")
                try:
                    fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    yield False
                else:
                    yield True
            finally:
                os.close(descriptor)
    except FileNotFoundError:
        raise JobError("job_store_not_found") from None
    except OSError:
        raise JobError("job_store_unavailable") from None
