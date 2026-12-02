import json
from hashlib import sha256
from http.client import HTTPResponse
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace

import pytest
from apizr_mlflow import MLflowReader, MLflowReadError
from apizr_mlflow import transport as http
from apizr_mlflow.cli import main
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from apizr.external_models import EXTERNAL_REFERENCE, ArtifactSelection, ExternalSource

ROOT = Path(__file__).resolve().parents[2]
RUN_ID = "0123456789abcdef0123456789abcdef"
MODEL = "/api/2.0/mlflow/model-versions/get?name=reviewed+model&version=2"
DOWNLOAD = MODEL.replace("/get?", "/get-download-uri?")
RUN = f"/api/2.0/mlflow/runs/get?run_id={RUN_ID}"
EXPERIMENT = "/api/2.0/mlflow/experiments/get?experiment_id=17"
ARTIFACT_ROOT = "/api/2.0/mlflow-artifacts/artifacts/"
RUN_ROOT = f"17/{RUN_ID}/artifacts"
MODEL_ROOT = f"17/models/m-{RUN_ID}/artifacts"
ARTIFACT = b"reviewed artifact bytes\n"
DIGEST = sha256(ARTIFACT).hexdigest()


def _wire(body, status=200, **headers):
    headers.setdefault("Content_Length", str(len(body)))
    head = "".join(
        f"{key.replace('_', '-')}: {value}\r\n" for key, value in headers.items()
    )
    return f"HTTP/1.1 {status} Fixture\r\n{head}\r\n".encode() + body


def _json(value):
    return _wire(json.dumps(value).encode())


@pytest.fixture
def api(monkeypatch):
    fixture = json.loads(
        (ROOT / "tests/fixtures/external-models/v1/mlflow-responses.json").read_bytes()
    )
    replies = {
        MODEL: _json({"model_version": fixture["model_version"]}),
        DOWNLOAD: _json({"artifact_uri": f"mlflow-artifacts:/{MODEL_ROOT}"}),
        RUN: _json({"run": fixture["run"]}),
        EXPERIMENT: _json({"experiment": fixture["experiment"]}),
        f"{ARTIFACT_ROOT}{MODEL_ROOT}/weights.bin": _wire(ARTIFACT),
        f"{ARTIFACT_ROOT}{RUN_ROOT}/model/weights.bin": _wire(ARTIFACT),
    }
    calls = []

    def connect(host, port, *, timeout):
        assert (host, port, timeout) == ("127.0.0.1", 5000, 15)
        path = None

        def request(method, url):
            nonlocal path
            calls.append((method, url))
            path = url

        def getresponse():
            response = HTTPResponse(
                SimpleNamespace(makefile=lambda *_: BytesIO(replies[path]))
            )
            response.begin()
            return response

        return SimpleNamespace(
            request=request, getresponse=getresponse, close=lambda: None
        )

    monkeypatch.setattr(http, "HTTPConnection", connect)
    return SimpleNamespace(
        reader=MLflowReader("http://127.0.0.1:5000/"),
        fixture=fixture,
        replies=replies,
        calls=calls,
    )


def test_model_run_and_experiment_round_trip(api):
    model = api.reader.read_model_version(
        "reviewed model",
        "2",
        artifact=ArtifactSelection(path="weights.bin", asserted_sha256=DIGEST),
    )
    run = api.reader.read_run(
        RUN_ID, artifact=ArtifactSelection(path="model/weights.bin")
    )
    experiment = api.reader.read_experiment("17")
    assert model.run == run.run
    assert run.run.experiment_id == experiment.experiment_id
    assert model.version == "2"
    assert experiment.name == "Review fixture"
    assert model.artifact.model_dump() == {
        "path": "weights.bin",
        "source_path": f"{MODEL_ROOT}/weights.bin",
        "observed_sha256": DIGEST,
        "observed_size": len(ARTIFACT),
        "asserted_sha256": DIGEST,
    }
    assert run.artifact.observed_sha256 == DIGEST
    assert run.artifact.asserted_sha256 is None
    schema = json.loads(
        (ROOT / "specs/apizr-external-reference-v1.schema.json").read_bytes()
    )
    assert schema == EXTERNAL_REFERENCE.json_schema()
    Draft202012Validator.check_schema(schema)
    for reference in (model, run, experiment):
        raw = reference.model_dump_json()
        assert "provider-only-field" not in raw
        assert EXTERNAL_REFERENCE.validate_json(raw) == reference
        Draft202012Validator(schema).validate(json.loads(raw))
    assert api.calls == [
        ("GET", path)
        for path in (
            MODEL,
            RUN,
            DOWNLOAD,
            f"{ARTIFACT_ROOT}{MODEL_ROOT}/weights.bin",
            RUN,
            f"{ARTIFACT_ROOT}{RUN_ROOT}/model/weights.bin",
            EXPERIMENT,
        )
    ]


def test_run_relative_model_root_and_metadata_only(api):
    model = api.reader.read_model_version("reviewed model", "2")
    assert model.artifact is None
    assert api.calls == [("GET", MODEL), ("GET", RUN)]
    api.replies[DOWNLOAD] = _json({"artifact_uri": f"runs:/{RUN_ID}/model"})
    assert (
        api.reader.read_model_version(
            "reviewed model", "2", artifact=ArtifactSelection(path="weights.bin")
        ).artifact.source_path
        == f"{RUN_ROOT}/model/weights.bin"
    )


def test_model_without_linked_run(api):
    version = api.fixture["model_version"]
    del version["run_id"]
    api.replies[MODEL] = _json({"model_version": version})
    model = api.reader.read_model_version("reviewed model", "2")
    assert model.run is None
    assert api.calls == [("GET", MODEL)]


@pytest.mark.parametrize("version", ["latest", "alias", "0", "02", "-1", "2.0", "2\n"])
def test_refuse_non_exact_version_before_io(api, version):
    with pytest.raises(MLflowReadError, match="mlflow_model_version_invalid"):
        api.reader.read_model_version("reviewed model", version)
    assert api.calls == []


@pytest.mark.parametrize(
    "field,value",
    [("name", "different"), ("version", "3"), ("status", "PENDING_REGISTRATION")],
)
def test_refuse_different_or_unready_version(api, field, value):
    api.fixture["model_version"][field] = value
    api.replies[MODEL] = _json({"model_version": api.fixture["model_version"]})
    with pytest.raises(MLflowReadError, match="external_identity_unresolved"):
        api.reader.read_model_version("reviewed model", "2")
    assert api.calls == [("GET", MODEL)]


def test_refuse_different_run_and_deleted_experiment(api):
    api.fixture["run"]["info"]["run_id"] = "a" * 32
    api.replies[RUN] = _json({"run": api.fixture["run"]})
    api.fixture["experiment"]["lifecycle_stage"] = "deleted"
    api.replies[EXPERIMENT] = _json({"experiment": api.fixture["experiment"]})
    with pytest.raises(MLflowReadError, match="external_identity_unresolved"):
        api.reader.read_run(RUN_ID)
    with pytest.raises(MLflowReadError, match="external_identity_unresolved"):
        api.reader.read_experiment("17")


@pytest.mark.parametrize(
    "uri,error",
    [
        ("file:///reviewed/model", "external_artifact_uri_unsupported"),
        ("https://user@storage.example.org/model", "external_artifact_uri_unsupported"),
        (
            "mlflow-artifacts://storage.example.org/model",
            "external_artifact_uri_unsupported",
        ),
        ("mlflow-artifacts:/17/model/../other", "external_artifact_uri_unsupported"),
        ("mlflow-artifacts:/17/model/%2e%2e", "external_artifact_uri_unsupported"),
        (
            "mlflow-artifacts:/17/model?download=true",
            "external_artifact_uri_unsupported",
        ),
        ("runs:/" + "a" * 32 + "/model", "external_identity_unresolved"),
        (None, "external_artifact_uri_unsupported"),
    ],
)
def test_refuse_untrusted_artifact_uris(api, uri, error):
    api.replies[DOWNLOAD] = _json({"artifact_uri": uri})
    with pytest.raises(MLflowReadError, match=error):
        api.reader.read_model_version(
            "reviewed model", "2", artifact=ArtifactSelection(path="weights.bin")
        )
    assert api.calls == [("GET", path) for path in (MODEL, RUN, DOWNLOAD)]


def test_refuse_unavailable_and_mismatched_artifacts(api):
    path = f"{ARTIFACT_ROOT}{MODEL_ROOT}/weights.bin"
    selection = ArtifactSelection(path="weights.bin", asserted_sha256=DIGEST)
    for reply, error in (
        (_wire(b"", 404), "external_identity_unresolved"),
        (_wire(b"different"), "external_artifact_digest_mismatch"),
        (
            _wire(b"", 302, Location="https://storage.example.org/weights"),
            "external_redirect_refused",
        ),
        (_wire(b"truncated", Content_Length="100"), "external_response_incomplete"),
        (_wire(b"compressed", Content_Encoding="gzip"), "external_response_invalid"),
        (
            _wire(b"", Content_Length=str(http.MAX_ARTIFACT_BYTES + 1)),
            "external_read_limit_exceeded",
        ),
    ):
        api.calls.clear()
        api.replies[path] = reply
        with pytest.raises(MLflowReadError, match=error):
            api.reader.read_model_version("reviewed model", "2", artifact=selection)
        assert api.calls == [("GET", url) for url in (MODEL, RUN, DOWNLOAD, path)]


def test_body_limit_applies_without_length_header(api, monkeypatch):
    monkeypatch.setattr(http, "MAX_METADATA_BYTES", 8)
    api.replies[RUN] = b"HTTP/1.0 200 Fixture\r\n\r\n" + b"x" * 9
    with pytest.raises(MLflowReadError, match="external_read_limit_exceeded"):
        api.reader.read_run(RUN_ID)


@pytest.mark.parametrize("payload", [b'{"run":0,"run":1}', b"[]", b"non-json"])
def test_malformed_metadata(api, payload):
    api.replies[RUN] = _wire(payload)
    with pytest.raises(MLflowReadError, match="external_response_invalid"):
        api.reader.read_run(RUN_ID)


@pytest.mark.parametrize(
    "uri",
    [
        "http://tracking.example.org",
        "https://user@registry.example.org",
        "https://registry.example.org/prefix",
        "https://registry.example.org?token=redacted",
        "https://registry.example.org:65536",
        "https://tracking..example.org",
        "file:///reviewed/model",
        "https://registry.example.org\n",
    ],
)
def test_origin_must_be_explicit_and_credential_free(uri):
    with pytest.raises(MLflowReadError, match="^external_origin_invalid$"):
        MLflowReader(uri)


def test_canonical_trusted_origins():
    assert (
        ExternalSource(
            system="mlflow", origin="https://TRACKING.example.org:443/"
        ).origin
        == "https://tracking.example.org"
    )
    assert (
        ExternalSource(system="mlflow", origin="http://[::1]:80/").origin
        == "http://[::1]"
    )


@pytest.mark.parametrize(
    "path", ["/weight.bin", "a//b", "a/../b", "a/./b", "a%2fb", "a\\b", "a?b"]
)
def test_reject_unsafe_file_selection(path):
    with pytest.raises(ValidationError):
        ArtifactSelection(path=path)


def test_reference_does_not_validate_mutated_evidence(api):
    ref = api.reader.read_run(
        RUN_ID, artifact=ArtifactSelection(path="model/weights.bin")
    )
    raw = ref.model_dump()
    raw["artifact"]["asserted_sha256"] = "0" * 64
    with pytest.raises(ValidationError, match="external_artifact_digest_mismatch"):
        EXTERNAL_REFERENCE.validate_python(raw)
    raw["artifact"]["asserted_sha256"] = None
    raw["artifact"]["source_path"] = "a/different.bin"
    with pytest.raises(ValidationError, match="external_artifact_path_mismatch"):
        EXTERNAL_REFERENCE.validate_python(raw)
    del raw["artifact"]
    raw["apizr_run_digest"] = DIGEST
    with pytest.raises(ValidationError):
        EXTERNAL_REFERENCE.validate_python(raw)


def test_cli_model_and_rejected_inputs(api, capsys):
    args = ["--tracking-uri", "http://127.0.0.1:5000", "model", "reviewed model"]
    assert main(args + ["2", "--artifact", "weights.bin", "--sha256", DIGEST]) == 0
    assert json.loads(capsys.readouterr().out)["artifact"]["asserted_sha256"] == DIGEST
    assert main([*args, "latest"]) == 2
    assert capsys.readouterr().err == "mlflow_model_version_invalid\n"
    with pytest.raises(SystemExit) as exc:
        main([*args, "2", "--sha256", DIGEST])
    assert exc.value.code == 2
    assert "--sha256 requires --artifact" in capsys.readouterr().err
