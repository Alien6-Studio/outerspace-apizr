"""Fit cosine's diagonal weights with pairwise logistic loss on labeled pairs."""

import json
import math
from pathlib import Path


def fit(pairs, *, epochs, learning_rate, regularization):
    dimensions = len(pairs[0])
    weights = [1.0] * dimensions
    scale = 1 / len(pairs)

    def loss():
        return scale * sum(
            math.log1p(
                math.exp(
                    -sum(
                        weight * value
                        for weight, value in zip(weights, row, strict=True)
                    )
                )
            )
            for row in pairs
        )

    initial_loss = loss()
    for _ in range(epochs):
        gradient = [regularization * (weight - 1) for weight in weights]
        for row in pairs:
            margin = sum(
                weight * value for weight, value in zip(weights, row, strict=True)
            )
            derivative = -scale / (1 + math.exp(margin))
            for column, value in enumerate(row):
                gradient[column] += derivative * value
        weights = [
            weight - learning_rate * change
            for weight, change in zip(weights, gradient, strict=True)
        ]
    return weights, initial_loss, loss()


def train() -> tuple[float, float]:
    dataset = json.loads(Path("training-input.json").read_bytes())
    settings = dataset["training"]
    weights, initial, final = fit(
        dataset["pairs"],
        epochs=settings["epochs"],
        learning_rate=settings["learning_rate"],
        regularization=settings["regularization"],
    )
    model = {
        "schema_version": "apizr.academy-code-retriever-reranker/v1",
        "protocol_sha256": dataset["protocol_sha256"],
        "catalog_sha256": dataset["catalog_sha256"],
        "encoder_snapshot_sha256": dataset["encoder_snapshot_sha256"],
        "weights": weights,
    }
    Path("reranker.json").write_text(
        json.dumps(model, sort_keys=True, allow_nan=False) + "\n"
    )
    return initial, final


if __name__ == "__main__":
    INITIAL_LOSS, FINAL_LOSS = train()
