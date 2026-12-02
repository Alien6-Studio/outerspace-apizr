"""Deterministic lexical lookup over already authorized descriptors."""

import math
import re
from collections import Counter
from collections.abc import Iterable
from heapq import nsmallest
from typing import Annotated

from pydantic import Field

from apizr.capabilities.types import ValueModel
from apizr.readiness import State

from .model import CapabilityDescriptor, Commit, RepositoryDescriptors

_CAMEL = re.compile(r"([a-z0-9])([A-Z])")
_TOKEN = re.compile(r"[^\W_]+")


class SearchQuery(ValueModel):
    text: Annotated[str, Field(max_length=256)] = ""
    repository: Annotated[str, Field(max_length=4096)] | None = None
    commit: Commit | None = None
    subdir: Annotated[str, Field(max_length=1024)] | None = None
    local_id: Annotated[str, Field(max_length=1024)] | None = None
    id: Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")] | None = None
    readiness: State | None = None
    limit: Annotated[int, Field(ge=1, le=100)] = 20


class SearchHit(ValueModel):
    descriptor: CapabilityDescriptor
    score: float | None = None


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(_CAMEL.sub(r"\1 \2", text).casefold())


def descriptor_text(item: CapabilityDescriptor) -> str:
    signature = item.signature
    fields = [item.span.module, item.span.symbol, item.description or ""]
    for parameter in signature.parameters:
        fields.append(parameter.name)
        if parameter.annotation is not None:
            fields.append(parameter.annotation.declared)
    if signature.returns.annotation is not None:
        fields.append(signature.returns.annotation.declared)
    return " ".join(fields)[:8192]


def _eligible(
    repositories: Iterable[RepositoryDescriptors], query: SearchQuery
) -> Iterable[CapabilityDescriptor]:
    for group in repositories:
        rev = group.revision
        if (
            query.repository is not None
            and rev.repository != query.repository
            or query.commit is not None
            and rev.commit != query.commit
            or query.subdir is not None
            and rev.subdir != query.subdir
        ):
            continue
        for item in group.descriptors:
            if (
                (query.id is None or item.id.value == query.id)
                and (query.local_id is None or item.local_id == query.local_id)
                and (
                    query.readiness is None
                    or item.repository_readiness == query.readiness
                )
            ):
                yield item


def search(
    repositories: Iterable[RepositoryDescriptors], query: SearchQuery
) -> tuple[SearchHit, ...]:
    query = SearchQuery.model_validate(query.model_dump(mode="json"))
    candidates = _eligible(repositories, query)
    if not query.text.strip():
        return tuple(
            SearchHit(descriptor=item)
            for item in nsmallest(
                query.limit,
                candidates,
                key=lambda item: (*item.revision.slot, item.local_id),
            )
        )
    scores = lexical_scores(candidates, query.text)
    return tuple(
        SearchHit(descriptor=item, score=score)
        for score, item in nsmallest(
            query.limit, scores, key=lambda pair: (-pair[0], pair[1].id.value)
        )
    )


def lexical_scores(
    candidates: Iterable[CapabilityDescriptor], text: str
) -> list[tuple[float, CapabilityDescriptor]]:
    terms = sorted(set(_tokens(text)))
    if not terms:
        return []
    vectors = []
    frequencies: Counter[str] = Counter()
    num_documents = total_length = 0
    selected = set(terms)
    for item in candidates:
        tokens = _tokens(descriptor_text(item))
        num_documents += 1
        total_length += len(tokens)
        counts = Counter(token for token in tokens if token in selected)
        if counts:
            frequencies.update(counts.keys())
            vectors.append((item, len(tokens), counts))
    if not vectors:
        return []
    mean = total_length / num_documents
    weights = {
        term: math.log1p((num_documents - count + 0.5) / (count + 0.5))
        for term, count in frequencies.items()
    }
    scores = []
    for item, length, counts in vectors:
        normalizer = 1.2 * (0.25 + 0.75 * length / mean)
        score = sum(
            weights[term] * (counts[term] * 2.2) / (counts[term] + normalizer)
            for term in terms
            if term in counts
        )
        scores.append((score, item))
    return scores
