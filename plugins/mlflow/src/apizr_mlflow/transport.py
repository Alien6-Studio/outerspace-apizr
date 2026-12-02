"""Bounded GETs on the operator's selected MLflow origin."""

import json
import re
from collections.abc import Iterator
from http.client import HTTPConnection, HTTPException, HTTPSConnection
from typing import cast
from urllib.parse import SplitResult, urlencode

from apizr.extension_runtime.protocol import unique_object

MAX_METADATA_BYTES = 2 * 1024 * 1024
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024
_SOCKET_TIMEOUT_SECONDS = 15


class MLflowReadError(ValueError):
    """A read failed with a diagnostic that omits remote content."""


def object_value(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        raise MLflowReadError("external_response_invalid")
    return cast(dict[str, object], value)


def get_metadata(origin: SplitResult, endpoint: str, **query: str) -> dict[str, object]:
    path = f"/api/2.0/mlflow/{endpoint}?{urlencode(query)}"
    payload = b"".join(get_chunks(origin, path, MAX_METADATA_BYTES))
    try:
        return object_value(
            json.loads(payload.decode("utf-8"), object_pairs_hook=unique_object)
        )
    except (ValueError, RecursionError):
        raise MLflowReadError("external_response_invalid") from None


def get_chunks(origin: SplitResult, path: str, limit: int) -> Iterator[bytes]:
    connection_type = HTTPSConnection if origin.scheme == "https" else HTTPConnection
    assert origin.hostname is not None
    connection = connection_type(
        origin.hostname, origin.port, timeout=_SOCKET_TIMEOUT_SECONDS
    )
    try:
        connection.request("GET", path)
        with connection.getresponse() as response:
            if response.status in (404, 410):
                raise MLflowReadError("external_identity_unresolved")
            if 300 <= response.status < 400:
                raise MLflowReadError("external_redirect_refused")
            if response.status != 200:
                raise MLflowReadError("external_read_failed")
            if response.getheader("Content-Encoding") not in (None, "identity"):
                raise MLflowReadError("external_response_invalid")
            length = response.getheader("Content-Length")
            transfer = response.getheader("Transfer-Encoding")
            if transfer not in (None, "chunked") or (
                length is not None
                and (transfer or not re.fullmatch(r"[0-9]{1,19}", length))
            ):
                raise MLflowReadError("external_response_invalid")
            expected_size = int(length) if length is not None else None
            if expected_size is not None and expected_size > limit:
                raise MLflowReadError("external_read_limit_exceeded")
            size = 0
            while chunk := response.read(min(_CHUNK_BYTES, limit - size + 1)):
                size += len(chunk)
                if size > limit:
                    raise MLflowReadError("external_read_limit_exceeded")
                yield chunk
            if expected_size is not None and size != expected_size:
                raise MLflowReadError("external_response_incomplete")
    except (HTTPException, OSError):
        raise MLflowReadError("external_read_failed") from None
    finally:
        connection.close()
