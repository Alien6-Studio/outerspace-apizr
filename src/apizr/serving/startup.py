"""Standalone startup copied into opted-in generated bundles."""

import json
import os
import stat
from hashlib import sha256


def _apizr_initialize(root, plan, load, size, digest, fields, contract_digest):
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
