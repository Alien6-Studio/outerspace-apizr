"""Compare one retained Apizr training Run with a separate local MLflow record."""

import argparse
import json
from hashlib import sha256
from pathlib import Path

import mlflow


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--apizr-run", type=Path, required=True)
    cli.add_argument("--model", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    root = args.output.resolve()
    root.mkdir()
    run_bytes = args.apizr_run.read_bytes()
    run_id = sha256(run_bytes).hexdigest()
    run = json.loads(run_bytes)
    metrics = {row["name"]: float(row["value"]) for row in run["metrics"]}
    artifact = next(item for item in run["outputs"] if item["name"] == "reranker")
    model_digest = sha256(args.model.read_bytes()).hexdigest()
    if artifact["digest"] != model_digest or run["status"] != "success":
        raise ValueError("The model must match the successful retained training Run.")

    mlflow.set_tracking_uri(f"sqlite:///{root / 'mlflow.sqlite'}")
    experiment_id = mlflow.create_experiment(
        "academy-code-retriever", artifact_location=(root / "artifacts").as_uri()
    )
    with mlflow.start_run(experiment_id=experiment_id) as observed:
        mlflow.log_metrics(metrics)
        mlflow.set_tags({"apizr_run_sha256": run_id, "reranker_sha256": model_digest})
        mlflow.log_artifact(str(args.model))
    retained = mlflow.get_run(observed.info.run_id)
    downloaded = mlflow.artifacts.download_artifacts(
        run_id=observed.info.run_id, artifact_path=args.model.name
    )
    if (
        retained.data.metrics != metrics
        or sha256(Path(downloaded).read_bytes()).hexdigest() != model_digest
    ):
        raise ValueError("The MLflow record differs from the retained Run or model.")
    report = {
        "run_digest": run_id,
        "mlflow_run_id": retained.info.run_id,
        "matched_metrics": metrics,
        "matched_artifact_sha256": model_digest,
        "tracking_store": "local-sqlite",
    }
    (root / "comparison.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    )
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
