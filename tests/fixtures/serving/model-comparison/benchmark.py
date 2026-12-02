"""Compare pinned encoders with the core's lexical and cosine rankers."""

import argparse
import gc
import json
import os
import platform
import resource
import runpy
import statistics
import subprocess
import sys
import time
from contextlib import contextmanager, nullcontext
from hashlib import file_digest
from importlib.metadata import version
from pathlib import Path

from apizr.capabilities.model import Digest
from apizr.capability_catalog import SearchQuery, admitted_repositories, search
from apizr.capability_catalog.embeddings import (
    DocumentEmbedding,
    DocumentEmbeddings,
    EmbeddingProfile,
    EmbeddingProvider,
    QueryEmbedding,
    exchange_bytes,
    project_input,
)
from apizr.capability_catalog.hybrid import SemanticIndex
from apizr.workspace.operator_policy import load_operator_policy

HERE = Path(__file__).resolve().parent
CODERANK = HERE.parent / "coderankembed"
ACADEMY = HERE.parents[3] / "examples" / "academy-code-retriever" / "protocol.json"


def pinned_json(path, expected):
    raw = path.read_bytes()
    if Digest.of_bytes(raw).value != expected:
        raise ValueError(f"{path.name} differs from the frozen protocol")
    return json.loads(raw)


def cases(protocol):
    catalog = pinned_json(
        CODERANK / "catalog-protocol.json", protocol["catalog_protocol_sha256"]
    )
    academy = pinned_json(ACADEMY, protocol["academy_protocol_sha256"])
    suites = {
        "catalog": catalog["queries"],
        "academy_final": academy["partitions"]["final_test"],
    }
    if {name: len(rows) for name, rows in suites.items()} != protocol["suites"]:
        raise ValueError("Unexpected query counts")
    return [{"suite": name, **row} for name, rows in suites.items() for row in rows]


def verify_snapshot(snapshot, files):
    if {path.name for path in snapshot.iterdir()} != set(files):
        raise ValueError("Unexpected model snapshot inventory")
    for name, entry in files.items():
        path = snapshot / name
        if (
            path.is_symlink()
            or not path.is_file()
            or path.stat().st_size != entry["size"]
        ):
            raise ValueError(f"Unexpected snapshot file: {name}")
        with path.open("rb") as stream:
            if file_digest(stream, "sha256").hexdigest() != entry["sha256"]:
                raise ValueError(f"Snapshot digest mismatch: {name}")


def validate_onnx(path):
    import onnx

    model = onnx.load(path, load_external_data=False)
    graph = model.graph
    if model.functions or model.training_info or graph.sparse_initializer:
        raise ValueError("Expected a self-contained inference graph")
    tensors = list(graph.initializer)
    for node in graph.node:
        if node.domain not in ("", "ai.onnx", "com.microsoft"):
            raise ValueError("Unexpected ONNX operator domain")
        for attribute in node.attribute:
            if attribute.type in (
                onnx.AttributeProto.GRAPH,
                onnx.AttributeProto.GRAPHS,
                onnx.AttributeProto.SPARSE_TENSOR,
                onnx.AttributeProto.SPARSE_TENSORS,
            ):
                raise ValueError("Unexpected ONNX graph attribute")
            if attribute.type == onnx.AttributeProto.TENSOR:
                tensors.append(attribute.t)
            tensors.extend(attribute.tensors)
    if any(tensor.external_data or tensor.data_location for tensor in tensors):
        raise ValueError("External ONNX tensor data is unsupported")


def onnx_encoder(snapshot, label, protocol, inputs):
    import numpy as np
    import onnxruntime as ort
    from tokenizers import Tokenizer

    ort.disable_telemetry_events()
    spec = protocol["onnx_models"][label]
    verify_snapshot(snapshot, spec["files"])
    graph = snapshot / "model.onnx"
    validate_onnx(graph)
    gc.collect()
    options = ort.SessionOptions()
    options.intra_op_num_threads = protocol["cpu_threads"]
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(
        str(graph), sess_options=options, providers=["CPUExecutionProvider"]
    )
    names = {item.name for item in session.get_inputs()}
    if not {"input_ids", "attention_mask"} <= names <= {
        "input_ids",
        "attention_mask",
        "token_type_ids",
    } or "last_hidden_state" not in {item.name for item in session.get_outputs()}:
        raise ValueError("Unexpected ONNX input/output contract")
    tokenizer = Tokenizer.from_file(str(snapshot / "tokenizer.json"))
    padding = {
        token: token_id
        for token in ("[PAD]", "<pad>")
        if (token_id := tokenizer.token_to_id(token)) is not None
    }
    if len(padding) != 1:
        raise ValueError("Expected padding token")
    ((pad_token, pad_id),) = padding.items()
    tokenizer.enable_padding(pad_id=pad_id, pad_token=pad_token)
    tokenizer.enable_truncation(max_length=protocol["max_tokens"])

    def embed(texts):
        tokens = tokenizer.encode_batch(texts)
        input_mapping = {
            "input_ids": [token.ids for token in tokens],
            "attention_mask": [token.attention_mask for token in tokens],
            "token_type_ids": [token.type_ids for token in tokens],
        }
        inputs = {
            name: np.asarray(input_mapping[name], dtype=np.int64) for name in names
        }
        (hidden,) = session.run(["last_hidden_state"], inputs)
        if spec["pooling"] == "masked-mean":
            mask = inputs["attention_mask"][:, :, None].astype(hidden.dtype)
            pooled = (hidden * mask).sum(axis=1) / mask.sum(axis=1)
        else:
            pooled = hidden[:, 0]
        vectors = pooled / np.linalg.norm(pooled, axis=1, keepdims=True)
        if (
            vectors.shape != (len(texts), spec["dimensions"])
            or not np.isfinite(vectors).all()
        ):
            raise ValueError("Unexpected embedding result")
        return vectors.tolist()

    batch = protocol["batch_size"]
    provider = EmbeddingProvider(
        id=label + "-onnx",
        model=spec["repository"],
        revision=spec["revision"],
        weights_sha256=Digest(value=spec["files"]["model.onnx"]["sha256"]),
        snapshot_sha256=Digest.of_bytes(json.dumps(spec, sort_keys=True).encode()),
        dimensions=spec["dimensions"],
        max_batch_size=batch,
        query_latency_budget_ms=120000,
    )
    documents = []
    for start in range(0, len(inputs.documents), batch):
        rows = inputs.documents[start : start + batch]
        for row, vector in zip(rows, embed([item.text for item in rows]), strict=True):
            documents.append(
                DocumentEmbedding(
                    id=row.id,
                    descriptor_sha256=row.descriptor_sha256,
                    text_sha256=row.text_digest,
                    vector=tuple(vector),
                )
            )
    bank = DocumentEmbeddings(
        schema_version="apizr.document-embeddings/v1",
        provider=provider,
        documents=tuple(documents),
    )

    def query(text):
        started = time.perf_counter_ns()
        (vector,) = embed([spec["query_prefix"] + text])
        return QueryEmbedding(
            schema_version="apizr.query-embedding/v1",
            provider=provider,
            query_sha256=Digest.of_bytes(text.encode()),
            vector=tuple(vector),
            observed_latency_ms=(time.perf_counter_ns() - started) / 1e6,
        )

    return bank, query


@contextmanager
def encoder(label, snapshot, protocol, inputs):
    if label == "coderankembed":
        pinned_json(
            CODERANK / "model-manifest.json", protocol["coderankembed_manifest_sha256"]
        )
        provider = runpy.run_path(str(CODERANK / "catalog_provider.py"))
        with provider["encoder"](snapshot, inputs) as session:
            yield (
                provider["document_bank"](inputs, session),
                lambda text: provider["query_embedding"](text, session),
            )
    else:
        yield onnx_encoder(snapshot, label, protocol, inputs)


def verify_cli(index, policy, output, first, semantic):
    command = [
        sys.executable,
        "-I",
        "-B",
        "-m",
        "apizr.cli",
        "catalog",
        "search",
        str(index),
        "--operator-policy",
        str(policy),
        "--query",
        first["query"],
        "--limit",
        "10",
    ]
    if semantic:
        for option, name in (
            ("--semantic-profile", "profile.json"),
            ("--document-embeddings", "documents.json"),
            ("--query-embedding", "first-query.json"),
        ):
            command.extend((option, str(output / name)))
    result = json.loads(
        subprocess.check_output(
            command, env={**os.environ, "PATH": "/no-git-required"}, timeout=30
        )
    )
    return [hit["descriptor"]["id"]["value"] for hit in result["hits"]]


def benchmark(index, policy, label, snapshot, output):
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    protocol_raw = (HERE / "protocol.json").read_bytes()
    protocol = json.loads(protocol_raw)
    metrics = runpy.run_path(str(CODERANK / "catalog_benchmark.py"))["metrics"]
    source = cases(protocol)
    repositories = admitted_repositories(index, policy=load_operator_policy(policy))
    inputs = project_input(repositories)
    if (
        Digest.of_bytes(exchange_bytes(inputs)).value
        != protocol["embedding_input_sha256"]
    ):
        raise ValueError("Unexpected admitted catalog")
    if not {row["target"] for row in source} <= {
        item.id.value for item in inputs.documents
    }:
        raise ValueError("A judgment targets a capability absent from the catalog")

    semantic = label != "bm25"
    output.mkdir()
    rows = []
    encode_times = []
    ranking_times = []
    setup_started = time.perf_counter_ns()
    runtime = (
        encoder(label, snapshot, protocol, inputs)
        if semantic
        else nullcontext((None, None))
    )
    with runtime as (bank, embed):
        setup_ms = (time.perf_counter_ns() - setup_started) / 1e6
        ranker = SemanticIndex(repositories, bank) if bank else None
        if bank is not None:
            bank_bytes = exchange_bytes(bank)
            profile = EmbeddingProfile(
                schema_version="apizr.embedding-profile/v1",
                provider=bank.provider,
                document_bank_sha256=Digest.of_bytes(bank_bytes),
            )
            (output / "profile.json").write_bytes(exchange_bytes(profile))
            (output / "documents.json").write_bytes(bank_bytes)
        for case in source:
            query = SearchQuery(text=case["query"], limit=10)
            embedding = embed(case["query"]) if embed is not None else None
            if embedding is not None:
                encode_times.append(embedding.observed_latency_ms)
            started = time.perf_counter_ns()
            hits = (
                ranker.search(query, embedding, ranking="semantic")
                if ranker is not None and embedding is not None
                else search(repositories, query)
            )
            ranking_times.append((time.perf_counter_ns() - started) / 1e6)
            order = [hit.descriptor.id.value for hit in hits]
            if not rows:
                expected = order
                if ranker is not None and embedding is not None:
                    # The CLI exercises the hybrid exchange. The table uses pure cosine.
                    (output / "first-query.json").write_bytes(exchange_bytes(embedding))
                    expected = [
                        hit.descriptor.id.value
                        for hit in ranker.search(query, embedding)
                    ]
                if verify_cli(index, policy, output, case, semantic) != expected:
                    raise ValueError(
                        "The installed CLI did not reproduce the first result"
                    )
            rows.append(
                {
                    **case,
                    "rank": order.index(case["target"]) + 1
                    if case["target"] in order
                    else 0,
                    "top10": order,
                }
            )

    groups = {
        name: [row["rank"] for row in rows if row["suite"] == name]
        for name in protocol["suites"]
    }
    raw = (json.dumps(rows, sort_keys=True, indent=2) + "\n").encode()
    (output / "rankings.json").write_bytes(raw)
    libraries = (
        ("torch", "transformers", "safetensors")
        if label == "coderankembed"
        else ("onnxruntime", "onnx", "numpy", "tokenizers")
        if semantic
        else ()
    )
    report = {
        "model": label,
        "protocol_sha256": Digest.of_bytes(protocol_raw).value,
        "rankings_sha256": Digest.of_bytes(raw).value,
        "documents": len(inputs.documents),
        "queries": len(rows),
        "metrics": {name: metrics(ranks) for name, ranks in groups.items()},
        "installed_cli_verified": True,
        "environment": {
            "system": platform.system(),
            "machine": platform.machine(),
            "python": platform.python_version(),
            "runtime_versions": {name: version(name) for name in libraries},
        },
        "runtime": {
            "load_verify_and_encode_documents_ms": setup_ms if semantic else None,
            "warm_encode_median_ms": statistics.median(encode_times)
            if encode_times
            else None,
            "ranking_median_ms": statistics.median(ranking_times),
            "peak_rss_bytes": resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
            * (1 if platform.system() == "Darwin" else 1024),
        },
    }
    (output / "evaluation.json").write_text(
        json.dumps(report, sort_keys=True, indent=2) + "\n"
    )
    print(json.dumps(report, sort_keys=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--model",
        choices=("bm25", "coderankembed", "jina-code", "bge-small"),
        required=True,
    )
    parser.add_argument("--index", type=Path, required=True)
    parser.add_argument("--operator-policy", type=Path, required=True)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if (args.snapshot is None) != (args.model == "bm25"):
        parser.error("Provide a local snapshot for each neural model.")
    benchmark(args.index, args.operator_policy, args.model, args.snapshot, args.output)
