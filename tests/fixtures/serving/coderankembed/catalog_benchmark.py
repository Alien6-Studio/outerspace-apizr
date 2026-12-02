"""Measure the shipped catalog rankers on a frozen set of admitted descriptors."""

import argparse
import json
import math
import os
import platform
import resource
import runpy
import statistics
import subprocess
import sys
import time
from pathlib import Path

from apizr.capabilities.model import Digest
from apizr.capability_catalog import SearchQuery, admitted_repositories, search
from apizr.capability_catalog.embeddings import (
    EmbeddingProfile,
    exchange_bytes,
    project_input,
)
from apizr.capability_catalog.hybrid import RRF_K, SemanticIndex
from apizr.workspace.operator_policy import load_operator_policy

HERE = Path(__file__).resolve().parent


def metrics(ranks):
    values = tuple(ranks)
    return {
        **{
            f"recall@{k}": sum(0 < rank <= k for rank in values) / len(values)
            for k in (1, 5, 10)
        },
        "mrr@10": sum(1 / rank for rank in values if rank) / len(values),
        "ndcg@10": sum(1 / math.log2(rank + 1) for rank in values if rank)
        / len(values),
    }


def prepare(index: Path, policy: Path, snapshot: Path, output: Path) -> None:
    protocol_bytes = (HERE / "catalog-protocol.json").read_bytes()
    protocol = json.loads(protocol_bytes)
    repositories = admitted_repositories(index, policy=load_operator_policy(policy))
    inputs = project_input(repositories)
    if (
        protocol["embedding_input_sha256"]
        != Digest.of_bytes(exchange_bytes(inputs)).value
        or protocol["hybrid_rrf_k"] != RRF_K
    ):
        raise ValueError("Pinned catalog or ranking protocol differs")
    assert {q["target"] for q in protocol["queries"]} <= {
        item.id.value for item in inputs.documents
    }
    provider = runpy.run_path(str(HERE / "catalog_provider.py"))
    started = time.perf_counter_ns()
    rows = []
    elapsed = {key: [] for key in ("query_encoder", "bm25", "semantic", "hybrid")}
    output.mkdir()
    with provider["encoder"](snapshot, inputs) as session:
        bank = provider["document_bank"](inputs, session)
        load_and_encode_ms = (time.perf_counter_ns() - started) / 1e6
        bank_bytes = exchange_bytes(bank)
        profile = EmbeddingProfile(
            schema_version="apizr.embedding-profile/v1",
            provider=bank.provider,
            document_bank_sha256=Digest.of_bytes(bank_bytes),
        )
        (output / "documents.json").write_bytes(bank_bytes)
        (output / "profile.json").write_bytes(exchange_bytes(profile))
        ranker = SemanticIndex(repositories, bank)
        for case in protocol["queries"]:
            query = SearchQuery(text=case["query"], limit=10)
            embedding = provider["query_embedding"](query.text, session)
            elapsed["query_encoder"].append(embedding.observed_latency_ms)
            if not rows:
                (output / "query.json").write_bytes(exchange_bytes(embedding))
            ranks = {}
            for name in ("bm25", "semantic", "hybrid"):
                start = time.perf_counter_ns()
                hits = (
                    search(repositories, query)
                    if name == "bm25"
                    else ranker.search(query, embedding, ranking=name)
                )
                elapsed[name].append((time.perf_counter_ns() - start) / 1e6)
                ranks[name] = [hit.descriptor.id.value for hit in hits]
            rows.append({**case, "rankings": ranks})

    def cli(*flags):
        result = subprocess.run(
            [
                sys.executable,
                "-I",
                "-m",
                "apizr.cli",
                "catalog",
                "search",
                str(index),
                "--operator-policy",
                str(policy),
                "--query",
                rows[0]["query"],
                "--limit",
                "10",
                *flags,
            ],
            env={**os.environ, "PATH": "/no-git-required"},
            capture_output=True,
            check=True,
            timeout=30,
        )
        return [
            hit["descriptor"]["id"]["value"]
            for hit in json.loads(result.stdout)["hits"]
        ]

    assert cli() == rows[0]["rankings"]["bm25"]
    assert (
        cli(
            "--semantic-profile",
            str(output / "profile.json"),
            "--document-embeddings",
            str(output / "documents.json"),
            "--query-embedding",
            str(output / "query.json"),
        )
        == rows[0]["rankings"]["hybrid"]
    )

    def target_ranks(search_mode):
        for row in rows:
            ranking = row["rankings"][search_mode]
            yield ranking.index(row["target"]) + 1 if row["target"] in ranking else 0

    rankings = (json.dumps(rows, indent=2, sort_keys=True) + "\n").encode()
    (output / "rankings.json").write_bytes(rankings)
    report = {
        "protocol_sha256": Digest.of_bytes(protocol_bytes).value,
        "rankings_sha256": Digest.of_bytes(rankings).value,
        "profile": profile.model_dump(mode="json"),
        "queries": len(rows),
        "documents": len(inputs.documents),
        "metrics": {
            name: metrics(target_ranks(name)) for name in ("bm25", "semantic", "hybrid")
        },
        "environment": {
            "system": platform.system(),
            "architecture": platform.machine(),
            "python": platform.python_version(),
        },
        "runtime": {
            "model_load_and_document_encode_ms": load_and_encode_ms,
            "document_bank_bytes": len(bank_bytes),
            "resident_median_ms": {
                name: statistics.median(values) for name, values in elapsed.items()
            },
            "peak_process_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            * (1 if platform.system() == "Darwin" else 1024),
        },
        "offline_cli_verified": True,
    }
    (output / "evaluation.json").write_text(
        json.dumps(report, indent=2, sort_keys=True) + "\n"
    )
    print(json.dumps(report["metrics"], sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", required=True, type=Path)
    parser.add_argument("--operator-policy", required=True, type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    prepare(args.index, args.operator_policy, args.snapshot, args.output)
