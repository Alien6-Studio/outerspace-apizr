"""Compile the reviewed two-repository composition fixture into REST and MCP."""

import argparse
import io
import json
import keyword
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal, Self

from pydantic import Field, field_validator, model_validator

from apizr.capabilities.model import Digest
from apizr.capabilities.types import ValueModel
from apizr.capability_catalog import CapabilityDescriptor, admitted_repositories
from apizr.contracts.analysis import LocalTarget
from apizr.contracts.application import ApplicationConfig
from apizr.contracts.json import encode
from apizr.contracts.json_budget import preflight_json
from apizr.exposure import ExposurePolicy
from apizr.extension_runtime.protocol import unique_object
from apizr.repository.serialization import canonical_bytes
from apizr.repository_interfaces.output import write_bundle
from apizr.repository_readiness import RepositoryReadinessPolicy
from apizr.workspace.application_dependencies import capture_dependency_wheels
from apizr.workspace.compiler import prepare_exposure, render_bundle
from apizr.workspace.files import absolute_path, read_regular
from apizr.workspace.operator_policy import (
    AnalysisGrant,
    AuthorizationDenied,
    OperatorPolicy,
    load_operator_policy,
)

MAX_PLAN_BYTES = 8192
Identifier = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_]{0,62}$")]


class BooleanArgument(ValueModel):
    parameter: Identifier
    value: bool


class Step(ValueModel):
    descriptor_id: Digest
    descriptor_sha256: Digest
    source: Literal["request", "step-1"]
    parameter: Identifier
    constants: Annotated[tuple[BooleanArgument, ...], Field(max_length=1)] = ()


class CompositionPlan(ValueModel):
    schema_version: Literal["apizr.composition-plan/v1"]
    entrypoint: Identifier
    input_type: Literal["string"]
    output_type: Literal["string"]
    steps: tuple[Step, Step]

    @field_validator("entrypoint")
    @classmethod
    def callable_name(cls, value: str) -> str:
        if keyword.iskeyword(value):
            raise ValueError("Expected a Python function name")
        return value

    @model_validator(mode="after")
    def linear_dataflow(self) -> Self:
        first, second = self.steps
        if (
            first.source != "request"
            or second.source != "step-1"
            or first.descriptor_id == second.descriptor_id
        ):
            raise ValueError(
                "Expected two distinct steps connected request → step 1 → step 2"
            )
        return self


@dataclass(frozen=True)
class ReviewedCallable:
    descriptor_sha256: str
    pin: str
    wheel_sha256: str
    module: str
    symbol: str
    parameter: str
    constants: tuple[BooleanArgument, ...] = ()


# These exact callable and wheel pairs were reviewed for string dataflow.
# In particular, Packaging's NormalizedName is a NewType over str.
REVIEWS = {
    "0c281bc32c1c657a168cf1eeffab7730ad66e20668d896a5ae0b0f832191d20c": ReviewedCallable(
        descriptor_sha256="179761aabe48e2617a0db6cfcb97bf1a037da627e2d68c6606cb4e660365f40b",
        pin="requests==2.34.2",
        wheel_sha256="2a0d60c172f83ac6ab31e4554906c0f3b3588d37b5cb939b1c061f4907e278e0",
        module="requests.utils",
        symbol="unquote_unreserved",
        parameter="uri",
    ),
    "ee6e1bca687fd5f1d0b1e379467722be4a40606cfd6668fe2c64ae900d026819": ReviewedCallable(
        descriptor_sha256="4744173fb73d440707e52bf3c2bb682bd105a2cd12c99d21eda794ac80a78638",
        pin="packaging==26.4",
        wheel_sha256="81383611a09c1bc0b08b76e0fd5829d7c6824c65b27a6aee339da133f4233ea2",
        module="packaging.utils",
        symbol="canonicalize_name",
        parameter="name",
        constants=(BooleanArgument(parameter="validate", value=True),),
    ),
}


def load_plan(path: Path) -> CompositionPlan:
    raw = read_regular(path, MAX_PLAN_BYTES)
    preflight_json(raw, max_bytes=MAX_PLAN_BYTES, max_depth=12, max_nodes=128)
    json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object)
    return CompositionPlan.model_validate_json(raw, strict=True)


def resolve_steps(
    plan: CompositionPlan, index: Path, authority: OperatorPolicy
) -> list[tuple[CapabilityDescriptor, ReviewedCallable]]:
    admitted = {
        item.id.value: item
        for repository in admitted_repositories(index, policy=authority)
        for item in repository.descriptors
    }
    resolved: list[tuple[CapabilityDescriptor, ReviewedCallable]] = []
    for step in plan.steps:
        identifier = step.descriptor_id.value
        descriptor = admitted.get(identifier)
        if descriptor is None:
            raise ValueError("composition_descriptor_unavailable")
        review = REVIEWS.get(identifier)
        if review is None:
            raise ValueError("composition_callable_unreviewed")
        actual = Digest.of_bytes(canonical_bytes(descriptor))
        if actual != step.descriptor_sha256 or actual.value != review.descriptor_sha256:
            raise ValueError("composition_descriptor_digest_mismatch")
        if step.parameter != review.parameter or step.constants != review.constants:
            raise ValueError("composition_argument_contract_mismatch")
        resolved.append((descriptor, review))
    if len({item.revision.repository for item, _ in resolved}) != 2:
        raise ValueError("composition_requires_two_repositories")
    return resolved


def source_bytes(
    plan: CompositionPlan,
    resolved: list[tuple[CapabilityDescriptor, ReviewedCallable]],
) -> bytes:
    imports, calls = [], []
    for position, (step, (_, review)) in enumerate(
        zip(plan.steps, resolved, strict=True), 1
    ):
        alias = f"_step_{position}"
        imports.append(f"from {review.module} import {review.symbol} as {alias}")
        argument = "value" if step.source == "request" else "first_result"
        arguments = [f"{review.parameter}={argument}"]
        arguments.extend(
            f"{item.parameter}={item.value!r}" for item in review.constants
        )
        calls.append(f"{alias}({', '.join(arguments)})")
    return "\n".join(
        (
            *imports,
            "",
            "",
            f"def {plan.entrypoint}(value: str) -> str:",
            '    """Run the reviewed two-step composition."""',
            f"    first_result = {calls[0]}",
            f"    return {calls[1]}",
            "",
        )
    ).encode("utf-8")


def build(
    plan: CompositionPlan,
    index: Path,
    authority: OperatorPolicy,
    wheelhouse: Path,
    output: Path,
) -> None:
    resolved = resolve_steps(plan, index, authority)
    archives: dict[str, bytes] = {}
    wheels = capture_dependency_wheels(
        wheelhouse, tuple(review.pin for _, review in resolved), snapshots=archives
    )
    by_pin = {wheel.pin: wheel for wheel in wheels}
    origins = []
    for descriptor, review in resolved:
        wheel = by_pin[review.pin]
        if (
            wheel.digest.value != review.wheel_sha256
            or review.module not in wheel.modules
        ):
            raise ValueError("composition_wheel_mismatch")
        member = review.module.replace(".", "/") + ".py"
        with zipfile.ZipFile(io.BytesIO(archives[wheel.filename])) as archive:
            if Digest.of_bytes(archive.read(member)) != descriptor.source_digest:
                raise ValueError("composition_wheel_source_mismatch")
        origins.append(
            {
                "descriptor": descriptor.id.model_dump(mode="json"),
                "revision": descriptor.revision.model_dump(mode="json"),
                "source": descriptor.source_path,
                "source_sha256": descriptor.source_digest.value,
                "wheel": wheel.filename,
                "wheel_sha256": wheel.digest.value,
            }
        )

    plan_raw = canonical_bytes(plan)
    source = source_bytes(plan, resolved)
    resources = {
        "composition-plan.json": plan_raw,
        "composition-evidence.json": encode(
            {
                "schema_version": "apizr.composition-evidence/v1",
                "plan_sha256": Digest.of_bytes(plan_raw).value,
                "adapter_sha256": Digest.of_bytes(source).value,
                "origins": origins,
            },
            MAX_PLAN_BYTES,
        ),
    }
    artifacts = dict(resources)
    artifacts.update({f"wheels/{name}": raw for name, raw in archives.items()})
    # The local grant covers only the freshly generated adapter and its evidence.
    with TemporaryDirectory(prefix="apizr-composition-") as temporary:
        root = Path(temporary).resolve()
        (root / "workflow.py").write_bytes(source)
        for name, raw in resources.items():
            (root / name).write_bytes(raw)
        local = OperatorPolicy(
            schema="apizr.operator-policy/v1",
            grants=(
                AnalysisGrant(
                    adapter="repository",
                    operation="analyze",
                    target=LocalTarget(root=str(root)),
                    permissions=("source.analyze",),
                ),
            ),
        )
        prepared = prepare_exposure(
            root,
            operator_policy=local,
            policy=ExposurePolicy.model_validate(
                {
                    "selection": {"include": [f"python:workflow:{plan.entrypoint}"]},
                    "interfaces": ["rest", "mcp"],
                    "execution": {"allowed": ["direct"]},
                    "eligibility": {"allow_conditional": True},
                }
            ),
            application=ApplicationConfig(
                dependencies=tuple(by_pin), resources=tuple(resources)
            ),
            readiness_policy=RepositoryReadinessPolicy.model_validate(
                {"execution": {"modes": ["direct"]}, "dependency_wheels": wheels}
            ),
        )
        retained = replace(prepared, dependency_archives=archives)
        for interface in ("rest", "mcp"):
            bundle = render_bundle(retained, interface=interface)
            artifacts.update(
                {f"{interface}/{name}": raw for name, raw in bundle.items()}
            )
    write_bundle(absolute_path(output), artifacts)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "index", "operator-policy", "wheelhouse", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    try:
        build(
            load_plan(args.plan),
            args.index,
            load_operator_policy(args.operator_policy),
            args.wheelhouse,
            args.output,
        )
    except (AuthorizationDenied, OSError, ValueError) as error:
        parser.exit(1, f"composition refused: {error}\n")
