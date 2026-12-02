"""Replay the original fixture arguments through the installed compiler."""

import argparse
from pathlib import Path

from apizr.cli.commands.compose import main

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("plan", "index", "operator-policy", "wheelhouse", "output"):
        parser.add_argument(f"--{name}", type=Path, required=True)
    args = parser.parse_args()
    raise SystemExit(
        main(
            [
                "build",
                "--plan",
                str(args.plan),
                "--index",
                str(args.index),
                "--operator-policy",
                str(args.operator_policy),
                "--wheelhouse",
                str(args.wheelhouse),
                "--output-dir",
                str(args.output),
                "--bindings",
                str(Path(__file__).with_name("bindings.json")),
            ]
        )
    )
