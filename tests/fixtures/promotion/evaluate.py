"""Rank with retained weights and unlabelled queries, and capture measurements."""

import json
import time
import tracemalloc
from hashlib import sha256
from pathlib import Path

weights = json.loads(Path("weights.json").read_text())
tasks = json.loads(Path("evaluation-queries.json").read_text())
latencies = []
cpu_start = time.process_time()
tracemalloc.start()
for role, task in tasks.items():
    rows = []
    for query in task["queries"]:
        started = time.perf_counter_ns()
        documents = sorted(weights, key=lambda document: (-weights[document], document))
        latencies.append((time.perf_counter_ns() - started) / 1_000_000)
        rows.append({"query_id": sha256(query.encode()).hexdigest(), "documents": documents})
    Path(f"{role}-rankings.json").write_text(json.dumps({
        "schema_version": "apizr.ranked-predictions/v1",
        "split_digest": task["split_digest"],
        "rankings": rows,
    }))
CPU_SECONDS = time.process_time() - cpu_start
_, PEAK_MEMORY = tracemalloc.get_traced_memory()
tracemalloc.stop()
P95_MS = sorted(latencies)[(95 * len(latencies) + 99) // 100 - 1]
