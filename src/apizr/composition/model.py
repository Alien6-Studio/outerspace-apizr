"""Versioned workflow and operator review contracts."""

import json
import keyword
import sys
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import ConfigDict, Field, field_validator, model_validator

from apizr.capabilities.model import Digest
from apizr.capabilities.types import ValueModel
from apizr.contracts.application import dependency_pins
from apizr.contracts.json_budget import preflight_json
from apizr.extension_runtime.protocol import unique_object
from apizr.workspace.files import read_regular

MAX_STEPS = 16
MAX_PLAN_BYTES = 64 * 1024
MAX_BINDINGS_BYTES = 256 * 1024
Identifier = Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]{0,62}$")]
Module = Annotated[
    str, Field(pattern=r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$", max_length=255)
]
ScalarType = Literal["string", "integer", "boolean"]
PythonScalar = type[str] | type[int] | type[bool]
PYTHON_TYPES: dict[ScalarType, PythonScalar] = {
    "string": str,
    "integer": int,
    "boolean": bool,
}


class StrictDocument(ValueModel):
    model_config = ConfigDict(strict=True)


class Argument(StrictDocument):
    parameter: Identifier
    value: Annotated[str, Field(max_length=4096)] | int | bool


class Call(StrictDocument):
    descriptor_id: Digest
    descriptor_sha256: Digest
    parameter: Identifier
    constants: Annotated[tuple[Argument, ...], Field(max_length=8)] = ()

    @model_validator(mode="after")
    def unique_arguments(self) -> Self:
        names = {item.parameter for item in self.constants}
        if len(names) != len(self.constants) or self.parameter in names:
            raise ValueError("composition_duplicate_argument")
        return self


class Step(Call):
    source: Annotated[str, Field(pattern=r"^(?:request|step-[1-9][0-9]?)$")]


class CompositionPlan(StrictDocument):
    schema_version: Literal["apizr.composition-plan/v1"]
    entrypoint: Identifier
    input_type: ScalarType
    output_type: ScalarType
    steps: Annotated[tuple[Step, ...], Field(min_length=2, max_length=MAX_STEPS)]

    @field_validator("entrypoint")
    @classmethod
    def callable_name(cls, value: str) -> str:
        if keyword.iskeyword(value) or value.startswith("_"):
            raise ValueError("composition_entrypoint_invalid")
        return value

    @model_validator(mode="after")
    def linear_dataflow(self) -> Self:
        if len({step.descriptor_id.value for step in self.steps}) != len(self.steps):
            raise ValueError("composition_duplicate_step")
        for position, step in enumerate(self.steps):
            expected = "request" if position == 0 else f"step-{position}"
            if step.source != expected:
                raise ValueError("composition_step_source_invalid")
        return self


class ReviewedBinding(Call):
    """An operator review of one exact call, including its fixed arguments."""

    module: Module
    pin: str
    wheel_sha256: Digest
    effects: Literal["pure"]

    @field_validator("module")
    @classmethod
    def import_name(cls, name: str) -> str:
        parts = name.split(".")
        if (
            not name.isascii()
            or parts[0] in sys.stdlib_module_names
            or any(keyword.iskeyword(part) for part in parts)
        ):
            raise ValueError("composition_module_invalid")
        return name

    @field_validator("pin")
    @classmethod
    def exact_pin(cls, value: str) -> str:
        return dependency_pins((value,))[0]


class ReviewedBindings(StrictDocument):
    schema_version: Literal["apizr.composition-bindings/v1"]
    bindings: Annotated[
        tuple[ReviewedBinding, ...], Field(min_length=2, max_length=256)
    ]

    @model_validator(mode="after")
    def unique_review(self) -> Self:
        if len({item.descriptor_id.value for item in self.bindings}) != len(
            self.bindings
        ):
            raise ValueError("composition_duplicate_binding")
        return self


def _document(path: Path, limit: int) -> bytes:
    raw = read_regular(path, limit)
    preflight_json(raw, max_bytes=limit, max_depth=12, max_nodes=16384)
    json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    return raw


def load_plan(path: Path) -> CompositionPlan:
    return CompositionPlan.model_validate_json(_document(path, MAX_PLAN_BYTES))


def load_bindings(path: Path) -> ReviewedBindings:
    return ReviewedBindings.model_validate_json(_document(path, MAX_BINDINGS_BYTES))
