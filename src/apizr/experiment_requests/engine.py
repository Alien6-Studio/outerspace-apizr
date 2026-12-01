"""Pure propose, validate and approve transitions; nothing here executes or reads files."""

from hashlib import sha256
from typing import Final

from pydantic import ValidationError

from apizr.contracts.json import SizeExceeded, encode
from apizr.experiment_requests.model import (
    ExperimentApprovalV1,
    ExperimentAuthorityV1,
    ExperimentDecisionV1,
    ExperimentRequestV1,
    ParameterRule,
    Refusal,
    RequestedParameter,
)
from apizr.experiments.capture_model import ExperimentPlanV2
from apizr.experiments.model import ExperimentPlan
from apizr.experiments.serialization import plan_digest

MAX_REQUEST_BYTES: Final = 256 * 1024
Plan = ExperimentPlan | ExperimentPlanV2


def request_bytes(request: ExperimentRequestV1) -> bytes:
    return encode(
        ExperimentRequestV1.model_validate(request).model_dump(mode="json"),
        MAX_REQUEST_BYTES,
    )


def request_digest(request: ExperimentRequestV1) -> str:
    return sha256(request_bytes(request)).hexdigest()


def authority_bytes(authority: ExperimentAuthorityV1) -> bytes:
    return encode(
        ExperimentAuthorityV1.model_validate(authority).model_dump(mode="json"),
        MAX_REQUEST_BYTES,
    )


def authority_digest(authority: ExperimentAuthorityV1) -> str:
    return sha256(authority_bytes(authority)).hexdigest()


def _parse(data: bytes) -> tuple[ExperimentRequestV1, str] | Refusal:
    if len(data) > MAX_REQUEST_BYTES:
        return "request_too_large"
    try:
        request = ExperimentRequestV1.model_validate_json(data)
        return request, request_digest(request)
    except SizeExceeded:
        return "request_too_large"
    except ValidationError as error:
        kinds = {item["type"] for item in error.errors()}
        if "extra_forbidden" in kinds:
            return "request_unknown_field"
        if any(
            item["loc"] == ("schema_version",) for item in error.errors()
        ) or kinds & {"literal_error"}:
            return "request_schema_unsupported"
        return "request_malformed"


def _allowed(rule: ParameterRule, item: RequestedParameter) -> bool:
    if rule.choices is not None:
        # Compare the same typed JSON representation used for request identities.
        value_bytes = encode(item.model_dump(mode="json")["value"], MAX_REQUEST_BYTES)
        choices = rule.model_dump(mode="json")["choices"]
        return any(
            encode(choice, MAX_REQUEST_BYTES) == value_bytes for choice in choices
        )
    value = item.value
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return (rule.minimum is None or value >= rule.minimum) and (
        rule.maximum is None or value <= rule.maximum
    )


def _refusals(
    request: ExperimentRequestV1, authority: ExperimentAuthorityV1, plan: Plan
) -> set[Refusal]:
    found: set[Refusal] = set()
    if request.plan_digest != plan_digest(plan):
        found.add("plan_mismatch")
    source = (
        plan.subject.identity if isinstance(plan, ExperimentPlanV2) else plan.subject
    )
    if (
        source is None
        or request.code.reference != source.reference
        or request.code.digest != source.digest
    ):
        found.add("code_not_in_plan")
    if request.code not in authority.code:
        found.add("code_not_authorized")
    if any(item not in authority.data for item in request.data):
        found.add("data_not_authorized")
    if any(item not in authority.models for item in request.models):
        found.add("model_not_authorized")
    declared = {item.name for item in plan.parameters}
    rules = {rule.name: rule for rule in authority.parameters}
    for item in request.parameters:
        if item.name not in declared:
            found.add("parameter_not_in_plan")
        rule = rules.get(item.name)
        if rule is None:
            found.add("parameter_not_authorized")
        elif not _allowed(rule, item):
            found.add("parameter_value_denied")
    if request.executor not in authority.executors:
        found.add("executor_not_authorized")
    limits = request.limits
    if "timeout" not in authority.enforceable:
        found.add("limit_unenforceable")
    if limits.timeout_seconds > authority.max_timeout_seconds:
        found.add("timeout_exceeds_authority")
    if limits.network == "egress" and not authority.allow_network:
        found.add("network_denied")
    requested = {
        "cpu": (limits.cpu_seconds, authority.max_cpu_seconds),
        "memory": (limits.memory_bytes, authority.max_memory_bytes),
        "gpu": (limits.gpu_count, authority.max_gpu_count),
        "cost": (limits.cost_units, authority.max_cost_units),
    }
    for resource, (value, ceiling) in requested.items():
        if value is None:
            continue
        if resource not in authority.enforceable:
            found.add("limit_unenforceable")
        elif ceiling is None or value > ceiling:
            found.add("limit_exceeds_authority")
    return found


def validate_request(
    data: bytes, authority: ExperimentAuthorityV1, plan: Plan
) -> ExperimentDecisionV1:
    """Propose to validate: every denial is a structured code, never silently dropped."""
    submitted = sha256(data).hexdigest()
    bound = authority_digest(authority)
    parsed = _parse(data)
    if isinstance(parsed, str):
        return ExperimentDecisionV1(
            stage="refused",
            submitted_sha256=submitted,
            authority_digest=bound,
            refusals=(parsed,),
        )
    request, digest = parsed
    found = _refusals(request, authority, plan)
    return ExperimentDecisionV1(
        stage="refused" if found else "validated",
        submitted_sha256=submitted,
        request_digest=digest,
        authority_digest=bound,
        plan_digest=request.plan_digest,
        refusals=tuple(found),
    )


def approve_request(
    validated: ExperimentDecisionV1,
    approval: ExperimentApprovalV1,
    request: ExperimentRequestV1,
    authority: ExperimentAuthorityV1,
) -> ExperimentDecisionV1:
    """Approval is a separate transition and can only follow a validated decision."""
    found: set[Refusal] = set()
    digest = request_digest(request)
    if (
        validated.stage != "validated"
        or validated.request_digest != digest
        or validated.plan_digest != request.plan_digest
    ):
        found.add("approval_before_validation")
    if (
        approval.request_digest != digest
        or approval.authority_digest != authority_digest(authority)
        or validated.authority_digest != approval.authority_digest
    ):
        found.add("approval_binding_mismatch")
    if approval.approver == request.proposer:
        found.add("approval_self_authorized")
    if approval.approver != authority.operator:
        found.add("approver_not_authorized")
    if approval.decision == "denied":
        found.add("approval_denied")
    return ExperimentDecisionV1(
        stage="denied" if found else "approved",
        submitted_sha256=validated.submitted_sha256,
        request_digest=digest,
        authority_digest=approval.authority_digest,
        plan_digest=validated.plan_digest,
        approver=approval.approver,
        refusals=tuple(found),
    )


__all__ = [
    "SizeExceeded",
    "approve_request",
    "authority_bytes",
    "authority_digest",
    "request_bytes",
    "request_digest",
    "validate_request",
]
