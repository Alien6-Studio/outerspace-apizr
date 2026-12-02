"""Seed the qualification server with two immutable test inputs and a movable alias."""

import json
import sys
from contextlib import redirect_stdout
from pathlib import Path

from mlflow import MlflowClient, set_tracking_uri


def seed(origin: str, root: Path) -> dict:
    set_tracking_uri(origin)
    client = MlflowClient(tracking_uri=origin, registry_uri=origin)
    experiment_id = client.create_experiment("Local Apizr reference qualification")
    client.set_experiment_tag(experiment_id, "fixture", "provider-only-field")
    name = "reviewed-model"
    client.create_registered_model(name)
    run_ids = []
    for version in (1, 2):
        run = client.create_run(experiment_id)
        run_id = run.info.run_id
        run_ids.append(run_id)
        client.log_param(run_id, "fixture", "provider-only-field")
        artifact_dir = root / str(version)
        artifact_dir.mkdir()
        artifact = artifact_dir / "weights.bin"
        artifact.write_bytes(f"fixture model version {version}\n".encode())
        model_id = None
        if version == 1:
            client.log_artifact(run_id, str(artifact), artifact_path="model")
            source = f"runs:/{run_id}/model"
        else:
            logged_model = client.create_logged_model(
                experiment_id, name=name, source_run_id=run_id
            )
            model_id = logged_model.model_id
            client.log_model_artifacts(model_id, str(artifact_dir))
            client.finalize_logged_model(model_id, "READY")
            source = f"models:/{model_id}"
        client.set_terminated(run_id)
        created = client.create_model_version(
            name,
            source,
            run_id=run_id,
            description="provider-only-field",
            model_id=model_id,
        )
        assert created.version == str(version)
    client.set_registered_model_alias(name, "champion", "2")
    return {"experiment_id": experiment_id, "run_ids": run_ids, "name": name}


if __name__ == "__main__":
    with redirect_stdout(sys.stderr):
        fixture = seed(sys.argv[1], Path(sys.argv[2]))
    print(json.dumps(fixture))
