"""Qualify actual generated REST and MCP against the same promoted bytes."""

import json
import subprocess
import sys
from hashlib import sha256
from pathlib import Path

import anyio
import httpx
import pytest
from governed.helpers import http_server
from jsonschema import Draft202012Validator
from mcp import Client, StdioServerParameters
from promotion.test_promotion import _approval, _policy, _pretrained
from promotion.test_promotion import study as study

from apizr.promotion import promotion_digest
from apizr.serving import ServingDeclaration, build_serving
from apizr.workspace.analysis_session import load_scope
from apizr.workspace.promotion_session import record_history_promotion, review_history

ROOT = Path(__file__).resolve().parents[2]
SOURCE = (ROOT / "tests/fixtures/serving/retrieve.py").read_bytes()
REST_SERVER = """
import runpy
import sys
from pathlib import Path
import uvicorn

app = runpy.run_path(str(Path(sys.argv[1]) / "app.py"))["app"]
uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[3]), log_level="error")
"""


@pytest.fixture(scope="module")
def serving_case(study, tmp_path_factory, request):
    root, _, _, specs, _, _, policy, proposal = study
    if getattr(request, "param", "trained") == "pretrained":
        policy, proposal = _pretrained(study)
    work = tmp_path_factory.mktemp("serving-decision")
    scope = load_scope(root / "apizr.toml", _policy(root))
    spec = specs["validation"]
    review = review_history(scope, proposal, policy, spec)
    decisions = work / "decisions"
    decision = record_history_promotion(
        scope, proposal, policy, spec, decisions=decisions, approval=_approval(review)
    )
    queries = json.loads((root / "evaluation-queries.json").read_bytes())["validation"][
        "queries"
    ]
    retained = json.loads((root / "validation-rankings.json").read_bytes())["rankings"]
    rankings = {row["query_id"]: row["documents"] for row in retained}
    expected = [rankings[sha256(query.encode()).hexdigest()] for query in queries]
    return {
        "decisions": decisions,
        "decision_digest": promotion_digest(decision),
        "weights": root / "weights.json",
        "weights_sha256": proposal.candidate.sha256,
        "queries": queries,
        "expected": expected,
    }


def prepare(root, case, source=SOURCE, *, name="retrieve", **updates):
    root.mkdir()
    code = root / "retriever.py"
    code.write_bytes(source)
    declaration = root / "serving.json"
    declaration.write_text(
        json.dumps(
            {
                "schema_version": "apizr.serving/v1",
                "decision_digest": case["decision_digest"],
                "source_sha256": sha256(source).hexdigest(),
                "weights_sha256": case["weights_sha256"],
                "callable": name,
                "backend": "direct",
                "lifecycle": "resident",
                "device": "cpu",
                "dependencies": "python-stdlib",
                "cancellation": "request-only",
            }
            | updates
        )
    )
    return code, declaration


def build(root, transport, case, source=SOURCE, *, name="retrieve", **updates):
    code, declaration = prepare(root, case, source, name=name, **updates)
    destination = root / "bundle"
    build_serving(
        transport,
        code,
        destination,
        declaration=declaration,
        decisions=case["decisions"],
        weights=case["weights"],
        module_name="serving_retriever",
    )
    return destination


def _rest_route(root):
    manifest = json.loads((root / "apizr-rest.json").read_bytes())
    return manifest["capabilities"][0]["route"]


async def _verify_mcp(root, case, *, bad_result=False):
    params = StdioServerParameters(
        command=sys.executable, args=[str(root / "server.py")], cwd=root
    )
    async with Client(params, read_timeout_seconds=10) as client:
        assert [tool.name for tool in (await client.list_tools()).tools] == ["retrieve"]
        invalid = await client.call_tool("retrieve", {"queries": ["ok", 1]})
        assert invalid.is_error and invalid.content[0].text == "Invalid tool arguments"
        result = await client.call_tool("retrieve", {"queries": case["queries"]})
        if bad_result:
            assert result.is_error and result.content[0].text == "Tool execution failed"
        else:
            assert not result.is_error
            assert result.structured_content == {"result": case["expected"]}
            assert json.loads(result.content[0].text) == result.structured_content
            # A running process keeps the verified snapshot; it never reloads a path.
            (root / "model.bin").write_bytes(b"0" * (root / "model.bin").stat().st_size)
            warm = await client.call_tool("retrieve", {"queries": case["queries"]})
            assert warm.structured_content == result.structured_content


@pytest.mark.parametrize("serving_case", ("trained", "pretrained"), indirect=True)
def test_real_rest_mcp_use_promoted_snapshot(serving_case, tmp_path):
    case = serving_case
    rest = build(tmp_path / "rest", "rest", case)
    mcp = build(tmp_path / "mcp", "mcp", case)
    contract = json.loads((rest / "apizr-serving.json").read_bytes())
    assert (rest / "apizr-serving.json").read_bytes() == (
        mcp / "apizr-serving.json"
    ).read_bytes()
    schema = json.loads((ROOT / "specs/apizr-serving-v1.schema.json").read_bytes())
    assert schema == ServingDeclaration.model_json_schema()
    Draft202012Validator(schema).validate(contract)
    for root, transport in ((rest, "rest"), (mcp, "mcp")):
        expected = case["weights_sha256"]
        assert sha256((root / "model.bin").read_bytes()).hexdigest() == expected
        manifest = json.loads((root / f"apizr-{transport}.json").read_bytes())
        assert manifest["artifacts"]["model.bin"]["value"] == expected
    with http_server(rest, "rest", server=REST_SERVER) as (origin, _):
        url = origin + _rest_route(rest)
        with httpx.Client(timeout=5) as client:
            assert client.post(url, json={"queries": [1]}).status_code == 422
            response = client.post(url, json={"queries": case["queries"]})
            assert response.status_code == 200 and response.json() == case["expected"]
            (rest / "model.bin").write_bytes(b"0" * (rest / "model.bin").stat().st_size)
            assert (
                client.post(url, json={"queries": case["queries"]}).json()
                == response.json()
            )
    anyio.run(_verify_mcp, mcp, case)
    for root, cmd in (
        (rest, ["-I", "-c", "import runpy; runpy.run_path('app.py')"]),
        (mcp, ["server.py"]),
    ):
        failure = subprocess.run(
            [sys.executable, *cmd], cwd=root, input=b"", capture_output=True, timeout=15
        )
        assert (
            failure.returncode
            and b"Serving model artifact unavailable or invalid" in failure.stderr
        )


def test_typed_result_failures_are_generic_in_both_protocols(serving_case, tmp_path):
    invalid = SOURCE.replace(
        b"return [list(_ordered) for _ in queries]", b"return ['private fixture value']"
    )
    rest = build(tmp_path / "rest", "rest", serving_case, invalid)
    mcp = build(tmp_path / "mcp", "mcp", serving_case, invalid)
    with http_server(rest, "rest", server=REST_SERVER) as (origin, _):
        response = httpx.post(
            origin + _rest_route(rest), json={"queries": ["test"]}, timeout=5
        )
        assert response.status_code == 500 and response.json() == {
            "detail": "Internal server error"
        }
    anyio.run(lambda: _verify_mcp(mcp, serving_case, bad_result=True))


def test_invocation_manifest_is_anchored_at_startup(serving_case, tmp_path):
    root = build(tmp_path / "rest", "rest", serving_case)
    manifest = root / "apizr-rest.json"
    declared = json.loads(manifest.read_bytes())
    declared["capabilities"][0]["name"] = "other"
    manifest.write_text(json.dumps(declared))
    result = subprocess.run(
        [sys.executable, "-I", "-c", "import runpy; runpy.run_path('app.py')"],
        cwd=root,
        capture_output=True,
        timeout=15,
    )
    assert result.returncode and b"Serving invocation contract changed" in result.stderr


def test_rest_client_timeout_leaves_the_resident_service_available(
    serving_case, tmp_path
):
    source = SOURCE.replace(b"import json", b"import json\nimport time").replace(
        b"    return [list(_ordered) for _ in queries]",
        b"    if queries == ['slow']:\n        time.sleep(0.5)\n"
        b"    return [list(_ordered) for _ in queries]",
    )
    root = build(tmp_path / "rest", "rest", serving_case, source)
    with http_server(root, "rest", server=REST_SERVER) as (origin, _):
        url = origin + _rest_route(root)
        with httpx.Client(timeout=5) as client:
            with pytest.raises(httpx.ReadTimeout):
                client.post(url, json={"queries": ["slow"]}, timeout=0.1)
            normal = client.post(url, json={"queries": serving_case["queries"]})
            assert (
                normal.status_code == 200 and normal.json() == serving_case["expected"]
            )


@pytest.mark.parametrize(
    "updates,source,error",
    [
        ({"device": "cuda"}, SOURCE, "serving_declaration_invalid"),
        ({"backend": "local-process"}, SOURCE, "serving_declaration_invalid"),
        ({"lifecycle": "per-call"}, SOURCE, "serving_declaration_invalid"),
        ({"cancellation": "hard"}, SOURCE, "serving_declaration_invalid"),
        ({"weights_sha256": "0" * 64}, SOURCE, "serving_selected_artifact_mismatch"),
        ({"source_sha256": "0" * 64}, SOURCE, "serving_source_digest_mismatch"),
        (
            {},
            SOURCE + b"\nimport unknown_dependency\n",
            "serving_dependency_unsupported",
        ),
        (
            {},
            SOURCE + b'\ndef dependency(): return __import__("json")\n',
            "serving_dependency_unsupported",
        ),
        (
            {},
            SOURCE.replace(b"_apizr_load_model", b"unbound_loader"),
            "serving_model_loader_required",
        ),
        (
            {},
            SOURCE.replace(b" -> list[list[str]]:", b":"),
            "serving_return_type_unsupported",
        ),
    ],
)
def test_unsupported_declarations_and_sources_refused(
    serving_case, tmp_path, updates, source, error
):
    with pytest.raises(ValueError, match=error):
        build(tmp_path / "inputs", "rest", serving_case, source, **updates)
    assert not (tmp_path / "inputs/bundle").exists()


def test_cli_build_and_refuse_changed_model(serving_case, tmp_path):
    code, declaration = prepare(tmp_path / "inputs", serving_case)
    output = tmp_path / "service"
    wrong = tmp_path / "weights"
    wrong.write_bytes(b"0" * serving_case["weights"].stat().st_size)
    cmd = [
        sys.executable,
        "-I",
        "-m",
        "apizr.cli",
        "generate",
        "rest",
        str(code),
        "--output-dir",
        str(output),
        "--serving",
        str(declaration),
        "--decisions",
        str(serving_case["decisions"]),
        "--weights",
    ]
    rejected = subprocess.run([*cmd, str(wrong)], capture_output=True, timeout=15)
    assert (
        rejected.returncode == 2 and b"serving_model_digest_mismatch" in rejected.stderr
    )
    assert not output.exists()
    generated = subprocess.check_output(
        [*cmd, str(serving_case["weights"])], timeout=15
    )
    assert json.loads(generated)["execution"]["serving"] == "apizr.serving/v1"
    assert (output / "model.bin").read_bytes() == serving_case["weights"].read_bytes()


def test_rejected_decision_cannot_bind_serving(serving_case, study, tmp_path):
    root, _, _, specs, _, _, policy, proposal = study
    scope = load_scope(root / "apizr.toml", _policy(root))
    spec = specs["validation"]
    review = review_history(scope, proposal, policy, spec)
    decisions = tmp_path / "decisions"
    denied = record_history_promotion(
        scope,
        proposal,
        policy,
        spec,
        decisions=decisions,
        approval=_approval(review, decision="denied"),
    )
    assert denied.outcome == "rejected"
    case = serving_case | {
        "decisions": decisions,
        "decision_digest": promotion_digest(denied),
    }
    with pytest.raises(ValueError, match="serving_model_not_selected"):
        build(tmp_path / "inputs", "rest", case)
