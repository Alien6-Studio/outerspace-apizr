"""Build and measure the recommended ranker over REST and MCP stdio."""

import argparse
import inspect
import json
import runpy
import sys
import time
from pathlib import Path

import anyio
from dataset import ROOT, digest, json_bytes
from mcp import Client, StdioServerParameters
from rank import rank

from apizr.capabilities.inspection import inspect_source
from apizr.generators.mcp import generate as generate_mcp
from apizr.generators.rest import generate as generate_rest

MODEL_LOADER = """
import json
import math
import os
from hashlib import sha256
from pathlib import Path

_state = {}


def retrieve(vector: list[float]) -> list[str]:
    if "model" not in _state:
        raw = Path(os.environ["APIZR_ACADEMY_MODEL"]).read_bytes()
        if sha256(raw).hexdigest() != MODEL_SHA256:
            raise ValueError("The selected Academy serving artifact changed.")
        _state["model"] = json.loads(raw)
    model = _state["model"]
    if len(vector) != len(model["weights"]) or not math.isclose(
        math.fsum(value * value for value in vector), 1.0, abs_tol=0.001
    ):
        raise ValueError("Expected one normalized query embedding.")
    return rank(vector, model["documents"], model["weights"])

"""


def build(features: Path, validation: Path, final: Path, output: Path):
    comparison = json.loads((validation / "evaluation.json").read_bytes())
    evaluation = json.loads((final / "evaluation.json").read_bytes())
    artifact = (final / "reranker.json").read_bytes()
    if any(
        item["reranker_sha256"] != digest(artifact) for item in (comparison, evaluation)
    ):
        raise ValueError("The serving inputs do not match the evaluated artifact.")
    documents = (features / "documents.json").read_bytes()
    if any(
        item["document_vectors_sha256"] != digest(documents)
        for item in (comparison, evaluation)
    ):
        raise ValueError("The document vectors changed after evaluation.")
    candidate = comparison["recommendation"]["candidate"]
    if candidate not in ("cosine", "reranker"):
        raise ValueError("The validation decision names an unsupported candidate.")
    learned = json.loads(artifact)
    payload = json_bytes(
        {
            "candidate": candidate,
            "catalog_sha256": learned["catalog_sha256"],
            "encoder_snapshot_sha256": learned["encoder_snapshot_sha256"],
            "documents": json.loads(documents),
            "weights": learned["weights"]
            if candidate == "reranker"
            else [1.0] * len(learned["weights"]),
        }
    )
    output.mkdir()
    model = output / "model.json"
    model.write_bytes(payload)
    source = (
        MODEL_LOADER
        + f"MODEL_SHA256 = {digest(payload)!r}\n\n"
        + inspect.getsource(rank)
    )
    raw = source.encode()
    analysis = inspect_source(raw, module_name="academy_retriever")
    generate_rest(analysis, raw, output / "rest", select=("retrieve",))
    generate_mcp(analysis, raw, output / "mcp", select=("retrieve",))
    return candidate, model


def measure(features: Path, validation: Path, final: Path, output: Path):
    candidate, model = build(features, validation, final, output)
    evidence = json.loads((final / "evaluation.json").read_bytes())
    query_vectors = (features / "final_test-queries.json").read_bytes()
    ranked = (final / f"{candidate}-rankings.json").read_bytes()
    if (
        digest(query_vectors) != evidence["query_vectors_sha256"]
        or digest(ranked) != evidence["rankings_sha256"][candidate]
    ):
        raise ValueError("The serving probes differ from the final test.")
    vectors = json.loads(query_vectors)[:8]
    expected = {
        row["query_id"]: row["documents"] for row in json.loads(ranked)["rankings"]
    }
    fixtures = ROOT.parents[1] / "tests" / "fixtures" / "serving" / "coderankembed"
    transport = runpy.run_path(str(fixtures / "transport.py"))
    stats = transport["_summary"]
    env = {"APIZR_ACADEMY_MODEL": str(model)}
    # Reuse the qualified loopback lifecycle for generated REST.
    rest_server = transport["_rest"]
    rest_times = []
    with rest_server(output / "rest", output, output / "rest.log", environment=env) as (
        client,
        route,
        _,
    ):
        for row in vectors:
            start = time.perf_counter_ns()
            reply = client.post(route, json={"vector": row["vector"]})
            rest_times.append((time.perf_counter_ns() - start) / 1e6)
            reply.raise_for_status()
            assert reply.json() == expected[row["query_id"]]

    async def mcp():
        target = StdioServerParameters(
            command=sys.executable,
            args=[str(output / "mcp" / "server.py")],
            env=env,
        )
        times = []
        async with Client(target) as client:
            for row in vectors:
                start = time.perf_counter_ns()
                reply = await client.call_tool("retrieve", {"vector": row["vector"]})
                times.append((time.perf_counter_ns() - start) / 1e6)
                assert not reply.is_error
                assert reply.structured_content == {"result": expected[row["query_id"]]}
        return times

    mcp_times = anyio.run(mcp)
    result = {
        "candidate": candidate,
        "model_sha256": digest(model.read_bytes()),
        "reproduced_rankings": len(vectors),
        "rest": {"first_request_ms": rest_times[0], "warm": stats(rest_times[1:])},
        "mcp_stdio": {"first_request_ms": mcp_times[0], "warm": stats(mcp_times[1:])},
    }
    (output / "transport.json").write_bytes(json_bytes(result))
    return result


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    for path in ("features", "validation", "final", "output"):
        cli.add_argument(f"--{path}", type=Path, required=True)
    args = cli.parse_args()
    print(
        json.dumps(
            measure(args.features, args.validation, args.final, args.output.resolve()),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
