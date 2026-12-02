"""Bind reviewed catalog entries and render ordinary Python, REST and MCP."""

import ast
import io
import keyword
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path
from tempfile import TemporaryDirectory

from apizr.capabilities.model import Digest, ExecutionForm
from apizr.capability_catalog import CapabilityDescriptor, admitted_repositories
from apizr.contracts.analysis import LocalTarget
from apizr.contracts.application import ApplicationConfig
from apizr.contracts.dependencies import DependencyWheel
from apizr.contracts.json import encode
from apizr.exposure import ExposurePolicy
from apizr.readiness import State
from apizr.repository.serialization import canonical_bytes
from apizr.repository_interfaces.output import write_bundle
from apizr.repository_readiness import RepositoryReadinessPolicy
from apizr.workspace.application_dependencies import capture_dependency_wheels
from apizr.workspace.compiler import prepare_exposure, render_bundle
from apizr.workspace.files import absolute_path
from apizr.workspace.operator_policy import AnalysisGrant, OperatorPolicy

from .model import (
    MAX_BINDINGS_BYTES,
    PYTHON_TYPES,
    CompositionPlan,
    PythonScalar,
    ReviewedBinding,
    ReviewedBindings,
)


@dataclass(frozen=True)
class ResolvedStep:
    descriptor: CapabilityDescriptor
    review: ReviewedBinding


@dataclass(frozen=True)
class BoundStep:
    source: ResolvedStep
    wheel: DependencyWheel
    return_type: PythonScalar


def _resolve(
    plan: CompositionPlan,
    bindings: ReviewedBindings,
    index: Path,
    authority: OperatorPolicy,
) -> list[ResolvedStep]:
    admitted = {
        item.id.value: item
        for repository in admitted_repositories(index, policy=authority)
        for item in repository.descriptors
    }
    reviews = {item.descriptor_id.value: item for item in bindings.bindings}
    resolved: list[ResolvedStep] = []
    for step in plan.steps:
        identifier = step.descriptor_id.value
        descriptor = admitted.get(identifier)
        if descriptor is None:
            raise ValueError("composition_descriptor_unavailable")
        review = reviews.get(identifier)
        if review is None:
            raise ValueError("composition_callable_unreviewed")
        actual = Digest.of_bytes(canonical_bytes(descriptor))
        if actual != step.descriptor_sha256 or actual != review.descriptor_sha256:
            raise ValueError("composition_descriptor_digest_mismatch")
        supplied = {
            item.parameter: (type(item.value), item.value) for item in step.constants
        }
        approved = {
            item.parameter: (type(item.value), item.value) for item in review.constants
        }
        if step.parameter != review.parameter or supplied != approved:
            raise ValueError("composition_argument_contract_mismatch")
        if (
            descriptor.execution != ExecutionForm.SYNC
            or descriptor.repository_readiness
            not in {
                State.READY,
                State.CONDITIONAL,
            }
        ):
            raise ValueError("composition_callable_ineligible")
        resolved.append(ResolvedStep(descriptor, review))
    if len({item.descriptor.revision.repository for item in resolved}) < 2:
        raise ValueError("composition_requires_two_repositories")
    return resolved


def _annotation_type(annotation: ast.expr | None) -> PythonScalar | None:
    return next(
        (
            kind
            for kind in PYTHON_TYPES.values()
            if isinstance(annotation, ast.Name) and annotation.id == kind.__name__
        ),
        None,
    )


def _return_type(
    annotation: ast.expr | None, module: ast.Module
) -> PythonScalar | None:
    direct = _annotation_type(annotation)
    if direct is not None or not isinstance(annotation, ast.Name):
        return direct
    imports_newtype = any(
        isinstance(node, ast.ImportFrom)
        and node.level == 0
        and node.module == "typing"
        and any(
            alias.name == "NewType" and alias.asname is None for alias in node.names
        )
        for node in module.body
    )
    if not imports_newtype:
        return None
    aliases = [
        node.value
        for node in module.body
        if isinstance(node, ast.Assign)
        and len(node.targets) == 1
        and isinstance(node.targets[0], ast.Name)
        and node.targets[0].id == annotation.id
    ]
    if len(aliases) != 1:
        return None
    match aliases[0]:
        case ast.Call(
            func=ast.Name(id="NewType"),
            args=[ast.Constant(value=name), base],
            keywords=[],
        ) if name == annotation.id:
            return _annotation_type(base)
    return None


def _signature(raw: bytes, entry: ResolvedStep, incoming: PythonScalar) -> PythonScalar:
    # The wheel member has already matched the reviewed Git source byte for byte.
    module = ast.parse(raw)
    descriptor, review = entry.descriptor, entry.review
    symbol = descriptor.span.symbol
    functions = [
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == symbol
    ]
    if (
        not symbol.isascii()
        or not symbol.isidentifier()
        or keyword.iskeyword(symbol)
        or len(functions) != 1
    ):
        raise ValueError("composition_callable_shape_unsupported")
    (function,) = functions
    args = function.args
    if (
        function.lineno != descriptor.span.line
        or function.decorator_list
        or args.posonlyargs
        or args.vararg
        or args.kwarg
    ):
        raise ValueError("composition_callable_shape_unsupported")
    parameters = args.args + args.kwonlyargs
    defaults = (
        [None] * (len(args.args) - len(args.defaults))
        + args.defaults
        + args.kw_defaults
    )
    supplied = {
        review.parameter: incoming,
        **{item.parameter: type(item.value) for item in review.constants},
    }
    for param, default in zip(parameters, defaults, strict=True):
        if param.arg in supplied:
            if _annotation_type(param.annotation) is not supplied.pop(param.arg):
                raise ValueError("composition_argument_type_mismatch")
        elif not isinstance(default, ast.Constant):
            raise ValueError("composition_unbound_argument")
    if supplied:
        raise ValueError("composition_unknown_argument")
    result = _return_type(function.returns, module)
    if result is None:
        raise ValueError("composition_return_type_unsupported")
    return result


def _bind(
    plan: CompositionPlan, resolved: list[ResolvedStep], wheelhouse: Path
) -> tuple[list[BoundStep], tuple[DependencyWheel, ...], dict[str, bytes]]:
    archives: dict[str, bytes] = {}
    pins = tuple(sorted({entry.review.pin for entry in resolved}))
    wheels = capture_dependency_wheels(wheelhouse, pins, snapshots=archives)
    by_pin = {wheel.pin: wheel for wheel in wheels}
    kind = PYTHON_TYPES[plan.input_type]
    bound = []
    for entry in resolved:
        descriptor, review = entry.descriptor, entry.review
        wheel = by_pin[review.pin]
        if wheel.digest != review.wheel_sha256 or review.module not in wheel.modules:
            raise ValueError("composition_wheel_mismatch")
        member = review.module.replace(".", "/")
        with zipfile.ZipFile(io.BytesIO(archives[wheel.filename])) as archive:
            names = set(archive.namelist())
            candidates = names.intersection((member + ".py", member + "/__init__.py"))
            if len(candidates) != 1:
                raise ValueError("composition_wheel_module_unsupported")
            (selected,) = candidates
            if archive.getinfo(selected).file_size > 16 * 1024 * 1024:
                raise ValueError("composition_wheel_module_too_large")
            try:
                raw = archive.read(selected)
            except (RuntimeError, zipfile.BadZipFile) as error:
                raise ValueError("composition_wheel_module_invalid") from error
        if Digest.of_bytes(raw) != descriptor.source_digest:
            raise ValueError("composition_wheel_source_mismatch")
        kind = _signature(raw, entry, kind)
        bound.append(BoundStep(entry, wheel, kind))
    if kind is not PYTHON_TYPES[plan.output_type]:
        raise ValueError("composition_output_type_mismatch")
    return bound, wheels, archives


def _adapter(plan: CompositionPlan, steps: list[BoundStep]) -> bytes:
    imports: list[str] = []
    calls: list[str] = []
    previous = "value"
    for position, step in enumerate(steps, 1):
        descriptor, review = step.source.descriptor, step.source.review
        alias = f"_call_{position}"
        result = f"step_{position}"
        imports.append(
            f"from {review.module} import {descriptor.span.symbol} as {alias}"
        )
        arguments = [f"{review.parameter}={previous}"]
        arguments.extend(
            f"{item.parameter}={item.value!r}" for item in review.constants
        )
        calls.extend(
            (
                f"    {result} = {alias}({', '.join(arguments)})",
                f"    if type({result}) is not {step.return_type.__name__}:",
                '        raise TypeError("Composition step returned the wrong type")',
            )
        )
        previous = result
    input_name = PYTHON_TYPES[plan.input_type].__name__
    output_name = PYTHON_TYPES[plan.output_type].__name__
    return "\n".join(
        (
            *imports,
            "",
            "",
            f"def {plan.entrypoint}(value: {input_name}) -> {output_name}:",
            '    """Run the reviewed composition."""',
            f"    if type(value) is not {input_name}:",
            '        raise TypeError("Composition input has the wrong type")',
            *calls,
            f"    return {previous}",
            "",
        )
    ).encode("utf-8")


def _bundles(
    plan: CompositionPlan,
    source: bytes,
    resources: dict[str, bytes],
    wheels: tuple[DependencyWheel, ...],
    archives: dict[str, bytes],
) -> dict[str, bytes]:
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
                dependencies=tuple(wheel.pin for wheel in wheels),
                resources=tuple(resources),
            ),
            readiness_policy=RepositoryReadinessPolicy.model_validate(
                {
                    "execution": {"modes": ["direct"]},
                    "dependency_wheels": wheels,
                }
            ),
        )
        retained = replace(prepared, dependency_archives=archives)
        rest = render_bundle(retained, interface="rest")
        mcp = render_bundle(retained, interface="mcp")
    return {
        **{f"rest/{key}": raw for key, raw in rest.items()},
        **{f"mcp/{key}": raw for key, raw in mcp.items()},
    }


def build(
    plan: CompositionPlan,
    bindings: ReviewedBindings,
    index: Path,
    authority: OperatorPolicy,
    wheelhouse: Path,
    output: Path,
) -> None:
    """Compile both interfaces before atomically writing the complete application."""
    plan = CompositionPlan.model_validate_json(canonical_bytes(plan))
    bindings = ReviewedBindings.model_validate_json(canonical_bytes(bindings))
    resolved = _resolve(plan, bindings, index, authority)
    steps, wheels, archives = _bind(plan, resolved, wheelhouse)
    source = _adapter(plan, steps)
    plan_raw = canonical_bytes(plan)
    resources = {
        "composition-plan.json": plan_raw,
        "composition-evidence.json": encode(
            {
                "schema_version": "apizr.composition-evidence/v1",
                "plan_sha256": Digest.of_bytes(plan_raw).value,
                "bindings_sha256": Digest.of_bytes(canonical_bytes(bindings)).value,
                "adapter_sha256": Digest.of_bytes(source).value,
                "origins": [
                    {
                        "descriptor": step.source.descriptor.id.model_dump(mode="json"),
                        "revision": step.source.descriptor.revision.model_dump(
                            mode="json"
                        ),
                        "source": step.source.descriptor.source_path,
                        "source_sha256": step.source.descriptor.source_digest.value,
                        "wheel": step.wheel.filename,
                        "wheel_sha256": step.wheel.digest.value,
                    }
                    for step in steps
                ],
            },
            MAX_BINDINGS_BYTES,
        ),
    }
    artifacts = {
        "workflow.py": source,
        **resources,
        **{f"wheels/{name}": raw for name, raw in archives.items()},
        **_bundles(plan, source, resources, wheels, archives),
    }
    write_bundle(absolute_path(output), artifacts)
