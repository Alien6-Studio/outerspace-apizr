"""Reproduce the v2 resident serving qualification with the retained CodeRankEmbed Run."""

import argparse
import json
import platform
import runpy
import time
from hashlib import file_digest, sha256
from pathlib import Path

import anyio

from apizr.evaluation import read_evaluation_spec
from apizr.experiments.history import show_run
from apizr.external_models import ExternalArtifactReference, ExternalSource
from apizr.promotion import (
    PinnedHuggingFaceVersion,
    PretrainedModelCandidate,
    PretrainedPromotionPolicy,
    PromotionApproval,
    PromotionProposal,
    promotion_bytes,
    promotion_digest,
    splits_digest,
)
from apizr.serving import ServingDeclarationV2, build_serving
from apizr.workspace.analysis_session import load_scope
from apizr.workspace.operator_policy import OperatorPolicy
from apizr.workspace.promotion_session import record_history_promotion, review_history

HERE = Path(__file__).resolve().parent
WEIGHTS = "model/model.safetensors"
LOADER = b"""

def _apizr_load_model(snapshot: Path) -> None:
    os.environ["APIZR_CODERANK_WORKSPACE"] = str(snapshot)
    _state["ranker"] = _load()
"""


def _decision(workspace, evidence, output):
    spec_raw = (workspace / "final_test-spec.json").read_bytes()
    spec = read_evaluation_spec(spec_raw)
    evaluation = show_run(workspace / "history", spec.candidate.run_digest)
    model = evidence["model"]
    name, revision = model["repository"], model["revision"]
    artifact = Path(WEIGHTS).name
    observed = {item.name: item for item in evaluation.run.observed_inputs}
    model_input = f"model:{artifact}"
    pin = model["files"][artifact]["sha256"]
    external = PinnedHuggingFaceVersion(
        source=ExternalSource(system="huggingface", origin="https://huggingface.co"),
        model_name=name,
        version=revision,
        artifact=ExternalArtifactReference(
            path=artifact,
            source_path=f"{name}/resolve/{revision}/{artifact}",
            observed_sha256=pin,
            observed_size=observed[model_input].size,
            asserted_sha256=pin,
        ),
    )
    # This test policy exercises the product admission path on the existing
    # evaluation. It is not a prospective research or release policy.
    policy = PretrainedPromotionPolicy.model_validate(
        {
            "target": "code-retriever-serving-qualification",
            "operator": "serving-fixture-operator",
            "evaluation_source_sha256": evaluation.run.subject.digest,
            "splits_digest": splits_digest(spec.splits),
            "model": external,
            "model_input": model_input,
            "evaluation_inputs": tuple(
                {"name": item.name, "sha256": item.digest}
                for item in observed.values()
                if item.name != model_input
            ),
            "metrics": ({"name": "recall", "k": 10, "minimum": 1.0},),
        }
    )
    proposal = PromotionProposal(
        target=policy.target,
        proposer="serving-fixture-proposer",
        candidate=PretrainedModelCandidate(external=external),
        evaluation_spec_digest=sha256(spec_raw).hexdigest(),
    )
    configuration = workspace / "apizr.toml"
    settings = 'schema_version="apizr.project/v1"\nroot="."\n'
    try:
        with configuration.open("x") as stream:
            stream.write(settings)
    except FileExistsError:
        if configuration.read_text() != settings:
            raise ValueError(
                "The retained evaluation has a different project definition"
            ) from None
    target = {"kind": "local", "root": str(workspace)}
    authority = OperatorPolicy.model_validate_json(
        json.dumps(
            {
                "schema": "apizr.operator-policy/v1",
                "grants": [
                    {
                        "adapter": "repository",
                        "operation": "analyze",
                        "target": target,
                        "permissions": ["source.analyze"],
                    },
                    {
                        "adapter": "experiments",
                        "operation": "history.read",
                        "target": target,
                        "permissions": ["experiments.read"],
                        "store": "history",
                    },
                ],
            }
        )
    )
    scope = load_scope(configuration, authority)
    split = runpy.run_path(str(HERE / "benchmark.py"))["_splits"]
    _, labels, _ = split(
        json.loads((HERE / "protocol.json").read_bytes()),
        json.loads((workspace / "corpus.json").read_bytes()),
    )
    sealed = output / "sealed-labels.json"
    sealed.write_bytes(labels["final_test"])
    decisions = output / "decisions"
    review = review_history(
        scope, proposal, policy, spec, store="history", sealed_labels=sealed
    )
    decision = record_history_promotion(
        scope,
        proposal,
        policy,
        spec,
        store="history",
        sealed_labels=sealed,
        decisions=decisions,
        approval=PromotionApproval(
            approver=policy.operator,
            review_digest=promotion_digest(review),
            decision="granted",
        ),
    )
    if decision.outcome != "selected":
        raise RuntimeError(
            "The retained fixture did not meet the serving qualification threshold"
        )
    return decision, decisions, observed


def prepare(work, output, wheelhouse, system, machine, python):
    transport = runpy.run_path(str(HERE / "transport.py"))
    workspace, source, evidence = transport["_evaluated_model"](work)
    output.mkdir(parents=True, exist_ok=False)
    decision, decisions, observed = _decision(workspace, evidence, output)
    assets = []
    for name in ("corpus", *(f"model:{item}" for item in evidence["model"]["files"])):
        item = observed[name]
        assets.append(
            {
                "path": item.reference,
                "evaluation_input": name,
                "sha256": item.digest,
                "size": item.size,
            }
        )
    wheels = []
    for path in sorted(wheelhouse.glob("*.whl")):
        distribution, version, *_ = path.name.split("-")
        with path.open("rb") as stream:
            digest = file_digest(stream, "sha256").hexdigest()
        wheels.append(
            {
                "distribution": distribution.lower().replace("_", "-"),
                "version": version,
                "sha256": digest,
            }
        )
    code = output / "retriever.py"
    code.write_bytes(source + LOADER)
    spec = ServingDeclarationV2.model_validate(
        {
            "schema_version": "apizr.serving/v2",
            "decision_digest": promotion_digest(decision),
            "source_sha256": sha256(code.read_bytes()).hexdigest(),
            "weights_sha256": decision.review.proposal.candidate.sha256,
            "callable": "retrieve",
            "backend": "direct",
            "lifecycle": "resident",
            "device": "cpu",
            "cancellation": "request-only",
            "weights_path": WEIGHTS,
            "assets": tuple(assets),
            "minimum_memory_bytes": 3 * 1024**3,
            "environment": {
                "system": system,
                "machine": machine,
                "python": python,
                "wheels": tuple(wheels),
            },
        }
    )
    declaration = output / "serving.json"
    declaration.write_bytes(promotion_bytes(spec))
    for mode in ("rest", "mcp"):
        build_serving(
            mode,
            code,
            output / mode,
            declaration=declaration,
            decisions=decisions,
            weights=workspace,
            module_name="resident_coderankembed",
        )


def measure(work, bundles, output):
    helpers = runpy.run_path(str(HERE / "transport.py"))
    workspace, _, evidence = helpers["_evaluated_model"](work)
    queries, rankings = helpers["_inputs"](work, limit=12)
    rest, mcp = bundles / "rest", bundles / "mcp"
    output.mkdir(parents=True, exist_ok=False)
    cold, warm, batched, rss = [], [], [], []
    for trial in range(3):
        start = time.perf_counter_ns()
        with helpers["_rest"](
            rest, workspace, output / f"rest-{trial}.log", startup_timeout=120
        ) as (client, route, pid):
            check = client.post(route, json={"queries": queries[:1], "limit": 10})
            cold.append(helpers["_ms"](start))
            assert check.status_code == 200 and check.json() == rankings[:1]
            check = client.post(route, json={"queries": queries[8:], "limit": 10})
            assert check.status_code == 200 and check.json() == rankings[8:]
            for inputs, expected, samples, count in (
                (queries[:1], rankings[:1], warm, 12),
                (queries[:8], rankings[:8], batched, 6),
            ):
                for _ in range(count):
                    start = time.perf_counter_ns()
                    check = client.post(route, json={"queries": inputs, "limit": 10})
                    samples.append(helpers["_ms"](start))
                    assert check.status_code == 200 and check.json() == expected
            assert client.post(route, json={"queries": [1]}).status_code == 422
            if platform.system() == "Linux":
                status = Path(f"/proc/{pid}/status").read_text().splitlines()
                rss.append(
                    int(
                        next(
                            entry.split()[1]
                            for entry in status
                            if entry.startswith("VmRSS:")
                        )
                    )
                    * 1024
                )
            else:
                import subprocess

                rss.append(
                    int(
                        subprocess.check_output(
                            ["ps", "-o", "rss=", "-p", str(pid)], timeout=5
                        ).strip()
                    )
                    * 1024
                )
    print("v2 REST reproduced all final-test rankings", flush=True)
    mcp_cold, mcp_warm, mcp_batches = [], [], []
    for _ in range(3):
        first, single, batch = anyio.run(
            helpers["_mcp_run"], mcp, workspace, queries, rankings
        )
        mcp_cold.append(first)
        mcp_warm.extend(single)
        mcp_batches.extend(batch)
    print("v2 MCP reproduced all final-test rankings", flush=True)
    summary = helpers["_summary"]
    return {
        "scope": "serving qualification fixture, not a release selection",
        "platform": [platform.system(), platform.machine(), platform.python_version()],
        "model_revision": evidence["model"]["revision"],
        "weights_sha256": evidence["model"]["files"][Path(WEIGHTS).name]["sha256"],
        "rankings_sha256": evidence["rankings_sha256"],
        "qualification_decision": json.loads((bundles / "serving.json").read_bytes())[
            "decision_digest"
        ],
        "declaration_sha256": sha256(
            (bundles / "serving.json").read_bytes()
        ).hexdigest(),
        "final_test_queries": len(queries),
        "rest": {
            "cold": summary(cold),
            "single": summary(warm),
            "batch_of_eight": summary(batched),
            "maximum_sampled_resident_bytes": max(rss),
        },
        "mcp_stdio": {
            "cold": summary(mcp_cold),
            "single": summary(mcp_warm),
            "batch_of_eight": summary(mcp_batches),
        },
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--work", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("prepare")
    setup.add_argument("--wheelhouse", required=True, type=Path)
    setup.add_argument("--system", default=platform.system())
    setup.add_argument("--machine", default=platform.machine())
    setup.add_argument("--python", default=platform.python_version())
    benchmark = commands.add_parser("measure")
    benchmark.add_argument("--bundles", required=True, type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(
            args.work.resolve(),
            args.output.resolve(),
            args.wheelhouse,
            args.system,
            args.machine,
            args.python,
        )
    else:
        result = measure(
            args.work.resolve(), args.bundles.resolve(), args.output.resolve()
        )
        (args.output / "resident.json").write_text(
            json.dumps(result, indent=2, sort_keys=True) + "\n"
        )
