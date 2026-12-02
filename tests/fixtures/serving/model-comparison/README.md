# CPU comparison of code retrievers

BM25 and three frozen encoders searched the same 453 admitted capability
descriptors from HTTPX, Click, Requests and Packaging. The benchmark kept the
32 catalog queries and 16 Academy final-test queries separate. Each query has
one judged target. It used the shipped BM25 ranker and pure cosine similarity
for the encoders. The installed CLI separately reproduced the first query's
top ten through BM25 or the hybrid exchange for each encoder.
[Frozen protocol](protocol.json) · [Catalog queries and repository revisions](../coderankembed/catalog-protocol.json) · [Academy split](../../../../examples/academy-code-retriever/protocol.json)

The protocol fixed the input digests, model revisions, original weight files,
four CPU threads, document batches of eight and the 512-token limit before
scoring. CodeRankEmbed used the qualified local PyTorch adapter. Jina Code
used attention-masked mean pooling, and BGE Small used CLS pooling with its
query instruction. Both used the publishers' FP32 ONNX graphs through ONNX
Runtime's CPU provider. BGE is a compact general-purpose comparator.
[CodeRankEmbed model card](https://huggingface.co/nomic-ai/CodeRankEmbed/tree/3c4b60807d71f79b43f3c4363786d9493691f8b1) · [Jina Code model card and files](https://huggingface.co/jinaai/jina-embeddings-v2-base-code/tree/516f4baf13dec4ddddda8631e019b5737c8bc250) · [BGE Small model card and files](https://huggingface.co/BAAI/bge-small-en-v1.5/tree/5c38ec7c405ec4b44b94cc5a9bb96e735b38267a)

## Retrieval quality

| Method | Catalog nDCG@10 | First | Top 10 | Academy nDCG@10 | First | Top 10 |
|---|---:|---:|---:|---:|---:|---:|
| BM25 | 0.7055 | 17/32 | 28/32 | 0.7440 | 10/16 | 14/16 |
| CodeRankEmbed | 0.9029 | 26/32 | 31/32 | 0.9226 | 13/16 | 16/16 |
| Jina Code | 0.7591 | 18/32 | 31/32 | 0.7462 | 9/16 | 15/16 |
| BGE Small | 0.8413 | 23/32 | 31/32 | 0.8519 | 12/16 | 15/16 |

CodeRankEmbed leads on nDCG@10 and first-place hits in both suites. All three
encoders find 31 of 32 catalog targets within the top ten. On the Academy
suite Jina Code moves one additional target into the top ten relative to
BM25 and has one fewer first-place hit. The suites have distinct queries
and targets and draw from the same four repositories. Both use authored
judgments, and the public source may appear in upstream training data.
CodeRankEmbed had already been evaluated on these suites. The comparison
extends the evidence for [#377](https://github.com/Alien6-Studio/outerspace-apizr/issues/377).

## CPU measurements

| Method | Verify, load and encode 453 documents | Median single-query encoding | Median ranking | Peak process RSS |
|---|---:|---:|---:|---:|
| BM25 | — | — | 4.77 ms | 0.14 GiB |
| CodeRankEmbed | 25.38 s | 14.43 ms | 21.24 ms | 1.75 GiB |
| Jina Code | 20.46 s | 6.73 ms | 21.16 ms | 1.72 GiB |
| BGE Small | 6.82 s | 2.56 ms | 15.10 ms | 0.97 GiB |

These are first-run timings from separate processes on the same macOS arm64
host with CPython 3.11.14. Query timing starts with the model already loaded.
Ranking timing uses the resident catalog. Peak RSS includes model file
checks, graph validation and document encoding. The two inference runtimes
and adapter paths differ. BGE Small had the lowest warm encoding time and
peak RSS among the three encoders in this run. These figures measure the
local benchmark and exclude REST and MCP transport latency.

A second execution produced byte-identical rankings for all four methods.
Each evaluation records the ranking file SHA-256 and the full set of scores.

| Method | Metrics and timings | Per-query top ten |
|---|---|---|
| BM25 | [Evaluation](bm25/evaluation.json) | [Rankings](bm25/rankings.json) |
| CodeRankEmbed | [Evaluation](coderankembed/evaluation.json) | [Rankings](coderankembed/rankings.json) |
| Jina Code | [Evaluation](jina-code/evaluation.json) | [Rankings](jina-code/rankings.json) |
| BGE Small | [Evaluation](bge-small/evaluation.json) | [Rankings](bge-small/rankings.json) |

## Replay

Install the same Apizr core wheel in both CPython 3.11.14 environments. The
comparison used `outerspace_apizr-0.4.6-py3-none-any.whl` with SHA-256
`d5590444b8aee9854c0f36e6465a7a778e7fd0226541ddc6b567512447873000` from
the development candidate. Use the existing [Academy artifact instructions](../../../../examples/academy-code-retriever/README.md#replay-from-github-actions).

Build the private index from the four exact repository revisions under the
corresponding operator grants. Use the
[catalog refresh instructions](../../../../README.md#search-a-local-catalog-of-repository-capabilities).
The runner verifies the admitted projection against `protocol.json` before
loading an encoder.

Stage the two ONNX snapshots locally using the repository, revision and
artifact paths in `protocol.json`. Each snapshot directory contains
`model.onnx` and `tokenizer.json`. The runner verifies the bytes before
loading them. Prepare the CodeRankEmbed directory from its
[verified snapshot instructions](../coderankembed/README.md#reproduce-on-macos-arm64).

Use the [hashed ONNX wheels](requirements-darwin-arm64.txt) in one environment.
For CodeRankEmbed use the wheel lock in the existing
[macOS resident profile](../coderankembed/resident-darwin-arm64-profile.json).
The `environment.wheels` entries provide each pinned `distribution`,
`version` and `sha256` for a `--require-hashes` install.

```sh
fixture=tests/fixtures/serving/model-comparison
"$ONNX_PYTHON" -I -B "$fixture/benchmark.py" --model bm25 \
  --index "$INDEX" --operator-policy "$OPERATOR_POLICY" --output bm25-results
"$ONNX_PYTHON" -I -B "$fixture/benchmark.py" --model bge-small --snapshot "$BGE" \
  --index "$INDEX" --operator-policy "$OPERATOR_POLICY" --output bge-results
"$CODERANK_PYTHON" -I -B "$fixture/benchmark.py" --model coderankembed \
  --snapshot "$CODERANK" --index "$INDEX" --operator-policy "$OPERATOR_POLICY" \
  --output coderank-results
"$ONNX_PYTHON" -I -B "$fixture/benchmark.py" --model jina-code --snapshot "$JINA" \
  --index "$INDEX" --operator-policy "$OPERATOR_POLICY" --output jina-results
```
