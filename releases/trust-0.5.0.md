# Trust boundaries for Agentic MLOps in Apizr 0.5.0

The operator controls the project, private settings and grants, approved code,
execution backend, artifact identity and delivery destination. Clients submit
data within those grants. Repository text, dataset content, model cards and
worker output carry no authority. The following controls apply to the
`0.5.0-dev` candidate.

| Surface | Enforced boundary | Qualification |
|---|---|---|
| Analysis, plan and catalog search | Analysis requires a project grant. Source inspection uses static evidence. Catalog scope is checked before ranking, and similarity carries no execution or exposure permission. Hybrid search consumes local vectors bound to the exact corpus and query. | [Static inspection](../tests/experiments/test_inspection_security.py), [catalog scope and integrity](../tests/capability_catalog/test_capability_catalog.py) |
| Proposal and approval | A proposal is data validated against the operator-selected Plan and authority. Exact references, digests and limits bind the request. A named operator other than the proposer approves it separately. | [Mismatches, limits, authorization and validation without I/O](../tests/experiment_requests/test_contracts.py) |
| MCP job operations | Startup grants validation and optional access to one approved job. Starting or cancelling that job requires an independent grant and the exact durable job ID. The server checks authorization and retained identity on each call. | [MCP grants, foreign identities, store replacement, timeouts and cancellation](../tests/mcp_plugin/test_mcp_experiment_jobs.py) |
| Worker, ledger and recovery | The local worker enforces a wall-clock budget. Transactional reservation allows one execution per job. After an interrupted run, reconciliation recovers verified retained evidence or records an unknown outcome without starting another attempt. | [Concurrent reservation, cancellation, recovery, corruption and upgrades](../tests/experiment_jobs/test_lifecycle.py), [approval and idempotency](../tests/experiment_jobs/test_planning.py) |
| History and evaluation | History grants bind the project and store. Evaluation binds the Run, output and partition. The MCP tool returns validation aggregates and has no path to sealed final-test labels. | [Sealed split, missing grants, stale digests and mismatched artifacts](../tests/evaluation/test_evaluation.py) |
| Promotion and serving | A required approval binds the reviewed candidate and criteria. Serving verifies the selected source or snapshot before import. The CodeRankEmbed qualification loads a pinned safetensors checkpoint and reviewed runtime files from disk. Runtime code and the loader remain trusted. | [Promotion](../tests/promotion/test_promotion.py), [startup identity](../tests/serving/test_serving.py), [checkpoint qualification](../tests/fixtures/serving/coderankembed/README.md) |
| Delivery | Delivery uses operator-selected immutable build and destination evidence. Per-operation grants control external effects. Recovery re-observes evidence for the same approved operation. | [Exact grants](../tests/mcp_plugin/test_delivery_authority.py), [delivery and recovery](../tests/delivery_batch/test_batch.py) |
| Secrets and optional components | Read-only protocol jobs receive the relevant analysis/history grants. Operational authorization stays in the server. Job receipts expose bounded metadata and diagnostic codes. The supported runtime filters inherited environment variables. | [MCP and delivery tests](../tests/mcp_plugin), [environment and output checks](../tests/experiment_jobs/test_lifecycle.py), [opaque output retention](../tests/experiments/test_results_security.py) |

## What the local experiment worker guarantees

A reviewed job runs as a supervised subprocess under the host account. Its
budget bounds wall-clock runtime. Preparation and cleanup can add time to
the tool call. Process supervision stops ordinary descendants in the worker group.
The host worker uses the account's filesystem rights and requires an explicitly
approved egress policy. It declines requests for network isolation and CPU,
memory, GPU or cost quotas. There is no aggregate quota across a set of jobs.
Use trusted workloads and protect the job ledger and selected runtime files
from writers you do not trust.

The OCI execution path for governed capabilities has separate qualification.
Its Linux tests exercise a non-root identity, network denial, read-only
filesystem boundaries, resource controls and removal on timeout. OCI serving
and governed execution are separate from the local experiment job worker.
The tests qualify the configured runtime and host controls. The kernel,
container engine and runtime image are part of the trusted computing base.

## Measured checks

- With the core and MCP plugin installed from wheels, a stdio session ran a
  job that would have waited 30 seconds. The 2-second approved budget stopped
  it after 2.001 seconds of measured runtime. The receipt reports
  `execution_timeout` and an observed Run identity. After reconnecting,
  a repeated call returned the same receipt. The ledger contains one Run and
  the workload's final marker is absent. The worker's effective user ID
  matches the supervising process. Its synthetic stdout content is absent
  from the receipt.
- The worker refuses admission when an approved request requires a GPU quota,
  even when the operator authority allows the requested value. The job
  remains planned. The tests also exercise a 1 ms mismatch between the
  approved limit and the worker's proposed budget.
- Six OCI integration cases ran on Linux arm64 with Docker Engine 29.1.5.
  They covered non-root execution, filesystem and resource restrictions,
  prohibited network access, environment filtering, timeout cleanup, and
  read-only mounts and bounded scratch space.
- The existing security mutation job exercises the worker's budget boundary
  and the MCP terminal diagnostic in disposable source copies. It requires
  each designated test to pass on the original code and fail by assertion on
  the altered copy. The regular compatibility jobs enforce distinct line
  and branch coverage thresholds for MCP dispatch.

[Qualification ticket #382](https://github.com/Alien6-Studio/outerspace-apizr/issues/382)
