"""Content-addressed candidate, policy, review and decision contracts."""

import json
from hashlib import sha256
from typing import Annotated, Literal, Self, TypeVar

from pydantic import Field, field_validator, model_validator

from apizr.contracts.distribution import Digest
from apizr.contracts.json import encode
from apizr.contracts.json_budget import preflight_json
from apizr.evaluation.model import (
    MAX_METRICS,
    DatasetSplit,
    EvaluationReport,
    RankingMetric,
    ScoringRole,
)
from apizr.experiments.model import ExperimentValue, Name, Size, ordered_evidence
from apizr.extension_runtime.protocol import unique_object
from apizr.external_models import ExternalModelVersionReference

MAX_DOCUMENT_BYTES = 256 * 1024
Resource = Literal["latency_p95_ms", "peak_memory_bytes", "cpu_seconds", "gpu_count"]
ResourceValue = Annotated[float, Field(ge=0, le=2**53)]
T = TypeVar("T", bound=ExperimentValue)


class PromotionRefused(ValueError):
    """A stable refusal without raw evidence, paths or model contents."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class ModelCandidate(ExperimentValue):
    schema_version: Literal["apizr.model-candidate/v1"] = "apizr.model-candidate/v1"
    run_digest: Digest
    output: Name
    sha256: Digest
    external: ExternalModelVersionReference | None = None

    @model_validator(mode="after")
    def bound_external_file(self) -> Self:
        if self.external is not None and (
            self.external.artifact is None
            or self.external.artifact.observed_sha256 != self.sha256
        ):
            raise ValueError("promotion_external_artifact_mismatch")
        return self


class PromotionProposal(ExperimentValue):
    schema_version: Literal["apizr.promotion-proposal/v1"] = (
        "apizr.promotion-proposal/v1"
    )
    target: Name
    proposer: Name
    candidate: ModelCandidate
    evaluation_spec_digest: Digest
    supersedes: Digest | None = None


class EvaluationInput(ExperimentValue):
    name: Name
    sha256: Digest


class ResourceLimit(ExperimentValue):
    name: Resource
    maximum: ResourceValue


class ResourceMeasurement(ExperimentValue):
    name: Resource
    value: ResourceValue


class PromotionPolicy(ExperimentValue):
    schema_version: Literal["apizr.promotion-policy/v1"] = "apizr.promotion-policy/v1"
    target: Name
    operator: Name
    training_plan_digest: Digest
    evaluation_source_sha256: Digest
    splits_digest: Digest
    partition: ScoringRole = "final_test"
    model_input: Name = "model"
    evaluation_inputs: Annotated[
        tuple[EvaluationInput, ...], Field(max_length=255)
    ] = ()
    holdout_inputs: Annotated[tuple[Digest, ...], Field(max_length=256)] = ()
    metrics: Annotated[
        tuple[RankingMetric, ...], Field(min_length=1, max_length=MAX_METRICS)
    ]
    resources: Annotated[tuple[ResourceLimit, ...], Field(max_length=4)] = ()
    require_approval: bool = True

    @field_validator("evaluation_inputs")
    @classmethod
    def named_inputs(
        cls, items: tuple[EvaluationInput, ...]
    ) -> tuple[EvaluationInput, ...]:
        return ordered_evidence(items, lambda item: item.name)

    @field_validator("holdout_inputs")
    @classmethod
    def unique_holdouts(cls, items: tuple[str, ...]) -> tuple[str, ...]:
        return ordered_evidence(items, lambda item: item)

    @field_validator("metrics")
    @classmethod
    def thresholds(cls, items: tuple[RankingMetric, ...]) -> tuple[RankingMetric, ...]:
        if any(item.minimum is None for item in items):
            raise ValueError("promotion_threshold_required")
        return ordered_evidence(items, lambda item: (item.name, f"{item.k:03d}"))

    @field_validator("resources")
    @classmethod
    def named_limits(
        cls, items: tuple[ResourceLimit, ...]
    ) -> tuple[ResourceLimit, ...]:
        return ordered_evidence(items, lambda item: item.name)

    @model_validator(mode="after")
    def unique_model_input(self) -> Self:
        if any(item.name == self.model_input for item in self.evaluation_inputs):
            raise ValueError("promotion_model_input_conflict")
        return self


class PromotionReview(ExperimentValue):
    schema_version: Literal["apizr.promotion-review/v1"] = "apizr.promotion-review/v1"
    proposal: PromotionProposal
    policy: PromotionPolicy
    model_size: Size
    evaluation: EvaluationReport
    resources: Annotated[tuple[ResourceMeasurement, ...], Field(max_length=4)] = ()
    meets_policy: bool

    @model_validator(mode="after")
    def bound_results(self) -> Self:
        if (
            self.proposal.target != self.policy.target
            or self.evaluation.spec_digest != self.proposal.evaluation_spec_digest
            or self.evaluation.run_digest == self.proposal.candidate.run_digest
            or self.evaluation.partition != self.policy.partition
        ):
            raise ValueError("promotion_review_binding_mismatch")
        external = self.proposal.candidate.external
        if external is not None and (
            external.artifact is None
            or external.artifact.observed_size != self.model_size
        ):
            raise ValueError("promotion_external_artifact_mismatch")
        if self.meets_policy != thresholds_met(
            self.policy, self.evaluation, self.resources
        ):
            raise ValueError("promotion_review_result_mismatch")
        return self


class PromotionApproval(ExperimentValue):
    schema_version: Literal["apizr.promotion-approval/v1"] = (
        "apizr.promotion-approval/v1"
    )
    approver: Name
    review_digest: Digest
    decision: Literal["granted", "denied"]


class PromotionDecision(ExperimentValue):
    schema_version: Literal["apizr.promotion-decision/v1"] = (
        "apizr.promotion-decision/v1"
    )
    review: PromotionReview
    approval: PromotionApproval | None = None
    outcome: Literal["selected", "rejected"]

    @model_validator(mode="after")
    def bound_decision(self) -> Self:
        if self.outcome != decision_outcome(self.review, self.approval):
            raise ValueError("promotion_decision_outcome_mismatch")
        return self


def thresholds_met(
    policy: PromotionPolicy,
    evaluation: EvaluationReport,
    resources: tuple[ResourceMeasurement, ...],
) -> bool:
    if evaluation.diagnostics:
        raise PromotionRefused("promotion_evaluation_unknown")
    measured = {(item.name, item.k): item for item in evaluation.metrics}
    passed = all(item.criterion_met is not False for item in evaluation.metrics)
    for metric in policy.metrics:
        result = measured.get((metric.name, metric.k))
        if result is None or result.value is None or metric.minimum is None:
            raise PromotionRefused("promotion_metric_evidence_missing")
        passed &= result.value >= metric.minimum
    if tuple(item.name for item in resources) != tuple(
        item.name for item in policy.resources
    ):
        raise PromotionRefused("promotion_resource_evidence_missing")
    for limit, resource in zip(policy.resources, resources, strict=True):
        passed &= resource.value <= limit.maximum
    return passed


def decision_outcome(
    review: PromotionReview, approval: PromotionApproval | None
) -> Literal["selected", "rejected"]:
    if approval is not None:
        if (
            approval.approver != review.policy.operator
            or approval.approver == review.proposal.proposer
            or approval.review_digest != promotion_digest(review)
        ):
            raise PromotionRefused("promotion_approval_invalid")
    if not review.meets_policy or (
        approval is not None and approval.decision == "denied"
    ):
        return "rejected"
    if approval is None and review.policy.require_approval:
        raise PromotionRefused("promotion_approval_required")
    return "selected"


def promotion_bytes(document: ExperimentValue) -> bytes:
    value = type(document).model_validate(document)
    return encode(value.model_dump(mode="json"), MAX_DOCUMENT_BYTES)


def promotion_digest(document: ExperimentValue) -> str:
    return sha256(promotion_bytes(document)).hexdigest()


def splits_digest(splits: tuple[DatasetSplit, ...]) -> str:
    """Commit to all three split memberships and their pinned label bytes."""
    data = [
        "apizr.promotion-splits/v1",
        [
            item.model_dump(mode="json")
            for item in sorted(splits, key=lambda item: item.role)
        ],
    ]
    return sha256(encode(data, MAX_DOCUMENT_BYTES)).hexdigest()


def read_promotion_document(data: bytes, model: type[T]) -> T:
    try:
        raw = preflight_json(
            data, max_bytes=MAX_DOCUMENT_BYTES, max_nodes=14000, max_depth=16
        )
        decoded = json.loads(raw, object_pairs_hook=unique_object)
        if not isinstance(decoded, dict) or "schema_version" not in decoded:
            raise ValueError
        return model.model_validate_json(raw)
    except (ValueError, RecursionError):
        raise PromotionRefused("promotion_document_invalid") from None
