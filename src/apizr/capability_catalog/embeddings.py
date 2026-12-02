"""Versioned numeric exchange with explicitly selected external embedding providers."""

import math
from collections.abc import Iterable
from pathlib import Path
from typing import Annotated, Literal, Self, TypeVar

from pydantic import ConfigDict, Field, model_validator

from apizr.capabilities.model import Digest
from apizr.capabilities.types import ValueModel
from apizr.contracts.json import encode
from apizr.contracts.json_budget import preflight_json
from apizr.repository.serialization import canonical_bytes
from apizr.workspace.files import read_regular

from .model import Commit, RepositoryDescriptors
from .search import descriptor_text

MAX_EMBEDDING_BYTES = 32 * 1024 * 1024
MAX_EMBEDDING_DOCUMENTS = 2048
MAX_DIMENSIONS = 2048
T = TypeVar("T", bound="Exchange")
Vector = Annotated[
    tuple[Annotated[float, Field(ge=-1.000001, le=1.000001)], ...],
    Field(min_length=1, max_length=MAX_DIMENSIONS),
]


class SemanticRefused(ValueError):
    """Fixed refusal code for an invalid semantic input."""


class Exchange(ValueModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)


class EmbeddingProvider(Exchange):
    schema_version: Literal["apizr.embedding-provider/v1"] = (
        "apizr.embedding-provider/v1"
    )
    id: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
    model: Annotated[
        str,
        Field(
            pattern=r"^[A-Za-z0-9_][A-Za-z0-9_.-]*(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)+$",
            max_length=255,
        ),
    ]
    revision: Commit
    weights_sha256: Digest
    snapshot_sha256: Digest
    dimensions: Annotated[int, Field(ge=1, le=MAX_DIMENSIONS)]
    normalization: Literal["l2"] = "l2"
    text_format: Literal["apizr.capability-text/v1"] = "apizr.capability-text/v1"
    max_batch_size: Annotated[int, Field(ge=1, le=64)]
    query_latency_budget_ms: Annotated[int, Field(ge=1, le=120000)]


class EmbeddingProfile(Exchange):
    schema_version: Literal["apizr.embedding-profile/v1"]
    provider: EmbeddingProvider
    document_bank_sha256: Digest


class DocumentIdentity(Exchange):
    id: Digest
    descriptor_sha256: Digest


class DocumentText(DocumentIdentity):
    text: Annotated[str, Field(min_length=1, max_length=8192)]

    @property
    def text_digest(self) -> Digest:
        return Digest.of_bytes(self.text.encode("utf-8"))


class EmbeddingInput(Exchange):
    schema_version: Literal["apizr.embedding-input/v1"]
    documents: Annotated[
        tuple[DocumentText, ...],
        Field(min_length=1, max_length=MAX_EMBEDDING_DOCUMENTS),
    ]

    @model_validator(mode="after")
    def ordered(self) -> Self:
        ids = tuple(item.id.value for item in self.documents)
        if ids != tuple(sorted(set(ids))):
            raise SemanticRefused("semantic_document_order_invalid")
        return self


def _validate_vector(vector: Vector, dimensions: int) -> None:
    if len(vector) != dimensions or not math.isclose(
        math.fsum(value * value for value in vector), 1.0, rel_tol=0.0, abs_tol=0.0001
    ):
        raise SemanticRefused("semantic_vector_invalid")


class DocumentEmbedding(DocumentIdentity):
    text_sha256: Digest
    vector: Vector


class DocumentEmbeddings(Exchange):
    schema_version: Literal["apizr.document-embeddings/v1"]
    provider: EmbeddingProvider
    documents: Annotated[
        tuple[DocumentEmbedding, ...],
        Field(min_length=1, max_length=MAX_EMBEDDING_DOCUMENTS),
    ]

    @model_validator(mode="after")
    def vectors(self) -> Self:
        ids = tuple(item.id.value for item in self.documents)
        if ids != tuple(sorted(set(ids))):
            raise SemanticRefused("semantic_document_order_invalid")
        for item in self.documents:
            _validate_vector(item.vector, self.provider.dimensions)
        return self


class QueryEmbedding(Exchange):
    schema_version: Literal["apizr.query-embedding/v1"]
    provider: EmbeddingProvider
    query_sha256: Digest
    vector: Vector
    observed_latency_ms: Annotated[float, Field(ge=0, le=120000)]

    @model_validator(mode="after")
    def compatible(self) -> Self:
        _validate_vector(self.vector, self.provider.dimensions)
        if self.observed_latency_ms > self.provider.query_latency_budget_ms:
            raise SemanticRefused("semantic_query_latency_budget")
        return self


def project_input(repositories: Iterable[RepositoryDescriptors]) -> EmbeddingInput:
    descriptors = (item for group in repositories for item in group.descriptors)
    documents = []
    for item in descriptors:
        if len(documents) == MAX_EMBEDDING_DOCUMENTS:
            raise SemanticRefused("semantic_document_limit")
        documents.append(
            DocumentText(
                id=item.id,
                descriptor_sha256=Digest.of_bytes(canonical_bytes(item)),
                text=descriptor_text(item),
            )
        )
    return EmbeddingInput(
        schema_version="apizr.embedding-input/v1",
        documents=tuple(sorted(documents, key=lambda item: item.id.value)),
    )


def exchange_bytes(value: Exchange) -> bytes:
    return encode(value.model_dump(mode="json"), MAX_EMBEDDING_BYTES)


def read_exchange(path: Path, model: type[T], *, expected: Digest | None = None) -> T:
    limit = (
        MAX_EMBEDDING_BYTES
        if model in (DocumentEmbeddings, EmbeddingInput)
        else 128 * 1024
    )
    raw = read_regular(path, limit)
    if expected is not None and Digest.of_bytes(raw) != expected:
        raise SemanticRefused("semantic_document_bank_digest_mismatch")
    preflight_json(raw, max_bytes=limit, max_depth=12, max_nodes=5_000_000)
    parsed = model.model_validate_json(raw, strict=True)
    if exchange_bytes(parsed) != raw:
        raise SemanticRefused("semantic_noncanonical_exchange")
    return parsed
