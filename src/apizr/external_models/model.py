"""External registry and tracker identities with no network or execution."""

from typing import Annotated, Literal, Self
from urllib.parse import urlsplit

from pydantic import AfterValidator, ConfigDict, Field, TypeAdapter, model_validator

from apizr.capabilities.types import ValueModel
from apizr.contracts.distribution import Digest

_DNS_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
_HTTPS_HOST = rf"(?:{_DNS_LABEL}(?:\.{_DNS_LABEL})*|\[::1\])"
_ORIGIN = rf"^(?:https://{_HTTPS_HOST}|http://(?:127\.0\.0\.1|\[::1\]))(?::[1-9][0-9]{{0,4}})?/?$"


def _origin(value: str) -> str:
    uri = urlsplit(value)
    host = uri.hostname
    if host is None or len(host) > 253:
        raise ValueError("external_origin_invalid")
    port = uri.port
    if host == "::1":
        host = "[::1]"
    default_port = 443 if uri.scheme == "https" else 80
    return f"{uri.scheme}://{host}" + (
        f":{port}" if port and port != default_port else ""
    )


def _identifier(value: str) -> str:
    if not value.isprintable() or value != value.strip():
        raise ValueError("external_identifier_invalid")
    return value


def _artifact_path(value: str) -> str:
    if any(segment in (".", "..") for segment in value.split("/")):
        raise ValueError("external_artifact_path_invalid")
    return value


ExternalIdentifier = Annotated[
    str, Field(min_length=1, max_length=255), AfterValidator(_identifier)
]
TrustedOrigin = Annotated[
    str,
    Field(
        max_length=270,
        pattern=_ORIGIN,
        description="HTTPS origin or literal loopback HTTP origin.",
    ),
    AfterValidator(_origin),
]
ArtifactPath = Annotated[
    str,
    Field(max_length=1024, pattern=r"^[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*$"),
    AfterValidator(_artifact_path),
]


class _ExternalValue(ValueModel):
    model_config = ConfigDict(
        strict=True, revalidate_instances="always", hide_input_in_errors=True
    )


class ExternalSource(_ExternalValue):
    system: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{0,63}$")]
    origin: TrustedOrigin


class ArtifactSelection(_ExternalValue):
    """Relative file to observe and an optional independently supplied digest."""

    path: ArtifactPath
    asserted_sha256: Digest | None = None


class ExternalArtifactReference(_ExternalValue):
    """Digest and byte count observed for one external file."""

    path: ArtifactPath
    source_path: ArtifactPath
    observed_sha256: Digest
    observed_size: Annotated[int, Field(ge=0, le=2**63 - 1)]
    asserted_sha256: Digest | None = None

    @model_validator(mode="after")
    def bound_observation(self) -> Self:
        if not (
            self.source_path == self.path or self.source_path.endswith("/" + self.path)
        ):
            raise ValueError("external_artifact_path_mismatch")
        if (
            self.asserted_sha256 is not None
            and self.asserted_sha256 != self.observed_sha256
        ):
            raise ValueError("external_artifact_digest_mismatch")
        return self


class _Reference(_ExternalValue):
    schema_version: Literal["apizr.external-reference/v1"] = (
        "apizr.external-reference/v1"
    )
    source: ExternalSource


class ExternalExperimentReference(_Reference):
    kind: Literal["experiment"] = "experiment"
    experiment_id: ExternalIdentifier
    name: ExternalIdentifier


class ExternalRunIdentity(_ExternalValue):
    """An opaque tracker identity scoped to the enclosing external source."""

    run_id: ExternalIdentifier
    experiment_id: ExternalIdentifier


class ExternalRunReference(_Reference):
    kind: Literal["run"] = "run"
    run: ExternalRunIdentity
    artifact: ExternalArtifactReference | None = None


class ExternalModelVersionReference(_Reference):
    kind: Literal["model-version"] = "model-version"
    model_name: ExternalIdentifier
    version: ExternalIdentifier
    run: ExternalRunIdentity | None = None
    artifact: ExternalArtifactReference | None = None


ExternalReference = Annotated[
    ExternalExperimentReference | ExternalRunReference | ExternalModelVersionReference,
    Field(discriminator="kind"),
]
EXTERNAL_REFERENCE: TypeAdapter[ExternalReference] = TypeAdapter(ExternalReference)
