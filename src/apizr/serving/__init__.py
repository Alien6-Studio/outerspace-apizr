"""Build a direct resident service from a selected local model."""

from .bundle import build_serving
from .model import ServingDeclaration, ServingDeclarationV2

__all__ = ["ServingDeclaration", "ServingDeclarationV2", "build_serving"]
