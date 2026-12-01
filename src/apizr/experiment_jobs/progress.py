"""Durable job transitions and their link to observed experiment evidence."""

from datetime import timedelta
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, Field, model_validator

from apizr.contracts.distribution import Digest
from apizr.experiments.capture_model import Run
from apizr.experiments.model import ExperimentValue

JobState = Literal[
    "planned", "admitted", "running", "succeeded", "failed", "cancelled", "unknown"
]
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})
WallTimeState = Literal["not_started", "pending", "measured", "unknown"]
WallTimeLimit = Annotated[int, Field(ge=1, le=86_400_000)]


def result_state(run: Run) -> Literal["succeeded", "failed", "cancelled"]:
    return "succeeded" if run.status == "success" else run.status


class JobProgress(ExperimentValue):
    state: JobState = "planned"
    worker_binding: Digest | None = None
    admitted_at: AwareDatetime | None = None
    started_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
    timeout_ms: WallTimeLimit | None = None
    deadline_at: AwareDatetime | None = None
    cancellation_requested: bool = False
    run_digest: Digest | None = None
    diagnostic: Literal["worker_outcome_unknown"] | None = None

    @model_validator(mode="after")
    def consistent(self) -> Self:
        admitted = self.state != "planned"
        attempted = self.state not in ("planned", "admitted")
        if (
            (self.worker_binding is not None) != admitted
            or (self.admitted_at is not None) != admitted
            or (self.updated_at is not None) != admitted
            or (self.started_at is not None) != attempted
            or (self.timeout_ms is not None and not admitted)
            or (self.cancellation_requested and not attempted)
            or (self.diagnostic is not None) != (self.state == "unknown")
            or (self.state in TERMINAL and self.run_digest is None)
            or (
                self.run_digest is not None and self.state not in TERMINAL | {"running"}
            )
        ):
            raise ValueError("job_progress_invalid")
        expected = (
            self.started_at + timedelta(milliseconds=self.timeout_ms)
            if self.started_at is not None and self.timeout_ms is not None
            else None
        )
        if self.deadline_at != expected:
            raise ValueError("job_deadline_invalid")
        return self


class JobUsage(ExperimentValue):
    """Accounting from the one retained Run, including during publication recovery."""

    wall_time_state: WallTimeState = "not_started"
    wall_time_seconds: Annotated[float, Field(ge=0, allow_inf_nan=False)] | None = None
    cpu_seconds: Literal["unsupported"] = "unsupported"
    gpu_count: Literal["unsupported"] = "unsupported"
    memory_bytes: Literal["unsupported"] = "unsupported"
    cost_units: Literal["unsupported"] = "unsupported"

    @model_validator(mode="after")
    def consistent(self) -> Self:
        if (self.wall_time_state == "measured") != (self.wall_time_seconds is not None):
            raise ValueError("job_usage_invalid")
        return self

    @classmethod
    def from_run(cls, progress: JobProgress, run: Run | None) -> Self:
        if run is not None:
            measured = run.timing.duration_seconds if run.timing is not None else None
            return cls(
                wall_time_state="measured" if measured is not None else "unknown",
                wall_time_seconds=measured,
            )
        if progress.state == "running":
            return cls(wall_time_state="pending")
        if progress.state == "unknown":
            return cls(wall_time_state="unknown")
        return cls()
