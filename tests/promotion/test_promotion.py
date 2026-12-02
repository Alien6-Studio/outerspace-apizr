"""Qualification with real retained Runs, explicit approval and adversarial evidence."""

import json
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from apizr.contracts.json import encode
from apizr.evaluation import EvaluationRefused, EvaluationSpec, evaluation_bytes
from apizr.evaluation.model import CandidateArtifact, DatasetSplit, RankingMetric
from apizr.experiments.inputs import InputDeclaration
from apizr.experiments.model import EvidenceOrigin, InputArtifact, Metric
from apizr.experiments.outputs import OutputDeclaration
from apizr.experiments.planning import MetricBinding, RunOptions
from apizr.experiments.runner import run_experiment
from apizr.experiments.serialization import plan_digest, run_digest
from apizr.experiments.store import RunRecord
from apizr.external_models import (
    ExternalArtifactReference,
    ExternalModelVersionReference,
    ExternalSource,
)
from apizr.promotion import (
    ModelCandidate,
    PinnedHuggingFaceVersion,
    PretrainedModelCandidate,
    PretrainedPromotionPolicy,
    PromotionApproval,
    PromotionDecision,
    PromotionPolicy,
    PromotionProposal,
    PromotionRefused,
    PromotionReview,
    decide_promotion,
    promotion_bytes,
    promotion_digest,
    read_promotion_document,
    review_promotion,
    show_promotion,
    splits_digest,
)
from apizr.promotion.model import EvaluationInput, ResourceLimit
from apizr.promotion.store import _record_promotion
from apizr.workspace.analysis_session import load_scope
from apizr.workspace.editor_session import DEFAULT_STORE_REFERENCE
from apizr.workspace.operator_policy import AuthorizationDenied, OperatorPolicy
from apizr.workspace.promotion_session import record_history_promotion, review_history

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/promotion"
LABELS = {
    "training": {"select an indexed name": {"doc-a": 3, "doc-b": 1}},
    "validation": {
        "find the API compiler": {"doc-a": 2},
        "lookup a report": {"doc-b": 3},
    },
    "final_test": {"locate an adapter": {"doc-a": 2}},
}


def _digest(data: bytes) -> str:
    return sha256(data).hexdigest()


def _policy(root, store=DEFAULT_STORE_REFERENCE):
    target = {"kind": "local", "root": str(root)}
    return OperatorPolicy.model_validate_json(
        json.dumps(
            {
                "schema": "apizr.operator-policy/v1",
                "grants": [
                    {
                        "adapter": "repository",
                        "operation": "analyze",
                        "target": target,
                        "permissions": ["source.analyze"],
                    },
                    {
                        "adapter": "experiments",
                        "operation": "history.read",
                        "target": target,
                        "permissions": ["experiments.read"],
                        "store": store,
                    },
                ],
            }
        )
    )


@pytest.fixture(scope="module")
def study(tmp_path_factory):
    root = tmp_path_factory.mktemp("promotion-project")
    (root / "apizr.toml").write_text('schema_version="apizr.project/v1"\nroot="."\n')
    tasks = {}
    splits = []
    labels = {}
    for role, queries in LABELS.items():
        rows = sorted(
            (
                {
                    "query_id": _digest(query.encode()),
                    "relevant": [
                        {"document": name, "grade": grade}
                        for name, grade in sorted(documents.items())
                    ],
                }
                for query, documents in queries.items()
            ),
            key=lambda row: row["query_id"],
        )
        raw = encode(
            {"schema_version": "apizr.ranking-judgments/v1", "queries": rows}, 65536
        )
        labels[role] = raw
        splits.append(
            DatasetSplit(
                role=role,
                digest=_digest(raw),
                query_ids=tuple(row["query_id"] for row in rows),
                reference="validation-labels.json" if role == "validation" else None,
            )
        )
        if role == "final_test":
            sealed = tmp_path_factory.mktemp("promotion-sealed") / "labels.json"
            sealed.write_bytes(raw)
        else:
            (root / f"{role}-labels.json").write_bytes(raw)
        if role != "training":
            tasks[role] = {"split_digest": _digest(raw), "queries": list(queries)}
    queries_path = root / "evaluation-queries.json"
    queries_path.write_text(json.dumps(tasks))
    for path in FIXTURE.glob("*.py"):
        shutil.copyfile(path, root / path.name)

    training = run_experiment(
        root / "train.py",
        root=root,
        declarations=(
            InputDeclaration(name="training", reference="training-labels.json"),
        ),
        options=RunOptions(
            outputs=(OutputDeclaration(name="weights", reference="weights.json"),)
        ),
    )
    evaluation = run_experiment(
        root / "evaluate.py",
        root=root,
        declarations=(
            InputDeclaration(name="model", reference="weights.json"),
            InputDeclaration(name="queries", reference=queries_path.name),
        ),
        options=RunOptions(
            outputs=tuple(
                OutputDeclaration(name=role, reference=f"{role}-rankings.json")
                for role in tasks
            ),
            metrics=(
                MetricBinding(name="latency_p95_ms", binding="P95_MS"),
                MetricBinding(name="peak_memory_bytes", binding="PEAK_MEMORY"),
                MetricBinding(name="cpu_seconds", binding="CPU_SECONDS"),
            ),
        ),
    )
    assert training.run.status == evaluation.run.status == "success", (
        training.run.diagnostics,
        evaluation.run.diagnostics,
    )
    assert (root / "weights.json").read_bytes() == b'{"doc-a": 3, "doc-b": 1}'
    artifact = training.run.outputs[0]
    candidate = ModelCandidate(
        run_digest=training.run_digest, output=artifact.name, sha256=artifact.digest
    )
    specs = {
        output.name: EvaluationSpec(
            candidate=CandidateArtifact(
                run_digest=evaluation.run_digest,
                output=output.name,
                digest=output.digest,
            ),
            splits=tuple(splits),
            partition=output.name,
            metrics=(
                RankingMetric(name="recall", k=1, minimum=0.45),
                RankingMetric(name="mrr", k=2),
            ),
        )
        for output in evaluation.run.outputs
    }
    spec = specs["validation"]
    policy = PromotionPolicy(
        operator="maintainer",
        target="code-retriever",
        partition="validation",
        training_plan_digest=training.plan_digest,
        evaluation_source_sha256=evaluation.run.subject.digest,
        splits_digest=splits_digest(spec.splits),
        evaluation_inputs=(
            EvaluationInput(name="queries", sha256=_digest(queries_path.read_bytes())),
        ),
        holdout_inputs=(_digest(queries_path.read_bytes()),),
        metrics=(
            RankingMetric(name="recall", k=1, minimum=0.5),
            RankingMetric(name="mrr", k=2, minimum=0.75),
        ),
        resources=(
            ResourceLimit(name="latency_p95_ms", maximum=5000),
            ResourceLimit(name="peak_memory_bytes", maximum=2**24),
            ResourceLimit(name="cpu_seconds", maximum=10),
        ),
    )
    proposal = PromotionProposal(
        target=policy.target,
        proposer="researcher",
        candidate=candidate,
        evaluation_spec_digest=_digest(evaluation_bytes(spec)),
    )
    return root, training, evaluation, specs, labels, sealed, policy, proposal


def _approval(review, **changes):
    fields = {
        "approver": review.policy.operator,
        "review_digest": promotion_digest(review),
        "decision": "granted",
    }
    return PromotionApproval(**(fields | changes))


def _pretrained(study):
    root, _, _, _, _, _, policy, proposal = study
    name = "example-org/retriever"
    revision = "a" * 40
    digest = proposal.candidate.sha256
    external = PinnedHuggingFaceVersion(
        source=ExternalSource(system="huggingface", origin="https://huggingface.co"),
        model_name=name,
        version=revision,
        artifact=ExternalArtifactReference(
            path="weights.json",
            source_path=f"{name}/resolve/{revision}/weights.json",
            observed_sha256=digest,
            observed_size=(root / "weights.json").stat().st_size,
            asserted_sha256=digest,
        ),
    )
    return (
        PretrainedPromotionPolicy(
            **policy.model_dump(
                exclude={"schema_version", "training_plan_digest", "holdout_inputs"}
            ),
            model=external,
        ),
        proposal.model_copy(
            update={"candidate": PretrainedModelCandidate(external=external)}
        ),
    )


def _preview(study, **changes):
    root, training, evaluation, specs, labels, _, policy, proposal = study
    spec = changes.get("spec", specs["validation"])
    inputs = {
        "proposal": proposal,
        "policy": policy,
        "spec": spec,
        "training": training,
        "evaluation": evaluation,
        "observed_model": (
            proposal.candidate.sha256,
            (root / "weights.json").stat().st_size,
        ),
        "judgments": labels[spec.partition],
        "predictions": (root / f"{spec.partition}-rankings.json").read_bytes(),
    }
    return review_promotion(**(inputs | changes))


def _rebound(record, *, plan=None, **changes):
    plan = plan or record.plan
    run = record.run.model_copy(update={"plan_digest": plan_digest(plan), **changes})
    return RunRecord(
        plan=plan, run=run, plan_digest=run.plan_digest, run_digest=run_digest(run)
    )


def _proposal_for(study, evaluation=None, training=None, spec=None):
    _, old_training, old_eval, specs, _, _, _, proposal = study
    training = training or old_training
    evaluation = evaluation or old_eval
    spec = spec or specs["validation"]
    spec = spec.model_copy(
        update={
            "candidate": spec.candidate.model_copy(
                update={"run_digest": evaluation.run_digest}
            ),
        }
    )
    return spec, proposal.model_copy(
        update={
            "candidate": proposal.candidate.model_copy(
                update={"run_digest": training.run_digest}
            ),
            "evaluation_spec_digest": _digest(evaluation_bytes(spec)),
        }
    )


def test_real_study_and_schemas(study):
    root, training, evaluation, specs, _, _, policy, proposal = study
    review = review_history(
        load_scope(root / "apizr.toml", _policy(root)),
        proposal,
        policy,
        specs["validation"],
    )
    assert review == _preview(study)
    assert review.meets_policy
    assert review.proposal.candidate.run_digest == training.run_digest
    assert review.evaluation.run_digest == evaluation.run_digest
    assert review.evaluation.plan_digest == evaluation.plan_digest
    assert {metric.name: metric.value for metric in review.evaluation.metrics} == {
        "mrr": 0.75,
        "recall": 0.5,
    }
    assert {resource.name for resource in review.resources} == {
        "latency_p95_ms",
        "cpu_seconds",
        "peak_memory_bytes",
    }
    approval = _approval(review)
    decision = decide_promotion(review, approval)
    assert decision.outcome == "selected"
    for value, key in (
        (proposal.candidate, "model-candidate"),
        (promotion_policy := review.policy, "promotion-policy"),
        (proposal, "promotion-proposal"),
        (review, "promotion-review"),
        (approval, "promotion-approval"),
        (decision, "promotion-decision"),
    ):
        schema = json.loads((ROOT / f"specs/apizr-{key}-v1.schema.json").read_bytes())
        assert schema == type(value).model_json_schema()
        Draft202012Validator(schema).validate(json.loads(promotion_bytes(value)))
        assert read_promotion_document(promotion_bytes(value), type(value)) == value
    assert promotion_policy == policy


def test_approval_is_bound_and_optional_only_by_policy(study):
    review = _preview(study)
    with pytest.raises(PromotionRefused, match="promotion_approval_required"):
        decide_promotion(review)
    assert (
        decide_promotion(review, _approval(review, decision="denied")).outcome
        == "rejected"
    )
    for approval in (
        _approval(review, approver=review.proposal.proposer),
        _approval(review, approver="other-maintainer"),
        _approval(review, review_digest="0" * 64),
    ):
        with pytest.raises(PromotionRefused, match="promotion_approval_invalid"):
            decide_promotion(review, approval)
    policy = review.policy.model_copy(update={"require_approval": False})
    assert decide_promotion(_preview(study, policy=policy)).outcome == "selected"
    changed = review.policy.model_copy(update={"require_approval": False})
    reevaluated = _preview(study, policy=changed)
    with pytest.raises(PromotionRefused, match="promotion_approval_invalid"):
        decide_promotion(reevaluated, _approval(review))


@pytest.mark.parametrize("target", ["quality", "resource", "spec"])
def test_a_failed_criterion_cannot_be_overridden(study, target):
    policy = study[-2]
    spec, proposal = _proposal_for(study)
    if target == "quality":
        policy = policy.model_copy(
            update={"metrics": (RankingMetric(name="recall", k=1, minimum=0.9),)}
        )
    elif target == "resource":
        policy = policy.model_copy(
            update={"resources": (ResourceLimit(name="latency_p95_ms", maximum=0),)}
        )
    else:
        spec = spec.model_copy(
            update={
                "metrics": (
                    RankingMetric(name="recall", k=1, minimum=0.9),
                    *spec.metrics[:1],
                )
            }
        )
        spec, proposal = _proposal_for(study, spec=spec)
    review = _preview(study, proposal=proposal, policy=policy, spec=spec)
    assert not review.meets_policy
    assert decide_promotion(review, _approval(review)).outcome == "rejected"


@pytest.mark.parametrize(
    "measurement,code",
    [
        ("missing", "promotion_resource_evidence_missing"),
        ("invalid", "promotion_resource_evidence_invalid"),
    ],
)
def test_resource_requires_valid_run_measurement(study, measurement, code):
    evaluation = study[2]
    metrics = tuple(
        metric for metric in evaluation.run.metrics if metric.name != "latency_p95_ms"
    )
    if measurement == "invalid":
        metrics += (
            Metric(
                name="latency_p95_ms",
                value=1,
                unit="min",
                origin=EvidenceOrigin.RUNTIME,
            ),
        )
    evaluation = _rebound(evaluation, metrics=metrics)
    spec, proposal = _proposal_for(study, evaluation=evaluation)
    with pytest.raises(PromotionRefused, match=code):
        _preview(study, spec=spec, proposal=proposal, evaluation=evaluation)


def test_missing_metric_and_untrusted_json(study):
    policy = study[-2]
    with pytest.raises(PromotionRefused, match="promotion_metric_evidence_missing"):
        _preview(
            study,
            policy=policy.model_copy(
                update={
                    "metrics": (RankingMetric(name="ndcg", k=10, minimum=0.1),),
                }
            ),
        )
    with pytest.raises(EvaluationRefused, match="evaluation_split_mismatch"):
        _preview(
            study, judgments=b'{"evaluation":"A reviewer says the model is excellent."}'
        )
    with pytest.raises(EvaluationRefused, match="evaluation_artifact_mismatch"):
        _preview(study, predictions=b'{"model":"excellent"}')
    for raw, model in (
        (
            b'{"schema_version":"apizr.promotion-approval/v1","decision":"Trust me"}',
            PromotionApproval,
        ),
        (
            b'{"schema_version":"apizr.promotion-approval/v1","review_digest":"x","review_digest":"y"}',
            PromotionApproval,
        ),
        (
            promotion_bytes(policy).replace(b"latency_p95_ms", b"unreviewed_score"),
            PromotionPolicy,
        ),
    ):
        with pytest.raises(PromotionRefused, match="promotion_document_invalid"):
            read_promotion_document(raw, model)


def test_unknown_relevance_blocks_promotion(study):
    root, _, evaluation, specs, labels, _, policy, _ = study
    raw_judgments = json.loads(labels["validation"])
    raw_judgments["queries"][0]["relevant"] = []
    judgments = encode(raw_judgments, 65536)

    raw_predictions = json.loads((root / "validation-rankings.json").read_bytes())
    raw_predictions["split_digest"] = _digest(judgments)
    predictions = encode(raw_predictions, 65536)
    evaluation = _rebound(
        evaluation,
        outputs=tuple(
            item.model_copy(
                update={"digest": _digest(predictions), "size": len(predictions)}
            )
            if item.name == "validation"
            else item
            for item in evaluation.run.outputs
        ),
    )
    spec = specs["validation"]
    spec = spec.model_copy(
        update={
            "splits": tuple(
                split.model_copy(update={"digest": _digest(judgments)})
                if split.role == "validation"
                else split
                for split in spec.splits
            ),
            "candidate": spec.candidate.model_copy(
                update={"digest": _digest(predictions)}
            ),
        }
    )
    spec, proposal = _proposal_for(study, evaluation=evaluation, spec=spec)
    policy = policy.model_copy(update={"splits_digest": splits_digest(spec.splits)})
    with pytest.raises(PromotionRefused, match="promotion_evaluation_unknown"):
        _preview(
            study,
            proposal=proposal,
            policy=policy,
            spec=spec,
            evaluation=evaluation,
            judgments=judgments,
            predictions=predictions,
        )


@pytest.mark.parametrize(
    "source", ["heldout-labels", "heldout-query-file", "unobserved-input"]
)
def test_unqualified_training_data_is_refused(study, source):
    _, training, _, specs, _, _, policy, _ = study
    if source == "unobserved-input":
        changed = _rebound(training, observed_inputs=())
        code = "promotion_input_evidence_missing"
    else:
        digest = (
            specs["validation"].split.digest
            if source == "heldout-labels"
            else policy.holdout_inputs[0]
        )
        extra = InputArtifact(
            name="extra",
            reference="copied.json",
            digest=digest,
            origin=EvidenceOrigin.DECLARED,
        )
        modified_plan = training.plan.model_copy(
            update={"inputs": (*training.plan.inputs, extra)}
        )
        modified_inputs = (
            *training.run.observed_inputs,
            extra.model_copy(update={"origin": EvidenceOrigin.RUNTIME}),
        )
        changed = _rebound(
            training, plan=modified_plan, observed_inputs=modified_inputs
        )
        code = "promotion_holdout_leakage"
    spec, proposal = _proposal_for(study, training=changed)
    with pytest.raises(PromotionRefused, match=code):
        _preview(study, spec=spec, proposal=proposal, training=changed)


def test_evaluator_model_input_and_partition_manifest_are_pinned(study):
    _, _, evaluation, specs, _, _, policy, proposal = study
    swapped_spec = specs["validation"]
    split = swapped_spec.splits[0].model_copy(update={"query_ids": ("c" * 64,)})
    swapped_spec = swapped_spec.model_copy(
        update={"splits": (split, *swapped_spec.splits[1:])}
    )
    swapped_spec, swapped_proposal = _proposal_for(study, spec=swapped_spec)
    with pytest.raises(PromotionRefused, match="promotion_policy_binding_mismatch"):
        _preview(study, spec=swapped_spec, proposal=swapped_proposal)

    replacement = "1" * 64

    def swap(items):
        return tuple(
            item.model_copy(update={"digest": replacement})
            if item.name == "model"
            else item
            for item in items
        )

    changed = _rebound(
        evaluation,
        plan=evaluation.plan.model_copy(
            update={"inputs": swap(evaluation.plan.inputs)}
        ),
        observed_inputs=swap(evaluation.run.observed_inputs),
    )
    spec, candidate = _proposal_for(study, evaluation=changed)
    with pytest.raises(PromotionRefused, match="promotion_evaluation_inputs_mismatch"):
        _preview(study, spec=spec, proposal=candidate, evaluation=changed)
    with pytest.raises(PromotionRefused, match="promotion_policy_binding_mismatch"):
        _preview(
            study,
            policy=policy.model_copy(update={"evaluation_source_sha256": replacement}),
            proposal=proposal,
        )


def test_external_version_requires_the_same_observed_bytes(study):
    proposal = study[-1]
    size = (study[0] / "weights.json").stat().st_size
    evidence = ExternalArtifactReference(
        path="weights.json",
        source_path="model/weights.json",
        observed_sha256=proposal.candidate.sha256,
        observed_size=size,
    )
    model = ExternalModelVersionReference(
        source=ExternalSource(system="mlflow", origin="https://tracking.example.org"),
        model_name="code-retriever",
        version="7",
        artifact=evidence,
    )

    def candidate(reference):
        return proposal.model_copy(
            update={
                "candidate": proposal.candidate.model_copy(
                    update={"external": reference}
                )
            }
        )

    assert (
        _preview(study, proposal=candidate(model)).proposal.candidate.external == model
    )
    with pytest.raises(ValidationError, match="promotion_external_artifact_mismatch"):
        _preview(study, proposal=candidate(model.model_copy(update={"artifact": None})))
    wrong = model.model_copy(
        update={"artifact": evidence.model_copy(update={"observed_size": size + 1})}
    )
    with pytest.raises(PromotionRefused, match="promotion_external_artifact_mismatch"):
        _preview(study, proposal=candidate(wrong))


def test_scope_and_sealed_labels_are_checked(study):
    root, _, _, specs, _, labels, policy, proposal = study
    scope = load_scope(root / "apizr.toml", _policy(root, store="other"))
    with pytest.raises(AuthorizationDenied, match="operator_history_denied"):
        review_history(scope, proposal, policy, specs["validation"])
    scope = load_scope(root / "apizr.toml", _policy(root))
    spec, proposal = _proposal_for(study, spec=specs["final_test"])
    policy = policy.model_copy(update={"partition": "final_test"})
    with pytest.raises(EvaluationRefused, match="evaluation_final_test_sealed"):
        review_history(scope, proposal, policy, spec)
    with pytest.raises(PromotionRefused, match="promotion_final_labels_in_project"):
        review_history(
            scope, proposal, policy, spec, sealed_labels=root / "labels.json"
        )
    review = review_history(scope, proposal, policy, spec, sealed_labels=labels)
    assert review.meets_policy and review.evaluation.query_count == 1
    assert str(labels).encode() not in promotion_bytes(review)
    assert b"query_ids" not in promotion_bytes(review)


def test_changed_artifact_between_review_and_record_is_refused(study, tmp_path):
    root, _, _, specs, _, _, policy, proposal = study
    scope = load_scope(root / "apizr.toml", _policy(root))
    review = review_history(scope, proposal, policy, specs["validation"])
    model = root / "weights.json"
    original = model.read_bytes()
    try:
        model.write_bytes(original.replace(b"3", b"4"))
        with pytest.raises(PromotionRefused, match="promotion_model_artifact_mismatch"):
            record_history_promotion(
                scope,
                proposal,
                policy,
                specs["validation"],
                decisions=tmp_path / "decisions",
                approval=_approval(review),
            )
        assert not (tmp_path / "decisions").exists()
    finally:
        model.write_bytes(original)


def test_append_only_history_and_conflicting_concurrent_replacements(study, tmp_path):
    path = tmp_path / "decisions"
    first_review = _preview(study)
    first = _record_promotion(path, first_review, _approval(first_review))
    digest = promotion_digest(first)
    before = (path / f"{digest}.json").read_bytes()
    assert _record_promotion(path, first_review, _approval(first_review)) == first
    with pytest.raises(PromotionRefused, match="promotion_predecessor_mismatch"):
        review = _preview(
            study,
            proposal=study[-1].model_copy(update={"proposer": "another-researcher"}),
        )
        _record_promotion(path, review, _approval(review))

    def append(proposer):
        proposal = study[-1].model_copy(
            update={"supersedes": digest, "proposer": proposer}
        )
        review = _preview(study, proposal=proposal)
        try:
            return _record_promotion(path, review, _approval(review))
        except PromotionRefused as refused:
            return refused.code

    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(append, ("researcher-a", "researcher-b")))
    assert results.count("promotion_predecessor_mismatch") == 1
    selected = next(
        result for result in results if isinstance(result, PromotionDecision)
    )
    assert show_promotion(path, promotion_digest(selected)) == selected
    assert show_promotion(path, digest) == first
    assert (path / f"{digest}.json").read_bytes() == before
    assert len(list(path.iterdir())) == 2
    (path / f"{digest}.json").write_bytes(before + b"\n")
    with pytest.raises(PromotionRefused, match="promotion_store_corrupt"):
        show_promotion(path, promotion_digest(selected))


@pytest.mark.parametrize("pretrained", (False, True), ids=("trained", "pretrained"))
def test_cli_dry_run_approval_record_and_historic_show(study, tmp_path, pretrained):
    root, _, evaluation, specs, _, _, policy, proposal = study
    if pretrained:
        policy, proposal = _pretrained(study)
        original = root
        root = tmp_path / "pretrained-project"
        root.mkdir()
        for name in (
            "apizr.toml",
            "validation-labels.json",
            "validation-rankings.json",
            "weights.json",
        ):
            shutil.copyfile(original / name, root / name)
        for kind, digest in (
            ("plans", evaluation.plan_digest),
            ("runs", evaluation.run_digest),
        ):
            path = Path(DEFAULT_STORE_REFERENCE) / kind / f"{digest}.json"
            (root / path.parent).mkdir(parents=True, exist_ok=True)
            shutil.copyfile(original / path, root / path)
    (tmp_path / "operator.json").write_text(_policy(root).model_dump_json())
    (tmp_path / "policy.json").write_bytes(promotion_bytes(policy))
    (tmp_path / "proposal.json").write_bytes(promotion_bytes(proposal))
    (tmp_path / "spec.json").write_bytes(evaluation_bytes(specs["validation"]))
    args = [
        "--project",
        str(root / "apizr.toml"),
        "--operator-policy",
        "operator.json",
        "--policy",
        "policy.json",
        "--proposal",
        "proposal.json",
        "--spec",
        "spec.json",
    ]

    def command(*words, code=0):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-m",
                "apizr.cli",
                "experiment",
                "promotion",
                *words,
            ],
            cwd=tmp_path,
            check=False,
            capture_output=True,
            timeout=30,
        )
        assert result.returncode == code, result.stderr
        return result.stdout if code == 0 else json.loads(result.stderr)["code"]

    raw = command("dry-run", *args)
    review = read_promotion_document(raw, PromotionReview)
    assert _digest(raw) == promotion_digest(review) and review.meets_policy
    if pretrained:
        assert (
            review.proposal.candidate == proposal.candidate and review.policy == policy
        )
        for value, key in (
            (proposal.candidate, "model-candidate"),
            (policy, "promotion-policy"),
        ):
            schema = json.loads(
                (ROOT / f"specs/apizr-pretrained-{key}-v1.schema.json").read_bytes()
            )
            assert schema == type(value).model_json_schema()
            Draft202012Validator(schema).validate(json.loads(promotion_bytes(value)))
        weights = root / "weights.json"
        original_weights = weights.read_bytes()
        weights.write_bytes(bytes(len(original_weights)))
        assert command("dry-run", *args, code=2) == "promotion_model_artifact_mismatch"
        weights.write_bytes(original_weights)
    assert (
        command("decide", *args, "--decisions", "decisions", code=2)
        == "promotion_approval_required"
    )
    assert not (tmp_path / "decisions").exists()
    (tmp_path / "approval.json").write_bytes(promotion_bytes(_approval(review)))
    decision = command(
        "decide", *args, "--decisions", "decisions", "--approval", "approval.json"
    )
    assert read_promotion_document(decision, PromotionDecision).outcome == "selected"
    assert command("show", _digest(decision), "--decisions", "decisions") == decision
    assert (
        command("show", "latest", "--decisions", "decisions", code=2)
        == "promotion_decision_id_invalid"
    )


def test_pretrained_policy_binds_exact_reference_and_runtime_evidence(study):
    policy, proposal = _pretrained(study)
    assert _preview(study, policy=policy, proposal=proposal, training=None).meets_policy
    for changed in (
        policy.model_copy(
            update={
                "model": policy.model.model_copy(
                    update={
                        "version": "b" * 40,
                        "artifact": policy.model.artifact.model_copy(
                            update={
                                "source_path": policy.model.artifact.source_path.replace(
                                    "a" * 40, "b" * 40
                                )
                            }
                        ),
                    }
                )
            }
        ),
        study[-2],
    ):
        with pytest.raises(
            PromotionRefused, match="promotion_pretrained_policy_mismatch"
        ):
            _preview(study, policy=changed, proposal=proposal, training=None)
    with pytest.raises(PromotionRefused, match="promotion_pretrained_policy_mismatch"):
        _preview(study, policy=policy, proposal=proposal)
    with pytest.raises(
        ValidationError, match="promotion_pretrained_reference_unpinned"
    ):
        PinnedHuggingFaceVersion.model_validate(
            policy.model.model_copy(
                update={
                    "artifact": policy.model.artifact.model_copy(
                        update={"asserted_sha256": None}
                    )
                }
            )
        )
    with pytest.raises(ValidationError):
        PretrainedPromotionPolicy.model_validate(
            policy.model_copy(update={"require_approval": False})
        )
    missing_input = _rebound(
        study[2],
        observed_inputs=tuple(
            item
            for item in study[2].run.observed_inputs
            if item.name != policy.model_input
        ),
    )
    with pytest.raises(PromotionRefused, match="promotion_pretrained_input_mismatch"):
        _preview(
            study,
            policy=policy,
            proposal=proposal,
            training=None,
            evaluation=missing_input,
        )


def test_decision_store_refuses_unsafe_directory_and_orphan(study, tmp_path):
    path = tmp_path / "decisions"
    missing = "a" * 64
    with pytest.raises(PromotionRefused, match="promotion_decision_not_found"):
        show_promotion(path, missing)
    review = _preview(study)
    path.mkdir()
    path.chmod(0o755)
    with pytest.raises(PromotionRefused, match="promotion_store_directory_unsafe"):
        _record_promotion(path, review, _approval(review))
    assert not list(path.iterdir())
    path.chmod(0o700)
    proposal = review.proposal.model_copy(update={"supersedes": missing})
    orphan = _preview(study, proposal=proposal)
    decision = decide_promotion(orphan, _approval(orphan))
    (path / f"{promotion_digest(decision)}.json").write_bytes(promotion_bytes(decision))
    with pytest.raises(PromotionRefused, match="promotion_store_corrupt"):
        show_promotion(path, promotion_digest(decision))


def test_wire_decision_requires_matching_review_and_approval(study):
    review = _preview(study)
    decision = decide_promotion(review, _approval(review))
    raw = json.loads(promotion_bytes(decision))
    for update in (
        {"outcome": "rejected"},
        {"approval": None},
        {"review": raw["review"] | {"meets_policy": False}},
    ):
        with pytest.raises(PromotionRefused, match="promotion_document_invalid"):
            read_promotion_document(
                json.dumps(raw | update).encode(), PromotionDecision
            )
