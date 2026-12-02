"""Exercise the new fixture contract independently of model wheels or Git access."""

import json
from pathlib import Path
from runpy import run_path

import pytest

FIXTURE = Path(__file__).parent / "fixtures" / "composition"


@pytest.fixture(scope="module")
def prototype():
    return run_path(str(FIXTURE / "prototype.py"))


@pytest.mark.parametrize(
    ("path", "value"),
    [
        (("schema_version",), "apizr.composition-plan/v2"),
        (("entrypoint",), "return"),
        (("input_type",), "integer"),
        (("steps", 0, "source"), "step-1"),
        (("steps", 1, "source"), "request"),
        (("steps", 1, "source"), "step-2"),
        (("steps", 1, "constants", 0, "value"), "true"),
    ],
)
def test_refuse_unsupported_plan_shapes(prototype, tmp_path, path, value):
    plan = json.loads((FIXTURE / "plan.json").read_bytes())
    target = plan
    for field in path[:-1]:
        target = target[field]
    target[path[-1]] = value
    supplied = tmp_path / "plan.json"
    supplied.write_text(json.dumps(plan))

    with pytest.raises(ValueError):
        prototype["load_plan"](supplied)


def test_global_descriptor_identity_must_be_distinct(prototype, tmp_path):
    plan = json.loads((FIXTURE / "plan.json").read_bytes())
    plan["steps"][1]["descriptor_id"] = plan["steps"][0]["descriptor_id"]
    supplied = tmp_path / "plan.json"
    supplied.write_text(json.dumps(plan))

    with pytest.raises(ValueError, match="two distinct steps"):
        prototype["load_plan"](supplied)


def test_duplicate_binding_is_ambiguous(prototype, tmp_path):
    plan = (
        (FIXTURE / "plan.json")
        .read_text()
        .replace('"source": "step-1"', '"source": "request", "source": "step-1"')
    )
    supplied = tmp_path / "plan.json"
    supplied.write_text(plan)

    with pytest.raises(ValueError, match="Duplicate JSON key"):
        prototype["load_plan"](supplied)


def test_fixture_uses_the_canonical_reviewed_dataflow(prototype):
    plan = prototype["load_plan"](FIXTURE / "plan.json")
    reviews = [prototype["REVIEWS"][step.descriptor_id.value] for step in plan.steps]
    assert [step.descriptor_sha256.value for step in plan.steps] == [
        review.descriptor_sha256 for review in reviews
    ]
    assert [step.parameter for step in plan.steps] == [
        review.parameter for review in reviews
    ]
    assert [step.constants for step in plan.steps] == [
        review.constants for review in reviews
    ]
