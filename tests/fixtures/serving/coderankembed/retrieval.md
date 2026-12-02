# Cross-repository Code Retriever benchmark

Both trials use the previously verified CodeRankEmbed checkpoint and the same
BM25 baseline as the Apizr trial. Each trial searches one combined corpus.
Git blob identities and one annotated target per query were fixed in a commit
before scoring. The programs read source as text and parse it with `ast`.
The protocol contains the upstream commit for each repository. The published
weights were used as-is, with no training or selection on the new queries.

The first trial contains 316 passages from 22 files in Click and Packaging.
The expanded trial contains 1,600 passages from 47 files across those two
repositories, Requests, HTTPX and attrs. Requests and HTTPX put similar
tools in the same index. The expanded trial also includes methods as passages.
Each passage contains up to 48 lines and 3,000 characters, and both methods
receive the same text. Results are reported by trial because the queries and
the indexed passages differ. These fixture judgments use a single intended
declaration, and other relevant declarations can appear in the corpus.

| Trial | Method | First | Top 5 | Top 10 | MRR@10 | nDCG@10 |
|---|---|---:|---:|---:|---:|---:|
| Two repositories | BM25 | 14/32 | 22/32 | 27/32 | 0.5652 | 0.6318 |
| Two repositories | CodeRankEmbed | 23/32 | 26/32 | 29/32 | 0.7649 | 0.7979 |
| Five repositories | BM25 | 15/48 | 28/48 | 35/48 | 0.4258 | 0.4977 |
| Five repositories | CodeRankEmbed | 29/48 | 43/48 | 46/48 | 0.7309 | 0.7866 |

| Target repository | First, BM25 / CodeRankEmbed | Top 5, BM25 / CodeRankEmbed | Top 10, BM25 / CodeRankEmbed |
|---|---:|---:|---:|
| Click | 7 / 13 | 10 / 15 | 14 / 15 |
| Packaging | 7 / 10 | 12 / 11 | 13 / 14 |
| Requests | 7 / 12 | 10 / 14 | 11 / 14 |
| HTTPX | 4 / 6 | 10 / 15 | 13 / 16 |
| attrs | 4 / 11 | 8 / 14 | 11 / 16 |

Each repository contributes 16 final-test queries. In the expanded trial,
BM25 returned a passage from the wrong repository first on 8 queries.
CodeRankEmbed did so on 5. In the first trial, BM25 returned one more
Packaging target in the top five. The results describe authored queries on
these exact revisions. The public repositories may have been represented in
the checkpoint's pretraining data. The expanded replay produced byte-identical
rankings. The wider model comparison informed the
[0.5.0 selection](../../../../releases/0.5.0.md#reference-code-retriever).

- [Two-repository protocol](multi-repo-protocol.json), [evaluation](multi-repo-evaluation.json) and [raw rankings](multi-repo-rankings.json)
- [Expanded protocol](expanded-repo-protocol.json), [evaluation](expanded-repo-evaluation.json) and [raw rankings](expanded-repo-rankings.json)

Use the isolated runtime and local snapshot from the
[serving qualification](README.md). Place local Git repositories under a
directory named `REPOSITORIES` using the keys in the selected protocol as
subdirectory names. The benchmark reads the pinned commits offline. Run it
once for each protocol with a new output directory.

```sh
/tmp/apizr-coderank-runtime/bin/python -I tests/fixtures/serving/coderankembed/multi_repo.py \
  --sources REPOSITORIES --snapshot SNAPSHOT --work RESULTS \
  --protocol tests/fixtures/serving/coderankembed/expanded-repo-protocol.json
```
