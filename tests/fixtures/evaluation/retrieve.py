"""Offline lexical Code Retriever fixture. Inputs contain queries and source only."""

import ast
import json
import re
from hashlib import sha256
from pathlib import Path


def tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z]+", text.lower()))


def corpus() -> dict[str, set[str]]:
    documents = {}
    for path in sorted(Path("corpus").glob("*.py")):
        source = path.read_text(encoding="utf-8")
        for node in ast.parse(source).body:
            if isinstance(node, ast.FunctionDef) and not node.name.startswith("_"):
                documents[f"{path.name}:{node.name}"] = tokens(
                    ast.get_source_segment(source, node) or node.name
                )
    return documents


def produce_rankings() -> None:
    documents = corpus()
    tasks = json.loads(Path("queries.json").read_text(encoding="utf-8"))
    for role, task in tasks.items():
        rankings = []
        for query in task["queries"]:
            words = tokens(query)
            ordered = sorted(
                documents,
                key=lambda document: (-len(words & documents[document]), document),
            )
            rankings.append({
                "query_id": sha256(query.encode()).hexdigest(),
                "documents": ordered,
            })
        payload = {
            "schema_version": "apizr.ranked-predictions/v1",
            "split_digest": task["split_digest"],
            "rankings": rankings,
        }
        Path(f"{role}-rankings.json").write_text(json.dumps(payload), encoding="utf-8")


if __name__ == "__main__":
    produce_rankings()
