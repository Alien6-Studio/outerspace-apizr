"""Operator CLI for planning approved experiments and reading their receipts."""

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
    show = commands.add_parser("show", help="Read and verify a previously planned job")
    show.add_argument("job_id", metavar="JOB", help="Full job SHA-256")
    for action in (plan, show):
        action.add_argument(
            "--store", type=Path, required=True, help="Private operator job directory"
        )


def dispatch(args: argparse.Namespace) -> int:
    from apizr.experiment_jobs import JobError, JobRefused, get_job, plan_job
    from apizr.experiment_requests import (
        MAX_REQUEST_BYTES,
        ExperimentApprovalV1,
        ExperimentAuthorityV1,
    )
    from apizr.experiments.serialization import MAX_ARTIFACT_BYTES, read_plan
    from apizr.workspace.files import read_regular

    try:
        if args.job_command == "show":
            job = get_job(args.store, args.job_id)
        else:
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
            )
        print(
            json.dumps(
                {
                    "job_id": job.job_id,
                    "state": job.state,
                    "decision": job.decision.model_dump(mode="json"),
                },
                sort_keys=True,
            )
        )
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
    return 0
