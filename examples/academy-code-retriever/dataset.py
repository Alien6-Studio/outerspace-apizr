"""Prepare pinned Academy judgments without importing the indexed repositories."""

import argparse
import json
from hashlib import sha256
from pathlib import Path

from apizr.capability_catalog.embeddings import EmbeddingInput, read_exchange
from apizr.evaluation.model import DatasetSplit, RankingJudgments

ROOT = Path(__file__).resolve().parent
PARTITIONS = ("training", "validation", "final_test")


def json_bytes(value):
    return (
        json.dumps(value, sort_keys=True, ensure_ascii=False, allow_nan=False) + "\n"
    ).encode()


def digest(raw):
    return sha256(raw).hexdigest()


def prepare(catalog: Path, destination: Path) -> dict:
    protocol_bytes = (ROOT / "protocol.json").read_bytes()
    protocol = json.loads(protocol_bytes)
    if protocol["embedding_input_sha256"] != digest(catalog.read_bytes()):
        raise ValueError("The exported catalog differs from the frozen protocol.")
    inputs = read_exchange(catalog, EmbeddingInput)
    document_ids = {row.id.value for row in inputs.documents}
    annotations = protocol["partitions"]
    if set(annotations) != set(PARTITIONS):
        raise ValueError("Unexpected partitions.")
    all_rows = [row for rows in annotations.values() for row in rows]
    query_ids = {digest(row["query"].encode()) for row in all_rows}
    target_ids = {row["target"] for row in all_rows}
    if (
        len(all_rows) != len(query_ids)
        or len(all_rows) != len(target_ids)
        or not target_ids <= document_ids
    ):
        raise ValueError("Judgments overlap or point outside the catalog.")

    destination.mkdir()
    splits = []
    counts = {}
    for role in PARTITIONS:
        rows = sorted(
            (
                {
                    "query_id": digest(row["query"].encode()),
                    "text": row["query"],
                    "target": row["target"],
                }
                for row in annotations[role]
            ),
            key=lambda row: row["query_id"],
        )
        judgments = RankingJudgments.model_validate_json(
            json_bytes(
                {
                    "queries": [
                        {
                            "query_id": row["query_id"],
                            "relevant": [{"document": row["target"], "grade": 1}],
                        }
                        for row in rows
                    ]
                }
            )
        )
        labels = json_bytes(judgments.model_dump(mode="json"))
        partition = destination / role
        partition.mkdir()
        (partition / "labels.json").write_bytes(labels)
        (partition / "queries.json").write_bytes(
            json_bytes(
                [{"query_id": row["query_id"], "text": row["text"]} for row in rows]
            )
        )
        counts[role] = len(rows)
        splits.append(
            DatasetSplit(
                role=role,
                digest=digest(labels),
                query_ids=tuple(row["query_id"] for row in rows),
                reference="validation-labels.json" if role == "validation" else None,
            ).model_dump(mode="json")
        )
    report = {
        "protocol_sha256": digest(protocol_bytes),
        "catalog_sha256": protocol["embedding_input_sha256"],
        "document_count": len(document_ids),
        "query_counts": counts,
        "splits": splits,
    }
    (destination / "split-manifest.json").write_bytes(json_bytes(report))
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--catalog", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    arguments = parser.parse_args()
    print(json.dumps(prepare(arguments.catalog, arguments.output), indent=2))


if __name__ == "__main__":
    main()
