"""Operator CLI for approved experiment jobs and observed outcomes."""

import argparse
import json
import sys
from pathlib import Path


def add_arguments(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="job_command", required=True)
    plan = commands.add_parser("plan", help="Persist an approved workload plan")
    plan.add_argument(
        "--request", type=Path, required=True, help="Submitted experiment request JSON"
    )
    plan.add_argument(
        "--plan",
        type=Path,
        required=True,
        help="Operator-selected Experiment Plan JSON",
    )
    plan.add_argument(
        "--authority", type=Path, required=True, help="Trusted operator authority JSON"
    )
    plan.add_argument(
        "--approval", type=Path, required=True, help="Approval supplied by the operator"
    )
    plan.add_argument(
        "--idempotency-key", help="Replay key scoped to this operator and job store"
    )
    admit = commands.add_parser(
        "admit", help="Qualify a planned job for the local worker"
    )
    run = commands.add_parser(
        "run", help="Run an admitted job once and publish its Experiment Run"
    )
    show = commands.add_parser("show", help="Read and verify a job and its outcome")
    cancel = commands.add_parser("cancel", help="Request cancellation of a running job")
    reconcile = commands.add_parser(
        "reconcile", help="Recover a retained Run or mark an interrupted job unknown"
    )
    for action in (admit, run):
        action.add_argument(
            "--root", type=Path, required=True, help="Trusted project root"
        )
        action.add_argument(
            "--authority",
            type=Path,
            required=True,
            help="Current operator authority JSON",
        )
    for action in (admit, run, show, cancel, reconcile):
        action.add_argument("job_id", metavar="JOB", help="Full job SHA-256")
    for action in (plan, admit, run, show, cancel, reconcile):
        action.add_argument(
            "--store", type=Path, required=True, help="Private operator job directory"
        )


def dispatch(args: argparse.Namespace) -> int:
    from apizr.experiment_jobs import (
        JobError,
        JobRefused,
        LocalExperimentWorker,
        admit_job,
        cancel_job,
        get_job,
        plan_job,
        reconcile_job,
        run_job,
    )
    from apizr.experiment_requests import (
        MAX_REQUEST_BYTES,
        ExperimentApprovalV1,
        ExperimentAuthorityV1,
    )
    from apizr.experiments.serialization import MAX_ARTIFACT_BYTES, read_plan
    from apizr.workspace.files import read_regular

    try:
        if args.job_command == "plan":
            job = plan_job(
                args.store,
                read_regular(args.request, MAX_REQUEST_BYTES),
                plan=read_plan(read_regular(args.plan, MAX_ARTIFACT_BYTES)),
                authority=ExperimentAuthorityV1.model_validate_json(
                    read_regular(args.authority, MAX_REQUEST_BYTES)
                ),
                approval=ExperimentApprovalV1.model_validate_json(
                    read_regular(args.approval, MAX_REQUEST_BYTES)
                ),
                idempotency_key=args.idempotency_key,
            )
        elif args.job_command in ("admit", "run"):
            authority = ExperimentAuthorityV1.model_validate_json(
                read_regular(args.authority, MAX_REQUEST_BYTES)
            )
            operation = admit_job if args.job_command == "admit" else run_job
            job = operation(
                args.store,
                args.job_id,
                authority=authority,
                worker=LocalExperimentWorker(args.root),
            )
        else:
            operation = {
                "show": get_job,
                "cancel": cancel_job,
                "reconcile": reconcile_job,
            }
            job = operation[args.job_command](args.store, args.job_id)
        receipt = job.progress.model_dump(
            mode="json",
            exclude_none=True,
            exclude={"worker_binding", "run_digest"},
        )
        receipt.update(
            job_id=job.job_id,
            decision=job.decision.model_dump(mode="json"),
            approved_timeout_ms=1000 * job.request.limits.timeout_seconds,
            usage=job.usage.model_dump(mode="json", exclude_none=True),
        )
        if job.run is not None:
            receipt["run_digest"] = job.progress.run_digest
            receipt["run_diagnostics"] = [item.code for item in job.run.diagnostics]
        print(json.dumps(receipt, sort_keys=True))
    except JobRefused as refusal:
        print(refusal.decision.model_dump_json(), file=sys.stderr)
        return 2
    except JobError as error:
        print(f"apizr experiment job {args.job_command}: {error}", file=sys.stderr)
        return 2
    except (OSError, ValueError, RecursionError):
        print(
            f"apizr experiment job {args.job_command}: job_input_invalid",
            file=sys.stderr,
        )
        return 2
    return int(
        args.job_command == "run" and job.state in ("failed", "cancelled", "unknown")
    )
