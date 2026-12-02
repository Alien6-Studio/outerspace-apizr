"""Atomic storage for a bounded, local capability index."""

import fcntl
import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from secrets import token_hex

from apizr.contracts.json import encode
from apizr.contracts.json_budget import preflight_json
from apizr.workspace.files import absolute_path, directory_fd
from apizr.workspace.operator_policy import (
    AuthorizationDenied,
    OperatorPolicy,
    decide_analysis,
)

from .model import CapabilityIndex, RepositoryDescriptors, RepositoryRevision

MAX_INDEX_BYTES = 32 * 1024 * 1024
ENTRY = "index.json"


def require_revision(policy: OperatorPolicy, revision: RepositoryRevision) -> None:
    decision = decide_analysis(policy, revision.analysis_target())
    if not decision.allowed:
        raise AuthorizationDenied(decision.code)


@contextmanager
def _directory(path: Path, *, write: bool, create: bool = False) -> Iterator[int]:
    path = absolute_path(path)
    if not path.name:
        raise ValueError("catalog_index_directory_invalid")
    with directory_fd(path.parent) as parent:
        if create:
            try:
                os.mkdir(path.name, mode=0o700, dir_fd=parent)
            except FileExistsError:
                pass
        root = os.open(
            path.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=parent
        )
        try:
            info = os.fstat(root)
            if info.st_uid != os.getuid() or info.st_mode & 0o077:
                raise ValueError("catalog_index_directory_unsafe")
            fcntl.flock(root, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
            yield root
        finally:
            os.close(root)


def _read(root: int, *, missing_ok: bool = False) -> CapabilityIndex:
    try:
        descriptor = os.open(
            ENTRY, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW, dir_fd=root
        )
    except FileNotFoundError:
        if missing_ok:
            return CapabilityIndex()
        raise
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if (
            not stat.S_ISREG(info.st_mode)
            or info.st_uid != os.getuid()
            or info.st_mode & 0o077
        ):
            raise ValueError("catalog_index_file_unsafe")
        raw = stream.read(MAX_INDEX_BYTES + 66)
    header, separator, payload = raw.partition(b"\n")
    if (
        not separator
        or len(payload) > MAX_INDEX_BYTES
        or header != sha256(payload).hexdigest().encode("ascii")
    ):
        raise ValueError("catalog_index_corrupt")
    preflight_json(
        payload, max_bytes=MAX_INDEX_BYTES, max_depth=32, max_nodes=2_000_000
    )
    index = CapabilityIndex.model_validate_json(payload, strict=True)
    if encode(index.model_dump(mode="json"), MAX_INDEX_BYTES) != payload:
        raise ValueError("catalog_index_corrupt")
    return index


def _write(root: int, index: CapabilityIndex) -> None:
    payload = encode(index.model_dump(mode="json"), MAX_INDEX_BYTES)
    preflight_json(
        payload, max_bytes=MAX_INDEX_BYTES, max_depth=32, max_nodes=2_000_000
    )
    temporary = f".{token_hex(16)}.tmp"
    descriptor = os.open(
        temporary,
        os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
        0o600,
        dir_fd=root,
    )
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(sha256(payload).hexdigest().encode("ascii") + b"\n")
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, ENTRY, src_dir_fd=root, dst_dir_fd=root)
        os.fsync(root)
    finally:
        try:
            os.unlink(temporary, dir_fd=root)
        except FileNotFoundError:
            pass


def refresh(
    path: Path, selected: RepositoryDescriptors, *, policy: OperatorPolicy
) -> bool:
    """Refresh one repository/subdirectory while retaining the other entries."""
    selected = RepositoryDescriptors.model_validate(selected.model_dump(mode="json"))
    require_revision(policy, selected.revision)
    with _directory(path, write=True, create=True) as root:
        index = _read(root, missing_ok=True)
        retained = {item.revision.slot: item for item in index.repositories}
        previous = retained.get(selected.revision.slot)
        if previous is not None:
            require_revision(policy, previous.revision)
            if previous == selected:
                return False
        retained[selected.revision.slot] = selected
        _write(root, CapabilityIndex(repositories=tuple(retained.values())))
        return True


def remove(path: Path, revision: RepositoryRevision, *, policy: OperatorPolicy) -> bool:
    """Remove only the specified revision, including when a refresh raced it."""
    revision = RepositoryRevision.model_validate(revision.model_dump(mode="json"))
    require_revision(policy, revision)
    with _directory(path, write=True) as root:
        index = _read(root)
        kept = tuple(item for item in index.repositories if item.revision != revision)
        if len(kept) == len(index.repositories):
            return False
        _write(root, CapabilityIndex(repositories=kept))
        return True


def admitted_repositories(
    path: Path, *, policy: OperatorPolicy
) -> tuple[RepositoryDescriptors, ...]:
    with _directory(path, write=False) as root:
        index = _read(root)
    return tuple(
        item
        for item in index.repositories
        if decide_analysis(policy, item.revision.analysis_target()).allowed
    )
