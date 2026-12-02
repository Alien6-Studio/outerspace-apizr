"""Fit document weights using the training judgments only."""

import json
from collections import Counter
from pathlib import Path

judgments = json.loads(Path("training-labels.json").read_text())
weights = Counter()
for query in judgments["queries"]:
    for relevance in query["relevant"]:
        weights[relevance["document"]] += relevance["grade"]
Path("weights.json").write_text(json.dumps(weights, sort_keys=True))
