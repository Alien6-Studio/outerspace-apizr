# CodeRankEmbed qualification trial

The trial uses the published CodeRankEmbed checkpoint at the exact revision in
`model-manifest.json`. Hugging Face identifies the model as MIT. Its 546,938,168
bytes of weights were downloaded and verified against the published SHA-256.
The evaluation adapter checks the snapshot files, imports the two pinned
Nomic source files locally and loads the safetensors checkpoint with strict
key matching. It uses CLS pooling and the query instruction from the model
card. The runtime runs on CPU with four PyTorch threads and a 512-token input
limit. [Pinned model card and files](https://huggingface.co/nomic-ai/CodeRankEmbed/tree/3c4b60807d71f79b43f3c4363786d9493691f8b1)

`protocol.json` fixed the Apizr source revision, file list, questions and
expected declarations before measurement. The corpus contains 114 top-level
functions or classes from 14 files. Each candidate passage is capped at 48
lines and 3,000 characters, with the same input text for both retrievers. The
baseline is BM25 with `k1=1.2`, `b=0.75`, lowercase splitting of identifiers
and document IDs as the tie-break. The model ranks by cosine similarity.

The judgments name one relevant declaration per question. They are authored
qualification fixtures for Apizr workflows. The protocol declares 10
validation and 12 final-test queries, plus three unused examples in the
training slot required by EvaluationSpec. The Apizr Runs only produce ranked
predictions. The scorer sees the judgments after the Runs finish. The fixture
measures retrieval on these questions and this corpus.

| Partition | Retriever | Recall@1 | Recall@5 | Recall@10 | MRR@10 | nDCG@10 |
|---|---|---:|---:|---:|---:|---:|
| Validation | BM25 | 0.4000 | 0.8000 | 0.9000 | 0.5850 | 0.6613 |
| Validation | CodeRankEmbed | 0.7000 | 1.0000 | 1.0000 | 0.8167 | 0.8631 |
| Final test | BM25 | 0.6667 | 0.8333 | 0.9167 | 0.7639 | 0.8015 |
| Final test | CodeRankEmbed | 0.5833 | 0.8333 | 1.0000 | 0.7167 | 0.7839 |

On the final test, CodeRankEmbed retrieved all 12 annotated declarations in
the top ten. BM25 retrieved 11 and placed eight first, compared with seven for
CodeRankEmbed. The result supports further testing of candidate recall. The
first-rank and graded ranking metrics favor BM25 on this partition.
`evaluation.json` retains the metric reports and Run identities.
`rankings.json` retains the individual results. Repeated evaluations
produced byte-identical rankings.

See the [cross-repository benchmark](retrieval.md) for additional evaluation
on Click, Packaging, Requests, HTTPX and attrs.

The transport trial generates the standard direct REST and MCP adapters from
the exact evaluated source. The experiments run in a separate Python
environment. Each resident process verifies and loads the local model on its
first inference request and reuses the weights and corpus vectors. Both
transports compare responses with the observed test rankings. The harness
also checks typed request rejection and refuses a substituted checkpoint.
`transport.json` records three cold starts per transport and warm timings
on the first resident process. `fresh-local.json` records three separately
launched local workers with the same model and single-query input. Cold
timings include the model load and corpus encoding. The REST RSS is sampled
after inference. These measurements predate the locked resident profile below.

| Mode | First response, median | Resident single query, median | Resident batch of eight, median |
|---|---:|---:|---:|
| Generated REST | 10.88 s | 17.20 ms | 34.06 ms |
| Generated MCP over stdio | 11.40 s | 23.45 ms | 50.12 ms |
| Fresh local worker without a network transport | 16.40 s | — | — |

The largest sampled REST process RSS was 1.73 GiB. These timings describe the
recorded macOS arm64 environment and the corpus in this fixture.

## Locked resident profile

`apizr generate rest` and `apizr generate mcp` emit the v2 profile for this
checkpoint. Both bundles reproduced all 12 held-out Apizr rankings. This
used a local qualification decision for the test target, bound to the exact
external version and files observed by the evaluation Run. The release
decision selects the same checkpoint as the reference Code Retriever.
[0.5.0 selection](../../../../releases/0.5.0.md#reference-code-retriever)

| Environment and mode | First response, median | Warm single, median | Warm batch of eight, median |
|---|---:|---:|---:|
| macOS arm64, resident REST | 10.62 s | 18.36 ms | 38.36 ms |
| macOS arm64, resident MCP stdio | 10.71 s | 18.97 ms | 39.00 ms |
| Linux arm64 OCI, resident REST | 44.47 s | 82.98 ms | 166.38 ms |
| Linux arm64 OCI, resident MCP stdio | 42.69 s | 79.28 ms | 161.75 ms |
| Linux arm64, fresh governed OCI worker | 44.36 s | — | — |

The resident measurements each use three process starts, 36 warm single
queries and 18 batches. The first response includes the private snapshot
copy, model load and corpus encoding. Peak sampled REST process RSS was
1.66 GiB on macOS and 0.97 GiB in the Linux container. The Linux resident
and per-call samples ran under Docker Desktop on the same macOS host with
four CPUs, 3 GiB and network access disabled. The Linux install used the
CPU-only PyTorch wheel, with GPU availability checked before measurement.
These are local process and VM timings for the recorded hardware and mounts.
The REST and MCP runtimes report strict result and input errors and refuse
to start from a changed model file or an unexpected Python environment.

The profiles retain each wheel SHA-256, runtime and model inventory.
The environment needs local disk for the verified copy. The serving CLI
refuses OCI **per-request** execution as a resident backend. The OCI samples
above separately measure a resident service in a container and the existing
governed per-invocation worker. The worker's immutable local image contains
the exact reviewed weights and uses the same retrieval code as the Run.
This compares the cold cost and supports keeping the existing direct resident
generator for these trusted CPU deployments.

- [macOS profile](resident-darwin-arm64-profile.json) and [macOS measurements](resident-darwin-arm64.json)
- [Linux profile](resident-linux-arm64-profile.json) and [Linux measurements](resident-linux-arm64.json)
- [Local qualification decision](resident-qualification-decision.json) and [fresh OCI measurements](fresh-oci.json)

A clean install of the hosted development core wheel regenerated the same
macOS profile and reproduced all 12 held-out rankings over both transports.
The replay records the wheel SHA-256, the same checkpoint and decision
digests, and its own cold, warm and batch measurements.
[Hosted-wheel replay](resident-darwin-arm64-hosted-replay.json) · [CI candidate](https://github.com/Alien6-Studio/outerspace-apizr/actions/runs/46893833740)

## Reproduce on macOS arm64

From the repository root, build the Apizr wheel from the measured revision
and install the recorded environment in an isolated Python 3.11 virtual
environment.

```sh
apizr_trial_source=$(mktemp -d)
git archive 1924a00dc9854b02dd17f6fc04cd64a4f015108c | tar -xf - -C "$apizr_trial_source"
uv build --wheel --out-dir /tmp/apizr-coderank-wheel "$apizr_trial_source"
uv venv --python 3.11 /tmp/apizr-coderank-runtime
uv pip install --only-binary=:all: --python /tmp/apizr-coderank-runtime/bin/python \
  -r tests/fixtures/serving/coderankembed/requirements-darwin-arm64.txt
uv pip install --no-deps --python /tmp/apizr-coderank-runtime/bin/python \
  /tmp/apizr-coderank-wheel/*.whl
```

Stage the exact files in a new local directory. Acquisition is a distinct
preparation step. The experiment and transport runners use this local
snapshot with offline model loading.

```sh
/tmp/apizr-coderank-runtime/bin/python -I - <<'PY'
import hashlib
import json
import shutil
from pathlib import Path

from huggingface_hub import snapshot_download

manifest = json.loads(Path("tests/fixtures/serving/coderankembed/model-manifest.json").read_bytes())
snapshot = Path(snapshot_download(
    manifest["repository"],
    revision=manifest["revision"],
    allow_patterns=list(manifest["files"]),
    token=False,
))
output = Path("/tmp/apizr-coderank-snapshot")
output.mkdir()
for name, artifact in manifest["files"].items():
    file = snapshot / name
    with file.open("rb") as stream:
        assert hashlib.file_digest(stream, "sha256").hexdigest() == artifact["sha256"]
    target = output / name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(file, target)
PY

/tmp/apizr-coderank-runtime/bin/python -I tests/fixtures/serving/coderankembed/benchmark.py \
  --snapshot /tmp/apizr-coderank-snapshot --work /tmp/apizr-coderank-evaluation
/tmp/apizr-coderank-runtime/bin/python -I tests/fixtures/serving/coderankembed/transport.py \
  --work /tmp/apizr-coderank-evaluation --output /tmp/apizr-coderank-transports
/tmp/apizr-coderank-runtime/bin/python -I tests/fixtures/serving/coderankembed/transport.py \
  --work /tmp/apizr-coderank-evaluation --output /tmp/apizr-coderank-fresh --fresh-local
```

For the resident replay, build the current wheel and install it in the
preparation environment. Assemble a local `WHEELHOUSE` matching the hashes
in the recorded profile. For Linux stage `torch==2.15.0+cpu` from the official
PyTorch CPU index. Run `resident.py --work EVALUATION --output BUNDLES prepare
--wheelhouse WHEELHOUSE`. For a cross-build supply the target `--system`,
`--machine` and `--python`. The generated requirements enumerate the complete
lock with hashes. Install them in a clean matching interpreter with
`pip install --no-index --find-links WHEELHOUSE -r BUNDLES/rest/requirements.txt`.
The measurement process also uses the current Apizr wheel to run its probes.
Run `resident.py --work EVALUATION --output RESULTS measure --bundles BUNDLES`.
The Linux sample used `python:3.11-slim` local image config
`7032841967d07aa3353905945dc186901c89b6b319c61425f4439f677a4a8a34`
and CPython 3.11.18.

For the governed worker, build `fresh-worker.Dockerfile` with the Linux
target and no network. Use BuildKit named contexts `wheelhouse` for the
wheel directory, `serving` for the Linux REST bundle, `core` for the Apizr
wheel directory and `evidence` for `EVALUATION/coderankembed`. Pass its
local full image ID to `transport.py --fresh-oci-image` with the same
`--work` and a new `--output`.
