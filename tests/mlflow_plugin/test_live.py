"""Opt-in qualification against real MLflow and independently installed wheels."""

import json
import os
import signal
import socket
import sqlite3
import subprocess
import time
from contextlib import closing, suppress
from hashlib import sha256
from http.client import HTTPConnection, HTTPException
from pathlib import Path

import pytest

SERVER_PYTHON = os.environ.get("APIZR_TEST_MLFLOW_PYTHON")
CLIENT_PYTHON = os.environ.get("APIZR_TEST_MLFLOW_CLIENT_PYTHON")
pytestmark = pytest.mark.skipif(
    not SERVER_PYTHON or not CLIENT_PYTHON,
    reason="opt-in MLflow server and wheel fixture",
)


def _database_contents(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as connection:
        return tuple(connection.iterdump())


def _ready(process, port):
    deadline = time.monotonic() + 60
    while process.poll() is None and time.monotonic() < deadline:
        with closing(HTTPConnection("127.0.0.1", port, timeout=1)) as connection:
            try:
                connection.request("GET", "/health")
                with connection.getresponse() as response:
                    if response.status == 200:
                        return True
            except (OSError, HTTPException):
                time.sleep(0.1)
    return False


@pytest.fixture
def mlflow_server(tmp_path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    uri = f"http://127.0.0.1:{port}"
    database = tmp_path / "tracking.db"
    artifacts = tmp_path / "artifacts"
    server_python = Path(SERVER_PYTHON).absolute()
    server_env = {
        "MLFLOW_DISABLE_TELEMETRY": "true",
        "MLFLOW_DISABLE_AGENT_HINT": "true",
    }
    transcript = tmp_path / "server.log"
    with transcript.open("wb") as stream:
        process = subprocess.Popen(
            [
                server_python.parent / "mlflow",
                "server",
                "--host",
                "127.0.0.1",
                "--port",
                str(port),
                "--workers",
                "1",
                "--backend-store-uri",
                f"sqlite:///{database}",
                "--artifacts-destination",
                artifacts.as_uri(),
                "--serve-artifacts",
            ],
            env=server_env,
            cwd=tmp_path,
            stdout=stream,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            assert _ready(process, port), transcript.read_text()
            seeder = subprocess.run(
                [
                    server_python,
                    "-I",
                    Path(__file__).with_name("seed_mlflow.py"),
                    uri,
                    tmp_path,
                ],
                env=server_env,
                cwd=tmp_path,
                capture_output=True,
                text=True,
                timeout=90,
            )
            assert seeder.returncode == 0, seeder.stderr
            yield uri, json.loads(seeder.stdout), database
        finally:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGTERM)
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGKILL)
                process.wait(timeout=5)


def test_real_mlflow_through_installed_profile(mlflow_server, tmp_path):
    uri, fixture, database = mlflow_server
    initial_db = _database_contents(database)
    python = Path(CLIENT_PYTHON).absolute()
    command = [python.parent / "apizr-mlflow", "--tracking-uri", uri]

    def run(*args, expected=0):
        result = subprocess.run(
            [*command, *args],
            env={},
            cwd=tmp_path,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == expected, result.stderr
        if expected != 0:
            assert result.stdout == ""
            return result.stderr.strip()
        assert "provider-only-field" not in result.stdout
        return json.loads(result.stdout)

    experiment = run("experiment", fixture["experiment_id"])
    first_run = run("run", fixture["run_ids"][0], "--artifact", "model/weights.bin")
    assert experiment["kind"] == "experiment"
    assert first_run["run"]["experiment_id"] == experiment["experiment_id"]
    assert first_run["artifact"]["asserted_sha256"] is None

    models = []
    for index, run_id in enumerate(fixture["run_ids"], start=1):
        digest = sha256(f"fixture model version {index}\n".encode()).hexdigest()
        model = run(
            "model",
            fixture["name"],
            str(index),
            "--artifact",
            "weights.bin",
            "--sha256",
            digest,
        )
        assert model["kind"] == "model-version"
        assert model["version"] == str(index)
        assert model["run"] == {
            "run_id": run_id,
            "experiment_id": experiment["experiment_id"],
        }
        assert model["artifact"]["observed_sha256"] == digest
        assert model["artifact"]["asserted_sha256"] == digest
        models.append(model)
    assert (
        models[0]["artifact"]["observed_sha256"]
        == first_run["artifact"]["observed_sha256"]
    )
    assert models[0]["artifact"]["source_path"] == first_run["artifact"]["source_path"]
    assert (
        models[0]["artifact"]["observed_sha256"]
        != models[1]["artifact"]["observed_sha256"]
    )
    assert "/models/" in models[1]["artifact"]["source_path"]

    assert (
        run("model", fixture["name"], "latest", expected=2)
        == "mlflow_model_version_invalid"
    )
    assert (
        run("model", fixture["name"], "champion", expected=2)
        == "mlflow_model_version_invalid"
    )
    assert (
        run("model", fixture["name"], "999", expected=2)
        == "external_identity_unresolved"
    )
    assert (
        run(
            "model",
            fixture["name"],
            "1",
            "--artifact",
            "weights.bin",
            "--sha256",
            models[1]["artifact"]["observed_sha256"],
            expected=2,
        )
        == "external_artifact_digest_mismatch"
    )
    assert run("model", fixture["name"], "1", "--artifact", "missing.bin", expected=2)
    assert _database_contents(database) == initial_db

    verification = subprocess.run(
        [
            python,
            "-I",
            "-c",
            """import importlib.util
import json
import sys
from pathlib import Path

import apizr.external_models
import apizr_mlflow

for package in (apizr.external_models, apizr_mlflow):
    assert Path(package.__file__).resolve().is_relative_to(Path(sys.prefix).resolve())
for name in ("mlflow", "numpy", "pandas", "sklearn"):
    assert importlib.util.find_spec(name) is None
for reference in json.load(sys.stdin):
    parsed = apizr.external_models.EXTERNAL_REFERENCE.validate_python(reference)
    assert json.loads(parsed.model_dump_json()) == reference
""",
        ],
        env={},
        cwd=tmp_path,
        text=True,
        capture_output=True,
        timeout=15,
        input=json.dumps([experiment, first_run, *models]),
    )
    assert verification.returncode == 0, verification.stderr
