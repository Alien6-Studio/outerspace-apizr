"""Agent-proposed experiment requests and operator-owned authority; pure values, no I/O."""

from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from apizr.contracts.distribution import Digest
from apizr.experiments.model import (
    ExperimentValue,
    Name,
    Reference,
    Text,
    ordered_evidence,
)
from apizr.experiments.values import FiniteValue

Resource = Literal["timeout", "cpu", "memory", "gpu", "cost"]
Seconds = Annotated[int, Field(ge=1, le=86400)]
Count = Annotated[int, Field(ge=0, le=2**53)]


class ArtifactRef(ExperimentValue):
    """An exact project-relative artifact; a mutable name is never an identity."""

    reference: Reference
    digest: Digest


class ModelRef(ExperimentValue):
    name: Name
    revision: Name
    digest: Digest


class RequestedParameter(ExperimentValue):
    name: Name
    value: FiniteValue


class Limits(ExperimentValue):
    timeout_seconds: Seconds
    network: Literal["none", "egress"] = "none"
    cpu_seconds: Seconds | None = None
    memory_bytes: Count | None = None
    gpu_count: Annotated[int, Field(ge=0, le=1024)] | None = None
    cost_units: Count | None = None


class ExperimentRequestV1(ExperimentValue):
    """A declarative proposal. It carries no policy, credential, root or executable."""

    schema_version: Literal["apizr.experiment-request/v1"] = (
        "apizr.experiment-request/v1"
    )
    proposer: Name
    purpose: Text
    plan_digest: Digest
    code: ArtifactRef
    data: Annotated[tuple[ArtifactRef, ...], Field(max_length=64)] = ()
    models: Annotated[tuple[ModelRef, ...], Field(max_length=16)] = ()
    parameters: Annotated[tuple[RequestedParameter, ...], Field(max_length=128)] = ()
    executor: Name
    limits: Limits

    @field_validator("data")
    @classmethod
    def ordered_data(cls, items: tuple[ArtifactRef, ...]) -> tuple[ArtifactRef, ...]:
        return ordered_evidence(items, lambda item: item.reference)

    @field_validator("models")
    @classmethod
    def ordered_models(cls, items: tuple[ModelRef, ...]) -> tuple[ModelRef, ...]:
        return ordered_evidence(items, lambda item: (item.name, item.revision))

    @field_validator("parameters")
    @classmethod
    def ordered_parameters(
        cls, items: tuple[RequestedParameter, ...]
    ) -> tuple[RequestedParameter, ...]:
        return ordered_evidence(items, lambda item: item.name)


class ParameterRule(ExperimentValue):
    """Exact allowed values, or an inclusive numeric range; never both."""

    name: Name
    choices: Annotated[tuple[FiniteValue, ...], Field(max_length=64)] | None = None
    minimum: float | None = None
    maximum: float | None = None

    @model_validator(mode="after")
    def one_form(self) -> Self:
        bounded = self.minimum is not None or self.maximum is not None
        if (self.choices is not None) == bounded:
            raise ValueError("parameter_rule_form")
        if (
            self.minimum is not None
            and self.maximum is not None
            and self.minimum > self.maximum
        ):
            raise ValueError("parameter_rule_range")
        return self


class ExperimentAuthorityV1(ExperimentValue):
    """What the operator permits. The agent never selects or supplies this."""

    schema_version: Literal["apizr.experiment-authority/v1"] = (
        "apizr.experiment-authority/v1"
    )
    operator: Name
    executors: Annotated[tuple[Name, ...], Field(min_length=1, max_length=16)]
    code: Annotated[tuple[ArtifactRef, ...], Field(max_length=256)] = ()
    data: Annotated[tuple[ArtifactRef, ...], Field(max_length=256)] = ()
    models: Annotated[tuple[ModelRef, ...], Field(max_length=64)] = ()
    parameters: Annotated[tuple[ParameterRule, ...], Field(max_length=256)] = ()
    allow_network: bool = False
    enforceable: Annotated[tuple[Resource, ...], Field(max_length=5)] = ("timeout",)
    max_timeout_seconds: Seconds
    max_cpu_seconds: Seconds | None = None
    max_memory_bytes: Count | None = None
    max_gpu_count: Annotated[int, Field(ge=0, le=1024)] | None = None
    max_cost_units: Count | None = None

    @field_validator("executors", "enforceable")
    @classmethod
    def unique_sorted(cls, items: tuple[str, ...]) -> tuple[str, ...]:
        return ordered_evidence(items, lambda item: item)

    @field_validator("code", "data")
    @classmethod
    def ordered_refs(cls, items: tuple[ArtifactRef, ...]) -> tuple[ArtifactRef, ...]:
        return ordered_evidence(items, lambda item: item.reference)

    @field_validator("models")
    @classmethod
    def ordered_models(cls, items: tuple[ModelRef, ...]) -> tuple[ModelRef, ...]:
        return ordered_evidence(items, lambda item: (item.name, item.revision))

    @field_validator("parameters")
    @classmethod
    def ordered_rules(
        cls, items: tuple[ParameterRule, ...]
    ) -> tuple[ParameterRule, ...]:
        return ordered_evidence(items, lambda item: item.name)


Refusal = Literal[
    "request_too_large",
    "request_malformed",
    "request_unknown_field",
    "request_schema_unsupported",
    "plan_mismatch",
    "code_not_authorized",
    "code_not_in_plan",
    "data_not_authorized",
    "model_not_authorized",
    "parameter_not_in_plan",
    "parameter_not_authorized",
    "parameter_value_denied",
    "executor_not_authorized",
    "timeout_exceeds_authority",
    "network_denied",
    "limit_unenforceable",
    "limit_exceeds_authority",
    "approval_binding_mismatch",
    "approval_self_authorized",
    "approver_not_authorized",
    "approval_before_validation",
    "approval_denied",
]


class ExperimentApprovalV1(ExperimentValue):
    """An operator's decision about one validated request under one authority."""

    schema_version: Literal["apizr.experiment-approval/v1"] = (
        "apizr.experiment-approval/v1"
    )
    approver: Name
    request_digest: Digest
    authority_digest: Digest
    decision: Literal["granted", "denied"]


class ExperimentDecisionV1(ExperimentValue):
    """The outcome of one transition. It starts nothing; execution is a later domain."""

    schema_version: Literal["apizr.experiment-decision/v1"] = (
        "apizr.experiment-decision/v1"
    )
    stage: Literal["validated", "refused", "approved", "denied"]
    submitted_sha256: Digest
    request_digest: Digest | None = None
    authority_digest: Digest
    plan_digest: Digest | None = None
    approver: Name | None = None
    refusals: Annotated[tuple[Refusal, ...], Field(max_length=32)] = ()

    @field_validator("refusals")
    @classmethod
    def ordered_refusals(cls, items: tuple[Refusal, ...]) -> tuple[Refusal, ...]:
        return tuple(sorted(set(items)))

    @model_validator(mode="after")
    def consistent(self) -> Self:
        failed = self.stage in ("refused", "denied")
        if failed != bool(self.refusals):
            raise ValueError("decision_refusal_stage")
        if (self.stage in ("approved", "denied")) != (self.approver is not None):
            raise ValueError("decision_approver_stage")
        if self.stage != "refused" and self.request_digest is None:
            raise ValueError("decision_request_digest")
        if self.stage in ("validated", "approved") and self.plan_digest is None:
            raise ValueError("decision_plan_digest")
        return self
