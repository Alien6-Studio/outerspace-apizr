"""Private append-only retention of canonical promotion decisions."""

import fcntl
import os
from hashlib import sha256
from pathlib import Path

from pydantic import TypeAdapter

from apizr.contracts.distribution import Digest
from apizr.experiments.store import (
    MAX_READ_BYTES,
    StoreError,
    _names,
    _publish,
    _read,
    _root,
)

from .engine import decide_promotion
from .model import (
    MAX_DOCUMENT_BYTES,
    PromotionApproval,
    PromotionDecision,
    PromotionRefused,
    PromotionReview,
    promotion_bytes,
    read_promotion_document,
)

_DIGEST: TypeAdapter[str] = TypeAdapter(Digest)


def _private(directory: int) -> None:
    info = os.fstat(directory)
    if info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise PromotionRefused("promotion_store_directory_unsafe")


def _load(directory: int) -> tuple[dict[str, PromotionDecision], dict[str, str], int]:
    entries: dict[str, PromotionDecision] = {}
    remaining = MAX_READ_BYTES
    for name in _names(directory):
        raw = _read(directory, name)
        remaining -= len(raw)
        if remaining < 0 or len(raw) > MAX_DOCUMENT_BYTES:
            raise PromotionRefused("promotion_store_limit")
        digest = sha256(raw).hexdigest()
        if digest + ".json" != name:
            raise PromotionRefused("promotion_store_corrupt")
        decision = read_promotion_document(raw, PromotionDecision)
        if promotion_bytes(decision) != raw:
            raise PromotionRefused("promotion_store_corrupt")
        entries[digest] = decision

    roots: set[str] = set()
    parents: set[str] = set()
    for decision in entries.values():
        proposal = decision.review.proposal
        if proposal.supersedes is None:
            if proposal.target in roots:
                raise PromotionRefused("promotion_store_corrupt")
            roots.add(proposal.target)
        else:
            parent = entries.get(proposal.supersedes)
            if (
                parent is None
                or parent.review.proposal.target != proposal.target
                or proposal.supersedes in parents
            ):
                raise PromotionRefused("promotion_store_corrupt")
            parents.add(proposal.supersedes)
    heads = {
        decision.review.proposal.target: digest
        for digest, decision in entries.items()
        if digest not in parents
    }
    if set(heads) != roots or len(heads) != len(entries) - len(parents):
        raise PromotionRefused("promotion_store_corrupt")
    return entries, heads, remaining


def _record_promotion(
    path: Path, review: PromotionReview, approval: PromotionApproval | None = None
) -> PromotionDecision:
    """Commit a decision against the current head of its target, or retry it unchanged."""
    decision = decide_promotion(review, approval)
    raw = promotion_bytes(decision)
    digest = sha256(raw).hexdigest()
    proposal = decision.review.proposal
    try:
        with _root(path, create=True) as directory:
            _private(directory)
            fcntl.flock(directory, fcntl.LOCK_EX)
            entries, heads, remaining = _load(directory)
            if digest not in entries:
                if proposal.supersedes != heads.get(proposal.target):
                    raise PromotionRefused("promotion_predecessor_mismatch")
                if len(raw) > remaining:
                    raise PromotionRefused("promotion_store_limit")
                _publish(directory, digest + ".json", raw)
            return decision
    except (OSError, StoreError):
        raise PromotionRefused("promotion_store_unavailable") from None


def show_promotion(path: Path, digest: str) -> PromotionDecision:
    """Inspect an exact historical decision, including one that has been superseded."""
    try:
        digest = _DIGEST.validate_python(digest, strict=True)
    except ValueError:
        raise PromotionRefused("promotion_decision_id_invalid") from None
    try:
        with _root(path, create=False) as directory:
            _private(directory)
            fcntl.flock(directory, fcntl.LOCK_SH)
            entries, _, _ = _load(directory)
            if digest in entries:
                return entries[digest]
    except FileNotFoundError:
        pass
    except (OSError, StoreError):
        raise PromotionRefused("promotion_store_unavailable") from None
    raise PromotionRefused("promotion_decision_not_found")
