"""Pure offline proposal, validation and approval; positive, negative and mutation cases."""

import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path
from typing import Any

import pytest
from jsonschema import Draft202012Validator

from apizr.experiment_requests import (
    ArtifactRef,
    ExperimentApprovalV1,
    ExperimentAuthorityV1,
    ExperimentDecisionV1,
    ExperimentRequestV1,
    Limits,
    ParameterRule,
    RequestedParameter,
    approve_request,
    authority_digest,
    request_bytes,
    request_digest,
    validate_request,
)
from apizr.experiments import (
    CaptureIdentity,
    CaptureMode,
    EvidenceOrigin,
    ExperimentPlan,
    ExperimentPlanV2,
    SourceEvidence,
    plan_digest,
)

ROOT = Path(__file__).resolve().parents[2]
PLAN = ExperimentPlan.model_validate_json(
    (ROOT / "tests/fixtures/experiments/v1/plan.json").read_bytes()
)
CODE = ArtifactRef(reference=PLAN.subject.reference, digest=PLAN.subject.digest)
DATA = ArtifactRef(reference="data/train.csv", digest=sha256(b"data").hexdigest())
NAME = PLAN.parameters[0].name if PLAN.parameters else "seed"


def authority(**changes):
    fields: dict[str, Any] = {
        "operator": "ops",
        "executors": ("local-process",),
        "code": (CODE,),
        "data": (DATA,),
        "parameters": (ParameterRule(name=NAME, minimum=0, maximum=100),),
        "max_timeout_seconds": 600,
        "enforceable": ("timeout", "memory"),
        "max_memory_bytes": 2**30,
    }
    return ExperimentAuthorityV1.model_validate(fields | changes)


def request(**changes):
    fields: dict[str, Any] = {
        "proposer": "agent",
        "purpose": "Train the baseline",
        "plan_digest": plan_digest(PLAN),
        "code": CODE,
        "data": (DATA,),
        "parameters": (RequestedParameter(name=NAME, value=7),),
        "executor": "local-process",
        "limits": Limits(timeout_seconds=300, memory_bytes=2**29),
    }
    return ExperimentRequestV1.model_validate(fields | changes)


def decide(req=None, auth=None, raw=None):
    req = req or request()
    return validate_request(raw or request_bytes(req), auth or authority(), PLAN)


def approval(req, auth, **changes):
    fields: dict[str, Any] = {
        "approver": "ops",
        "request_digest": request_digest(req),
        "authority_digest": authority_digest(auth),
        "decision": "granted",
    }
    return ExperimentApprovalV1.model_validate(fields | changes)


def test_parameter_name_is_declared_by_the_plan():
    assert NAME in {item.name for item in PLAN.parameters}


def test_valid_request_is_validated_and_bound_to_exact_identities():
    decision = decide()
    assert decision.stage == "validated" and not decision.refusals
    assert decision.request_digest == request_digest(request())
    assert decision.authority_digest == authority_digest(authority())
    assert decision.plan_digest == plan_digest(PLAN)


def test_timeout_must_be_enforceable_even_when_within_the_maximum():
    assert decide(auth=authority(enforceable=("memory",))).refusals == (
        "limit_unenforceable",
    )


def test_v1_binds_the_reference_as_well_as_its_digest():
    renamed = ArtifactRef(reference="renamed.ipynb", digest=CODE.digest)
    assert decide(request(code=renamed), authority(code=(renamed,))).refusals == (
        "code_not_in_plan",
    )


@pytest.mark.parametrize(
    "allowed,value,accepted",
    [
        (True, True, True),
        (True, 1, False),
        ([1], [True], False),
        ({"a": 1, "b": 2}, {"b": 2, "a": 1}, True),
    ],
)
def test_choice_rules_use_canonical_typed_values(allowed, value, accepted):
    rule = ParameterRule(name=NAME, choices=(allowed,))
    req = request(parameters=(RequestedParameter(name=NAME, value=value),))
    assert (decide(req, authority(parameters=(rule,))).stage == "validated") == accepted


@pytest.mark.parametrize("case", ["match", "reference", "digest", "unknown"])
def test_v2_code_is_bound_to_the_source_recorded_in_the_plan(case):
    source = PLAN.subject
    plan = ExperimentPlanV2(
        subject=(
            SourceEvidence()
            if case == "unknown"
            else SourceEvidence(identity=source, origin=EvidenceOrigin.RUNTIME)
        ),
        capture=CaptureIdentity(
            mode=CaptureMode.SDK_SESSION, producer="sdk", producer_version="1"
        ),
        execution=PLAN.execution,
        parameters=PLAN.parameters,
    )
    code = ArtifactRef(
        reference="other.py" if case == "reference" else source.reference,
        digest=sha256(b"other").hexdigest() if case == "digest" else source.digest,
    )
    proposed = request(plan_digest=plan_digest(plan), code=code)
    decision = validate_request(request_bytes(proposed), authority(code=(code,)), plan)
    if case == "match":
        assert decision.stage == "validated"
    else:
        assert decision.refusals == ("code_not_in_plan",)


def test_serialization_is_canonical_and_stable():
    first = request_bytes(request())
    assert first.endswith(b"\n")
    assert request_bytes(ExperimentRequestV1.model_validate_json(first)) == first


@pytest.mark.parametrize(
    "changes,code",
    [
        ({"plan_digest": sha256(b"x").hexdigest()}, "plan_mismatch"),
        (
            {"code": ArtifactRef(reference="evil.py", digest=sha256(b"e").hexdigest())},
            "code_not_authorized",
        ),
        (
            {
                "data": (
                    ArtifactRef(reference="d.csv", digest=sha256(b"d").hexdigest()),
                )
            },
            "data_not_authorized",
        ),
        ({"executor": "shell"}, "executor_not_authorized"),
        (
            {"parameters": (RequestedParameter(name=NAME, value=1000),)},
            "parameter_value_denied",
        ),
        (
            {"parameters": (RequestedParameter(name="other", value=1),)},
            "parameter_not_authorized",
        ),
        ({"limits": Limits(timeout_seconds=601)}, "timeout_exceeds_authority"),
        (
            {"limits": Limits(timeout_seconds=1, network="egress")},
            "network_denied",
        ),
        (
            {"limits": Limits(timeout_seconds=1, gpu_count=1)},
            "limit_unenforceable",
        ),
        (
            {"limits": Limits(timeout_seconds=1, memory_bytes=2**31)},
            "limit_exceeds_authority",
        ),
    ],
)
def test_every_broadening_is_refused_with_a_structured_code(changes, code):
    decision = decide(request(**changes))
    assert decision.stage == "refused"
    assert code in decision.refusals


def test_boolean_is_not_a_number_for_range_rules():
    req = request(parameters=(RequestedParameter(name=NAME, value=True),))
    assert "parameter_value_denied" in decide(req).refusals


def test_authority_cannot_come_from_the_request():
    raw = json.loads(request_bytes(request()))
    for key in ("authority", "policy", "executable", "project_root", "credentials"):
        decision = decide(raw=json.dumps(raw | {key: "x"}).encode())
        assert decision.refusals == ("request_unknown_field",), key
        assert decision.request_digest is None


def test_unknown_limit_field_is_refused_not_ignored():
    raw = json.loads(request_bytes(request()))
    raw["limits"]["privileged"] = True
    assert decide(raw=json.dumps(raw).encode()).refusals == ("request_unknown_field",)


@pytest.mark.parametrize(
    "raw,code",
    [
        (b"not json", "request_malformed"),
        (b"[]", "request_malformed"),
        (b"{" + b" " * (256 * 1024), "request_too_large"),
    ],
)
def test_unparseable_input_is_refused(raw, code):
    assert decide(raw=raw).refusals == (code,)


def test_canonical_size_limit_returns_a_structured_decision(monkeypatch):
    req = request(parameters=(RequestedParameter(name=NAME, value="x" * 1024),))
    compact = req.model_dump_json(exclude_defaults=True).encode()
    assert len(compact) < len(request_bytes(req))
    monkeypatch.setattr(
        "apizr.experiment_requests.engine.MAX_REQUEST_BYTES", len(compact)
    )
    result = validate_request(compact, authority(), PLAN)
    assert result.refusals == ("request_too_large",) and result.request_digest is None


def test_unsupported_schema_version_is_refused():
    raw = json.loads(request_bytes(request()))
    raw["schema_version"] = "apizr.experiment-request/v2"
    assert decide(raw=json.dumps(raw).encode()).refusals == (
        "request_schema_unsupported",
    )


def test_approval_follows_validation_and_never_executes():
    req, auth = request(), authority()
    validated = decide(req, auth)
    approved = approve_request(validated, approval(req, auth), req, auth)
    assert approved.stage == "approved" and approved.approver == "ops"
    assert approved.request_digest == validated.request_digest


def test_agent_cannot_authorize_itself():
    req, auth = request(), authority()
    result = approve_request(
        decide(req, auth), approval(req, auth, approver="agent"), req, auth
    )
    assert result.stage == "denied" and "approval_self_authorized" in result.refusals


def test_approval_is_restricted_to_the_operator_named_in_the_authority():
    req, auth = request(), authority()
    other = approval(req, auth, approver="other-operator")
    result = approve_request(decide(req, auth), other, req, auth)
    assert result.stage == "denied" and result.refusals == ("approver_not_authorized",)


def test_approval_requires_the_plan_recorded_at_validation():
    req, auth = request(), authority()
    decision = decide(req, auth).model_copy(update={"plan_digest": "0" * 64})
    result = approve_request(decision, approval(req, auth), req, auth)
    assert result.stage == "denied" and "approval_before_validation" in result.refusals


def test_approval_cannot_follow_a_refused_decision():
    req, auth = request(executor="shell"), authority()
    refused = decide(req, auth)
    result = approve_request(refused, approval(req, auth), req, auth)
    assert result.stage == "denied"
    assert "approval_before_validation" in result.refusals


def test_approval_is_bound_to_the_exact_request_and_authority():
    req, auth = request(), authority()
    validated = decide(req, auth)
    other = authority(max_timeout_seconds=900)
    result = approve_request(
        validated,
        approval(req, auth, authority_digest=authority_digest(other)),
        req,
        auth,
    )
    assert "approval_binding_mismatch" in result.refusals
    result = approve_request(
        validated,
        approval(req, auth, request_digest=sha256(b"y").hexdigest()),
        req,
        auth,
    )
    assert "approval_binding_mismatch" in result.refusals


def test_operator_denial_is_recorded():
    req, auth = request(), authority()
    result = approve_request(
        decide(req, auth), approval(req, auth, decision="denied"), req, auth
    )
    assert result.stage == "denied" and result.refusals == ("approval_denied",)


def test_decision_invariants_reject_inconsistent_records():
    base: dict[str, Any] = {
        "submitted_sha256": sha256(b"a").hexdigest(),
        "authority_digest": sha256(b"b").hexdigest(),
    }
    request_id = sha256(b"c").hexdigest()
    for fields in (
        {"stage": "refused"},
        {"stage": "validated", "refusals": ["plan_mismatch"]},
        {"stage": "approved", "request_digest": request_id},
    ):
        with pytest.raises(ValueError):
            ExperimentDecisionV1.model_validate(base | fields)


def test_validation_performs_no_io_or_execution(monkeypatch):
    def forbidden(*args, **kwargs):
        raise AssertionError("proposal validation must not run anything")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    monkeypatch.setattr("builtins.open", forbidden)
    assert decide().stage == "validated"


@pytest.mark.parametrize(
    "name,model",
    [
        ("request", ExperimentRequestV1),
        ("authority", ExperimentAuthorityV1),
        ("approval", ExperimentApprovalV1),
        ("decision", ExperimentDecisionV1),
    ],
)
def test_schema_parity_and_strictness(name, model):
    schema = json.loads(
        (ROOT / f"specs/apizr-experiment-{name}-v1.schema.json").read_bytes()
    )
    assert schema == model.model_json_schema()
    Draft202012Validator.check_schema(schema)
    assert schema["properties"]["schema_version"]["const"] == (
        f"apizr.experiment-{name}/v1"
    )
    for definition in [schema, *schema.get("$defs", {}).values()]:
        if definition.get("type") == "object":
            assert definition["additionalProperties"] is False


def test_exported_request_validates_against_schema():
    schema = json.loads(
        (ROOT / "specs/apizr-experiment-request-v1.schema.json").read_bytes()
    )
    Draft202012Validator(schema).validate(json.loads(request_bytes(request())))


def test_export_is_deterministic():
    paths = [
        ROOT / f"specs/apizr-experiment-{n}-v1.schema.json"
        for n in ("request", "authority", "approval", "decision")
    ]
    before = [p.read_bytes() for p in paths]
    subprocess.run(
        [sys.executable, str(ROOT / "scripts/export_experiment_schemas.py")], check=True
    )
    assert [p.read_bytes() for p in paths] == before
