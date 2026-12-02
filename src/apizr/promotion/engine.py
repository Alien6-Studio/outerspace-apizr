"""Verify model lineage, recompute quality and apply the operator's criteria."""

from hashlib import sha256
from typing import Final

from apizr.evaluation import EvaluationSpec, evaluate_rankings, evaluation_bytes
from apizr.experiments.model import EvidenceOrigin, OutputArtifact
from apizr.experiments.store import Record, record_source, validate_record

from .model import (
    PROMOTION_POLICY,
    ModelCandidate,
    PretrainedModelCandidate,
    PromotionApproval,
    PromotionDecision,
    PromotionPolicy,
    PromotionProposal,
    PromotionRefused,
    PromotionReview,
    Resource,
    ResourceMeasurement,
    SelectionPolicy,
    check_candidate_policy,
    decision_outcome,
    splits_digest,
    thresholds_met,
)

_UNITS: Final[dict[Resource, str]] = {
    "latency_p95_ms": "ms",
    "peak_memory_bytes": "bytes",
    "cpu_seconds": "s",
    "gpu_count": "count",
}


def model_output(candidate: ModelCandidate, record: Record) -> OutputArtifact:
    if candidate.run_digest != record.run_digest or record.run.status != "success":
        raise PromotionRefused("promotion_training_run_mismatch")
    for output in record.run.outputs:
        if output.name == candidate.output:
            if output.digest != candidate.sha256 or output.size is None:
                raise PromotionRefused("promotion_model_artifact_mismatch")
            return output
    raise PromotionRefused("promotion_model_artifact_missing")


def pretrained_model_reference(
    candidate: PretrainedModelCandidate, evaluation: Record, name: str
) -> str:
    artifact = candidate.external.artifact
    for item in evaluation.run.observed_inputs:
        if item.name == name and (
            item.origin == EvidenceOrigin.RUNTIME
            and item.content_origin in (None, EvidenceOrigin.RUNTIME)
            and item.digest == artifact.observed_sha256
            and item.size == artifact.observed_size
            and item.reference is not None
        ):
            return item.reference
    raise PromotionRefused("promotion_pretrained_input_mismatch")


def _verified_inputs(
    record: Record, spec: EvaluationSpec, *, additional_holdouts: tuple[str, ...] = ()
) -> dict[str, str]:
    heldout = [split for split in spec.splits if split.role != "training"]
    digests = {split.digest for split in heldout} | set(additional_holdouts)
    references = {split.reference for split in heldout if split.reference is not None}
    observed = record.run.observed_inputs
    if any(
        item.digest in digests or item.reference in references
        for item in (*record.plan.inputs, *observed)
    ):
        raise PromotionRefused("promotion_holdout_leakage")
    planned = {item.name: item for item in record.plan.inputs}
    if set(planned) != {item.name for item in observed}:
        raise PromotionRefused("promotion_input_evidence_missing")
    verified = {}
    for item in observed:
        declared = planned[item.name]
        if (
            item.origin != EvidenceOrigin.RUNTIME
            or item.content_origin not in (None, EvidenceOrigin.RUNTIME)
            or item.digest is None
            or item.reference is None
            or declared.digest != item.digest
            or declared.reference != item.reference
        ):
            raise PromotionRefused("promotion_input_evidence_missing")
        verified[item.name] = item.digest
    return verified


def _resources(
    policy: SelectionPolicy, evaluation: Record
) -> tuple[ResourceMeasurement, ...]:
    measurements = {metric.name: metric for metric in evaluation.run.metrics}
    result = []
    for limit in policy.resources:
        measured = measurements.get(limit.name)
        if measured is None:
            raise PromotionRefused("promotion_resource_evidence_missing")
        value = measured.value
        if (
            measured.unit not in (None, _UNITS[limit.name])
            or isinstance(value, bool)
            or not isinstance(value, (int, float))
            or not 0 <= value <= 2**53
            or (
                limit.name in ("gpu_count", "peak_memory_bytes") and value != int(value)
            )
        ):
            raise PromotionRefused("promotion_resource_evidence_invalid")
        result.append(ResourceMeasurement(name=limit.name, value=value))
    return tuple(result)


def check_proposal(
    proposal: PromotionProposal, policy: SelectionPolicy, spec: EvaluationSpec
) -> None:
    """Bind the selected spec and holdout design before resolving any data files."""
    check_candidate_policy(proposal, policy)
    if (
        proposal.target != policy.target
        or proposal.evaluation_spec_digest != sha256(evaluation_bytes(spec)).hexdigest()
        or spec.partition != policy.partition
        or splits_digest(spec.splits) != policy.splits_digest
    ):
        raise PromotionRefused("promotion_policy_binding_mismatch")


def review_promotion(
    proposal: PromotionProposal,
    policy: SelectionPolicy,
    spec: EvaluationSpec,
    training: Record | None,
    evaluation: Record,
    *,
    observed_model: tuple[str, int],
    judgments: bytes,
    predictions: bytes,
) -> PromotionReview:
    """Recompute a review from canonical Runs, retained bytes and a trusted file observation."""
    proposal = PromotionProposal.model_validate(proposal)
    policy = PROMOTION_POLICY.validate_python(policy)
    spec = EvaluationSpec.model_validate(spec)
    check_proposal(proposal, policy, spec)
    evaluation = validate_record(evaluation)
    source = record_source(evaluation)
    if source is None or source.digest != policy.evaluation_source_sha256:
        raise PromotionRefused("promotion_policy_binding_mismatch")
    candidate = proposal.candidate
    if isinstance(candidate, PretrainedModelCandidate):
        if training is not None:
            raise PromotionRefused("promotion_pretrained_policy_mismatch")
        pretrained_model_reference(candidate, evaluation, policy.model_input)
        if observed_model != (
            candidate.sha256,
            candidate.external.artifact.observed_size,
        ):
            raise PromotionRefused("promotion_model_artifact_mismatch")
    else:
        if training is None or not isinstance(policy, PromotionPolicy):
            raise PromotionRefused("promotion_training_evidence_mismatch")
        _verify_training(
            candidate,
            policy,
            spec,
            validate_record(training),
            evaluation,
            observed_model,
        )
    evaluation_inputs = _verified_inputs(evaluation, spec)
    expected = {item.name: item.sha256 for item in policy.evaluation_inputs}
    expected[policy.model_input] = candidate.sha256
    if evaluation_inputs != expected:
        raise PromotionRefused("promotion_evaluation_inputs_mismatch")

    report = evaluate_rankings(
        spec, evaluation, judgments=judgments, predictions=predictions
    )
    resources = _resources(policy, evaluation)
    return PromotionReview(
        proposal=proposal,
        policy=policy,
        model_size=observed_model[1],
        evaluation=report,
        resources=resources,
        meets_policy=thresholds_met(policy, report, resources),
    )


def _verify_training(
    candidate: ModelCandidate,
    policy: PromotionPolicy,
    spec: EvaluationSpec,
    training: Record,
    evaluation: Record,
    observed_model: tuple[str, int],
) -> None:
    if training.run_digest == evaluation.run_digest:
        raise PromotionRefused("promotion_policy_binding_mismatch")
    artifact = model_output(candidate, training)
    if observed_model != (artifact.digest, artifact.size):
        raise PromotionRefused("promotion_model_artifact_mismatch")
    external = candidate.external
    if external is not None and (
        external.artifact is None
        or external.artifact.observed_size != observed_model[1]
    ):
        raise PromotionRefused("promotion_external_artifact_mismatch")
    inputs = _verified_inputs(training, spec, additional_holdouts=policy.holdout_inputs)
    training_split = next(split for split in spec.splits if split.role == "training")
    if (
        training.plan_digest != policy.training_plan_digest
        or training_split.digest not in inputs.values()
    ):
        raise PromotionRefused("promotion_training_evidence_mismatch")


def decide_promotion(
    review: PromotionReview, approval: PromotionApproval | None = None
) -> PromotionDecision:
    """Apply a separately trusted operator approval to the exact reviewed evidence."""
    review = PromotionReview.model_validate(review)
    if approval is not None:
        approval = PromotionApproval.model_validate(approval)
    return PromotionDecision(
        review=review, approval=approval, outcome=decision_outcome(review, approval)
    )
