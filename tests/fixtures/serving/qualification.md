# Serving qualification on the trained lexical fixture

The promotion fixture trains document weights from the training judgments and
evaluates them in a separate Run. The serving tests record an approved
decision, build REST and MCP from the same inference source and selected
weights, and compare the answers to the retained evaluation rankings.
They exercise the generated endpoints with HTTP and the MCP SDK.

The benchmark runs the generated REST route over loopback. It uses three
server launches per mode, 12 single-query requests and six eight-query
batches after the first response. Every response is checked against the
retained rankings. In the fresh-worker baselines, the exact 24-byte model is
embedded in the benchmark source and checked and decoded in each invocation.
The direct service verifies its bundled file and initializes the model once
per start. The model decode measurement includes the ranking initialization.
The RSS measurement is peak RSS reported by the process running inference.
For fresh workers the reported RSS excludes their REST frontend. The OCI
sample ran in a Linux arm64 worker from a macOS arm64 host.

| Backend | Cold start through first response, median | Repeated single request, median | Eight-query batch, median |
|---|---:|---:|---:|
| Direct resident | 181.1 ms | 0.62 ms | 0.61 ms |
| Local process per request | 353.4 ms | 121.9 ms | 122.1 ms |
| OCI container per request | 771.4 ms | 445.4 ms | 414.8 ms |

These are local measurements for a small CPU fixture. The sample counts,
nearest-rank p95, batch throughput, process RSS and model digest are in
`benchmark.json`. The [CodeRankEmbed trial](coderankembed/README.md) records
the evaluation, locked resident REST/MCP measurements, and fresh-worker
baselines for the selected reference checkpoint.
[0.5.0 selection](../../../releases/0.5.0.md#reference-code-retriever)

From the repository root, build a core wheel and a local OCI test image,
then select that immutable image with the benchmark environment variables.

```sh
uv build --wheel --out-dir /tmp/apizr-serving-wheels
uv run --locked python -m scripts.qualification.packaging.build_worker_image \
  /tmp/apizr-serving-wheels/*.whl --base-image python:3.11-slim \
  --output /tmp/apizr-serving-worker.json
APIZR_TEST_OCI_IMAGE=/tmp/apizr-serving-worker.json \
  APIZR_SERVING_BENCHMARK=/tmp/apizr-serving-benchmark.json \
  uv run --locked pytest tests/serving/test_benchmark.py -n 0
```
