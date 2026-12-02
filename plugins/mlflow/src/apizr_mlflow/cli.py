"""Command-line entrypoint for the optional MLflow read profile."""

import argparse
import sys

from pydantic import ValidationError

from apizr.external_models import ArtifactSelection

from .reader import MLflowReader
from .transport import MLflowReadError


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read exact external references from MLflow."
    )
    parser.add_argument("--tracking-uri", required=True, metavar="ORIGIN")
    commands = parser.add_subparsers(dest="kind", required=True)
    experiment = commands.add_parser("experiment", help="Read an experiment by ID.")
    experiment.add_argument("experiment_id")
    run = commands.add_parser("run", help="Read a run by ID.")
    run.add_argument("run_id")
    model = commands.add_parser(
        "model", help="Read a registered model version by name and number."
    )
    model.add_argument("name")
    model.add_argument("version")
    for command in (run, model):
        command.add_argument(
            "--artifact", metavar="PATH", help="Observe a relative artifact file."
        )
        command.add_argument(
            "--sha256",
            metavar="DIGEST",
            help="Require the artifact to match this SHA-256.",
        )
    args = parser.parse_args(argv)
    artifact = None
    if args.kind != "experiment":
        try:
            if args.artifact is not None:
                artifact = ArtifactSelection(
                    path=args.artifact, asserted_sha256=args.sha256
                )
            elif args.sha256 is not None:
                parser.error("--sha256 requires --artifact")
        except ValidationError:
            parser.error("invalid artifact path or SHA-256")
    try:
        reader = MLflowReader(args.tracking_uri)
        if args.kind == "experiment":
            reference = reader.read_experiment(args.experiment_id)
        elif args.kind == "run":
            reference = reader.read_run(args.run_id, artifact=artifact)
        else:
            reference = reader.read_model_version(
                args.name, args.version, artifact=artifact
            )
    except MLflowReadError as error:
        print(error, file=sys.stderr)
        return 2
    print(reference.model_dump_json())
    return 0
