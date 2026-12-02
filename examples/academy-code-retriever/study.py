"""Prepare an operator-reviewed training job and evaluate its retained artifact."""

import argparse
import json
import shutil
from pathlib import Path

from dataset import ROOT, digest, json_bytes

from apizr.evaluation import EvaluationSpec, evaluate_rankings, evaluation_bytes
from apizr.evaluation.model import CandidateArtifact, DatasetSplit, RankingMetric
from apizr.experiment_jobs import (
    LocalExperimentWorker,
    admit_job,
    get_job,
    plan_job,
)
from apizr.experiment_requests import (
    ArtifactRef,
    ExperimentApprovalV1,
    ExperimentAuthorityV1,
    ExperimentRequestV1,
    Limits,
    authority_digest,
    request_bytes,
    request_digest,
)
from apizr.experiments.inputs import InputDeclaration
from apizr.experiments.inspection import inspect_experiment
from apizr.experiments.outputs import OutputDeclaration
from apizr.experiments.planning import MetricBinding, RunOptions, derive_plan
from apizr.experiments.runner import run_experiment
from apizr.experiments.serialization import plan_bytes, plan_digest, read_plan
from apizr.workspace.mcp_experiments import ExperimentSelection, JobSelection


def propose(features: Path, work: Path) -> dict:
    project = work / "project"
    project.mkdir(parents=True)
    shutil.copyfile(ROOT / "train.py", project / "train.py")
    shutil.copyfile(features / "training-input.json", project / "training-input.json")
    (project / "apizr.toml").write_text('schema_version="apizr.project/v1"\nroot="."\n')
    options = RunOptions(
        timeout_ms=10000,
        metrics=(
            MetricBinding(name="initial_loss", binding="INITIAL_LOSS"),
            MetricBinding(name="final_loss", binding="FINAL_LOSS"),
        ),
        outputs=(OutputDeclaration(name="reranker", reference="reranker.json"),),
    )
    inspection = inspect_experiment(
        project / "train.py",
        root=project,
        declarations=(
            InputDeclaration(name="training", reference="training-input.json"),
        ),
    )
    plan = derive_plan(inspection, execution=options)
    code = ArtifactRef(reference=plan.subject.reference, digest=plan.subject.digest)
    data = tuple(
        ArtifactRef(reference=item.reference, digest=item.digest)
        for item in plan.inputs
        if item.reference is not None and item.digest is not None
    )
    authority = ExperimentAuthorityV1(
        operator="academy-operator",
        executors=("local-process",),
        code=(code,),
        data=data,
        allow_network=True,
        max_timeout_seconds=10,
    )
    proposal = ExperimentRequestV1(
        proposer="academy-researcher",
        purpose="Fit diagonal weights for code retrieval on the training partition.",
        plan_digest=plan_digest(plan),
        executor="local-process",
        code=code,
        data=data,
        limits=Limits(timeout_seconds=10, network="egress"),
    )
    (work / "plan.json").write_bytes(plan_bytes(plan))
    (work / "authority.json").write_text(authority.model_dump_json())
    (work / "request.json").write_bytes(request_bytes(proposal))
    return {
        "request_digest": request_digest(proposal),
        "authority_digest": authority_digest(authority),
        "plan_digest": plan_digest(plan),
        "operator": authority.operator,
    }


def admit(work: Path, approval_file: Path) -> dict:
    project = work / "project"
    plan = read_plan((work / "plan.json").read_bytes())
    authority = ExperimentAuthorityV1.model_validate_json(
        (work / "authority.json").read_bytes()
    )
    approval = ExperimentApprovalV1.model_validate_json(approval_file.read_bytes())
    store = work / "jobs"
    job = plan_job(
        store,
        (work / "request.json").read_bytes(),
        plan=plan,
        authority=authority,
        approval=approval,
    )
    job = admit_job(
        store, job.job_id, authority=authority, worker=LocalExperimentWorker(project)
    )
    selection = ExperimentSelection(
        schema_version="apizr.mcp-experiment-selection/v1",
        project_root=str(project),
        plan=job.plan,
        authority=authority,
        job=JobSelection(
            store=str(store), job_id=job.job_id, execute=True, cancel=True
        ),
    )
    (work / "selection.json").write_text(selection.model_dump_json())
    (work / "operator.json").write_bytes(
        json_bytes(
            {
                "schema": "apizr.operator-policy/v1",
                "grants": [
                    {
                        "adapter": "repository",
                        "operation": "analyze",
                        "target": {"kind": "local", "root": str(project)},
                        "permissions": ["source.analyze"],
                    }
                ],
            }
        )
    )
    return {"job_id": job.job_id, "state": job.state}


def evaluate(work: Path, features: Path, splits: Path, partition: str, output: Path):
    selection = ExperimentSelection.model_validate_json(
        (work / "selection.json").read_bytes()
    )
    selected = selection.job
    if selected is None:
        raise ValueError("Select the approved training job before evaluation.")
    job = get_job(Path(selected.store), selected.job_id)
    if job.state != "succeeded" or job.run is None:
        raise ValueError("The reviewed training job has no successful Run.")
    artifact = next(item for item in job.run.outputs if item.name == "reranker")
    model = (work / "project" / "reranker.json").read_bytes()
    if digest(model) != artifact.digest:
        raise ValueError("The training artifact changed after the Run.")
    manifest = json.loads((splits / "split-manifest.json").read_bytes())
    split = next(item for item in manifest["splits"] if item["role"] == partition)
    output.mkdir()
    inputs = {
        "model": "reranker.json",
        "document_vectors": "documents.json",
        "queries": "queries.json",
        "partition": "partition.json",
    }
    (output / inputs["model"]).write_bytes(model)
    shutil.copyfile(features / "documents.json", output / inputs["document_vectors"])
    shutil.copyfile(features / f"{partition}-queries.json", output / inputs["queries"])
    (output / inputs["partition"]).write_bytes(
        json_bytes(
            {
                "split_digest": split["digest"],
                "protocol_sha256": manifest["protocol_sha256"],
                "catalog_sha256": manifest["catalog_sha256"],
            }
        )
    )
    shutil.copyfile(ROOT / "rank.py", output / "rank.py")
    observations = tuple(
        OutputDeclaration(name=method, reference=f"{method}-rankings.json")
        for method in ("bm25", "cosine", "reranker")
    )
    record = run_experiment(
        output / "rank.py",
        root=output,
        declarations=tuple(
            InputDeclaration(name=name, reference=reference)
            for name, reference in inputs.items()
        ),
        options=RunOptions(outputs=observations, timeout_ms=10000),
    )
    if record.run.status != "success":
        raise ValueError(f"Ranking failed with {record.run.diagnostics!r}.")
    # Read the operator-selected labels only after the ranking Run is retained.
    judgments = (splits / partition / "labels.json").read_bytes()
    metrics = {}
    for prediction in record.run.outputs:
        spec = EvaluationSpec(
            candidate=CandidateArtifact(
                run_digest=record.run_digest,
                output=prediction.name,
                digest=prediction.digest,
            ),
            partition=partition,
            splits=tuple(
                DatasetSplit.model_validate_json(json_bytes(item))
                for item in manifest["splits"]
            ),
            metrics=(
                RankingMetric(name="recall", k=1),
                RankingMetric(name="mrr", k=10),
                RankingMetric(name="ndcg", k=10),
            ),
        )
        report = evaluate_rankings(
            spec,
            record,
            predictions=(output / f"{prediction.name}-rankings.json").read_bytes(),
            judgments=judgments,
        )
        (output / f"{prediction.name}-evaluation.json").write_bytes(
            evaluation_bytes(report)
        )
        metrics[prediction.name] = {
            f"{item.name}@{item.k}": item.value for item in report.metrics
        }
    observed_inputs = {item.name: item.digest for item in record.run.observed_inputs}
    result = {
        "partition": partition,
        "queries": len(split["query_ids"]),
        "training_job_id": job.job_id,
        "training_run_digest": job.progress.run_digest,
        "ranking_run_digest": record.run_digest,
        "reranker_sha256": artifact.digest,
        "document_vectors_sha256": observed_inputs["document_vectors"],
        "query_vectors_sha256": observed_inputs["queries"],
        "rankings_sha256": {item.name: item.digest for item in record.run.outputs},
        "metrics": metrics,
    }
    if partition == "validation":
        protocol = json.loads((ROOT / "protocol.json").read_bytes())
        gain = metrics["reranker"]["ndcg@10"] - metrics["cosine"]["ndcg@10"]
        result["recommendation"] = {
            "ndcg_at_10_gain": gain,
            "minimum_gain": protocol["validation_minimum_gain"],
            "candidate": (
                "reranker" if gain >= protocol["validation_minimum_gain"] else "cosine"
            ),
        }
    (output / "evaluation.json").write_bytes(json_bytes(result))
    return result


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--work", type=Path, required=True)
    operations = cli.add_subparsers(dest="operation", required=True)
    proposal = operations.add_parser("propose")
    proposal.add_argument("--features", type=Path, required=True)
    approval = operations.add_parser("admit")
    approval.add_argument("--approval", type=Path, required=True)
    score = operations.add_parser("evaluate")
    score.add_argument("--features", type=Path, required=True)
    score.add_argument("--splits", type=Path, required=True)
    score.add_argument(
        "--partition", choices=("validation", "final_test"), required=True
    )
    score.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    work = args.work.resolve()
    if args.operation == "propose":
        result = propose(args.features, work)
    elif args.operation == "admit":
        result = admit(work, args.approval)
    else:
        result = evaluate(
            work, args.features, args.splits, args.partition, args.output.resolve()
        )
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
