"""Operator-selected serving identity and supported execution requirements."""

import keyword
from typing import Annotated, Literal

from pydantic import AfterValidator

from apizr.contracts.distribution import Digest
from apizr.experiments.model import ExperimentValue, Name


def _function(value: str) -> str:
    if not value.isidentifier() or value.startswith("_") or keyword.iskeyword(value):
        raise ValueError("serving_callable_invalid")
    return value


class ServingDeclaration(ExperimentValue):
    schema_version: Literal["apizr.serving/v1"]
    decision_digest: Digest
    source_sha256: Digest
    weights_sha256: Digest
    callable: Annotated[Name, AfterValidator(_function)]
    backend: Literal["direct"]
    lifecycle: Literal["resident"]
    device: Literal["cpu"]
    dependencies: Literal["python-stdlib"]
    cancellation: Literal["request-only"]
