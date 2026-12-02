"""MCP tools for one operator-selected experiment plan and approved job."""

import re
from pathlib import Path
from threading import Event
from typing import Literal

from pydantic import Field

from apizr.contracts.distribution import Digest
from apizr.evaluation import EvaluationRefused, EvaluationReport
from apizr.experiment_jobs import (
    RUN_HISTORY,
    JobError,
    JobState,
    JobUsage,
    LocalExperimentWorker,
    cancel_job,
    run_job,
)
from apizr.experiment_requests import (
    ExperimentDecisionV1,
    ExperimentRequestV1,
    request_bytes,
    validate_request,
)
from apizr.experiments.model import ExperimentValue
from apizr.experiments.store import StoreError
from apizr.workspace.analysis_session import Scope, check_scope
from apizr.workspace.editor_session import history_error
from apizr.workspace.evaluation_session import evaluate_history
from apizr.workspace.mcp_experiments import ExperimentSession


class ValidateArguments(ExperimentValue):
    request: ExperimentRequestV1


class StatusArguments(ExperimentValue):
    pass


class JobArguments(ExperimentValue):
    expected_job_id: Digest = Field(
        description="Full durable job ID returned by apizr_job_status. This identity pins the approved request and authority."
    )


class JobReceipt(ExperimentValue):
    schema_version: Literal["apizr.mcp-job-receipt/v1"] = "apizr.mcp-job-receipt/v1"
    job_id: Digest
    request_digest: Digest
    state: JobState
    approved_timeout_ms: int
    worker_timeout_ms: int | None
    cancellation_requested: bool
    run_digest: Digest | None
    run_diagnostics: tuple[str, ...] = ()
    diagnostic: Literal["worker_outcome_unknown"] | None
    usage: JobUsage


class EvaluationReceipt(ExperimentValue):
    schema_version: Literal["apizr.mcp-job-evaluation/v1"] = (
        "apizr.mcp-job-evaluation/v1"
    )
    job_id: Digest
    evaluation: EvaluationReport


EXPERIMENT_TOOLS = (
    (
        "apizr_job_validate",
        "validate",
        "Submit a declarative proposal for validation against the operator-selected Plan and authority. Artifact references are identities, never file arguments. Returns a decision with fixed refusal codes. Never reads project source, persists a job, grants approval or starts execution.",
        ValidateArguments,
        ExperimentDecisionV1,
    ),
    (
        "apizr_job_status",
        "status",
        "Read the one operator-selected approved job's durable ID, state, time budget, usage and any retained Run identity. Use after transport loss before considering any action. Never starts or reconciles work.",
        StatusArguments,
        JobReceipt,
    ),
    (
        "apizr_job_evaluation",
        "evaluation",
        "Read aggregate validation scores of the selected job's retained successful Run against the operator-selected evaluation spec. Requires history.read for its history. No labels, predictions, project text or final-test access is returned.",
        JobArguments,
        EvaluationReceipt,
    ),
    (
        "apizr_job_execute",
        "execute",
        "Start only the operator-selected, separately admitted job under its approved wall-time budget. Pass the exact job ID. Retrying cannot start another attempt. After interruption inspect status; uncertain jobs require operator reconciliation.",
        JobArguments,
        JobReceipt,
    ),
    (
        "apizr_job_cancel",
        "cancel",
        "Request cancellation of the one selected running job. Pass the exact job ID. Consult status for the final outcome; the cancellation request is not a terminal result.",
        JobArguments,
        JobReceipt,
    ),
)
EXPERIMENT_TITLES = {
    "apizr_job_validate": "Validate Experiment Proposal",
    "apizr_job_status": "Inspect Approved Experiment Job",
    "apizr_job_evaluation": "Inspect Experiment Evaluation",
    "apizr_job_execute": "Execute Approved Experiment Job",
    "apizr_job_cancel": "Request Experiment Cancellation",
}


def available_experiment_tools(session: ExperimentSession | None) -> tuple:
    if session is None:
        return ()
    selection = session.selection
    job = selection.job
    available = {"validate"}
    if job is not None:
        available.add("status")
        if selection.evaluation is not None:
            available.add("evaluation")
        if job.execute:
            available.add("execute")
        if job.cancel:
            available.add("cancel")
    return tuple(tool for tool in EXPERIMENT_TOOLS if tool[1] in available)


def call_experiment(
    session: ExperimentSession,
    scope: Scope,
    operation: str,
    arguments: ExperimentValue,
    cancel: Event,
) -> dict:
    check_scope(scope)
    selection = session.selection
    try:
        if isinstance(arguments, ValidateArguments):
            decision = validate_request(
                request_bytes(arguments.request), selection.authority, selection.plan
            )
            return {"ok": True, "value": decision.model_dump(mode="json")}
        selected = selection.job
        if selected is None or (
            isinstance(arguments, JobArguments)
            and arguments.expected_job_id != selected.job_id
        ):
            raise JobError("job_identity_mismatch")
        store = Path(selected.store)
        job = session.reviewed_job()
        if operation == "execute":
            if not selected.execute:
                raise JobError("job_execution_not_granted")
            job = run_job(
                store,
                job.job_id,
                authority=selection.authority,
                worker=LocalExperimentWorker(Path(scope.root)),
                cancel=cancel.is_set,
            )
        elif operation == "cancel":
            if not selected.cancel:
                raise JobError("job_cancellation_not_granted")
            job = cancel_job(store, job.job_id)
        elif operation == "evaluation":
            spec = selection.evaluation
            if (
                spec is None
                or job.state != "succeeded"
                or spec.candidate.run_digest != job.progress.run_digest
            ):
                raise JobError("job_evaluation_result_mismatch")
            history = store / RUN_HISTORY
            if not history.is_relative_to(scope.root):
                raise JobError("job_evaluation_history_out_of_scope")
            report = evaluate_history(
                scope, spec, store=history.relative_to(scope.root).as_posix()
            )
            return {
                "ok": True,
                "value": EvaluationReceipt(
                    job_id=job.job_id, evaluation=report
                ).model_dump(mode="json"),
            }
        receipt = JobReceipt(
            job_id=job.job_id,
            request_digest=job.approval.request_digest,
            state=job.state,
            approved_timeout_ms=1000 * job.request.limits.timeout_seconds,
            worker_timeout_ms=job.progress.timeout_ms,
            cancellation_requested=job.progress.cancellation_requested,
            run_digest=job.progress.run_digest if job.run is not None else None,
            run_diagnostics=(
                tuple(item.code for item in job.run.diagnostics)
                if job.run is not None
                else ()
            ),
            diagnostic=job.progress.diagnostic,
            usage=job.usage,
        )
        return {"ok": True, "value": receipt.model_dump(mode="json")}
    except EvaluationRefused as error:
        code = error.code
    except StoreError as error:
        code = history_error(error)
    except JobError as error:
        code = (
            str(error)
            if re.fullmatch(r"job_[a-z0-9_]{1,60}", str(error))
            else "job_operation_failed"
        )
    except OSError:
        code = "job_io_failed"
    return {"ok": False, "error": {"code": code, "diagnostics": []}}
