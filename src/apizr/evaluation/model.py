"""Versioned contracts for computing retrieval quality from retained evidence."""

from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from apizr.contracts.distribution import Digest
from apizr.experiments.model import ExperimentValue, Name, Reference, ordered_evidence

MAX_QUERIES = 1024
MAX_RANK = 100
MAX_METRICS = 24
SplitRole = Literal["training", "validation", "final_test"]
ScoringRole = Literal["validation", "final_test"]
MetricName = Literal["recall", "mrr", "ndcg", "macro_f1", "balanced_accuracy"]
# Set-level metrics over the top-ranked document of single-label queries.
CLASSIFICATION_METRICS = frozenset({"macro_f1", "balanced_accuracy"})
UnitScore = Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class DatasetSplit(ExperimentValue):
    """Pinned judgments and exact membership for one independent partition."""

    role: SplitRole
    digest: Digest
    query_ids: Annotated[
        tuple[Digest, ...], Field(min_length=1, max_length=MAX_QUERIES)
    ]
    reference: Reference | None = None

    @field_validator("query_ids")
    @classmethod
    def unique_queries(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return ordered_evidence(values, lambda value: value)

    @model_validator(mode="after")
    def validation_file_only(self) -> Self:
        if (self.role == "validation") != (self.reference is not None):
            raise ValueError("evaluation_split_reference_invalid")
        return self


class CandidateArtifact(ExperimentValue):
    """Exact ranked output of an approved, successful Experiment Run."""

    run_digest: Digest
    output: Name
    digest: Digest


class RankingMetric(ExperimentValue):
    name: MetricName
    k: Annotated[int, Field(ge=1, le=MAX_RANK)]
    minimum: UnitScore | None = None

    @model_validator(mode="after")
    def classification_reads_top_label(self) -> Self:
        if self.name in CLASSIFICATION_METRICS and self.k != 1:
            raise ValueError("evaluation_classification_k_invalid")
        return self


class EvaluationSpec(ExperimentValue):
    """Operator-selected artifact, partition membership and predeclared criteria."""

    schema_version: Literal["apizr.evaluation-spec/v1"] = "apizr.evaluation-spec/v1"
    candidate: CandidateArtifact
    partition: ScoringRole = "validation"
    splits: Annotated[tuple[DatasetSplit, ...], Field(min_length=3, max_length=3)]
    metrics: Annotated[
        tuple[RankingMetric, ...], Field(min_length=1, max_length=MAX_METRICS)
    ]

    @field_validator("splits")
    @classmethod
    def unique_roles(cls, values: tuple[DatasetSplit, ...]) -> tuple[DatasetSplit, ...]:
        return ordered_evidence(values, lambda value: value.role)

    @field_validator("metrics")
    @classmethod
    def unique_metrics(
        cls, values: tuple[RankingMetric, ...]
    ) -> tuple[RankingMetric, ...]:
        return ordered_evidence(values, lambda value: (value.name, f"{value.k:03d}"))

    @model_validator(mode="after")
    def disjoint_splits(self) -> Self:
        if len({split.digest for split in self.splits}) != len(self.splits):
            raise ValueError("evaluation_split_digest_reused")
        members = [query for split in self.splits for query in split.query_ids]
        if len(set(members)) != len(members):
            raise ValueError("evaluation_split_overlap")
        return self

    @property
    def split(self) -> DatasetSplit:
        return next(split for split in self.splits if split.role == self.partition)


class Relevance(ExperimentValue):
    document: Name
    grade: Annotated[int, Field(ge=1, le=3)]


class QueryJudgments(ExperimentValue):
    query_id: Digest
    relevant: Annotated[tuple[Relevance, ...], Field(max_length=128)]

    @field_validator("relevant")
    @classmethod
    def unique_documents(cls, values: tuple[Relevance, ...]) -> tuple[Relevance, ...]:
        return ordered_evidence(values, lambda value: value.document)


class RankingJudgments(ExperimentValue):
    schema_version: Literal["apizr.ranking-judgments/v1"] = "apizr.ranking-judgments/v1"
    queries: Annotated[
        tuple[QueryJudgments, ...], Field(min_length=1, max_length=MAX_QUERIES)
    ]

    @field_validator("queries")
    @classmethod
    def unique_queries(
        cls, values: tuple[QueryJudgments, ...]
    ) -> tuple[QueryJudgments, ...]:
        return ordered_evidence(values, lambda value: value.query_id)


class QueryRanking(ExperimentValue):
    query_id: Digest
    documents: Annotated[tuple[Name, ...], Field(max_length=MAX_RANK)]

    @field_validator("documents")
    @classmethod
    def unique_ranked_documents(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        if len(set(values)) != len(values):
            raise ValueError("evaluation_duplicate_ranked_document")
        return values


class RankedPredictions(ExperimentValue):
    schema_version: Literal["apizr.ranked-predictions/v1"] = (
        "apizr.ranked-predictions/v1"
    )
    split_digest: Digest
    rankings: Annotated[
        tuple[QueryRanking, ...], Field(min_length=1, max_length=MAX_QUERIES)
    ]

    @field_validator("rankings")
    @classmethod
    def unique_queries(
        cls, values: tuple[QueryRanking, ...]
    ) -> tuple[QueryRanking, ...]:
        return ordered_evidence(values, lambda value: value.query_id)


class MetricResult(RankingMetric):
    state: Literal["measured", "unknown"]
    value: UnitScore | None = None
    criterion_met: bool | None = None

    @model_validator(mode="after")
    def observed_value(self) -> Self:
        if (self.state == "measured") != (self.value is not None):
            raise ValueError("evaluation_metric_state_invalid")
        expected = (
            self.value >= self.minimum
            if self.value is not None and self.minimum is not None
            else None
        )
        if self.criterion_met != expected:
            raise ValueError("evaluation_criterion_invalid")
        return self


class EvaluationReport(ExperimentValue):
    schema_version: Literal["apizr.evaluation-report/v1"] = "apizr.evaluation-report/v1"
    spec_digest: Digest
    run_digest: Digest
    plan_digest: Digest
    candidate_digest: Digest
    partition: ScoringRole
    split_digest: Digest
    query_count: Annotated[int, Field(ge=1, le=MAX_QUERIES)]
    metrics: Annotated[
        tuple[MetricResult, ...], Field(min_length=1, max_length=MAX_METRICS)
    ]
    diagnostics: tuple[Literal["evaluation_relevance_unknown"], ...] = Field(
        default=(), max_length=1
    )

    @field_validator("metrics")
    @classmethod
    def unique_metrics(
        cls, values: tuple[MetricResult, ...]
    ) -> tuple[MetricResult, ...]:
        return ordered_evidence(values, lambda value: (value.name, f"{value.k:03d}"))

    @model_validator(mode="after")
    def diagnostic_matches_scores(self) -> Self:
        expected = "unknown" if self.diagnostics else "measured"
        if any(metric.state != expected for metric in self.metrics):
            raise ValueError("evaluation_report_state_invalid")
        return self
