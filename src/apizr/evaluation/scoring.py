"""Deterministic ranking metrics over immutable judgments and observed predictions."""

import json
from hashlib import sha256
from math import fsum, log2
from typing import TypeVar

from apizr.contracts.json import encode
from apizr.contracts.json_budget import preflight_json
from apizr.evaluation.model import (
    EvaluationReport,
    EvaluationSpec,
    MetricResult,
    RankedPredictions,
    RankingJudgments,
    RankingMetric,
)
from apizr.experiments.model import ExperimentValue, OutputArtifact
from apizr.experiments.serialization import MAX_ARTIFACT_BYTES
from apizr.experiments.store import Record, validate_record
from apizr.extension_runtime.protocol import unique_object

T = TypeVar("T", bound=ExperimentValue)
MAX_EVALUATION_BYTES = MAX_ARTIFACT_BYTES


class EvaluationRefused(ValueError):
    """A stable diagnostic that can be presented without exposing its input."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


def _read(data: bytes, model: type[T], code: str) -> T:
    try:
        text = preflight_json(
            data, max_bytes=MAX_EVALUATION_BYTES, max_nodes=700_000, max_depth=16
        )
        decoded = json.loads(text, object_pairs_hook=unique_object)
        if not isinstance(decoded, dict) or "schema_version" not in decoded:
            raise ValueError
        return model.model_validate_json(text)
    except (ValueError, RecursionError):
        raise EvaluationRefused(code) from None


def read_evaluation_spec(data: bytes) -> EvaluationSpec:
    return _read(data, EvaluationSpec, "evaluation_spec_invalid")


def evaluation_bytes(spec: EvaluationSpec | EvaluationReport) -> bytes:
    value = type(spec).model_validate(spec)
    return encode(value.model_dump(mode="json"), MAX_EVALUATION_BYTES)


def candidate_artifact(spec: EvaluationSpec, record: Record) -> OutputArtifact:
    """Select the approved, observed output without reading any paths from it."""
    spec = EvaluationSpec.model_validate(spec)
    record = validate_record(record)
    if record.run_digest != spec.candidate.run_digest:
        raise EvaluationRefused("evaluation_run_mismatch")
    if record.run.status != "success":
        raise EvaluationRefused("evaluation_run_unsuccessful")
    for output in record.run.outputs:
        if output.name == spec.candidate.output:
            if output.digest != spec.candidate.digest:
                raise EvaluationRefused("evaluation_artifact_mismatch")
            return output
    raise EvaluationRefused("evaluation_artifact_missing")


def _dcg(grades: list[int]) -> float:
    return fsum((2**grade - 1) / log2(rank + 2) for rank, grade in enumerate(grades))


def _score(
    metric: RankingMetric, relevant: dict[str, int], ranked: tuple[str, ...]
) -> float:
    grades = [relevant.get(document, 0) for document in ranked[: metric.k]]
    if metric.name == "recall":
        return sum(grade > 0 for grade in grades) / len(relevant)
    if metric.name == "mrr":
        return next((1.0 / rank for rank, grade in enumerate(grades, 1) if grade), 0.0)
    ideal = sorted(relevant.values(), reverse=True)[: metric.k]
    return min(1.0, _dcg(grades) / _dcg(ideal))


def evaluate_rankings(
    spec: EvaluationSpec, record: Record, *, judgments: bytes, predictions: bytes
) -> EvaluationReport:
    """Compute a bounded, reproducible report from bytes supplied by a trusted caller."""
    spec = EvaluationSpec.model_validate(spec)
    output = candidate_artifact(spec, record)
    split = spec.split
    if len(judgments) > MAX_EVALUATION_BYTES or len(predictions) > MAX_EVALUATION_BYTES:
        raise EvaluationRefused("evaluation_input_too_large")
    if sha256(judgments).hexdigest() != split.digest:
        raise EvaluationRefused("evaluation_split_mismatch")
    if sha256(predictions).hexdigest() != output.digest or (
        output.size is not None and output.size != len(predictions)
    ):
        raise EvaluationRefused("evaluation_artifact_mismatch")
    ranked = _read(predictions, RankedPredictions, "evaluation_predictions_invalid")
    expected = _read(judgments, RankingJudgments, "evaluation_judgments_invalid")
    if ranked.split_digest != split.digest:
        raise EvaluationRefused("evaluation_split_mismatch")
    if (
        tuple(row.query_id for row in expected.queries) != split.query_ids
        or tuple(row.query_id for row in ranked.rankings) != split.query_ids
    ):
        raise EvaluationRefused("evaluation_membership_mismatch")
    paired = tuple(
        ({item.document: item.grade for item in row.relevant}, ranking.documents)
        for row, ranking in zip(expected.queries, ranked.rankings, strict=True)
    )
    unknown = any(not relevant for relevant, _ in paired)
    results = []
    for metric in spec.metrics:
        value = (
            fsum(_score(metric, relevant, ranking) for relevant, ranking in paired)
            / len(paired)
            if not unknown
            else None
        )
        results.append(
            MetricResult(
                name=metric.name,
                k=metric.k,
                minimum=metric.minimum,
                state="unknown" if unknown else "measured",
                value=value,
                criterion_met=value >= metric.minimum
                if value is not None and metric.minimum is not None
                else None,
            )
        )
    return EvaluationReport(
        spec_digest=sha256(evaluation_bytes(spec)).hexdigest(),
        run_digest=record.run_digest,
        plan_digest=record.plan_digest,
        candidate_digest=output.digest,
        partition=spec.partition,
        split_digest=split.digest,
        query_count=len(paired),
        metrics=tuple(results),
        diagnostics=("evaluation_relevance_unknown",) if unknown else (),
    )
