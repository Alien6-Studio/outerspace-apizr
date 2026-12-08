"""Qualify real retrieval, old history and operator-scoped read-only evaluation."""

import json
import shutil
import subprocess
import sys
from hashlib import sha256
from math import log2
from pathlib import Path

import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from apizr.contracts.json import encode
from apizr.evaluation import (
    EvaluationRefused,
    EvaluationReport,
    EvaluationSpec,
    evaluate_rankings,
    evaluation_bytes,
    read_evaluation_spec,
)
from apizr.evaluation.model import (
    CandidateArtifact,
    DatasetSplit,
    RankedPredictions,
    RankingJudgments,
    RankingMetric,
)
from apizr.experiments.history import list_runs
from apizr.experiments.outputs import OutputDeclaration
from apizr.experiments.planning import RunOptions
from apizr.experiments.runner import run_experiment
from apizr.experiments.serialization import run_digest
from apizr.experiments.store import DEFAULT_STORE, RunRecord
from apizr.workspace import evaluation_session
from apizr.workspace.analysis_session import load_scope
from apizr.workspace.editor_session import DEFAULT_STORE_REFERENCE
from apizr.workspace.evaluation_session import evaluate_history
from apizr.workspace.operator_policy import AuthorizationDenied, OperatorPolicy

ROOT = Path(__file__).resolve().parents[2]
FIXTURE = ROOT / "tests/fixtures/evaluation"


def snapshot(root):
    return {
        path.relative_to(root): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file()
    }


def operator_policy(root, *, store=DEFAULT_STORE_REFERENCE):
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
                        "store": store,
                        "permissions": ["experiments.read"],
                    },
                ],
            }
        )
    )


@pytest.fixture(scope="module")
def retrieval(tmp_path_factory):
    root = tmp_path_factory.mktemp("retrieval")
    (root / "apizr.toml").write_text('schema_version="apizr.project/v1"\nroot="."\n')
    (root / "corpus").mkdir()
    archive = ROOT / "tests/fixtures/experiments/published-0.4.5"
    shutil.copytree(archive, root / DEFAULT_STORE)
    historical = snapshot(root / DEFAULT_STORE)
    fixture = json.loads((FIXTURE / "code-retriever.json").read_bytes())
    for pinned in fixture["corpus"]:
        origin = ROOT / pinned["reference"]
        raw = origin.read_bytes()
        assert sha256(raw).hexdigest() == pinned["sha256"]
        (root / "corpus" / origin.name).write_bytes(raw)
    splits = []
    labels = {}
    tasks = {}
    for role, source in fixture["splits"].items():
        queries = [
            {
                "query_id": sha256(query.encode()).hexdigest(),
                "relevant": [
                    {"document": name, "grade": grade}
                    for name, grade in sorted(documents.items())
                ],
            }
            for query, documents in source["queries"].items()
        ]
        queries.sort(key=lambda query: query["query_id"])
        payload = encode(
            {"schema_version": "apizr.ranking-judgments/v1", "queries": queries}, 65536
        )
        assert sha256(payload).hexdigest() == source["digest"]
        labels[role] = payload
        splits.append(
            DatasetSplit(
                role=role,
                digest=source["digest"],
                query_ids=tuple(query["query_id"] for query in queries),
                reference="validation-labels.json" if role == "validation" else None,
            )
        )
        if role != "training":
            tasks[role] = {
                "split_digest": source["digest"],
                "queries": list(source["queries"]),
            }
    (root / "queries.json").write_text(json.dumps(tasks))
    script = root / "retrieve.py"
    shutil.copyfile(FIXTURE / "retrieve.py", script)
    record = run_experiment(
        script,
        root=root,
        store=root / DEFAULT_STORE,
        options=RunOptions(
            outputs=tuple(
                OutputDeclaration(name=role, reference=f"{role}-rankings.json")
                for role in tasks
            )
        ),
    )
    assert record.run.status == "success", record.run.diagnostics
    for path, data in historical.items():
        assert (root / DEFAULT_STORE / path).read_bytes() == data
    (root / "validation-labels.json").write_bytes(labels["validation"])
    sealed = tmp_path_factory.mktemp("sealed") / "labels.json"
    sealed.write_bytes(labels["final_test"])
    specs = {}
    for artifact in record.run.outputs:
        specs[artifact.name] = EvaluationSpec(
            candidate=CandidateArtifact(
                run_digest=record.run_digest,
                output=artifact.name,
                digest=artifact.digest,
            ),
            partition=artifact.name,
            splits=tuple(splits),
            metrics=(
                RankingMetric(name="recall", k=1, minimum=0.7),
                RankingMetric(name="mrr", k=3),
                RankingMetric(name="ndcg", k=3),
            ),
        )
    return root, record, specs, labels, sealed


def test_real_lexical_retrieval_reuses_authorized_history(retrieval, monkeypatch):
    root, record, specs, _, _ = retrieval
    before = snapshot(root)
    scope = load_scope(root / "apizr.toml", operator_policy(root))
    listing = list_runs(root / DEFAULT_STORE, include_values=True)
    assert listing.total >= 2

    def forbidden(*args, **kwargs):
        raise AssertionError("Evaluation must not execute a candidate")

    monkeypatch.setattr(subprocess, "Popen", forbidden)
    report = evaluate_history(scope, specs["validation"])
    values = {item.name: item for item in report.metrics}
    assert (
        report.run_digest == record.run_digest
        and report.plan_digest == record.plan_digest
    )
    assert report.split_digest == specs["validation"].split.digest
    assert report.query_count == 3 and not report.diagnostics
    assert values["recall"].value == pytest.approx((1 / 3 + 1 + 1) / 3)
    assert values["recall"].criterion_met is True
    assert values["mrr"].value == pytest.approx(1.0)
    assert values["ndcg"].value == pytest.approx(1.0)
    assert evaluation_bytes(report) == evaluation_bytes(
        evaluate_history(scope, specs["validation"])
    )
    assert snapshot(root) == before


def test_cli_sealed_partition_requires_operator_file(retrieval, tmp_path):
    root, record, specs, _, sealed = retrieval
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(operator_policy(root).model_dump_json())
    spec_path = tmp_path / "evaluation.json"
    base = [
        sys.executable,
        "-I",
        "-m",
        "apizr.cli",
        "experiment",
        "evaluate",
        "--project",
        str(root / "apizr.toml"),
        "--operator-policy",
        str(policy_path),
        "--spec",
        str(spec_path),
    ]
    spec_path.write_bytes(evaluation_bytes(specs["final_test"]))
    refused = subprocess.run(base, capture_output=True, timeout=30, check=False)
    assert refused.returncode == 2 and not refused.stdout
    assert json.loads(refused.stderr)["code"] == "evaluation_final_test_sealed"
    reported = subprocess.check_output(
        base + ["--sealed-labels", str(sealed)], timeout=30
    )
    report = EvaluationReport.model_validate_json(reported)
    assert (
        report.partition == "final_test"
        and report.split_digest == specs["final_test"].split.digest
    )
    assert report.run_digest == record.run_digest and report.query_count == 2
    assert str(sealed).encode() not in reported and b"illustrative VAT" not in reported
    drifted = tmp_path / "drifted.json"
    drifted.write_bytes(sealed.read_bytes() + b" ")
    refused = subprocess.run(
        base + ["--sealed-labels", str(drifted)],
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert refused.returncode == 2 and not refused.stdout
    assert json.loads(refused.stderr)["code"] == "evaluation_split_mismatch"
    spec_path.write_bytes(evaluation_bytes(specs["validation"]))
    score = subprocess.check_output(base, timeout=30)
    assert EvaluationReport.model_validate_json(score).partition == "validation"
    assert b"query_ids" not in score and b"rankings" not in score


def test_history_grant_and_sealed_partition_gate_precede_artifact_reads(
    retrieval, monkeypatch
):
    root, _, specs, _, _ = retrieval

    def unreadable(*args, **kwargs):
        raise AssertionError("Unauthorized artifact read")

    monkeypatch.setattr(evaluation_session, "read_regular", unreadable)
    scope = load_scope(root / "apizr.toml", operator_policy(root, store="other"))
    with pytest.raises(AuthorizationDenied, match="operator_history_denied"):
        evaluate_history(scope, specs["validation"])
    scope = load_scope(root / "apizr.toml", operator_policy(root))
    with pytest.raises(EvaluationRefused, match="evaluation_final_test_sealed"):
        evaluate_history(scope, specs["final_test"])


@pytest.mark.parametrize(
    "role,code",
    [
        ("validation-labels.json", "evaluation_split_unavailable"),
        ("validation-rankings.json", "evaluation_artifact_unavailable"),
    ],
)
def test_missing_or_unreadable_inputs_are_refusals(retrieval, monkeypatch, role, code):
    root, _, specs, _, _ = retrieval
    read = evaluation_session.read_regular

    def missing(path, maximum):
        if path.name == role:
            raise FileNotFoundError("private path")
        return read(path, maximum)

    monkeypatch.setattr(evaluation_session, "read_regular", missing)
    scope = load_scope(root / "apizr.toml", operator_policy(root))
    with pytest.raises(EvaluationRefused, match=f"^{code}$"):
        evaluate_history(scope, specs["validation"])


def _repin(record, spec, raw):
    digest = sha256(raw).hexdigest()
    outputs = tuple(
        output.model_copy(update={"digest": digest, "size": len(raw)})
        if output.name == spec.candidate.output
        else output
        for output in record.run.outputs
    )
    observed = record.run.model_copy(update={"outputs": outputs})
    candidate = RunRecord(
        plan=record.plan,
        plan_digest=record.plan_digest,
        run=observed,
        run_digest=run_digest(observed),
    )
    selection = spec.candidate.model_copy(
        update={"digest": digest, "run_digest": candidate.run_digest}
    )
    return candidate, spec.model_copy(update={"candidate": selection})


def test_drifted_split_and_mismatched_artifact_are_refused(retrieval):
    root, record, specs, labels, _ = retrieval
    spec = specs["validation"]
    raw = (root / "validation-rankings.json").read_bytes()
    with pytest.raises(EvaluationRefused, match="evaluation_split_mismatch"):
        evaluate_rankings(
            spec, record, judgments=labels["validation"] + b" ", predictions=raw
        )
    with pytest.raises(EvaluationRefused, match="evaluation_artifact_mismatch"):
        evaluate_rankings(
            spec, record, judgments=labels["validation"], predictions=raw + b" "
        )
    with pytest.raises(EvaluationRefused, match="evaluation_artifact_mismatch"):
        evaluate_rankings(
            specs["final_test"].model_copy(
                update={
                    "partition": "validation",
                    "candidate": specs["final_test"].candidate.model_copy(
                        update={"output": "validation"}
                    ),
                }
            ),
            record,
            judgments=labels["validation"],
            predictions=raw,
        )


def test_reordered_hits_change_all_metrics_and_can_fail_the_criterion(retrieval):
    root, record, specs, labels, _ = retrieval
    spec = specs["validation"]
    predicted = json.loads((root / "validation-rankings.json").read_bytes())
    query_id = sha256(b"quote order stock tax").hexdigest()
    row = next(item for item in predicted["rankings"] if item["query_id"] == query_id)
    row["documents"] = ["pricing.py:discounted", "inventory.py:product", "api.py:quote"]
    raw = json.dumps(predicted).encode()
    observed, approved = _repin(record, spec, raw)
    report = evaluate_rankings(
        approved, observed, judgments=labels["validation"], predictions=raw
    )
    scores = {metric.name: metric for metric in report.metrics}
    assert scores["recall"].value == pytest.approx(2 / 3)
    assert scores["recall"].criterion_met is False
    assert scores["mrr"].value == pytest.approx((0.5 + 2) / 3)
    dcg = 1 / log2(3) + 7 / log2(4)
    ideal = 7 + 3 / log2(3) + 1 / log2(4)
    assert scores["ndcg"].value == pytest.approx((dcg / ideal + 2) / 3)


@pytest.mark.parametrize(
    "damage,code",
    [
        ("fabricated_metric", "evaluation_predictions_invalid"),
        ("duplicate_hit", "evaluation_predictions_invalid"),
        ("missing_query", "evaluation_membership_mismatch"),
        ("other_partition", "evaluation_split_mismatch"),
    ],
)
def test_rejects_bad_candidate_rows_even_if_observed_and_approved(
    retrieval, damage, code
):
    root, record, specs, labels, _ = retrieval
    spec = specs["validation"]
    value = json.loads((root / "validation-rankings.json").read_bytes())
    if damage == "fabricated_metric":
        value["recall_at_1"] = 1.0
    elif damage == "duplicate_hit":
        value["rankings"][0]["documents"].append(value["rankings"][0]["documents"][0])
    elif damage == "missing_query":
        value["rankings"].pop()
    else:
        value["split_digest"] = specs["final_test"].split.digest
    raw = json.dumps(value).encode()
    observed, approved = _repin(record, spec, raw)
    with pytest.raises(EvaluationRefused, match=code):
        evaluate_rankings(
            approved, observed, judgments=labels["validation"], predictions=raw
        )


def test_unjudged_query_is_unknown_and_empty_rankings_are_observed_zero(retrieval):
    root, record, specs, labels, _ = retrieval
    spec = specs["validation"]
    pred = json.loads((root / "validation-rankings.json").read_bytes())
    for ranking in pred["rankings"]:
        ranking["documents"] = []
    data = json.dumps(pred).encode()
    observed, approved = _repin(record, spec, data)
    zero = evaluate_rankings(
        approved, observed, judgments=labels["validation"], predictions=data
    )
    assert all(m.value == 0 and m.state == "measured" for m in zero.metrics)
    judgments = json.loads(labels["validation"])
    judgments["queries"][0]["relevant"] = []
    label_bytes = json.dumps(judgments).encode()
    digest = sha256(label_bytes).hexdigest()
    splits = tuple(
        s.model_copy(update={"digest": digest}) if s.role == "validation" else s
        for s in spec.splits
    )
    pred["split_digest"] = digest
    data = json.dumps(pred).encode()
    observed, approved = _repin(
        record, spec.model_copy(update={"splits": splits}), data
    )
    unknown = evaluate_rankings(
        approved, observed, judgments=label_bytes, predictions=data
    )
    assert all(
        m.value is None and m.state == "unknown" and m.criterion_met is None
        for m in unknown.metrics
    )
    assert unknown.diagnostics == ("evaluation_relevance_unknown",)


def _single_label(record, spec, labels, ranked):
    """Relabel the validation split as one-label classification and pin predictions."""
    ids = spec.split.query_ids
    judgments = {
        "schema_version": "apizr.ranking-judgments/v1",
        "queries": [
            {"query_id": query, "relevant": [{"document": label, "grade": 1}]}
            for query, label in zip(ids, labels, strict=True)
        ],
    }
    label_bytes = json.dumps(judgments).encode()
    digest = sha256(label_bytes).hexdigest()
    splits = tuple(
        s.model_copy(update={"digest": digest}) if s.role == "validation" else s
        for s in spec.splits
    )
    metrics = (
        RankingMetric(name="recall", k=1),
        RankingMetric(name="macro_f1", k=1, minimum=0.7),
        RankingMetric(name="balanced_accuracy", k=1, minimum=0.7),
    )
    predictions = {
        "schema_version": "apizr.ranked-predictions/v1",
        "split_digest": digest,
        "rankings": [
            {"query_id": query, "documents": documents}
            for query, documents in zip(ids, ranked, strict=True)
        ],
    }
    data = json.dumps(predictions).encode()
    observed, approved = _repin(
        record, spec.model_copy(update={"splits": splits, "metrics": metrics}), data
    )
    return evaluate_rankings(
        approved, observed, judgments=label_bytes, predictions=data
    )


def test_classification_metrics_score_top_labels_over_the_whole_split(retrieval):
    _, record, specs, _, _ = retrieval
    spec = specs["validation"]
    labels = ("googie", "googie", "other")
    report = _single_label(
        record, spec, labels, (["googie", "other"], ["other", "googie"], ["other"])
    )
    scores = {metric.name: metric for metric in report.metrics}
    assert scores["recall"].value == pytest.approx(2 / 3)
    # googie: 1 hit of 2, claimed once; other: 1 hit of 1, claimed twice.
    assert scores["macro_f1"].value == pytest.approx(2 / 3)
    assert scores["macro_f1"].criterion_met is False
    assert scores["balanced_accuracy"].value == pytest.approx((1 / 2 + 1) / 2)
    assert scores["balanced_accuracy"].criterion_met is True
    # An unexpected predicted label lowers macro F1; an empty ranking only misses.
    report = _single_label(record, spec, labels, (["googie"], ["art_deco"], []))
    scores = {metric.name: metric for metric in report.metrics}
    assert scores["macro_f1"].value == pytest.approx((2 / 3 + 0 + 0) / 3)
    assert scores["balanced_accuracy"].value == pytest.approx((1 / 2 + 0) / 2)


def test_classification_metrics_require_top_label_and_single_label_judgments(
    retrieval,
):
    root, record, specs, labels, _ = retrieval
    with pytest.raises(ValidationError, match="evaluation_classification_k_invalid"):
        RankingMetric(name="macro_f1", k=3)
    spec = specs["validation"]
    spec = spec.model_copy(
        update={"metrics": (*spec.metrics, RankingMetric(name="macro_f1", k=1))}
    )
    raw = (root / "validation-rankings.json").read_bytes()
    observed, approved = _repin(record, spec, raw)
    with pytest.raises(EvaluationRefused, match="evaluation_single_label_required"):
        evaluate_rankings(
            approved, observed, judgments=labels["validation"], predictions=raw
        )


def test_spec_refuses_overlap_and_explicit_version_is_required(retrieval):
    _, _, specs, _, _ = retrieval
    spec = specs["validation"]
    with pytest.raises(EvaluationRefused, match="evaluation_spec_invalid"):
        read_evaluation_spec(
            evaluation_bytes(spec).replace(b'"schema_version":', b'"missing_version":')
        )
    splits = tuple(
        item.model_copy(update={"query_ids": (spec.split.query_ids[0],)})
        if item.role == "training"
        else item
        for item in spec.splits
    )
    with pytest.raises(ValidationError, match="evaluation_split_overlap"):
        EvaluationSpec.model_validate(spec.model_copy(update={"splits": splits}))


@pytest.mark.parametrize(
    "name,model",
    [
        ("evaluation-spec", EvaluationSpec),
        ("evaluation-report", EvaluationReport),
        ("ranking-judgments", RankingJudgments),
        ("ranked-predictions", RankedPredictions),
    ],
)
def test_exported_schemas_match_python_contracts(name, model):
    saved = json.loads((ROOT / "specs" / f"apizr-{name}-v1.schema.json").read_bytes())
    Draft202012Validator.check_schema(saved)
    assert saved == model.model_json_schema()
