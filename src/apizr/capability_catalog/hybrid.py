"""Score authorized capabilities using validated vectors and existing BM25."""

import math
from collections.abc import Iterable
from typing import Literal

from apizr.capabilities.model import Digest

from .embeddings import (
    DocumentEmbeddings,
    QueryEmbedding,
    SemanticRefused,
    project_input,
)
from .model import RepositoryDescriptors
from .search import SearchHit, SearchQuery, _eligible, lexical_scores

RRF_K = 60


class SemanticHit(SearchHit):
    lexical_score: float | None = None
    semantic_score: float


class SemanticIndex:
    """One fixed, already admitted catalog with a complete companion vector bank."""

    def __init__(
        self, repositories: Iterable[RepositoryDescriptors], bank: DocumentEmbeddings
    ) -> None:
        self._repositories = tuple(repositories)
        expected = project_input(self._repositories).documents
        vectors = bank.documents
        if len(expected) != len(vectors) or any(
            doc.id != row.id
            or doc.descriptor_sha256 != row.descriptor_sha256
            or doc.text_digest != row.text_sha256
            for doc, row in zip(expected, vectors, strict=True)
        ):
            raise SemanticRefused("semantic_catalog_mismatch")
        self._provider = bank.provider
        self._vectors = {row.id.value: row.vector for row in vectors}

    def search(
        self,
        query: SearchQuery,
        embedding: QueryEmbedding,
        *,
        ranking: Literal["hybrid", "semantic"] = "hybrid",
    ) -> tuple[SemanticHit, ...]:
        query = SearchQuery.model_validate(query.model_dump(mode="json"))
        if (
            not query.text.strip()
            or Digest.of_bytes(query.text.encode("utf-8")) != embedding.query_sha256
        ):
            raise SemanticRefused("semantic_query_mismatch")
        if embedding.provider != self._provider:
            raise SemanticRefused("semantic_provider_mismatch")

        candidates = tuple(_eligible(self._repositories, query))
        semantic = sorted(
            (
                (
                    min(
                        1.0,
                        max(
                            -1.0,
                            math.fsum(
                                a * b
                                for a, b in zip(
                                    self._vectors[item.id.value],
                                    embedding.vector,
                                    strict=True,
                                )
                            ),
                        ),
                    ),
                    item,
                )
                for item in candidates
            ),
            key=lambda pair: (-pair[0], pair[1].id.value),
        )
        lexical = sorted(
            lexical_scores(candidates, query.text),
            key=lambda pair: (-pair[0], pair[1].id.value),
        )
        lexical_ranks = {
            item.id.value: (place, score)
            for place, (score, item) in enumerate(lexical, start=1)
        }
        hits = []
        for place, (cosine, item) in enumerate(semantic, start=1):
            lexical_rank, bm25 = lexical_ranks.get(item.id.value, (0, None))
            score = cosine
            if ranking == "hybrid":
                score = 1 / (RRF_K + place)
                if lexical_rank:
                    score += 1 / (RRF_K + lexical_rank)
            hits.append(
                SemanticHit(
                    descriptor=item,
                    score=score,
                    lexical_score=bm25,
                    semantic_score=cosine,
                )
            )
        return tuple(
            sorted(
                hits, key=lambda hit: (-(hit.score or 0.0), hit.descriptor.id.value)
            )[: query.limit]
        )
