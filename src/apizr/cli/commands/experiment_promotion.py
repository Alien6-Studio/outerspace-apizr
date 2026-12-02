"""Preview, record and inspect local model selection decisions."""

import argparse
import json
import sys
from pathlib import Path


def add_arguments(parser: argparse.ArgumentParser) -> None:
    commands = parser.add_subparsers(dest="promotion_command", required=True)
    preview = commands.add_parser("dry-run", help="Review an exact model candidate")
    decide = commands.add_parser("decide", help="Record a local selection decision")
    show = commands.add_parser("show", help="Inspect a retained decision by SHA-256")
    for action in (preview, decide):
        action.add_argument(
            "--project", type=Path, required=True, help="Operator-selected project TOML"
        )
        action.add_argument(
            "--operator-policy",
            type=Path,
            required=True,
            help="Operator policy granting history reads",
        )
        action.add_argument(
            "--policy",
            type=Path,
            required=True,
            help="Operator-selected promotion policy JSON",
        )
        action.add_argument(
            "--proposal", type=Path, required=True, help="Candidate proposal JSON"
        )
        action.add_argument(
            "--spec", type=Path, required=True, help="Exact EvaluationSpec JSON"
        )
        action.add_argument("--store", help="History location relative to the project")
        action.add_argument(
            "--sealed-labels",
            type=Path,
            help="Operator-selected final-test labels outside the project",
        )
    for action in (decide, show):
        action.add_argument(
            "--decisions",
            type=Path,
            required=True,
            help="Private promotion decisions directory",
        )
    decide.add_argument(
        "--approval",
        type=Path,
        help="Operator-selected approval of the reviewed evidence",
    )
    show.add_argument("decision_id", metavar="SHA256")


def dispatch(args: argparse.Namespace) -> int:
    from apizr.evaluation import EvaluationRefused, read_evaluation_spec
    from apizr.evaluation.scoring import MAX_EVALUATION_BYTES
    from apizr.experiments.store import StoreError
    from apizr.promotion import (
        PromotionApproval,
        PromotionPolicy,
        PromotionProposal,
        PromotionRefused,
        promotion_bytes,
        read_promotion_document,
        show_promotion,
    )
    from apizr.promotion.model import MAX_DOCUMENT_BYTES
    from apizr.workspace.analysis_session import load_scope
    from apizr.workspace.editor_session import DEFAULT_STORE_REFERENCE, history_error
    from apizr.workspace.files import read_regular
    from apizr.workspace.operator_policy import (
        AuthorizationDenied,
        load_operator_policy,
    )
    from apizr.workspace.promotion_session import (
        record_history_promotion,
        review_history,
    )

    try:
        if args.promotion_command == "show":
            result = show_promotion(args.decisions, args.decision_id)
        else:
            scope = load_scope(args.project, load_operator_policy(args.operator_policy))
            policy = read_promotion_document(
                read_regular(args.policy, MAX_DOCUMENT_BYTES), PromotionPolicy
            )
            proposal = read_promotion_document(
                read_regular(args.proposal, MAX_DOCUMENT_BYTES), PromotionProposal
            )
            spec = read_evaluation_spec(read_regular(args.spec, MAX_EVALUATION_BYTES))
            store = args.store if args.store is not None else DEFAULT_STORE_REFERENCE
            if args.promotion_command == "decide":
                approval = (
                    read_promotion_document(
                        read_regular(args.approval, MAX_DOCUMENT_BYTES),
                        PromotionApproval,
                    )
                    if args.approval is not None
                    else None
                )
                result = record_history_promotion(
                    scope,
                    proposal,
                    policy,
                    spec,
                    decisions=args.decisions,
                    approval=approval,
                    store=store,
                    sealed_labels=args.sealed_labels,
                )
            else:
                result = review_history(
                    scope,
                    proposal,
                    policy,
                    spec,
                    store=store,
                    sealed_labels=args.sealed_labels,
                )
        sys.stdout.buffer.write(promotion_bytes(result))
    except (AuthorizationDenied, EvaluationRefused, PromotionRefused) as error:
        print(json.dumps({"code": error.code}), file=sys.stderr)
        return 2
    except StoreError as error:
        print(json.dumps({"code": history_error(error)}), file=sys.stderr)
        return 2
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"code": "promotion_input_invalid"}), file=sys.stderr)
        return 2
    return 0
