"""Standalone startup copied into opted-in generated bundles."""

import json
import os
import platform
import stat
from contextlib import ExitStack
from hashlib import sha256
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from tempfile import TemporaryDirectory


def _apizr_verify_contract(plan, fields, contract_digest):
    try:
        contract = (
            json.dumps(
                {name: plan[name] for name in fields},
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            + "\n"
        )
        if sha256(contract.encode()).hexdigest() != contract_digest:
            raise ValueError
    except (KeyError, ValueError, RecursionError):
        raise RuntimeError("Serving invocation contract changed") from None


def _apizr_initialize(root, plan, load, size, digest, fields, contract_digest):
    _apizr_verify_contract(plan, fields, contract_digest)
    try:
        fd = os.open(root / "model.bin", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as stream:
            info = os.fstat(stream.fileno())
            if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                raise ValueError
            weights = stream.read(size + 1)
        if len(weights) != size or sha256(weights).hexdigest() != digest:
            raise ValueError
    except (OSError, ValueError):
        raise RuntimeError("Serving model artifact unavailable or invalid") from None
    module = load(root, plan)
    try:
        module._apizr_load_model(weights)
    except Exception:
        raise RuntimeError("Serving model initialization failed") from None
    return module


def _apizr_copy_snapshot(root, assets, destination=None):
    if not root.is_absolute() or ".." in root.parts:
        raise ValueError("Invalid snapshot root")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    with ExitStack() as stack:
        source = os.open(root.anchor, flags)
        stack.callback(os.close, source)
        for component in root.parts[1:]:
            source = os.open(component, flags, dir_fd=source)
            stack.callback(os.close, source)
        for name, size, expected in assets:
            parts = name.split("/")
            with ExitStack() as files:
                parent = source
                for component in parts[:-1]:
                    parent = os.open(component, flags, dir_fd=parent)
                    files.callback(os.close, parent)
                fd = os.open(
                    parts[-1],
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=parent,
                )
                stream = files.enter_context(os.fdopen(fd, "rb"))
                info = os.fstat(stream.fileno())
                if not stat.S_ISREG(info.st_mode) or info.st_size != size:
                    raise ValueError("Invalid snapshot file size")
                output = None
                if destination is not None:
                    path = destination / name
                    path.parent.mkdir(parents=True, exist_ok=True)
                    output = files.enter_context(path.open("xb"))
                digest = sha256()
                remaining = size
                while remaining:
                    chunk = stream.read(min(remaining, 1024 * 1024))
                    if not chunk:
                        raise ValueError("Invalid snapshot file size")
                    remaining -= len(chunk)
                    digest.update(chunk)
                    if output is not None:
                        output.write(chunk)
                if stream.read(1) or digest.hexdigest() != expected:
                    raise ValueError("Invalid snapshot digest")


def _apizr_initialize_snapshot(
    root, plan, load, assets, environment, fields, contract_digest
):
    _apizr_verify_contract(plan, fields, contract_digest)
    system, machine, python, packages = environment
    try:
        if (
            platform.python_implementation() != "CPython"
            or (platform.system(), platform.machine(), platform.python_version())
            != (system, machine, python)
            or any(version(name) != pinned for name, pinned in packages)
        ):
            raise ValueError
    except (PackageNotFoundError, ValueError):
        raise RuntimeError(
            "Serving Python environment does not match the wheel lock"
        ) from None

    with ExitStack() as stack:
        try:
            staged = Path(os.environ["APIZR_SERVING_MODEL_DIR"])
            snapshot = TemporaryDirectory(prefix="apizr-serving-")
            stack.callback(snapshot.cleanup)
            path = Path(snapshot.name)
            _apizr_copy_snapshot(staged, assets, path)
        except (KeyError, OSError, ValueError):
            raise RuntimeError(
                "Serving model snapshot unavailable or invalid"
            ) from None
        module = load(root, plan)
        try:
            module._apizr_load_model(path)
        except Exception:
            raise RuntimeError("Serving model initialization failed") from None
        # A resident process keeps its verified files for loaders backed by disk.
        module._apizr_serving_snapshot = snapshot
        stack.pop_all()
    return module
