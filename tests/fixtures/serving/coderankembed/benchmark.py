"""Reproduce the CodeRankEmbed comparison on a pinned Apizr source tree."""

import argparse
import ast
import hashlib
import importlib.metadata
import json
import os
import platform
import shutil
import subprocess
from pathlib import Path

from apizr.evaluation import evaluate_rankings, evaluation_bytes
from apizr.evaluation.model import (
    CandidateArtifact,
    DatasetSplit,
    EvaluationSpec,
    RankingJudgments,
    RankingMetric,
)
from apizr.experiments.inputs import InputDeclaration
from apizr.experiments.outputs import OutputDeclaration
from apizr.experiments.planning import RunOptions
from apizr.experiments.runner import run_experiment

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[3]
SCORED = ("validation", "final_test")
METRICS = (
    RankingMetric(name="recall", k=1),
    RankingMetric(name="recall", k=5),
    RankingMetric(name="recall", k=10),
    RankingMetric(name="mrr", k=10),
    RankingMetric(name="ndcg", k=10),
)

ENTRYPOINT = """

if __name__ == "__main__":
    from hashlib import sha256

    tasks = json.loads(Path("queries.json").read_bytes())
    for role, task in tasks.items():
        queries = task["queries"]
        rows = []
        for offset in range(0, len(queries), 8):
            batch = queries[offset:offset + 8]
            for query, ranking in zip(batch, retrieve(batch, limit=10), strict=True):
                rows.append({"query_id": sha256(query.encode()).hexdigest(), "documents": ranking})
        Path(f"{role}-rankings.json").write_text(json.dumps({
            "schema_version": "apizr.ranked-predictions/v1",
            "split_digest": task["split_digest"],
            "rankings": rows,
        }, sort_keys=True) + "\\n")
"""

LEXICAL = """
import json
import math
import re
from collections import Counter
from pathlib import Path


def _tokens(text):
    text = re.sub(r"([a-z0-9])([A-Z])", r"\\1 \\2", text)
    return re.findall(r"[a-z0-9]+", text.lower())


def retrieve(queries: list[str], limit: int = 5) -> list[list[str]]:
    corpus = json.loads(Path("corpus.json").read_bytes())
    documents = {name: Counter(_tokens(text)) for name, text in corpus.items()}
    df = Counter(term for doc in documents.values() for term in doc)
    count = len(documents)
    mean = sum(sum(doc.values()) for doc in documents.values()) / count
    results = []
    for query in queries:
        terms = sorted(set(_tokens(query)) & df.keys())
        ranks = {}
        for name, doc in documents.items():
            normalizer = 1.2 * (0.25 + 0.75 * sum(doc.values()) / mean)
            ranks[name] = sum(
                math.log1p((count - df[term] + 0.5) / (df[term] + 0.5))
                * (doc[term] * 2.2) / (doc[term] + normalizer)
                for term in terms if doc[term]
            )
        results.append(sorted(documents, key=lambda name: (-ranks[name], name))[:limit])
    return results
"""


def _json(value):
    return (
        json.dumps(value, sort_keys=True, ensure_ascii=False, indent=2) + "\n"
    ).encode()


def _sha(data):
    return hashlib.sha256(data).hexdigest()


def _corpus(protocol):
    documents = {}
    files = {}
    revision = protocol["corpus_revision"]
    for name in protocol["files"]:
        raw = subprocess.check_output(
            ["git", "show", f"{revision}:{name}"], cwd=REPO, timeout=15
        )
        files[name] = _sha(raw)
        text = raw.decode("utf-8")
        for item in ast.parse(text).body:
            if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                source = ast.get_source_segment(text, item)
                assert source is not None
                identifier = f"{name.removeprefix('src/apizr/')}:{item.name}"
                documents[identifier] = "\n".join(source.splitlines()[:48])[:3000]
    return documents, files


def _splits(protocol, corpus):
    splits, judgments, tasks = [], {}, {}
    for role, pairs in protocol["splits"].items():
        assert all(document in corpus for _, document in pairs)
        rows = [
            {
                "query_id": _sha(query.encode()),
                "relevant": [{"document": name, "grade": 3}],
            }
            for query, name in pairs
        ]
        labels = RankingJudgments.model_validate_json(
            _json(
                {
                    "schema_version": "apizr.ranking-judgments/v1",
                    "queries": rows,
                }
            )
        )
        raw = _json(labels.model_dump(mode="json"))
        digest = _sha(raw)
        judgments[role] = raw
        splits.append(
            DatasetSplit(
                role=role,
                digest=digest,
                query_ids=tuple(item.query_id for item in labels.queries),
                reference="validation-labels.json" if role == "validation" else None,
            )
        )
        if role in SCORED:
            tasks[role] = {"split_digest": digest, "queries": [q for q, _ in pairs]}
    return tuple(splits), judgments, tasks


def _experiment(root, source, model_files=(), *, timeout_ms=180000):
    script = root / "retriever.py"
    script.write_bytes(source + ENTRYPOINT.encode())
    os.environ["APIZR_CODERANK_WORKSPACE"] = str(root)
    os.environ["HF_HOME"] = str(root.parent / "hf-cache")
    record = run_experiment(
        script,
        root=root,
        store=root / "history",
        declarations=(
            InputDeclaration(name="corpus", reference="corpus.json"),
            InputDeclaration(name="queries", reference="queries.json"),
            *(
                InputDeclaration(name=f"model:{name}", reference=f"model/{name}")
                for name in model_files
            ),
        ),
        options=RunOptions(
            timeout_ms=timeout_ms,
            environment_names=("APIZR_CODERANK_WORKSPACE", "HF_HOME"),
            outputs=tuple(
                OutputDeclaration(name=role, reference=f"{role}-rankings.json")
                for role in SCORED
            ),
        ),
    )
    if record.run.status != "success":
        raise RuntimeError(f"Experiment failed: {record.run.diagnostics!r}")
    return record


def evaluate(snapshot, work, *, protocol_path=HERE / "protocol.json", collect=_corpus):
    protocol_bytes = protocol_path.read_bytes()
    protocol = json.loads(protocol_bytes)
    model = json.loads((HERE / "model-manifest.json").read_bytes())
    model_files = {
        name: artifact["sha256"] for name, artifact in model["files"].items()
    }
    documents, corpus_files = collect(protocol)
    splits, judgments, tasks = _splits(protocol, documents)
    corpus_bytes = _json(documents)
    source = (
        (HERE / "inference.py").read_bytes()
        + f"\nMODEL_FILES = {model_files!r}\nCORPUS_SHA256 = {_sha(corpus_bytes)!r}\n".encode()
    )
    work.mkdir(parents=True, exist_ok=False)
    reports = {}
    ranks = {}
    sources = {}
    for method, code in (("bm25", LEXICAL.encode()), ("coderankembed", source)):
        stage = work / method
        stage.mkdir()
        (stage / "corpus.json").write_bytes(corpus_bytes)
        (stage / "queries.json").write_bytes(_json(tasks))
        if method == "coderankembed":
            for name in model_files:
                artifact = snapshot / name
                if artifact.resolve(strict=True) != artifact or not artifact.is_file():
                    raise ValueError(f"Unsafe snapshot artifact {name}")
                target = stage / "model" / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(artifact, target)
        print(f"Running {method} on {len(documents)} passages", flush=True)
        record = _experiment(
            stage,
            code,
            model_files if method == "coderankembed" else (),
            timeout_ms=protocol.get("experiment_timeout_ms", 180000),
        )
        sources[method] = record.run.subject.digest
        if method == "coderankembed":
            inputs = {item.name: item.digest for item in record.run.observed_inputs}
            assert all(
                inputs.get(f"model:{name}") == digest
                for name, digest in model_files.items()
            )
        reports[method] = {}
        ranks[method] = {}
        for role in SCORED:
            data = (stage / f"{role}-rankings.json").read_bytes()
            spec = EvaluationSpec(
                candidate=CandidateArtifact(
                    run_digest=record.run_digest, output=role, digest=_sha(data)
                ),
                partition=role,
                splits=splits,
                metrics=METRICS,
            )
            (stage / f"{role}-spec.json").write_bytes(evaluation_bytes(spec))
            report = evaluate_rankings(
                spec, record, judgments=judgments[role], predictions=data
            )
            reports[method][role] = report.model_dump(mode="json")
            ranks[method][role] = json.loads(data)
    (work / "rankings.json").write_bytes(_json(ranks))
    result = {
        "protocol_sha256": _sha(protocol_bytes),
        **{
            key: protocol[key]
            for key in ("corpus_revision", "repositories")
            if key in protocol
        },
        "corpus_sha256": _sha(corpus_bytes),
        "corpus_files": (
            {name: {"sha256": digest} for name, digest in corpus_files.items()}
            if "repositories" in protocol
            else corpus_files
        ),
        "documents": len(documents),
        "model": model,
        "source_sha256": sources,
        "rankings_sha256": _sha(_json(ranks)),
        "environment": {
            "python": platform.python_version(),
            "architecture": platform.machine(),
            "system": platform.system(),
            "packages": {
                name: importlib.metadata.version(name)
                for name in ("torch", "transformers", "safetensors", "einops")
            },
        },
        "evaluation": reports,
    }
    (work / "evaluation.json").write_bytes(_json(result))
    print(f"Retained results in {work / 'evaluation.json'}", flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--snapshot", type=Path, required=True)
    parser.add_argument("--work", type=Path, required=True)
    args = parser.parse_args()
    evaluate(args.snapshot.resolve(strict=True), args.work.resolve())
