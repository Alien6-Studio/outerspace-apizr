"""Operator-selected workers and qualification for the trusted local runner."""

import os
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import ClassVar, Protocol

from apizr.contracts.json import encode
from apizr.experiment_jobs.store import JobError, PlannedJob
from apizr.experiments.capture_model import Run
from apizr.experiments.inputs import FingerprintPolicy, InputDeclaration
from apizr.experiments.inspection import inspect_experiment
from apizr.experiments.model import EvidenceOrigin, ExperimentPlan
from apizr.experiments.planning import RunOptions, derive_plan
from apizr.experiments.runner import execute_plan
from apizr.experiments.serialization import MAX_ARTIFACT_BYTES, plan_digest
from apizr.scientific_providers.contracts.selection import (
    ProviderReport,
    ProviderSelection,
)
from apizr.workspace.files import absolute_path, directory_fd, read_regular


@dataclass(frozen=True)
class PreparedWorkload:
    """Worker binding, enforceable wall limit and execution under a monotonic deadline."""

    binding: str
    execute: Callable[[Callable[[], bool], float], Run]
    timeout_ms: int | None = None


class WorkerBackend(Protocol):
    """Trusted backend selected by the operator. Qualification must be effect-free."""

    executor: ClassVar[str]

    def prepare(self, job: PlannedJob) -> PreparedWorkload: ...


@dataclass(frozen=True)
class LocalExperimentWorker:
    """Run an exact reviewed Plan in a supervised host process within its deadline."""

    executor: ClassVar[str] = "local-process"
    root: Path

    def prepare(self, job: PlannedJob) -> PreparedWorkload:
        plan = job.plan
        if (
            not isinstance(plan, ExperimentPlan)
            or plan.execution.kind != "trusted-local-process"
        ):
            raise JobError("job_worker_plan_unsupported")
        limits = job.request.limits
        if limits.network != "egress" or not job.authority.allow_network:
            raise JobError("job_worker_network_unsupported")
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
        if job.request.parameters or job.request.models:
            raise JobError("job_worker_bindings_unsupported")
        inputs = set()
        declarations = []
        for item in plan.inputs:
            if item.reference is None or item.digest is None:
                raise JobError("job_worker_input_unverified")
            inputs.add((item.reference, item.digest))
            if item.origin == EvidenceOrigin.DECLARED:
                declarations.append(
                    InputDeclaration(name=item.name, reference=item.reference)
                )
        if inputs != {(item.reference, item.digest) for item in job.request.data}:
            raise JobError("job_worker_input_mismatch")
        controls = {
            item.name: item.model_dump(mode="json")["value"]
            for item in plan.execution.controls
        }
        if controls.get("environment") != "clean":
            raise JobError("job_worker_environment_unsupported")
        try:
            options = RunOptions.model_validate_json(
                encode(
                    {
                        "timeout_ms": controls["timeout_ms"],
                        "environment_names": controls["environment_names"],
                        "metrics": controls["required_metrics"],
                        "outputs": controls["required_outputs"],
                        "max_output_bytes": controls["max_output_bytes"],
                    },
                    MAX_ARTIFACT_BYTES,
                )
            )
            policy = FingerprintPolicy.model_validate(
                {"max_file_bytes": controls["max_input_bytes"]}
            )
            providers = None
            if "scientific_providers" in controls:
                report = ProviderReport.model_validate_json(
                    encode(controls["scientific_providers"], MAX_ARTIFACT_BYTES)
                )
                choices = tuple(provider.choice for provider in report.providers)
                if any(choice.identity.name != "apizr.builtin" for choice in choices):
                    raise JobError("job_worker_providers_unsupported")
                providers = ProviderSelection(providers=choices)
        except JobError:
            raise
        except (KeyError, ValueError):
            raise JobError("job_worker_controls_invalid") from None
        if options.timeout_ms > 1000 * limits.timeout_seconds:
            raise JobError("job_worker_timeout_exceeds_request")

        root = absolute_path(self.root)
        source = root / plan.subject.reference
        try:
            with directory_fd(root) as directory:
                info = os.fstat(directory)
            if (
                sha256(read_regular(source, 16 * 1024**2)).hexdigest()
                != plan.subject.digest
            ):
                raise JobError("job_worker_plan_changed")
            inspection = inspect_experiment(
                source,
                root=root,
                module_name=plan.subject.module,
                declarations=tuple(declarations),
                fingerprint_policy=policy,
                providers=providers,
            )
            if (
                plan_digest(derive_plan(inspection, execution=options))
                != job.request.plan_digest
            ):
                raise JobError("job_worker_plan_changed")
        except JobError:
            raise
        except (OSError, ValueError, SyntaxError, RecursionError):
            raise JobError("job_worker_preflight_failed") from None
        binding = sha256(
            encode(
                [
                    "apizr.local-experiment-worker/v1",
                    os.fsencode(root).hex(),
                    info.st_dev,
                    info.st_ino,
                    job.request.plan_digest,
                ],
                MAX_ARTIFACT_BYTES,
            )
        ).hexdigest()

        def execute(cancel: Callable[[], bool], deadline: float | None = None) -> Run:
            return execute_plan(
                inspection,
                plan,
                root=root,
                options=options,
                cancel=cancel,
                deadline=deadline,
            )

        return PreparedWorkload(binding, execute, timeout_ms=options.timeout_ms)
