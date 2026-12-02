"""Standalone CPU encoder for the exact qualified CodeRankEmbed snapshot."""

import argparse
import json
import os
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from apizr.capabilities.model import Digest
from apizr.capability_catalog.embeddings import (
    DocumentEmbedding,
    DocumentEmbeddings,
    EmbeddingInput,
    EmbeddingProfile,
    EmbeddingProvider,
    QueryEmbedding,
    exchange_bytes,
    read_exchange,
)

HERE = Path(__file__).resolve().parent


def provider() -> EmbeddingProvider:
    raw = (HERE / "model-manifest.json").read_bytes()
    manifest = json.loads(raw)
    return EmbeddingProvider(
        id="coderankembed-cpu",
        model=manifest["repository"],
        revision=manifest["revision"],
        weights_sha256=Digest(value=manifest["files"]["model.safetensors"]["sha256"]),
        snapshot_sha256=Digest.of_bytes(raw),
        dimensions=768,
        max_batch_size=8,
        query_latency_budget_ms=120000,
    )


@contextmanager
def encoder(snapshot: Path, inputs: EmbeddingInput | None = None) -> Iterator[tuple]:
    manifest = json.loads((HERE / "model-manifest.json").read_bytes())
    files = {path: item["sha256"] for path, item in manifest["files"].items()}
    corpus = (
        {item.id.value: item.text for item in inputs.documents}
        if inputs
        else {"bootstrap": "def bootstrap(): pass"}
    )
    corpus_bytes = json.dumps(corpus, ensure_ascii=False, sort_keys=True).encode(
        "utf-8"
    )
    suffix = f"\nMODEL_FILES = {files!r}\nCORPUS_SHA256 = {Digest.of_bytes(corpus_bytes).value!r}\n"
    source = (HERE / "inference.py").read_text() + suffix
    code = {"__name__": "coderankembed_catalog_provider"}
    exec(compile(source, str(HERE / "inference.py"), "exec"), code)
    with TemporaryDirectory(prefix="apizr-catalog-encoder-") as temporary:
        root = Path(temporary).resolve()
        (root / "model").symlink_to(
            snapshot.resolve(strict=True), target_is_directory=True
        )
        (root / "corpus.json").write_bytes(corpus_bytes)
        with patch.dict(
            os.environ,
            {"APIZR_CODERANK_WORKSPACE": str(root), "HF_HOME": str(root / "hf-cache")},
        ):
            torch, model, tokenizer, names, matrix = code["_load"]()
            yield (
                code["_embed"],
                code["_prefix"],
                torch,
                model,
                tokenizer,
                names,
                matrix,
            )


def document_bank(inputs: EmbeddingInput, session: tuple) -> DocumentEmbeddings:
    *_, names, matrix = session
    if names != tuple(item.id.value for item in inputs.documents):
        raise ValueError("Encoder changed document order")
    return DocumentEmbeddings(
        schema_version="apizr.document-embeddings/v1",
        provider=provider(),
        documents=tuple(
            DocumentEmbedding(
                id=item.id,
                descriptor_sha256=item.descriptor_sha256,
                text_sha256=item.text_digest,
                vector=tuple(vector),
            )
            for item, vector in zip(inputs.documents, matrix.tolist(), strict=True)
        ),
    )


def query_embedding(
    query: str, session: tuple, *, started: int | None = None
) -> QueryEmbedding:
    if not query.strip() or len(query) > 256:
        raise ValueError("Expected a non-empty query up to 256 characters")
    embed, prefix, torch, model, tokenizer, _, _ = session
    start = time.perf_counter_ns() if started is None else started
    (vector,) = embed(torch, model, tokenizer, [prefix + query]).tolist()
    return QueryEmbedding(
        schema_version="apizr.query-embedding/v1",
        provider=provider(),
        query_sha256=Digest.of_bytes(query.encode("utf-8")),
        vector=tuple(vector),
        observed_latency_ms=(time.perf_counter_ns() - start) / 1e6,
    )


def write(path: Path, data: bytes) -> None:
    with path.open("xb") as stream:
        stream.write(data)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", required=True, type=Path)
    operations = parser.add_subparsers(dest="operation", required=True)
    bank = operations.add_parser("documents", help="Encode a complete exported catalog")
    bank.add_argument("--input", type=Path, required=True)
    bank.add_argument("--output-dir", type=Path, required=True)
    query = operations.add_parser("query", help="Encode the exact search query")
    query.add_argument("--text", required=True)
    query.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.operation == "documents":
        inputs = read_exchange(args.input, EmbeddingInput)
        with encoder(args.snapshot, inputs) as session:
            data = exchange_bytes(document_bank(inputs, session))
        profile = EmbeddingProfile(
            schema_version="apizr.embedding-profile/v1",
            provider=provider(),
            document_bank_sha256=Digest.of_bytes(data),
        )
        args.output_dir.mkdir()
        write(args.output_dir / "documents.json", data)
        write(args.output_dir / "profile.json", exchange_bytes(profile))
    else:
        started = time.perf_counter_ns()
        with encoder(args.snapshot) as session:
            embedding = query_embedding(args.text, session, started=started)
        write(args.output, exchange_bytes(embedding))


if __name__ == "__main__":
    main()
