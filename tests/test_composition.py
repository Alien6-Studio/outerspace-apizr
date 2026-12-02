"""Check composition contracts and compile reviewed callables outside the demo."""

import json
import sys
import zipfile
from pathlib import Path
from runpy import run_path

import pytest
from jsonschema import Draft202012Validator

from apizr.capabilities.model import Digest
from apizr.capability_catalog import RepositoryRevision, project_descriptors, refresh
from apizr.cli import main
from apizr.composition.model import (
    CompositionPlan,
    ReviewedBindings,
    load_bindings,
    load_plan,
)
from apizr.contracts.analysis import LocalTarget
from apizr.graph import graph_repository
from apizr.repository.serialization import canonical_bytes
from apizr.workspace.operator_policy import AnalysisGrant, OperatorPolicy

FIXTURE = Path(__file__).parent / "fixtures" / "composition"


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("schema_version",), "apizr.composition-plan/v2"),
        (("entrypoint",), "return"),
        (("input_type",), "number"),
        (("steps", 0, "source"), "step-1"),
        (("steps", 1, "source"), "request"),
        (("steps", 1, "source"), "step-2"),
        (("steps", 1, "constants", 0, "value"), [True]),
    ],
)
def test_refuse_unsupported_plan_shapes(tmp_path, path, value):
    plan = json.loads((FIXTURE / "plan.json").read_bytes())
    target = plan
    for field in path[:-1]:
        target = target[field]
    target[path[-1]] = value
    supplied = tmp_path / "plan.json"
    supplied.write_text(json.dumps(plan))

    with pytest.raises(ValueError):
        load_plan(supplied)


def test_global_descriptor_identity_must_be_distinct(tmp_path):
    plan = json.loads((FIXTURE / "plan.json").read_bytes())
    plan["steps"][1]["descriptor_id"] = plan["steps"][0]["descriptor_id"]
    supplied = tmp_path / "plan.json"
    supplied.write_text(json.dumps(plan))

    with pytest.raises(ValueError, match="composition_duplicate_step"):
        load_plan(supplied)


def test_duplicate_binding_is_ambiguous(tmp_path):
    plan = (
        (FIXTURE / "plan.json")
        .read_text()
        .replace('"source": "step-1"', '"source": "request", "source": "step-1"')
    )
    supplied = tmp_path / "plan.json"
    supplied.write_text(plan)

    with pytest.raises(ValueError, match="Duplicate JSON key"):
        load_plan(supplied)


def test_fixture_matches_public_schemas():
    root = FIXTURE.parents[2]
    for filename, contract, document in (
        ("plan", CompositionPlan, load_plan(FIXTURE / "plan.json")),
        ("bindings", ReviewedBindings, load_bindings(FIXTURE / "bindings.json")),
    ):
        path = root / "specs" / f"apizr-composition-{filename}-v1.schema.json"
        schema = json.loads(path.read_bytes())
        assert schema == contract.model_json_schema()
        Draft202012Validator(schema).validate(document.model_dump(mode="json"))
    for step, binding in zip(
        load_plan(FIXTURE / "plan.json").steps,
        load_bindings(FIXTURE / "bindings.json").bindings,
        strict=True,
    ):
        assert step.model_dump(exclude={"source"}) == binding.model_dump(
            include=set(type(step).model_fields) - {"source"}
        )


def analysis_policy(*targets):
    return OperatorPolicy(
        schema="apizr.operator-policy/v1",
        grants=tuple(
            AnalysisGrant(
                adapter="repository",
                operation="analyze",
                target=target,
                permissions=("source.analyze",),
            )
            for target in targets
        ),
    )


@pytest.fixture
def composition(tmp_path):
    index = tmp_path / "catalog"
    wheels = tmp_path / "wheels"
    wheels.mkdir()
    sources = (
        (
            "flow_alpha",
            "a",
            'def length(value: str) -> int:\n    return len(value)\n\ndef label(value: bool, *, yes: str) -> str:\n    return yes if value else "short"\n',
        ),
        (
            "flow_beta",
            "b",
            "def meets_threshold(value: int, *, threshold: int) -> bool:\n    return value >= threshold\n",
        ),
    )
    revisions = [
        RepositoryRevision(
            repository=f"https://example.com/{module}.git", commit=letter * 40
        )
        for module, letter, _ in sources
    ]
    authority = analysis_policy(*(revision.analysis_target() for revision in revisions))
    bindings = {}
    for (module, _, text), revision in zip(sources, revisions, strict=True):
        project = tmp_path / module
        project.mkdir()
        (project / f"{module}.py").write_text(text)
        facts = graph_repository(
            project, operator_policy=analysis_policy(LocalTarget(root=str(project)))
        )
        group = project_descriptors(revision, facts.catalog, facts.graph)
        refresh(index, group, policy=authority)
        wheel = wheels / f"{module}-1.0-py3-none-any.whl"
        info = f"{module}-1.0.dist-info"
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(f"{module}.py", text)
            archive.writestr(
                f"{info}/METADATA",
                f"Metadata-Version: 2.3\nName: {module.replace('_', '-')}\nVersion: 1.0\n",
            )
            archive.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nTag: py3-none-any\n")
            archive.writestr(f"{info}/RECORD", "")
        for descriptor in group.descriptors:
            name = descriptor.span.symbol
            constants = {
                "label": [{"parameter": "yes", "value": "long"}],
                "meets_threshold": [{"parameter": "threshold", "value": 3}],
            }
            bindings[name] = {
                "descriptor_id": descriptor.id.model_dump(),
                "descriptor_sha256": Digest.of_bytes(
                    canonical_bytes(descriptor)
                ).model_dump(),
                "parameter": "value",
                "constants": constants.get(name, []),
                "pin": f"{module.replace('_', '-')}==1.0",
                "module": module,
                "wheel_sha256": Digest.of_bytes(wheel.read_bytes()).model_dump(),
                "effects": "pure",
            }
    steps = []
    for source, function in zip(
        ("request", "step-1", "step-2"),
        ("length", "meets_threshold", "label"),
        strict=True,
    ):
        steps.append(
            {
                key: bindings[function][key]
                for key in (
                    "descriptor_id",
                    "descriptor_sha256",
                    "parameter",
                    "constants",
                )
            }
            | {"source": source}
        )
    plan_doc = {
        "schema_version": "apizr.composition-plan/v1",
        "entrypoint": "classify_length",
        "input_type": "string",
        "output_type": "string",
        "steps": steps,
    }
    bindings_doc = {
        "schema_version": "apizr.composition-bindings/v1",
        "bindings": list(bindings.values()),
    }
    paths = {
        "index": index,
        "wheelhouse": wheels,
        "operator-policy": tmp_path / "operator.json",
        "plan": tmp_path / "plan.json",
        "bindings": tmp_path / "bindings.json",
        "output-dir": tmp_path / "build",
    }
    paths["operator-policy"].write_text(authority.model_dump_json(by_alias=True))
    paths["plan"].write_text(json.dumps(plan_doc))
    paths["bindings"].write_text(json.dumps(bindings_doc))
    return paths


def build_command(paths):
    return main(
        [
            "compose",
            "build",
            *(
                part
                for option, path in paths.items()
                for part in (f"--{option}", str(path))
            ),
        ]
    )


def test_cli_compiles_three_steps_with_two_repositories(composition, monkeypatch):
    assert build_command(composition) == 0
    assert "flow_alpha" not in sys.modules
    assert "flow_beta" not in sys.modules
    out = composition["output-dir"]
    for wheel in sorted((out / "wheels").glob("*.whl")):
        monkeypatch.syspath_prepend(str(wheel))
    adapter = run_path(str(out / "workflow.py"))["classify_length"]
    assert adapter("one") == "long" and adapter("no") == "short"
    with pytest.raises(TypeError, match="input has the wrong type"):
        adapter(3)
    monkeypatch.setattr(sys.modules["flow_beta"], "meets_threshold", lambda **kw: 1)
    interpreter = run_path(str(out / "workflow.py"))["classify_length"]
    with pytest.raises(TypeError, match="step returned the wrong type"):
        interpreter("one")
    for mode in ("rest", "mcp"):
        assert (out / mode / "source/workflow.py").read_bytes() == (
            out / "workflow.py"
        ).read_bytes()
        assert (out / mode / "source/composition-plan.json").read_bytes() == (
            out / "composition-plan.json"
        ).read_bytes()
    assert len(list((out / "wheels").glob("*.whl"))) == 2


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        ("type", "composition_argument_type_mismatch"),
        ("constant", "composition_argument_contract_mismatch"),
        ("policy", "composition_descriptor_unavailable"),
        ("wheel", "composition_wheel_mismatch"),
        ("effect", "pure"),
    ],
)
def test_cli_refusal_does_not_create_output(composition, capsys, fault, code):
    if fault in {"type", "constant"}:
        path = composition["plan"]
        plan = json.loads(path.read_bytes())
        if fault == "type":
            plan["input_type"] = "boolean"
        else:
            plan["steps"][1]["constants"][0]["value"] = True
        path.write_text(json.dumps(plan))
    elif fault == "policy":
        path = composition["operator-policy"]
        policy = json.loads(path.read_bytes())
        policy["grants"].pop()
        path.write_text(json.dumps(policy))
    elif fault == "wheel":
        (wheel,) = composition["wheelhouse"].glob("flow_beta-*.whl")
        with zipfile.ZipFile(wheel, "a") as archive:
            archive.comment = b"wheel contents changed"
    else:
        path = composition["bindings"]
        reviews = json.loads(path.read_bytes())
        reviews["bindings"][0]["effects"] = "unknown"
        path.write_text(json.dumps(reviews))
    assert build_command(composition) == 2
    assert code in capsys.readouterr().err
    assert not composition["output-dir"].exists()
