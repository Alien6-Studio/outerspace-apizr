# Apizr MLflow read profile

This optional profile is in development for Apizr 0.5.0. Install the core and
profile wheels built from the same checkout. They currently inherit the
repository's package version, so use the local core wheel when installing.

```sh
uv build --wheel --out-dir /tmp/apizr-mlflow-wheels .
uv build --wheel --out-dir /tmp/apizr-mlflow-wheels plugins/mlflow
uv venv --python 3.11 /tmp/apizr-mlflow-client
uv pip install --python /tmp/apizr-mlflow-client/bin/python /tmp/apizr-mlflow-wheels/*.whl
```

Use the `apizr-mlflow` console script from that environment. Select the server
origin and the exact experiment ID, run ID, or registered model name and
positive numeric version.

```sh
apizr-mlflow --tracking-uri http://127.0.0.1:5000 experiment 1
apizr-mlflow --tracking-uri http://127.0.0.1:5000 run "$MLFLOW_RUN_ID"
apizr-mlflow --tracking-uri http://127.0.0.1:5000 model retriever 2 \
  --artifact MLmodel --sha256 "$EXPECTED_SHA256"
```

The command emits one `apizr.external-reference/v1` JSON document. The
[schema](../../specs/apizr-external-reference-v1.schema.json) and
`apizr.external_models.EXTERNAL_REFERENCE` support offline validation.

- A model version records its registry origin, exact name and version, and
  any linked run and experiment IDs. An external run ID identifies a record
  within its tracker. An Apizr Experiment Run and a serving bundle have their
  own contracts and identities.
- `--artifact` observes one relative file. Its reference contains the source
  path, byte size and SHA-256 computed over the bytes received. `--sha256`
  supplies an independent assertion. A mismatch or an unavailable file fails
  the read. A metadata-only read has a null artifact field.
- Use a trusted, dedicated HTTPS origin or literal loopback HTTP. The
  tracking API, registry and artifact proxy share that origin. Artifact reads
  accept MLflow's hostless proxy URIs and registered run-relative roots bound
  to the linked run. The profile refuses aliases, redirects, direct storage
  URLs and credential-bearing URLs. It issues GETs and retains only the
  identity fields and file observations. It uses no MLflow SDK and streams
  file bytes for hashing, without retaining or loading model files.
- The read profile accepts metadata up to 2 MiB and individual files up to
  64 MiB. It uses an HTTP socket timeout of 15 seconds.

The Python API offers the same reads through `apizr_mlflow.MLflowReader`.
Pass an `apizr.external_models.ArtifactSelection` to
`read_run` or `read_model_version` to include a file observation.

## Qualify with a local MLflow server

Install the real server into a separate Python environment. The test starts
a loopback-only server with its own SQLite database and artifact directory.

```sh
uv venv --python 3.11 /tmp/apizr-mlflow-server
uv pip install --python /tmp/apizr-mlflow-server/bin/python mlflow==3.18.0
APIZR_TEST_MLFLOW_PYTHON=/tmp/apizr-mlflow-server/bin/python \
APIZR_TEST_MLFLOW_CLIENT_PYTHON=/tmp/apizr-mlflow-client/bin/python \
  uv run --locked pytest tests/mlflow_plugin/test_live.py
```
