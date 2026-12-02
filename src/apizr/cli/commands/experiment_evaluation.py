"""Read-only CLI entry point for evaluating pinned Experiment Run outputs."""

import argparse
import json
import sys
from pathlib import Path


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--project", type=Path, required=True, help="Operator-selected project TOML"
    )
    parser.add_argument(
        "--operator-policy",
        type=Path,
        required=True,
        help="Operator policy with the exact history grant",
    )
    parser.add_argument(
        "--spec", type=Path, required=True, help="Operator-approved EvaluationSpec JSON"
    )
    parser.add_argument("--store", help="History location relative to the project root")
    parser.add_argument(
        "--sealed-labels",
        type=Path,
        help="Separate operator file for an approved final-test spec",
    )


def dispatch(args: argparse.Namespace) -> int:
    from apizr.evaluation import (
        EvaluationRefused,
        evaluation_bytes,
        read_evaluation_spec,
    )
    from apizr.evaluation.scoring import MAX_EVALUATION_BYTES
    from apizr.experiments.store import StoreError
    from apizr.workspace.analysis_session import load_scope
    from apizr.workspace.editor_session import DEFAULT_STORE_REFERENCE, history_error
    from apizr.workspace.evaluation_session import evaluate_history
    from apizr.workspace.files import read_regular
    from apizr.workspace.operator_policy import (
        AuthorizationDenied,
        load_operator_policy,
    )

    try:
        authority = load_operator_policy(args.operator_policy)
        scope = load_scope(args.project, authority)
        spec = read_evaluation_spec(read_regular(args.spec, MAX_EVALUATION_BYTES))
        report = evaluate_history(
            scope,
            spec,
            store=args.store if args.store is not None else DEFAULT_STORE_REFERENCE,
            sealed_labels=args.sealed_labels,
        )
        sys.stdout.buffer.write(evaluation_bytes(report))
    except (AuthorizationDenied, EvaluationRefused) as error:
        print(json.dumps({"code": error.code}), file=sys.stderr)
        return 2
    except StoreError as error:
        print(json.dumps({"code": history_error(error)}), file=sys.stderr)
        return 2
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"code": "evaluation_input_invalid"}), file=sys.stderr)
        return 2
    return 0
