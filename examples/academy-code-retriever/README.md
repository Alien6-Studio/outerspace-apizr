# Academy capstone · Code retrieval with Apizr

Prepare code retrieval judgments in Jupyter, train a diagonal reranker on
embeddings from a frozen CodeRankEmbed checkpoint, compare rankings and
exercise the selected method over generated REST and MCP. This is a new
0.5.0 development lesson. The [12 historical recordings](https://github.com/Alien6-Studio/outerspace-apizr/blob/2419a90bc6b281b2e0243bd7907cc57ada095a8a/academy/recordings.json)
retain five 0.4.3 labels and seven 0.4.6 labels.

## Reproduce the study

Use the core and MCP plugin wheels built from the same development revision.
The [repository lock](../../uv.lock) supplies the Jupyter qualification group
for the notebook and the HTTP and MCP extras plus the development group for
the transport proof. Use the
[verified CodeRankEmbed snapshot and isolated encoder runtime](../../tests/fixtures/serving/coderankembed/README.md)
to prepare embeddings. The training program uses the Python standard library.
The measured optional clients used LangGraph 1.2.25 with MCP SDK 2.3.0 and
MLflow 3.18.0 in separate runtimes.

1. Prepare the [pinned catalog](../../tests/fixtures/serving/coderankembed/catalog-hybrid.md).
   Export it with `apizr catalog embedding-input`. Save the export as
   `catalog-input.json` in a fresh notebook directory with `prepare.ipynb`,
   `dataset.py` and `protocol.json`. Run the notebook with the installed
   candidate kernel. Its Run records the two input digests, the counts and
   the split manifest. `dataset.py --catalog FILE --output DIRECTORY` also
   prepares the same files from the command line.
2. Encode the query and document vectors. The encoder reads the exact
   catalog and local checkpoint. The feature preparation reads only the
   training labels and writes a standalone labeled training input.

   ```sh
   "$ENCODER_PYTHON" examples/academy-code-retriever/features.py \
     --index "$INDEX" --operator-policy "$CATALOG_POLICY" --snapshot "$SNAPSHOT" \
     --splits "$PARTITIONS" --output "$FEATURES"
   ```

3. Use `study.py --work "$JOB" propose --features "$FEATURES"` with the core
   wheel installed. Review the Plan, authority and proposal. A separate
   operator records the `apizr.experiment-approval/v1` document using the
   exact reported request and authority digests and their approver identity.
   The standard local worker runs reviewed code with host privileges and an
   approved egress policy. The job has a 10-second wall budget.

   ```sh
   "$CORE_PYTHON" examples/academy-code-retriever/study.py --work "$JOB" \
     admit --approval "$APPROVAL"
   "$LANGGRAPH_PYTHON" examples/research-serving/supervised_mcp.py \
     --apizr "$APIZR" --project "$JOB/project/apizr.toml" \
     --operator-policy "$JOB/operator.json" --plugins-dir "$PLUGINS" \
     --experiment-selection "$JOB/selection.json" --proposal "$JOB/request.json" --execute
   ```

4. Evaluate validation first. The recommendation compares nDCG@10 with the
   predeclared +0.005 gain over cosine. Then run the same LangGraph command
   with `--validation-report "$VALIDATION/evaluation.json"` as its
   action. The graph correlates the report with the retained job and Run
   and checks the recommendation. Keep final-test judgments in the
   operator workspace. Apizr retains the rankings before the scorer
   opens the corresponding labels.

   ```sh
   "$CORE_PYTHON" examples/academy-code-retriever/study.py --work "$JOB" \
     evaluate --features "$FEATURES" --splits "$PARTITIONS" \
     --partition validation --output "$VALIDATION"
   ```

   After the graph records its recommendation, score the final partition.

   ```sh
   "$CORE_PYTHON" examples/academy-code-retriever/study.py --work "$JOB" \
     evaluate --features "$FEATURES" --splits "$PARTITIONS" \
     --partition final_test --output "$FINAL"
   ```

5. Run the transport proof in the environment with the core wheel, HTTP
   and MCP dependencies. It builds an asset from the exact evaluated vectors
   and selected weights, then verifies its SHA-256 when loading it. The
   service accepts a normalized query embedding from the external encoder.
   Both transports compare their outputs with the retained final-test ranks.

   ```sh
   "$SERVING_PYTHON" examples/academy-code-retriever/serving.py \
     --features "$FEATURES" --validation "$VALIDATION" --final "$FINAL" \
     --output "$SERVING"
   ```

6. Optionally compare MLflow with the retained Apizr Run. Pass the JSON
   file for the exact Run digest in `$JOB/jobs/history/runs/`. The comparison
   logs and reads back the two loss metrics and the identical model artifact
   in a local MLflow SQLite tracking store.

   ```sh
   "$MLFLOW_PYTHON" examples/academy-code-retriever/mlflow_comparison.py \
     --apizr-run "$TRAINING_RUN_JSON" --model "$JOB/project/reranker.json" \
     --output "$MLFLOW_COMPARISON"
   ```

## Measured result

Each partition has 16 distinct queries with one annotated target apiece.
The training and validation labels reuse the historical four-repository
catalog benchmark. The final-test targets were newly annotated for this
study and withheld from fitting and the validation decision. All methods
search the same 453-descriptor corpus. The public code may have appeared
in the upstream encoder's pretraining data. The measured ranking
characterizes these queries and annotations.

| Method | Validation nDCG@10 | Final nDCG@10 | Final first result |
|---|---:|---:|---:|
| BM25 | 0.6283 | 0.7440 | 10/16 |
| Frozen encoder with cosine | 0.8289 | 0.9226 | 13/16 |
| Learned diagonal reranker | 0.8289 | 0.9226 | 13/16 |

The approved training job ran 40 epochs on 128 pairs. Pairwise training
loss moved from 0.574250 to 0.572947. Replaying training produced identical
[reranker bytes](recorded-reranker.json) in the measured environment. Validation kept cosine because
its nDCG@10 matched the trained variant's. The wider release comparison
selected the same frozen checkpoint for the Code Retriever.
[0.5.0 selection](../../releases/0.5.0.md#reference-code-retriever)

The generated REST and MCP services reproduced the selected top ten for
eight final-test probes. The first request took 79.3 ms over REST and 59.9 ms
over MCP stdio. The warm medians over seven requests were 9.1 and 9.9 ms.
First-request timing includes loading the serving asset. Process startup,
protocol handshake and encoding the query text run outside this measurement.
[Run identities, metrics and asset digests](evidence.json)

## Replay from GitHub Actions

The hosted replay verified all nine distribution checksums from the
`release-candidate` artifact for commit `1eb06f7f`. Fresh installations
used those exact core and MCP wheels. Jupyter captured the split manifest,
the approved training job produced one Run, and the learned weights and
held-out rankings were byte-identical to the local qualification.
LangGraph checked the correlated validation report. Generated REST and
MCP reproduced all eight probes, and local MLflow retained the same loss
metrics and artifact. The `hosted_replay` entry in [evidence.json](evidence.json)
records the wheel and Run digests.

The workflow artifact requires a GitHub account and uses the development
branch's 0.4.6 compatibility version. The direct download request returned
HTTP 401 without authentication. The qualification from publicly
downloadable 0.5.0 candidate wheels remains tracked in #383.
[Workflow artifact](https://github.com/Alien6-Studio/outerspace-apizr/actions/runs/46890277558/artifacts/15609025875) · [Ticket #383](https://github.com/Alien6-Studio/outerspace-apizr/issues/383)

## Replay with local 0.5.0 wheels

The coordinated 0.5.0 rehearsal verified nine archive checksums. Fresh
environments installed its exact core and MCP wheels. Jupyter produced the
same split manifest, and the frozen encoder reproduced the feature files
byte for byte. The read-only LangGraph pass observed the admitted job.
Explicit execution produced one retained Run and the same learned weights.
All three methods reproduced their validation and final-test rankings.

Validation kept cosine with a gain of 0.0000 against the predeclared 0.005
threshold. On the final test its nDCG@10 was 0.9226. Generated REST and MCP
returned the expected rankings for all eight probes. Local MLflow read back
the same artifact and both loss metrics. The `versioned_local_replay` record
retains the checksums, Run identities and transport timings. The remaining
acceptance check runs from publicly accessible wheels.
[Local rehearsal evidence](evidence.json) · [Ticket #383](https://github.com/Alien6-Studio/outerspace-apizr/issues/383)

## Responsibilities and sources

The Python trainer fits the weights. Apizr binds the Plan, approved budget,
Run, dataset partitions and ranked outputs. LangGraph orchestrates calls
to the operator-authorized MCP session. MLflow tracks the separately logged
metrics and artifact. Hugging Face hosts the frozen upstream checkpoint.
Trunx provides separate artifact storage. The local capstone retains evidence
in the job history and the local MLflow tracking store. [Trunx](https://trunx.io/)

The notebook, programs and judgments are part of the GPL-3.0-or-later
repository. Source texts are retrieved from the commits in `protocol.json`
under their upstream terms. [HTTPX license](https://github.com/encode/httpx/blob/c894c553dbbc6ecc25843d9ea8159a1e826f01d3/LICENSE.md) · [Click license](https://github.com/pallets/click/blob/b2e30a175449cfda909ee4fbf4a29a6a071cad53/LICENSE.txt) · [Requests license](https://github.com/psf/requests/blob/6e83187b8feb273ed4c6cdab5efd8d54901dfab3/LICENSE) · [Packaging license](https://github.com/pypa/packaging/blob/19a13d0652ab358ac6be3f069a7fb2f1b304ac73/LICENSE)

The upstream CodeRankEmbed model card marks the pinned checkpoint as MIT.
The capstone keeps that checkpoint frozen and uses its verified local
snapshot. [Pinned model card](https://huggingface.co/nomic-ai/CodeRankEmbed/blob/3c4b60807d71f79b43f3c4363786d9493691f8b1/README.md)
