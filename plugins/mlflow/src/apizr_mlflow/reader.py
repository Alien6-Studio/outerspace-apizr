"""Read exact registry, run and experiment identities using the MLflow REST API."""

from hashlib import sha256
from typing import Annotated, TypeVar
from urllib.parse import urlsplit

from pydantic import Field, TypeAdapter, ValidationError

from apizr.external_models import (
    ArtifactSelection,
    ExternalArtifactReference,
    ExternalExperimentReference,
    ExternalModelVersionReference,
    ExternalRunIdentity,
    ExternalRunReference,
    ExternalSource,
)
from apizr.external_models.model import ArtifactPath, ExternalIdentifier

from .transport import (
    MAX_ARTIFACT_BYTES,
    MLflowReadError,
    get_chunks,
    get_metadata,
    object_value,
)

_NAME: TypeAdapter[str] = TypeAdapter(ExternalIdentifier)
_VERSION: TypeAdapter[str] = TypeAdapter(
    Annotated[str, Field(pattern=r"^[1-9][0-9]{0,18}$")]
)
_EXPERIMENT_ID: TypeAdapter[str] = TypeAdapter(
    Annotated[str, Field(pattern=r"^(?:0|[1-9][0-9]{0,18})$")]
)
_RUN_ID: TypeAdapter[str] = TypeAdapter(
    Annotated[str, Field(pattern=r"^[0-9a-f]{32}$")]
)
_ARTIFACT_PATH: TypeAdapter[str] = TypeAdapter(ArtifactPath)
_SELECTION: TypeAdapter[ArtifactSelection] = TypeAdapter(ArtifactSelection)
_PROXY_URI_PREFIX = "mlflow-artifacts:/"
_ARTIFACT_ENDPOINT = "/api/2.0/mlflow-artifacts/artifacts/"

T = TypeVar("T")


def _validate(adapter: TypeAdapter[T], value: object, error: str) -> T:
    try:
        return adapter.validate_python(value, strict=True)
    except ValidationError:
        raise MLflowReadError(error) from None


def _proxy_path(uri: object) -> str:
    if not isinstance(uri, str) or not uri.startswith(_PROXY_URI_PREFIX):
        raise MLflowReadError("external_artifact_uri_unsupported")
    return _validate(
        _ARTIFACT_PATH,
        uri.removeprefix(_PROXY_URI_PREFIX),
        "external_artifact_uri_unsupported",
    )


class MLflowReader:
    """Read from one explicitly chosen MLflow tracking and registry server."""

    def __init__(self, tracking_uri: str):
        try:
            self._source = ExternalSource(system="mlflow", origin=tracking_uri)
        except ValidationError:
            raise MLflowReadError("external_origin_invalid") from None
        self._origin = urlsplit(self._source.origin)

    def read_experiment(self, experiment_id: str) -> ExternalExperimentReference:
        experiment_id = _validate(
            _EXPERIMENT_ID, experiment_id, "mlflow_experiment_id_invalid"
        )
        experiment = object_value(
            get_metadata(
                self._origin, "experiments/get", experiment_id=experiment_id
            ).get("experiment")
        )
        if (
            experiment.get("experiment_id") != experiment_id
            or experiment.get("lifecycle_stage") != "active"
        ):
            raise MLflowReadError("external_identity_unresolved")
        name = _validate(_NAME, experiment.get("name"), "external_response_invalid")
        return ExternalExperimentReference(
            source=self._source, experiment_id=experiment_id, name=name
        )

    def _run(self, run_id: str) -> tuple[ExternalRunIdentity, object]:
        run = object_value(
            get_metadata(self._origin, "runs/get", run_id=run_id).get("run")
        )
        info = object_value(run.get("info"))
        if info.get("run_id") != run_id or info.get("lifecycle_stage") != "active":
            raise MLflowReadError("external_identity_unresolved")
        experiment_id = _validate(
            _EXPERIMENT_ID, info.get("experiment_id"), "external_response_invalid"
        )
        return ExternalRunIdentity(
            run_id=run_id, experiment_id=experiment_id
        ), info.get("artifact_uri")

    def read_run(
        self, run_id: str, *, artifact: ArtifactSelection | None = None
    ) -> ExternalRunReference:
        run_id = _validate(_RUN_ID, run_id, "mlflow_run_id_invalid")
        run, uri = self._run(run_id)
        evidence = (
            self._observe_artifact(_proxy_path(uri), artifact)
            if artifact is not None
            else None
        )
        return ExternalRunReference(source=self._source, run=run, artifact=evidence)

    def read_model_version(
        self, name: str, version: str, *, artifact: ArtifactSelection | None = None
    ) -> ExternalModelVersionReference:
        name = _validate(_NAME, name, "mlflow_model_name_invalid")
        version = _validate(_VERSION, version, "mlflow_model_version_invalid")
        query = {"name": name, "version": version}
        model = object_value(
            get_metadata(self._origin, "model-versions/get", **query).get(
                "model_version"
            )
        )
        if (
            model.get("name") != name
            or model.get("version") != version
            or model.get("status") != "READY"
        ):
            raise MLflowReadError("external_identity_unresolved")
        run = run_uri = None
        run_id = model.get("run_id")
        if run_id is not None and run_id != "":
            run, run_uri = self._run(
                _validate(_RUN_ID, run_id, "external_response_invalid")
            )

        evidence = None
        if artifact is not None:
            uri = get_metadata(
                self._origin, "model-versions/get-download-uri", **query
            ).get("artifact_uri")
            # MLflow can return a run-relative URI for older registered models.
            if run is not None and isinstance(uri, str) and uri.startswith("runs:/"):
                prefix = f"runs:/{run.run_id}/"
                if not uri.startswith(prefix):
                    raise MLflowReadError("external_identity_unresolved")
                root = (
                    _proxy_path(run_uri)
                    + "/"
                    + _validate(
                        _ARTIFACT_PATH,
                        uri.removeprefix(prefix),
                        "external_artifact_uri_unsupported",
                    )
                )
            else:
                root = _proxy_path(uri)
            evidence = self._observe_artifact(root, artifact)
        return ExternalModelVersionReference(
            source=self._source,
            model_name=name,
            version=version,
            run=run,
            artifact=evidence,
        )

    def _observe_artifact(
        self, root: str, artifact: ArtifactSelection
    ) -> ExternalArtifactReference:
        artifact = _validate(
            _SELECTION, artifact, "external_artifact_selection_invalid"
        )
        source_path = _validate(
            _ARTIFACT_PATH,
            f"{root}/{artifact.path}",
            "external_artifact_uri_unsupported",
        )
        digest = sha256()
        size = 0
        for chunk in get_chunks(
            self._origin, _ARTIFACT_ENDPOINT + source_path, MAX_ARTIFACT_BYTES
        ):
            digest.update(chunk)
            size += len(chunk)
        observed_sha256 = digest.hexdigest()
        if (
            artifact.asserted_sha256 is not None
            and artifact.asserted_sha256 != observed_sha256
        ):
            raise MLflowReadError("external_artifact_digest_mismatch")
        return ExternalArtifactReference(
            path=artifact.path,
            source_path=source_path,
            observed_sha256=observed_sha256,
            observed_size=size,
            asserted_sha256=artifact.asserted_sha256,
        )
