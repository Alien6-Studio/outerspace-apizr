"""Operator-selected serving identity and supported execution requirements."""

import keyword
from typing import Annotated, Literal

from pydantic import (
    AfterValidator,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

from apizr.contracts.distribution import Digest
from apizr.experiments.model import ExperimentValue, Name, Reference, ordered_evidence

MAX_ASSET_BYTES = 1024**3
MAX_SNAPSHOT_BYTES = 2 * MAX_ASSET_BYTES


def _function(value: str) -> str:
    if not value.isidentifier() or value.startswith("_") or keyword.iskeyword(value):
        raise ValueError("serving_callable_invalid")
    return value


class _ServingIdentity(ExperimentValue):
    decision_digest: Digest
    source_sha256: Digest
    weights_sha256: Digest
    callable: Annotated[Name, AfterValidator(_function)]
    backend: Literal["direct"]
    lifecycle: Literal["resident"]
    device: Literal["cpu"]
    cancellation: Literal["request-only"]


class ServingDeclaration(_ServingIdentity):
    schema_version: Literal["apizr.serving/v1"]
    dependencies: Literal["python-stdlib"]


class ServingAsset(ExperimentValue):
    path: Reference
    evaluation_input: Name
    sha256: Digest
    size: Annotated[int, Field(ge=0, le=MAX_ASSET_BYTES)]


class ServingWheel(ExperimentValue):
    distribution: Annotated[
        str, Field(pattern=r"^[a-z0-9]+(?:-[a-z0-9]+)*$", max_length=128)
    ]
    version: Annotated[str, Field(pattern=r"^[0-9][0-9A-Za-z.!+_-]*$", max_length=64)]
    sha256: Digest


class ServingEnvironment(ExperimentValue):
    system: Literal["Darwin", "Linux"]
    machine: Literal["arm64", "aarch64", "x86_64"]
    python: Annotated[str, Field(pattern=r"^3\.[0-9]{1,2}\.[0-9]{1,3}$")]
    wheels: Annotated[tuple[ServingWheel, ...], Field(min_length=1, max_length=128)]

    @field_validator("wheels")
    @classmethod
    def unique_wheels(
        cls, wheels: tuple[ServingWheel, ...]
    ) -> tuple[ServingWheel, ...]:
        return ordered_evidence(wheels, lambda wheel: wheel.distribution)


class ServingDeclarationV2(_ServingIdentity):
    schema_version: Literal["apizr.serving/v2"]
    weights_path: Reference
    assets: Annotated[tuple[ServingAsset, ...], Field(min_length=1, max_length=128)]
    environment: ServingEnvironment
    minimum_memory_bytes: Annotated[int, Field(gt=0, le=2**53)]

    @field_validator("assets")
    @classmethod
    def unique_paths(cls, assets: tuple[ServingAsset, ...]) -> tuple[ServingAsset, ...]:
        return ordered_evidence(assets, lambda asset: asset.path.casefold())

    @model_validator(mode="after")
    def bound_snapshot(self) -> "ServingDeclarationV2":
        paths = {asset.path.casefold() for asset in self.assets}
        if (
            len({asset.evaluation_input for asset in self.assets}) != len(self.assets)
            or any(
                path[:index] in paths
                for path in paths
                for index, character in enumerate(path)
                if character == "/"
            )
            or sum(asset.size for asset in self.assets) > MAX_SNAPSHOT_BYTES
            or not any(
                asset.path == self.weights_path and asset.sha256 == self.weights_sha256
                for asset in self.assets
            )
        ):
            raise ValueError("serving_snapshot_invalid")
        return self


SERVING_DECLARATION: TypeAdapter[ServingDeclaration | ServingDeclarationV2] = (
    TypeAdapter(
        Annotated[
            ServingDeclaration | ServingDeclarationV2,
            Field(discriminator="schema_version"),
        ]
    )
)
