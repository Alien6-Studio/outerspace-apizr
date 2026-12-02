"""Export labeled training pairs and unlabeled query vectors from the pinned encoder."""

import argparse
import json
import runpy
from pathlib import Path

from dataset import PARTITIONS, ROOT, digest, json_bytes

from apizr.capability_catalog import SearchQuery, admitted_repositories, search
from apizr.capability_catalog.embeddings import exchange_bytes, project_input
from apizr.workspace.operator_policy import load_operator_policy

ENCODER = ROOT.parents[1] / "tests" / "fixtures" / "serving" / "coderankembed"


def build(index: Path, policy: Path, snapshot: Path, splits: Path, output: Path):
    protocol_bytes = (ROOT / "protocol.json").read_bytes()
    protocol = json.loads(protocol_bytes)
    if protocol["model_manifest_sha256"] != digest(
        (ENCODER / "model-manifest.json").read_bytes()
    ):
        raise ValueError("The encoder snapshot manifest differs from the protocol.")
    manifest = json.loads((splits / "split-manifest.json").read_bytes())
    if manifest["protocol_sha256"] != digest(protocol_bytes):
        raise ValueError("The prepared judgments use a different protocol.")
    repositories = admitted_repositories(index, policy=load_operator_policy(policy))
    inputs = project_input(repositories)
    if protocol["embedding_input_sha256"] != digest(exchange_bytes(inputs)):
        raise ValueError("The admitted catalog differs from the protocol.")

    scorer = runpy.run_path(str(ENCODER / "catalog_provider.py"))
    output.mkdir()
    queries = {}
    with scorer["encoder"](snapshot, inputs) as session:
        *_, names, matrix = session
        documents = dict(zip(names, matrix.tolist(), strict=True))
        for role in PARTITIONS:
            rows = json.loads((splits / role / "queries.json").read_bytes())
            expected = next(row for row in manifest["splits"] if row["role"] == role)
            if [digest(row["text"].encode()) for row in rows] != expected["query_ids"]:
                raise ValueError("Query identity differs from the prepared split.")
            vectors = []
            for row in rows:
                embedding = scorer["query_embedding"](row["text"], session)
                if embedding.query_sha256.value != row["query_id"]:
                    raise ValueError("Encoder returned a different query identity.")
                lexical = search(repositories, SearchQuery(text=row["text"], limit=10))
                vectors.append(
                    {
                        "query_id": row["query_id"],
                        "vector": list(embedding.vector),
                        "bm25": [hit.descriptor.id.value for hit in lexical],
                    }
                )
            queries[role] = vectors

    training = (splits / "training" / "labels.json").read_bytes()
    if digest(training) != manifest["splits"][0]["digest"]:
        raise ValueError("The training labels differ from the prepared split.")
    targets = {
        row["query_id"]: row["relevant"][0]["document"]
        for row in json.loads(training)["queries"]
    }
    pairs = []
    for row in queries["training"]:
        query = row["vector"]
        target = targets[row["query_id"]]
        neighbors = sorted(
            (name for name in documents if name != target),
            key=lambda name: (
                -sum(q * d for q, d in zip(query, documents[name], strict=True)),
                name,
            ),
        )[: protocol["training"]["cosine_negatives"]]
        for name in neighbors:
            pairs.append(
                [
                    q * (target_component - negative_component)
                    for q, target_component, negative_component in zip(
                        query, documents[target], documents[name], strict=True
                    )
                ]
            )
    train_input = {
        "protocol_sha256": manifest["protocol_sha256"],
        "catalog_sha256": manifest["catalog_sha256"],
        "encoder_snapshot_sha256": protocol["model_manifest_sha256"],
        "training_labels_sha256": digest(training),
        "training": protocol["training"],
        "pairs": pairs,
    }
    (output / "training-input.json").write_bytes(json_bytes(train_input))
    (output / "documents.json").write_bytes(json_bytes(documents))
    for role in ("validation", "final_test"):
        (output / f"{role}-queries.json").write_bytes(json_bytes(queries[role]))


def main() -> None:
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument("--index", type=Path, required=True)
    cli.add_argument("--operator-policy", type=Path, required=True)
    cli.add_argument("--snapshot", type=Path, required=True)
    cli.add_argument("--splits", type=Path, required=True)
    cli.add_argument("--output", type=Path, required=True)
    args = cli.parse_args()
    build(args.index, args.operator_policy, args.snapshot, args.splits, args.output)


if __name__ == "__main__":
    main()
