"""Inference for the trained lexical fixture used by the promotion tests."""

import json

_ordered = []


def _apizr_load_model(weights: bytes) -> None:
    global _ordered
    learned = json.loads(weights)
    _ordered = sorted(learned, key=lambda document: (-learned[document], document))


def retrieve(queries: list[str]) -> list[list[str]]:
    """Return one ranked list of document identifiers per query."""
    return [list(_ordered) for _ in queries]
