# Optional semantic ranking on the capability catalog

This qualification used the shipped catalog and its `apizr.capability-text/v1`
projection. Requests, HTTPX, Click and Packaging contributed 453 admitted
descriptors. The 32 authored queries each identify one intended capability.
The repository revisions, exported descriptor digest, questions and targets
were frozen before scoring. The evaluated checkpoint follows the local
inventory in `model-manifest.json`. The catalog benchmark compares ranking
methods. The subsequent release selection uses the wider model comparison.
[Frozen protocol](catalog-protocol.json) · [Evaluation](catalog-evaluation.json) · [Rankings](catalog-rankings.json)
[0.5.0 selection](../../../../releases/0.5.0.md#reference-code-retriever)

| Ranking | First | Top 5 | Top 10 | nDCG@10 |
|---|---:|---:|---:|---:|
| BM25 | 17/32 | 25/32 | 28/32 | 0.7055 |
| CodeRankEmbed cosine | 26/32 | 31/32 | 31/32 | 0.9029 |
| Hybrid RRF | 21/32 | 28/32 | 32/32 | 0.8313 |

CodeRankEmbed placed the most targets first. The hybrid result recovered one
additional target in the top ten. The fixed fusion used equal contributions
from both ranked lists and a reciprocal rank constant of 60. These counts
describe the annotated targets on the pinned catalog. The upstream model
may have seen the public repositories during pretraining.

On the measured macOS arm64 host with CPython 3.11.14, the warm single-query
encoder median was 18.93 ms. Resident ranking medians were 5.58 ms for BM25,
22.77 ms for cosine and 22.98 ms for hybrid. Ranking timings use a loaded
catalog and exclude model encoding, process startup and file loading. Model
load and document encoding took 18.67 s. The JSON vector bank used 7.50 MB
and peak process RSS for the qualification was 1.77 GiB. The clean core-only
CLI reproduced both BM25 and hybrid answers with local files.

## Replay the operator workflow

Use the [verified CodeRankEmbed snapshot and isolated runtime](README.md).
Install a current Apizr wheel from this branch in that runtime so the encoder
can emit the v1 exchange documents. Build the index from the exact URLs,
commits and subdirectories in the frozen protocol. Use authorized Git
acquisition and the catalog refresh command described in the project README.
Set `ENCODER_PYTHON` to the Python executable in the isolated model runtime
and `SNAPSHOT` to the verified model directory.

```sh
apizr catalog embedding-input ./capability-index --operator-policy operator.json > input.json
fixture=tests/fixtures/serving/coderankembed
"$ENCODER_PYTHON" -I "$fixture/catalog_provider.py" --snapshot "$SNAPSHOT" \
  documents --input input.json --output-dir vectors
query='Stream an HTTP response without reading the whole body up front'
"$ENCODER_PYTHON" -I "$fixture/catalog_provider.py" --snapshot "$SNAPSHOT" \
  query --text "$query" --output vectors/query.json
apizr catalog search ./capability-index --operator-policy operator.json \
  --query "$query" --semantic-profile vectors/profile.json \
  --document-embeddings vectors/documents.json --query-embedding vectors/query.json
```

Run the complete comparison with a new output directory.

```sh
"$ENCODER_PYTHON" -I "$fixture/catalog_benchmark.py" \
  --index ./capability-index --operator-policy operator.json \
  --snapshot "$SNAPSHOT" --output results
```

The profile pins the SHA-256 of the exported document bank and the provider
identity. The bank must cover the exact granted catalog with its current
descriptor and text digests. A catalog change or a change in granted
repositories requires a new bank. The query vector binds the exact string
and the same provider identity. The core limits each bank to 32 MiB, each
vector to 2,048 dimensions and each catalog projection to 2,048 descriptors.
