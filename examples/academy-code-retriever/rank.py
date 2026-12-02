"""Produce top-ten rankings before the operator opens the held-out judgments."""

import json
from pathlib import Path


def rank(query, documents, weights):
    adjusted = [q * w for q, w in zip(query, weights, strict=True)]
    return sorted(
        documents,
        key=lambda name: (
            -sum(q * d for q, d in zip(adjusted, documents[name], strict=True)),
            name,
        ),
    )[:10]


def main() -> None:
    document_vectors = json.loads(Path("documents.json").read_bytes())
    model = json.loads(Path("reranker.json").read_bytes())
    queries = json.loads(Path("queries.json").read_bytes())
    partition = json.loads(Path("partition.json").read_bytes())
    if any(
        model[field] != partition[field]
        for field in ("catalog_sha256", "protocol_sha256")
    ):
        raise ValueError("The reranker and evaluation use different inputs.")

    reports = {"bm25": [], "cosine": [], "reranker": []}
    for query in queries:
        methods = {
            "bm25": query["bm25"],
            "cosine": rank(
                query["vector"], document_vectors, [1.0] * len(model["weights"])
            ),
            "reranker": rank(query["vector"], document_vectors, model["weights"]),
        }
        for name, documents in methods.items():
            reports[name].append(
                {"query_id": query["query_id"], "documents": documents}
            )
    for name, rows in reports.items():
        payload = {
            "schema_version": "apizr.ranked-predictions/v1",
            "split_digest": partition["split_digest"],
            "rankings": rows,
        }
        Path(f"{name}-rankings.json").write_text(
            json.dumps(payload, sort_keys=True) + "\n"
        )


if __name__ == "__main__":
    main()
