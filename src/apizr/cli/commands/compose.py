"""Compile an explicit catalog workflow without acquiring or executing source."""

import argparse
import sys
from collections.abc import Sequence
from pathlib import Path

from apizr.composition.compiler import build
from apizr.composition.model import load_bindings, load_plan
from apizr.workspace.operator_policy import AuthorizationDenied, load_operator_policy


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="apizr compose",
        description="Compile a reviewed multi-repository workflow.",
    )
    commands = parser.add_subparsers(dest="command", required=True)
    compile_plan = commands.add_parser(
        "build", help="Generate Python, REST and MCP from one plan"
    )
    for name, description in (
        ("plan", "Typed composition plan JSON"),
        ("bindings", "Trusted operator-reviewed bindings JSON"),
        ("index", "Private capability catalog"),
        ("operator-policy", "Analysis grants for each selected Git revision"),
        ("wheelhouse", "Local wheels matching the reviewed pins"),
        ("output-dir", "New or empty destination directory"),
    ):
        compile_plan.add_argument(
            f"--{name}", type=Path, required=True, help=description
        )
    args = parser.parse_args(argv)
    try:
        build(
            load_plan(args.plan),
            load_bindings(args.bindings),
            args.index,
            load_operator_policy(args.operator_policy),
            args.wheelhouse,
            args.output_dir,
        )
    except (
        AuthorizationDenied,
        OSError,
        ValueError,
        SyntaxError,
        RecursionError,
    ) as error:
        print(f"apizr compose build: {error}", file=sys.stderr)
        return 2
    print("Composition generated (Python, REST, MCP)")
    return 0
