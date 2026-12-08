# OuterSpace Apizr

<!-- apizr-development: 0.5.0 -->

Turn existing Python functions into REST APIs or MCP tools. Inspect training
scripts and notebooks, record experiments, and compare their results.

Apizr **0.4.6** supports Python **3.11.5–3.15** on macOS and Linux.

[![PyPI](https://img.shields.io/pypi/v/outerspace-apizr.svg)](https://pypi.org/project/outerspace-apizr/)
[![CI](https://github.com/Alien6-Studio/outerspace-apizr/actions/workflows/ci.yml/badge.svg?branch=master)](https://github.com/Alien6-Studio/outerspace-apizr/actions/workflows/ci.yml?query=branch%3Amaster)
[![Security](https://github.com/Alien6-Studio/outerspace-apizr/actions/workflows/security.yml/badge.svg?branch=master)](https://github.com/Alien6-Studio/outerspace-apizr/actions/workflows/security.yml?query=branch%3Amaster)
[![Documentation](https://github.com/Alien6-Studio/outerspace-apizr/actions/workflows/site.yml/badge.svg?branch=gh-pages)](https://apizr.outerspace.sh/)
[![Python](https://img.shields.io/badge/python-3.11%E2%80%933.15-blue.svg)](https://pypi.org/project/outerspace-apizr/)
[![License](https://img.shields.io/badge/license-GPL--3.0--or--later-blue.svg)](https://apizr.outerspace.sh/about/LICENSE/)
[![Apizr MCP server on Glama](https://glama.ai/mcp/servers/Alien6-Studio/outerspace-apizr/badges/score.svg)](https://glama.ai/mcp/servers/Alien6-Studio/outerspace-apizr)
[![MCPLookup Trust Index](https://mcplookup.com/badge/io.github.Alien6-Studio/outerspace-apizr?embed=a6d68610-7a46-4689-8add-e364a971ddbf)](https://mcplookup.com/badge/go/a6d68610-7a46-4689-8add-e364a971ddbf/io.github.Alien6-Studio/outerspace-apizr)

## Install

With [uv](https://docs.astral.sh/uv/getting-started/installation/):

```sh
uv tool install outerspace-apizr==0.4.6
apizr --version
```

![Install Apizr 0.4.6 with uv](https://apizr.outerspace.sh/assets/videos/uv-install-0.4.6.gif)

Prefer pip or Homebrew? Follow the [installation guide](https://apizr.outerspace.sh/getting-started/install/).

## Try it

Save this as `pricing.py`:

```python
def total(quantity: int, unit_price: float) -> float:
    return round(quantity * unit_price, 2)
```

Inspect the function, then generate its MCP server:

```sh
apizr inspect pricing.py
apizr generate mcp pricing.py --select total --output-dir dist/mcp
```

Apizr reads the function without running it. You choose which functions to expose.
The generated server runs them when a client calls them.

Follow the [Quickstart](https://apizr.outerspace.sh/getting-started/quickstart/)
to start a server and make your first REST or MCP calls. The
[full walkthrough](https://apizr.outerspace.sh/getting-started/introduction/)
explains how this works across a project.

## Work with experiments

Start with a training script or notebook you want to understand:

<!-- experiment-inspection:readme -->
```sh
apizr experiment inspect train.py
```

The report shows the data, parameters and calculations found in the source.
It does not train a model or invent scores.

You can then run trusted code, keep its history, compare results and share a
selected prediction function. Start with the
[Data Scientist quickstart](https://apizr.outerspace.sh/getting-started/data-science/),
or follow the [Academy](https://apizr.outerspace.sh/academy/).

### Governed jobs in 0.5.0 development

The operator supplies a reviewed Experiment Plan, an authority file and an
approval bound to the request. The job store is a private directory on the
controller host. Admission and execution use the same operator-selected project
root and current authority.

```sh
apizr experiment job plan --store jobs --request request.json --plan plan.json \
  --authority authority.json --approval approval.json
apizr experiment job admit JOB --store jobs --root project --authority authority.json
apizr experiment job run JOB --store jobs --root project --authority authority.json
apizr experiment job show JOB --store jobs
```

For retries from a client or a workflow checkpoint, pass the same
`--idempotency-key` to `job plan`. Keys contain 1 to 128 ASCII letters,
digits, periods, underscores or hyphens. A key belongs to one operator in one
job store. It binds to the exact approved request, including its plan and input
digests. Reusing the key for a different request is refused. Replaying a request
with a different key still returns the same job. A separate execution requires
a distinct request and approval.

The local worker runs trusted code with host filesystem and network access. It
requires explicit `egress` permission, a bounded wall timeout and a reviewed
environment allowlist. It requires exact local input digests and declines
requests for network isolation, CPU, GPU, memory or cost enforcement, parameter
overrides and model bindings.

Use `apizr experiment job cancel JOB --store jobs` from another process to
request cancellation. After interruption, use
`apizr experiment job reconcile JOB --store jobs` to recover a recorded Run or
observe `unknown`. View the Run linked by a completed job with
`apizr experiment show RUN --store jobs/history`. The job receipt shows the
approved time ceiling, the qualified worker's timeout and the deadline reserved
at launch. Its wall-time usage comes from the retained Run. An interrupted job
without a Run reports unknown usage. CPU, GPU, memory and cost measurements are
unsupported by the controller.

### Evaluate a retrieval Run

The operator supplies an EvaluationSpec that pins a successful Run and its
ranked output, the judgments digest and membership for each split, and the
metrics and optional thresholds. The existing project and history grants
authorize the read.

```sh
apizr experiment evaluate --project project/apizr.toml \
  --operator-policy operator.json --spec validation.json
```

The scorer computes Recall@k, MRR@k and graded nDCG@k from the retained ranking.
Each report carries its Run, Plan, artifact, split and spec digests. A missing
relevance judgment leaves the aggregate unknown. An explicitly empty ranking
with known relevance scores zero.

The same contract scores a classifier. Each example is a query whose single
relevant document is its true label, and the classifier ranks the labels. With
`k` set to 1, `macro_f1` and `balanced_accuracy` score the top-ranked label
over the whole split, and `recall` at 1 is the top-1 accuracy. An empty
ranking predicts no label. These metrics refuse judgments with more than one
relevant document per query.

The validation spec selects a project-relative judgments file. For a sealed
final test the operator selects a separate final-test spec and supplies the
exact judgments file with `--sealed-labels`. Reports contain aggregate scores
and provenance. The existing `experiment list`, `show` and `diff` commands
continue to read the same history.

### Read external model references

The optional MLflow read profile in 0.5.0 development reads exact model
versions, runs and experiments from a selected tracker. It can verify a file's
SHA-256 through the MLflow artifact proxy. See `plugins/mlflow/README.md` for
installation and usage.

### Select a model with a promotion policy

The 0.5.0 development CLI reviews a model output from a successful training
Run and the rankings from a separate evaluation Run that observed the same
model digest as an input. An optional external model version must identify
the same file bytes. The review rehashes the model and recomputes ranking
scores from retained predictions and pinned judgments.

The operator supplies the promotion policy, history grant and any approval.
The promotion policy pins the training Plan, evaluator source SHA-256, split
membership commitment and auxiliary evaluation inputs. Use
`apizr.promotion.splits_digest(spec.splits)` for the split commitment. The
policy sets minimum scores and can cap `latency_p95_ms`, `peak_memory_bytes`,
`cpu_seconds` and `gpu_count` recorded by the evaluator. Both Runs need
fingerprinted inputs. The review checks both input manifests for holdout
labels and checks training inputs against any additional files pinned in
`holdout_inputs`. Keep final-test labels outside the project and supply them
with `--sealed-labels` for a final-test review.

```sh
apizr experiment promotion dry-run --project project/apizr.toml \
  --operator-policy operator.json --policy promotion-policy.json \
  --proposal proposal.json --spec evaluation.json \
  --sealed-labels holdout/labels.json > review.json
apizr experiment promotion decide --project project/apizr.toml \
  --operator-policy operator.json --policy promotion-policy.json \
  --proposal proposal.json --spec evaluation.json \
  --sealed-labels holdout/labels.json \
  --approval approval.json --decisions decisions > decision.json
apizr experiment promotion show DECISION_SHA256 --decisions decisions
```

For approval, the policy's operator records `approver`, the SHA-256 of
`review.json` as `review_digest`, and `decision` as `granted` or `denied` in an
`apizr.promotion-approval/v1` document. The operator must be distinct from
the proposer. The CLI rechecks the Runs and files when recording a decision.
A later proposal for the same target names the current decision's SHA-256
in `supersedes`. Every decision remains available by its original digest.
The Python history API provides `review_history` and
`record_history_promotion` in `apizr.workspace.promotion_session`.

For a pretrained Hugging Face model, use an
`apizr.pretrained-model-candidate/v1` candidate and an
`apizr.pretrained-promotion-policy/v1` operator policy with the same model
reference. Pin the owner and repository, the full commit SHA, the artifact
path, the independently obtained SHA-256 and the byte count. Stage the
weights locally and include them as the evaluation Run's `model_input`.
The review checks the recorded input and rehashes the staged file. The
pretrained policy requires separate operator approval and records the
external version without claiming local training provenance.

### Serve selected model weights

The optional direct serving profile takes a local promotion decision, a
reviewed Python inference module and the exact local model file. The module
defines `_apizr_load_model(weights: bytes)` and the typed inference function.
The loader initializes the process from the verified bytes. Review the
module as trusted code, including its import-time behavior and loader.

```json
{
  "schema_version": "apizr.serving/v1",
  "decision_digest": "DECISION_SHA256",
  "source_sha256": "INFERENCE_SOURCE_SHA256",
  "weights_sha256": "MODEL_SHA256",
  "callable": "retrieve",
  "backend": "direct",
  "lifecycle": "resident",
  "device": "cpu",
  "dependencies": "python-stdlib",
  "cancellation": "request-only"
}
```

```sh
apizr generate rest retriever.py --serving serving.json --decisions decisions \
  --weights weights.json --output-dir rest-bundle
apizr generate mcp retriever.py --serving serving.json --decisions decisions \
  --weights weights.json --output-dir mcp-bundle
```

Install each bundle's generated requirements. Start REST with
`uvicorn app:app --app-dir rest-bundle` and connect an MCP stdio client to
`python mcp-bundle/server.py`.

Each process checks its invocation contract and the bundled weights during
startup, then uses the in-memory model for subsequent requests. Both
transports check the declared JSON return type. The callable can accept a
batch through a typed list argument. Use a single reviewed module with
standard-library imports and a local model of up to 64 MiB. The profile runs
trusted code with host access. Request cancellation can end the client's
wait, and an in-flight synchronous call can finish in its thread. GPU,
fresh-worker execution and enforced interruption requirements are refused.

The lexical promotion fixture qualifies both generated transports. The
loopback REST benchmark records startup, repeated inference, batches and
peak process RSS for the direct profile and the existing fresh-worker
baselines. See `tests/fixtures/serving/qualification.md` for the setup and
`tests/fixtures/serving/benchmark.json` for the measurements.

#### Serve a locked model snapshot

`apizr.serving/v2` accepts a staged directory through `--weights`. Its
declaration lists each relative asset path, evaluation input name, byte
count and SHA-256. `weights_path` identifies the selected model weights.
Generation checks every file against the selected decision's evaluation
policy. The reviewed module receives a private verified directory through
`_apizr_load_model(snapshot: pathlib.Path)`.

The declaration pins the OS, machine, CPython version and the complete
wheel lock for the chosen runtime. Install the generated `requirements.txt`
in a clean environment with `python -m pip install --no-index --find-links
WHEELHOUSE -r BUNDLE/requirements.txt`. At startup, set
`APIZR_SERVING_MODEL_DIR` to the canonical absolute path of the staged
assets. The server checks dependency versions, streams the verified files
into a private local directory and loads the model once. Each worker needs
temporary disk space for the snapshot. Allocate at least the declared
`minimum_memory_bytes` in the deployment. The model loader runs as trusted
code. The profile supports CPU and request-only cancellation.

### Search a local catalog of repository capabilities

`apizr catalog refresh` acquires an exact Git commit and derives descriptors
from Catalog v1, Graph v1 and Repository Readiness v1. The operator policy
must grant `git.fetch` and `source.analyze` for the supplied URL, commit and
subdirectory. Use a private index directory whose parent already exists.
`--source-root` selects Python roots within the granted subdirectory.

```sh
apizr catalog refresh ./capability-index --git REPOSITORY --ref COMMIT \
  --subdir SUBDIR --operator-policy operator.json
apizr catalog search ./capability-index --query 'stream a response' \
  --operator-policy operator.json
apizr catalog remove ./capability-index --git REPOSITORY --ref COMMIT \
  --subdir SUBDIR --operator-policy operator.json
```

Search and removal work offline with `source.analyze` grants. Search can
filter by repository, commit, subdirectory, local capability ID, descriptor
SHA-256 or readiness. Omit the query for structured lookup. A refresh
replaces the revision for the selected repository and subdirectory. Moving
that entry to another commit requires analysis grants for both revisions.

Each descriptor preserves static declaration evidence and the existing Graph
evidence for dependencies. The inferred readiness state describes the
analysis policy. An optional `--license` records a license declaration made
by the operator. [Qualification on pinned Requests and HTTPX](https://github.com/Alien6-Studio/outerspace-apizr/blob/71a175e478c9069239cdac7eed6fa7cabb46ee2a/tests/fixtures/capability-catalog/qualification.json)

For optional hybrid search, use `apizr catalog embedding-input` to export the
granted capability texts. An external encoder produces a document vector
bank, a profile that pins that bank and a vector for the exact query.

```sh
apizr catalog embedding-input ./capability-index --operator-policy operator.json > input.json
apizr catalog search ./capability-index --query 'stream a response' \
  --operator-policy operator.json --semantic-profile profile.json \
  --document-embeddings documents.json --query-embedding query.json
```

Select the profile from a trusted encoder. The core verifies the bank digest,
catalog scope, document text digests, model identity, dimensions and query
hash. Results report the BM25 and cosine scores alongside the fused rank score.
Readiness and execution permissions retain their original meaning. The search
command processes local files and keeps the encoder out of the core wheel.
[Semantic retrieval qualification](https://github.com/Alien6-Studio/outerspace-apizr/issues/380)

### Compose capabilities from several Git repositories

Use `apizr compose build` to generate one Python workflow and its standalone
REST and MCP interfaces. The plan orders two to sixteen synchronous
capabilities from at least two indexed repositories. Each step passes a
string, integer or boolean to the next step. A separate operator-reviewed
file binds each selected callable and its fixed arguments to an exact catalog
descriptor and a local wheel.

```sh
apizr compose build --plan composition.json --bindings reviewed-bindings.json \
  --index ./capability-index --operator-policy operator.json \
  --wheelhouse ./wheelhouse --output-dir ./composition-build
```

Compilation checks the source grants, descriptor and wheel digests, and
the type of every connection. It writes the generated `workflow.py`, REST
and MCP bundles, the admitted wheels and their provenance. The generated
services run the reviewed packages with the host process's rights. Use the
exact emitted wheels and a trusted runtime dependency closure.
[Plan and bindings example](https://github.com/Alien6-Studio/outerspace-apizr/blob/cac46db89e7b3b0aba9a61e9adbec65b899c109b/tests/fixtures/composition/README.md)

## Go further

- [Track Python calls and Jupyter cells](https://apizr.outerspace.sh/getting-started/tracking/).
- [Review experiments in VS Code](https://apizr.outerspace.sh/academy/vscode/).
- [Analyze a project from an MCP client](https://apizr.outerspace.sh/reference/apizr-mcp-server/).
- [Build a service image](https://apizr.outerspace.sh/reference/oci-service-plugin/)
  or [deliver it with Attest](https://apizr.outerspace.sh/reference/attest-delivery-plugin/).

The core handles inspection and generation. Plugins are optional. Run generated
services and experiments only with code and dependencies you trust.

[Documentation](https://apizr.outerspace.sh/) ·
[Release notes](https://github.com/Alien6-Studio/outerspace-apizr/releases) ·
[Contributing](https://apizr.outerspace.sh/about/CONTRIBUTING/) ·
[Report an issue](https://github.com/Alien6-Studio/outerspace-apizr/issues)
