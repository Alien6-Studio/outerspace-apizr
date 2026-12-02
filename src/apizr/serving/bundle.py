"""Reuse the static generators and bind startup to one selected artifact."""

import ast
import json
import sys
from hashlib import sha256
from importlib.resources import files
from pathlib import Path
from typing import Literal

from apizr.capabilities.inspection import inspect_source
from apizr.capabilities.model import Digest
from apizr.contracts.types import TypeSpec
from apizr.experiments.serialization import MAX_ARTIFACT_BYTES
from apizr.generators.mcp.generator import render as render_mcp
from apizr.generators.rest.generator import render as render_rest
from apizr.interfaces.output import write_bundle
from apizr.interfaces.serialization import json_bytes
from apizr.promotion.model import (
    MAX_DOCUMENT_BYTES,
    PromotionRefused,
    read_promotion_document,
)
from apizr.promotion.store import show_promotion
from apizr.workspace.files import read_regular

from .model import ServingDeclaration

MAX_WEIGHTS_BYTES = 64 * 1024 * 1024
_STARTUP = {
    "rest": ("app.py", b"\n\nROOT = Path(__file__).resolve().parent\n"),
    "mcp": ("server.py", b'\n\nif __name__ == "__main__":\n'),
}


def _validate_source(raw: bytes) -> None:
    tree = ast.parse(raw)
    loaders = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_apizr_load_model"
    ]
    if len(loaders) != 1:
        raise ValueError("serving_model_loader_required")
    loader = loaders[0]
    args = loader.args
    if (
        loader.decorator_list
        or len(args.posonlyargs) + len(args.args) != 1
        or args.kwonlyargs
        or args.vararg
        or args.kwarg
        or args.defaults
        or any(
            isinstance(node, (ast.Yield, ast.YieldFrom)) for node in ast.walk(loader)
        )
    ):
        raise ValueError("serving_model_loader_invalid")
    for node in ast.walk(tree):
        if (
            isinstance(node, (ast.Name, ast.alias))
            and (node.id if isinstance(node, ast.Name) else node.name) == "__import__"
        ):
            raise ValueError("serving_dependency_unsupported")
        if isinstance(node, ast.Import):
            names = [name.name for name in node.names]
        elif isinstance(node, ast.ImportFrom):
            if node.level or node.module is None:
                raise ValueError("serving_dependency_unsupported")
            names = [node.module]
        else:
            continue
        roots = {name.split(".")[0] for name in names}
        if not roots <= sys.stdlib_module_names or "importlib" in roots:
            raise ValueError("serving_dependency_unsupported")


def _concrete_return(spec: TypeSpec) -> bool:
    return (
        spec.kind not in ("any", "set")
        and all(_concrete_return(item) for item in spec.items)
        and all(_concrete_return(field.type) for field in spec.fields)
    )


def build_serving(
    transport: Literal["rest", "mcp"],
    source: Path,
    destination: Path,
    *,
    declaration: Path,
    decisions: Path,
    weights: Path,
    module_name: str,
) -> tuple[str, ...]:
    """Build without importing the reviewed inference source or loading its model."""
    try:
        spec = read_promotion_document(
            read_regular(declaration, MAX_DOCUMENT_BYTES), ServingDeclaration
        )
    except PromotionRefused:
        raise ValueError("serving_declaration_invalid") from None
    selected = show_promotion(decisions, spec.decision_digest)
    if selected.outcome != "selected":
        raise ValueError("serving_model_not_selected")
    candidate = selected.review.proposal.candidate
    size = selected.review.model_size
    if candidate.sha256 != spec.weights_sha256:
        raise ValueError("serving_selected_artifact_mismatch")
    if size > MAX_WEIGHTS_BYTES:
        raise ValueError("serving_model_size_unsupported")
    if source.suffix != ".py":
        raise ValueError("serving_source_must_be_python")
    raw = read_regular(source, MAX_ARTIFACT_BYTES)
    if sha256(raw).hexdigest() != spec.source_sha256:
        raise ValueError("serving_source_digest_mismatch")
    _validate_source(raw)
    model = read_regular(weights, size)
    if len(model) != size or sha256(model).hexdigest() != spec.weights_sha256:
        raise ValueError("serving_model_digest_mismatch")

    inspected = inspect_source(raw, module_name=module_name)
    render = render_rest if transport == "rest" else render_mcp
    bundle = render(inspected, raw, select=(spec.callable,))
    manifest_path = f"apizr-{transport}.json"
    manifest = json.loads(bundle[manifest_path])
    (invocation,) = manifest["capabilities" if transport == "rest" else "tools"]
    if not _concrete_return(TypeSpec.model_validate(invocation["returns"])):
        raise ValueError("serving_return_type_unsupported")

    entry, marker = _STARTUP[transport]
    if bundle[entry].count(marker) != 1:
        raise ValueError("serving_generator_bootstrap_missing")
    runtime = files("apizr.serving").joinpath("startup.py").read_bytes()
    contract = {name: value for name, value in manifest.items() if name != "artifacts"}
    contract_digest = sha256(json_bytes(contract)).hexdigest()
    validate_import = (
        "\nfrom apizr_runtime import validate\n" if transport == "mcp" else ""
    )
    normalize = (
        "normalize_rest_result" if transport == "rest" else "normalize_result_for_json"
    )
    hook = (
        validate_import
        + "\n\n_apizr_load_source = load_source\n"
        + "_apizr_normalize_json = normalize_result_for_json\n"
        "def load_source(root, plan):\n"
        f"    return _apizr_initialize(root, plan, _apizr_load_source, {size}, "
        f"{spec.weights_sha256!r}, {tuple(contract)!r}, {contract_digest!r})\n"
        f"def {normalize}(value):\n"
        "    normalized = _apizr_normalize_json(value)\n"
        f"    validate(normalized, {invocation['returns']!r})\n"
        "    return normalized\n"
    ).encode()
    if transport == "rest":
        openapi = json.loads(bundle["openapi.json"])
        response = openapi["paths"][invocation["route"]]["post"]["responses"]["200"]
        response["description"] = "Validated JSON function result"
        bundle["openapi.json"] = json_bytes(openapi)
    bundle.update(
        {
            entry: bundle[entry].replace(marker, b"\n\n" + runtime + hook + marker),
            "model.bin": model,
            "apizr-serving.json": json_bytes(spec.model_dump(mode="json")),
        }
    )
    manifest["artifacts"] = {
        name: Digest.of_bytes(content).model_dump(mode="json")
        for name, content in bundle.items()
        if name != manifest_path
    }
    bundle[manifest_path] = json_bytes(manifest)
    write_bundle(destination, bundle)
    return tuple(sorted(bundle))
