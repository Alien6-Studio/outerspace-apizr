"""Operator-selected experiment authority for a single MCP project."""

import json
import os
from pathlib import Path
from typing import Literal, Self

from pydantic import Field, field_validator, model_validator

from apizr.contracts.distribution import Digest
from apizr.contracts.publication import Docker, Model
from apizr.evaluation import EvaluationSpec
from apizr.experiment_jobs import JobError, PlannedJob, get_job
from apizr.experiment_requests import ExperimentAuthorityV1, authority_digest
from apizr.experiments.capture_model import Plan
from apizr.experiments.serialization import plan_digest
from apizr.extension_runtime.protocol import unique_object
from apizr.workspace.analysis_session import MAX_SESSION_BYTES
from apizr.workspace.files import directory_fd, read_regular


class JobSelection(Model):
    store: str
    job_id: Digest
    execute: bool = False
    cancel: bool = False

    _store_path = field_validator("store")(Docker.absolute.__func__)


class ExperimentSelection(Model):
    """Private startup configuration. Tool arguments cannot change its authority."""

    schema_version: Literal["apizr.mcp-experiment-selection/v1"]
    project_root: str
    plan: Plan
    authority: ExperimentAuthorityV1
    job: JobSelection | None = None
    evaluation: EvaluationSpec | None = None

    _project_path = field_validator("project_root")(Docker.absolute.__func__)

    @model_validator(mode="after")
    def validation_evaluation_only(self) -> Self:
        if self.evaluation is not None and (
            self.job is None or self.evaluation.partition != "validation"
        ):
            raise ValueError("experiment_evaluation_scope_invalid")
        return self


class ExperimentSession(Model):
    selection: ExperimentSelection
    store_identity: tuple[int, int] | None = Field(default=None)

    @model_validator(mode="after")
    def bound_store(self) -> Self:
        if (self.selection.job is None) != (self.store_identity is None):
            raise ValueError("experiment_store_identity_invalid")
        return self

    def reviewed_job(self) -> PlannedJob:
        selected = self.selection.job
        if selected is None:
            raise JobError("job_not_selected")
        store = Path(selected.store)
        if _store_identity(store) != self.store_identity:
            raise JobError("job_store_changed")
        job = get_job(store, selected.job_id)
        if job.request.plan_digest != plan_digest(
            self.selection.plan
        ) or job.decision.authority_digest != authority_digest(
            self.selection.authority
        ):
            raise JobError("job_selection_mismatch")
        return job


def _store_identity(path: Path) -> tuple[int, int]:
    with directory_fd(path) as descriptor:
        info = os.fstat(descriptor)
    return info.st_dev, info.st_ino


def load_experiment_session(path: Path, project_root: str) -> ExperimentSession:
    if not path.is_absolute():
        raise ValueError("absolute_experiment_selection_required")
    raw = read_regular(path, MAX_SESSION_BYTES)
    json.loads(raw, object_pairs_hook=unique_object)
    selection = ExperimentSelection.model_validate_json(raw)
    if selection.project_root != project_root:
        raise ValueError("experiment_project_mismatch")
    selected = selection.job
    session = ExperimentSession(
        selection=selection,
        store_identity=_store_identity(Path(selected.store)) if selected else None,
    )
    if selected is not None:
        session.reviewed_job()
    return session
