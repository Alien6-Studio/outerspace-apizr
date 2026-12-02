"""CodeRankEmbed qualification adapter for the pinned, reviewed local snapshot."""

import hashlib
import json
import math
import os
import sys
import types
from pathlib import Path
from threading import Lock

# The qualification builder binds the verified files after this template.
MODEL_FILES: dict[str, str] = {}
CORPUS_SHA256 = ""

_state = {}
_prefix = "Represent this query for searching relevant code: "


def _verified_snapshot(root):
    root = root.resolve(strict=True)
    if {
        p.relative_to(root).as_posix() for p in root.rglob("*") if not p.is_dir()
    } != set(MODEL_FILES):
        raise ValueError("Unexpected CodeRankEmbed snapshot inventory")
    for name, expected in MODEL_FILES.items():
        file = root / name
        if file.resolve(strict=True) != file or not file.is_file():
            raise ValueError("Unsafe CodeRankEmbed artifact path")
        with file.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != expected:
                raise ValueError("CodeRankEmbed artifact digest mismatch")
    return root


def _nomic_modules(root):
    # Give the two inspected Python files an isolated namespace for their relative import.
    prefix = "_apizr_coderankembed"
    package = types.ModuleType(prefix)
    package.__path__ = []
    sys.modules[prefix] = package
    result = []
    try:
        for name in ("configuration_hf_nomic_bert", "modeling_hf_nomic_bert"):
            path = root / f"{name}.py"
            source = path.read_bytes()
            if hashlib.sha256(source).hexdigest() != MODEL_FILES[path.name]:
                raise ValueError("CodeRankEmbed Python digest mismatch")
            module = types.ModuleType(f"{prefix}.{name}")
            module.__package__ = prefix
            module.__file__ = str(path)
            sys.modules[module.__name__] = module
            result.append(module)
            exec(compile(source, str(path), "exec"), module.__dict__)
        return tuple(result)
    except BaseException:
        for module in result:
            sys.modules.pop(module.__name__, None)
        sys.modules.pop(prefix, None)
        raise


def _embed(torch, model, tokenizer, texts):
    inputs = tokenizer(
        texts, padding=True, truncation=True, max_length=512, return_tensors="pt"
    )
    with torch.inference_mode():
        embeddings = model(**inputs, return_dict=True).last_hidden_state[:, 0]
        result = torch.nn.functional.normalize(embeddings, dim=1)
    if not torch.isfinite(result).all():
        raise ValueError("Non-finite CodeRankEmbed result")
    return result


def _load():
    root = Path(os.environ["APIZR_CODERANK_WORKSPACE"]).resolve(strict=True)
    model_root = _verified_snapshot(root / "model")
    data = (root / "corpus.json").read_bytes()
    if hashlib.sha256(data).hexdigest() != CORPUS_SHA256:
        raise ValueError("Corpus digest mismatch")
    corpus = json.loads(data)
    # The transformer and tokenizer receive local artifacts only.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["TRANSFORMERS_OFFLINE"] = "1"
    os.environ["TOKENIZERS_PARALLELISM"] = "false"
    import torch
    from safetensors.torch import load_file
    from transformers import AutoTokenizer

    torch.set_num_threads(4)
    configuration, implementation = _nomic_modules(model_root)
    config = configuration.NomicBertConfig.from_json_file(
        str(model_root / "config.json")
    )
    config.use_flash_attn = False
    model = implementation.NomicBertModel(config, add_pooling_layer=False)
    model.load_state_dict(
        load_file(str(model_root / "model.safetensors"), device="cpu"), strict=True
    )
    model.eval()
    tokenizer = AutoTokenizer.from_pretrained(
        str(model_root), local_files_only=True, trust_remote_code=False
    )
    names = tuple(corpus)
    vectors = torch.cat(
        [
            _embed(
                torch,
                model,
                tokenizer,
                [corpus[name] for name in names[start : start + 8]],
            )
            for start in range(0, len(names), 8)
        ]
    )
    return torch, model, tokenizer, names, vectors


def retrieve(queries: list[str], limit: int = 5) -> list[list[str]]:
    """Rank the fixed Apizr code passages for a batch of at most eight queries."""
    if (
        not 1 <= len(queries) <= 8
        or not 1 <= limit <= 10
        or any(not query.strip() or len(query) > 2048 for query in queries)
    ):
        raise ValueError("Invalid retrieval bounds")
    # CPython atomically installs one lock in this process's dict.
    with _state.setdefault("lock", Lock()):
        if "ranker" not in _state:
            _state["ranker"] = _load()
        torch, model, tokenizer, names, vectors = _state["ranker"]
        # The model card defines this instruction for queries only.
        query_vectors = _embed(
            torch, model, tokenizer, [_prefix + query for query in queries]
        )
        similarities = (query_vectors @ vectors.T).tolist()
    if not all(math.isfinite(score) for row in similarities for score in row):
        raise ValueError("Non-finite retrieval score")
    rankings = []
    for row in similarities:
        scored = sorted(
            zip(names, row, strict=True), key=lambda item: (-item[1], item[0])
        )
        rankings.append([name for name, _ in scored[:limit]])
    return rankings
