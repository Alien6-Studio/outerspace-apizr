"""Durable job transitions and their link to observed experiment evidence."""

from typing import Literal, Self

from pydantic import AwareDatetime, model_validator

from apizr.contracts.distribution import Digest
from apizr.experiments.capture_model import Run
from apizr.experiments.model import ExperimentValue

JobState = Literal[
    "planned", "admitted", "running", "succeeded", "failed", "cancelled", "unknown"
]
TERMINAL = frozenset({"succeeded", "failed", "cancelled"})


def result_state(run: Run) -> Literal["succeeded", "failed", "cancelled"]:
    return "succeeded" if run.status == "success" else run.status


class JobProgress(ExperimentValue):
    state: JobState = "planned"
    worker_binding: Digest | None = None
    admitted_at: AwareDatetime | None = None
    started_at: AwareDatetime | None = None
    updated_at: AwareDatetime | None = None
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
            or (self.cancellation_requested and not attempted)
            or (self.diagnostic is not None) != (self.state == "unknown")
            or (self.state in TERMINAL and self.run_digest is None)
            or (
                self.run_digest is not None and self.state not in TERMINAL | {"running"}
            )
        ):
            raise ValueError("job_progress_invalid")
        return self
