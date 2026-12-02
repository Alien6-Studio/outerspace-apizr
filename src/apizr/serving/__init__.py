"""Build a direct resident service from a selected local model."""

from .bundle import build_serving
from .model import ServingDeclaration

__all__ = ["ServingDeclaration", "build_serving"]
