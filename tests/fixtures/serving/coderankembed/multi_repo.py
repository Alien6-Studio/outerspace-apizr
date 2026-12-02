"""Compare CodeRankEmbed and BM25 on one corpus from two pinned repositories."""

import argparse
import ast
import hashlib
import runpy
import subprocess
from pathlib import Path

HERE = Path(__file__).resolve().parent
DECLARATIONS = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)


def collect(protocol, sources):
    documents, files = {}, {}
    for package, manifest in protocol["repositories"].items():
        for name in manifest["files"]:
            raw = subprocess.check_output(
                ["git", "show", f"{manifest['revision']}:{name}"],
                cwd=sources / package,
                timeout=15,
            )
            prefix = f"{package}:{name}"
            files[prefix] = hashlib.sha256(raw).hexdigest()
            text = raw.decode("utf-8")
            for item in ast.parse(text).body:
                if isinstance(item, DECLARATIONS):
                    source = ast.get_source_segment(text, item)
                    assert source is not None
                    documents[f"{prefix}:{item.name}"] = "\n".join(
                        source.splitlines()[:48]
                    )[:3000]
    return documents, files


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sources", required=True, type=Path)
    parser.add_argument("--snapshot", required=True, type=Path)
    parser.add_argument("--work", required=True, type=Path)
    args = parser.parse_args()
    evaluate = runpy.run_path(str(HERE / "benchmark.py"))["evaluate"]
    evaluate(
        args.snapshot.resolve(strict=True),
        args.work.resolve(),
        protocol_path=HERE / "multi-repo-protocol.json",
        collect=lambda protocol: collect(protocol, args.sources.resolve(strict=True)),
    )
