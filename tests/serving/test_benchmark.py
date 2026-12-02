"""Opt-in loopback benchmark using genuine direct, local-process and OCI REST."""

import json
import math
import os
import platform
import statistics
import time
from hashlib import sha256
from pathlib import Path

import httpx
import pytest
from governed.helpers import http_server
from serving.test_serving import REST_SERVER, SOURCE, _rest_route, build
from serving.test_serving import serving_case as serving_case
from serving.test_serving import study as study

from apizr.capabilities.inspection import inspect_source
from apizr.execution.policy import ExecutionPolicy, Limits
from apizr.generators.rest import generate
from apizr.oci.model import ExecutionPolicyV2, RuntimeImage

FRESH = b"""
    data = %r
    if hashlib.sha256(data).hexdigest() != %r:
        raise ValueError("Invalid benchmark model")
    _apizr_load_model(data)
"""
MEASURE = b"""
def measured_retrieve(queries: list[str]) -> dict[str, int | list[list[str]]]:
    # Verify a copy of the exact small fixture in fresh workers.
    %s
    rankings = retrieve(queries)
    rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return {"rankings": rankings, "peak_rss_bytes": rss if sys.platform == "darwin" else rss * 1024, "decode_ns": _decode_ns}
"""


def _instrument(data, digest, *, fresh):
    source = (
        SOURCE.replace(
            b"import json\n",
            b"import hashlib\nimport json\nimport resource\nimport sys\nimport time\n",
        )
        .replace(b"_ordered = []", b"_ordered = []\n_decode_ns = 0")
        .replace(
            b"    global _ordered\n",
            b"    global _ordered, _decode_ns\n    started = time.perf_counter_ns()\n",
        )
        .replace(
            b"    _ordered = sorted(learned, key=lambda document: (-learned[document], document))",
            b"    _ordered = sorted(learned, key=lambda document: (-learned[document], document))\n"
            b"    _decode_ns = time.perf_counter_ns() - started",
        )
    )
    return source + MEASURE % (FRESH % (data, digest) if fresh else b"")


def _stats(samples):
    ordered = sorted(samples)
    return {
        "samples": len(samples),
        "median": round(statistics.median(ordered), 3),
        "p95_nearest_rank": round(ordered[math.ceil(0.95 * len(ordered)) - 1], 3),
    }


def _measure(bundle, case):
    first, single, batch, memory, decode = [], [], [], [], []
    queries = case["queries"]
    expected = case["expected"]
    batch_inputs = (queries * 8)[:8]
    batch_expected = (expected * 8)[:8]

    def request(url, inputs, rankings):
        started = time.perf_counter_ns()
        response = client.post(url, json={"queries": inputs})
        elapsed = (time.perf_counter_ns() - started) / 1e6
        assert response.status_code == 200, response.text
        payload = response.json()
        assert payload["rankings"] == rankings
        memory.append(payload["peak_rss_bytes"])
        return elapsed, payload["decode_ns"] / 1e6

    with httpx.Client(timeout=20, trust_env=False) as client:
        for index in range(3):
            started = time.perf_counter_ns()
            with http_server(bundle, "rest", server=REST_SERVER) as (origin, _):
                url = origin + _rest_route(bundle)
                _, loaded = request(url, queries[:1], expected[:1])
                first.append((time.perf_counter_ns() - started) / 1e6)
                decode.append(loaded)
                if index == 0:
                    for _ in range(12):
                        elapsed, _ = request(url, queries[:1], expected[:1])
                        single.append(elapsed)
                    for _ in range(6):
                        elapsed, _ = request(url, batch_inputs, batch_expected)
                        batch.append(elapsed)
    return {
        "cold_start_to_first_response_ms": _stats(first),
        "repeated_single_request_ms": _stats(single),
        "repeated_batch_8_request_ms": _stats(batch),
        "batch_8_queries_per_second_at_median": round(
            8000 / statistics.median(batch), 2
        ),
        "model_decode_and_rank_initialization_ms": _stats(decode),
        "maximum_reported_process_peak_rss_bytes": max(memory),
    }


def test_record_rest_benchmarks(serving_case, tmp_path):
    output = os.environ.get("APIZR_SERVING_BENCHMARK")
    if output is None:
        pytest.skip("explicit benchmark output and local OCI worker image required")
    image = RuntimeImage.model_validate_json(
        Path(os.environ["APIZR_TEST_OCI_IMAGE"]).read_bytes()
    )
    case = serving_case
    data = case["weights"].read_bytes()
    digest = case["weights_sha256"]
    direct = build(
        tmp_path / "direct",
        "rest",
        case,
        _instrument(data, digest, fresh=False),
        name="measured_retrieve",
    )
    fresh = _instrument(data, digest, fresh=True)
    plans = {
        "local-process": (ExecutionPolicy(limits=Limits(wall_time_ms=15000)), None),
        "oci-container": (ExecutionPolicyV2(limits=Limits(wall_time_ms=15000)), image),
    }
    results = {"direct": _measure(direct, case)}
    for backend, (policy, runtime) in plans.items():
        root = tmp_path / backend
        generate(
            inspect_source(fresh, module_name="serving_measurement"),
            fresh,
            root,
            select=["measured_retrieve"],
            execution_policy=policy,
            runtime_image=runtime,
        )
        results[backend] = _measure(root, case)
    payload = {
        "fixture": "trained lexical promotion fixture",
        "model": {"sha256": sha256(data).hexdigest(), "bytes": len(data)},
        "host": {
            "system": platform.system(),
            "machine": platform.machine(),
            "python": platform.python_version(),
        },
        "worker": image.model_dump(mode="json"),
        "transport": "REST over loopback",
        "results": results,
    }
    Path(output).write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n")
