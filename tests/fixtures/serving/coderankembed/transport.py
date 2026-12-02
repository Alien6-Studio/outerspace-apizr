"""Verify and time generated REST and MCP against the evaluated CodeRankEmbed."""

import argparse
import json
import math
import os
import shutil
import socket
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path

import anyio
import httpx
from mcp import Client, StdioServerParameters

from apizr.capabilities.inspection import inspect_source
from apizr.execution.planner import plan as execution_plan
from apizr.execution.policy import Environment, ExecutionPolicy, Limits
from apizr.execution.supervisor import execute
from apizr.generators.mcp import generate as generate_mcp
from apizr.generators.rest import generate as generate_rest
from apizr.oci.model import ExecutionPolicyV2, Resources, RuntimeImage
from apizr.oci.planner import plan as oci_plan
from apizr.oci.supervisor import execute as execute_oci


def _environment(workspace):
    return {
        "APIZR_CODERANK_WORKSPACE": str(workspace),
        "APIZR_SERVING_MODEL_DIR": str(workspace),
        "HF_HOME": str(workspace.parent / "hf-cache"),
        "HF_HUB_OFFLINE": "1",
        "TRANSFORMERS_OFFLINE": "1",
    }


@contextmanager
def _rest(root, workspace, log_path, *, startup_timeout=15, environment=None):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    with log_path.open("wb") as log:
        process = subprocess.Popen(
            [
                sys.executable,
                "-I",
                "-m",
                "uvicorn",
                "app:app",
                "--app-dir",
                str(root),
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--log-level",
                "warning",
            ],
            env=_environment(workspace) if environment is None else environment,
            cwd=root,
            stdout=log,
            stderr=subprocess.STDOUT,
        )
        origin = f"http://127.0.0.1:{port}"
        try:
            with httpx.Client(timeout=120, trust_env=False) as client:
                deadline = time.monotonic() + startup_timeout
                while True:
                    try:
                        if (
                            client.get(origin + "/health", timeout=0.25).status_code
                            == 200
                        ):
                            break
                    except httpx.HTTPError:
                        pass
                    if process.poll() is not None or time.monotonic() > deadline:
                        raise RuntimeError(log_path.read_text())
                    time.sleep(0.05)
                plan = json.loads((root / "apizr-rest.json").read_bytes())
                yield client, origin + plan["capabilities"][0]["route"], process.pid
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=5)


def _inputs(work, *, limit=8):
    queries = json.loads((work / "coderankembed/queries.json").read_bytes())[
        "final_test"
    ]["queries"]
    predictions = json.loads((work / "rankings.json").read_bytes())["coderankembed"][
        "final_test"
    ]["rankings"]
    by_query = {row["query_id"]: row["documents"] for row in predictions}
    rankings = [
        by_query[sha256(query.encode()).hexdigest()] for query in queries[:limit]
    ]
    return queries[:limit], rankings


def _evaluated_model(work):
    workspace = work / "coderankembed"
    evidence = json.loads((work / "evaluation.json").read_bytes())
    source = (workspace / "retriever.py").read_bytes()
    if (
        sha256(source).hexdigest() != evidence["source_sha256"]["coderankembed"]
        or sha256((work / "rankings.json").read_bytes()).hexdigest()
        != evidence["rankings_sha256"]
    ):
        raise ValueError("Evaluation artifact digest mismatch")
    return workspace, source, evidence


def _ms(start):
    return (time.perf_counter_ns() - start) / 1e6


def _summary(samples):
    ordered = sorted(samples)
    return {
        "samples": len(samples),
        "median_ms": round(statistics.median(ordered), 3),
        "p95_nearest_rank_ms": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
    }


async def _mcp_run(root, workspace, queries, rankings):
    target = StdioServerParameters(
        command=sys.executable,
        args=[str(root / "server.py")],
        cwd=root,
        env=_environment(workspace),
    )
    started = time.perf_counter_ns()
    async with Client(target, read_timeout_seconds=120) as client:
        assert [tool.name for tool in (await client.list_tools()).tools] == ["retrieve"]
        warm, batched = [], []
        check = await client.call_tool(
            "retrieve", {"queries": queries[:1], "limit": 10}
        )
        cold = _ms(started)
        assert not check.is_error and check.structured_content == {
            "result": rankings[:1]
        }
        for inputs, expected, samples, count in (
            (queries[:1], rankings[:1], warm, 12),
            (queries[:8], rankings[:8], batched, 6),
        ):
            for _ in range(count):
                mark = time.perf_counter_ns()
                response = await client.call_tool(
                    "retrieve", {"queries": inputs, "limit": 10}
                )
                samples.append(_ms(mark))
                assert not response.is_error and response.structured_content == {
                    "result": expected
                }
                assert (
                    json.loads(response.content[0].text) == response.structured_content
                )
        if queries[8:]:
            response = await client.call_tool(
                "retrieve", {"queries": queries[8:], "limit": 10}
            )
            assert not response.is_error and response.structured_content == {
                "result": rankings[8:]
            }
        malformed = await client.call_tool("retrieve", {"queries": [1], "limit": 10})
        assert malformed.is_error
    return cold, warm, batched


def verify(work, output):
    workspace, source, evidence = _evaluated_model(work)
    queries, rankings = _inputs(work)
    output.mkdir(parents=True, exist_ok=False)
    rest, mcp = output / "rest", output / "mcp"
    inspection = inspect_source(source, module_name="qualified_coderankembed")
    generate_rest(inspection, source, rest, select=("retrieve",))
    generate_mcp(inspection, source, mcp, select=("retrieve",))
    cold, warm, batched, resident = [], [], [], []
    for trial in range(3):
        started = time.perf_counter_ns()
        with _rest(rest, workspace, output / f"rest-{trial}.log") as (
            client,
            route,
            pid,
        ):
            check = client.post(route, json={"queries": queries[:1], "limit": 10})
            cold.append(_ms(started))
            assert check.status_code == 200 and check.json() == rankings[:1]
            if trial == 0:
                for inputs, expected, samples, count in (
                    (queries[:1], rankings[:1], warm, 12),
                    (queries, rankings, batched, 6),
                ):
                    for _ in range(count):
                        mark = time.perf_counter_ns()
                        response = client.post(
                            route, json={"queries": inputs, "limit": 10}
                        )
                        samples.append(_ms(mark))
                        assert (
                            response.status_code == 200 and response.json() == expected
                        )
                assert client.post(route, json={"queries": [1]}).status_code == 422
            rss = subprocess.check_output(
                ["ps", "-o", "rss=", "-p", str(pid)], timeout=5
            )
            resident.append(int(rss.strip()) * 1024)
    print("REST reproduced the evaluated rankings", flush=True)

    mcp_cold, mcp_warm, mcp_batched = [], [], []
    for trial in range(3):
        first, single, batch = anyio.run(_mcp_run, mcp, workspace, queries, rankings)
        mcp_cold.append(first)
        if trial == 0:
            mcp_warm.extend(single)
            mcp_batched.extend(batch)
    print("MCP reproduced the same rankings and JSON representation", flush=True)

    altered = output / "substituted"
    shutil.copytree(
        workspace / "model",
        altered / "model",
        ignore=shutil.ignore_patterns("model.safetensors"),
    )
    shutil.copyfile(workspace / "corpus.json", altered / "corpus.json")
    (altered / "model/model.safetensors").write_bytes(b"substituted")
    log_path = output / "substituted.log"
    with _rest(rest, altered, log_path) as (client, route, _):
        check = client.post(route, json={"queries": queries[:1], "limit": 10})
        assert check.status_code == 500 and check.json() == {
            "detail": "Internal server error"
        }
    assert "CodeRankEmbed artifact digest mismatch" in log_path.read_text()

    report = {
        "model": evidence["model"],
        "corpus_sha256": evidence["corpus_sha256"],
        "source_sha256": sha256(source).hexdigest(),
        "rankings_sha256": evidence["rankings_sha256"],
        "environment": evidence["environment"],
        "device": "cpu",
        "cold_includes_model_loading_and_corpus_encoding": True,
        "reproduced_rankings": True,
        "rest_weight_substitution_refused": True,
        "rest": {
            "first_response": _summary(cold),
            "single": _summary(warm),
            "batch_of_eight": _summary(batched),
            "maximum_sampled_resident_bytes": max(resident),
        },
        "mcp_stdio": {
            "first_response": _summary(mcp_cold),
            "single": _summary(mcp_warm),
            "batch_of_eight": _summary(mcp_batched),
        },
    }
    (output / "transport.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    )
    print(f"Retained transport measurements in {output / 'transport.json'}", flush=True)


def measure_fresh_local(work, output):
    workspace, source, evidence = _evaluated_model(work)
    queries, rankings = _inputs(work)
    environment = _environment(workspace)
    os.environ.update(environment)
    policy = ExecutionPolicy(
        limits=Limits(wall_time_ms=120000),
        environment=Environment(allow=tuple(environment)),
    )
    plan = execution_plan(
        inspect_source(source, module_name="fresh_coderankembed"),
        source,
        "retrieve",
        policy,
    )
    samples = []
    for _ in range(3):
        started = time.perf_counter_ns()
        result = execute(plan, source, {"queries": queries[:1], "limit": 10})
        samples.append(_ms(started))
        if result.status != "success" or result.value != rankings[:1]:
            raise RuntimeError(f"Fresh local worker failed: {result.status}")
    output.mkdir(parents=True, exist_ok=False)
    report = {
        "mode": "local-process invocation without network transport",
        "source_sha256": sha256(source).hexdigest(),
        "model": evidence["model"],
        "single_fresh_worker": _summary(samples),
        "reproduced_rankings": True,
    }
    (output / "fresh-local.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    )
    print(f"Retained fresh-worker timings in {output / 'fresh-local.json'}", flush=True)


def measure_fresh_oci(work, output, image):
    _, source, evidence = _evaluated_model(work)
    queries, rankings = _inputs(work)
    os.environ["APIZR_CODERANK_WORKSPACE"] = "/model-evidence"
    os.environ["HF_HOME"] = "/tmp/model-cache"
    resources = Resources(memory_bytes=3 * 1024**3, cpu_millis=4000, pids=128)
    policy = ExecutionPolicyV2(
        limits=Limits(wall_time_ms=120000),
        resources=resources,
        environment=Environment(allow=("APIZR_CODERANK_WORKSPACE", "HF_HOME")),
    )
    runtime = RuntimeImage(image=image, platform="linux/arm64")
    plan = oci_plan(
        inspect_source(source, module_name="fresh_coderankembed"),
        source,
        "retrieve",
        policy,
        runtime,
    )
    samples = []
    for _ in range(3):
        start = time.perf_counter_ns()
        result = execute_oci(plan, source, {"queries": queries[:1], "limit": 10})
        samples.append(_ms(start))
        if result.status != "success" or result.value != rankings[:1]:
            raise RuntimeError(f"Fresh OCI worker failed: {result.status}")
    report = {
        "mode": "one governed OCI worker per invocation",
        "runtime": runtime.model_dump(mode="json"),
        "resources": resources.model_dump(mode="json"),
        "source_sha256": sha256(source).hexdigest(),
        "weights_sha256": evidence["model"]["files"]["model.safetensors"]["sha256"],
        "rankings_sha256": evidence["rankings_sha256"],
        "single_fresh_worker": _summary(samples),
        "reproduced_rankings": True,
    }
    output.mkdir(parents=True, exist_ok=False)
    (output / "fresh-oci.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    )
    print(
        f"Retained fresh OCI worker timings in {output / 'fresh-oci.json'}", flush=True
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--fresh-local", action="store_true")
    modes.add_argument("--fresh-oci-image")
    args = parser.parse_args()
    work, output = args.work.resolve(strict=True), args.output.resolve()
    if args.fresh_oci_image:
        measure_fresh_oci(work, output, args.fresh_oci_image)
    else:
        qualify = measure_fresh_local if args.fresh_local else verify
        qualify(work, output)
