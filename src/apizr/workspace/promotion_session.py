"""Promotion over one operator-authorized project and its immutable Run history."""

from pathlib import Path

from apizr.contracts.analysis import LocalTarget
from apizr.evaluation import EvaluationSpec
from apizr.experiments._files import FileFailure, fingerprint_file
from apizr.experiments.history import select_runs
from apizr.promotion import (
    PromotionApproval,
    PromotionDecision,
    PromotionPolicy,
    PromotionProposal,
    PromotionRefused,
    PromotionReview,
    review_promotion,
)
from apizr.promotion.engine import check_proposal, model_output
from apizr.promotion.store import _record_promotion
from apizr.workspace.analysis_session import Scope, check_scope
from apizr.workspace.editor_session import DEFAULT_STORE_REFERENCE
from apizr.workspace.evaluation_session import (
    check_label_selection,
    read_evaluation_inputs,
)
from apizr.workspace.files import absolute_path
from apizr.workspace.operator_policy import AuthorizationDenied, decide_history

MAX_MODEL_BYTES = 1024**4


def review_history(
    scope: Scope,
    proposal: PromotionProposal,
    policy: PromotionPolicy,
    spec: EvaluationSpec,
    *,
    store: str = DEFAULT_STORE_REFERENCE,
    sealed_labels: Path | None = None,
) -> PromotionReview:
    """Dry-run admission from retained Runs and fresh observations of their files."""
    proposal = PromotionProposal.model_validate(proposal)
    policy = PromotionPolicy.model_validate(policy)
    spec = EvaluationSpec.model_validate(spec)
    access = decide_history(scope.operator_policy, LocalTarget(root=scope.root), store)
    if not access.allowed:
        raise AuthorizationDenied(access.code)
    check_scope(scope)
    check_proposal(proposal, policy, spec)
    check_label_selection(spec, sealed_labels)
    root = absolute_path(Path(scope.root))
    if sealed_labels is not None and absolute_path(sealed_labels).is_relative_to(root):
        raise PromotionRefused("promotion_final_labels_in_project")
    training, evaluation = select_runs(
        root / store, (proposal.candidate.run_digest, spec.candidate.run_digest)
    )
    artifact = model_output(proposal.candidate, training)
    if artifact.reference is None:
        raise PromotionRefused("promotion_model_artifact_unavailable")
    try:
        observed_model = fingerprint_file(root, artifact.reference, MAX_MODEL_BYTES)
    except (OSError, FileFailure):
        raise PromotionRefused("promotion_model_artifact_unavailable") from None
    judgments, predictions = read_evaluation_inputs(
        root, spec, evaluation, sealed_labels
    )
    review = review_promotion(
        proposal,
        policy,
        spec,
        training,
        evaluation,
        observed_model=observed_model,
        judgments=judgments,
        predictions=predictions,
    )
    check_scope(scope)
    return review


def record_history_promotion(
    scope: Scope,
    proposal: PromotionProposal,
    policy: PromotionPolicy,
    spec: EvaluationSpec,
    *,
    decisions: Path,
    approval: PromotionApproval | None = None,
    store: str = DEFAULT_STORE_REFERENCE,
    sealed_labels: Path | None = None,
) -> PromotionDecision:
    """Recheck the source evidence before appending a decision."""
    review = review_history(
        scope, proposal, policy, spec, store=store, sealed_labels=sealed_labels
    )
    return _record_promotion(decisions, review, approval)
