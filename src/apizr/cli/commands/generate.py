"""Modern generation orchestration; analysis stays upstream of backend planning."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="apizr generate",
        description="Generate REST/MCP for one Python source or notebook. For a repository, use apizr expose build.",
    )
    targets = parser.add_subparsers(dest="target", required=True)
    for name in ("rest", "mcp"):
        target = targets.add_parser(
            name, help=f"Generate a static {name.upper()} bundle"
        )
        target.add_argument("source", type=Path)
        target.add_argument("--output-dir", type=Path, required=True)
        target.add_argument("--module-name")
        target.add_argument(
            "--execution-policy",
            type=Path,
            help="Opt into local-process v1 or OCI-container v2 governed execution",
        )
        target.add_argument(
            "--runtime-image", help="Full immutable local sha256 image ID; OCI only"
        )
        target.add_argument(
            "--runtime-platform", choices=["linux/amd64", "linux/arm64"]
        )
        target.add_argument("--select", help="Comma-separated capability names or IDs")
        target.add_argument(
            "--serving", type=Path, help="Reviewed serving declaration JSON"
        )
        target.add_argument(
            "--decisions", type=Path, help="Private promotion decisions directory"
        )
        target.add_argument(
            "--weights",
            type=Path,
            help="Exact local model file or staged serving snapshot",
        )
    args = parser.parse_args(argv)
    from apizr.capabilities import document_digest
    from apizr.capabilities.source import read_source

    if args.target == "rest":
        from apizr.generators.rest import generate
    else:
        from apizr.generators.mcp import generate
    from apizr.capabilities.inspection import Inspection, inspect_source
    from apizr.interfaces.planner import GenerationRefused
    from apizr.interfaces.schema import ContractError
    from apizr.readiness import assess, report_digest

    try:
        module_name = args.module_name or args.source.stem
        if args.serving is not None:
            from apizr.serving import build_serving

            if args.decisions is None or args.weights is None:
                raise ValueError("Serving requires --decisions and --weights")
            if any(
                value is not None
                for value in (
                    args.execution_policy,
                    args.runtime_image,
                    args.runtime_platform,
                    args.select,
                )
            ):
                raise ValueError(
                    "Serving requires the direct backend and the declared callable"
                )
            names = build_serving(
                args.target,
                args.source,
                args.output_dir,
                declaration=args.serving,
                decisions=args.decisions,
                weights=args.weights,
                module_name=module_name,
            )
            serving = json.loads((args.output_dir / "apizr-serving.json").read_bytes())[
                "schema_version"
            ]
            print(
                json.dumps(
                    {
                        "schema_version": f"apizr.{args.target}/v1",
                        "files": names,
                        "execution": {"mode": "direct", "serving": serving},
                    },
                    sort_keys=True,
                )
            )
            return 0
        if args.decisions is not None or args.weights is not None:
            raise ValueError("Model inputs require --serving")
        if args.source.suffix not in {".py", ".ipynb"}:
            raise ValueError(
                f"{args.target.upper()} generation supports one .py or .ipynb file"
            )
        raw = read_source(args.source)
        executable = raw
        if args.source.suffix == ".py":
            inspected = inspect_source(raw, module_name=module_name)
        else:
            from apizr.generators.notebooks import inspect_notebook_bytes

            notebook = inspect_notebook_bytes(raw, module_name=module_name)
            executable = notebook.python_source.encode("utf-8")
            readiness = assess(notebook.document, executable)
            inspected = Inspection(
                capability_ir=notebook.document,
                ir_digest=document_digest(notebook.document),
                readiness=readiness,
                readiness_digest=report_digest(readiness),
            )
        selected = None
        if args.select is not None:
            selected = [part.strip() for part in args.select.split(",")]
            if not all(selected):
                raise ValueError("Selection requires non-empty capability names or IDs")
        from apizr.execution.policy import ExecutionPolicy
        from apizr.oci.model import ExecutionPolicyV2, RuntimeImage

        policy: ExecutionPolicy | ExecutionPolicyV2 | None = None
        runtime_image = None
        if args.execution_policy is not None:
            with args.execution_policy.open("rb") as policy_file:
                policy_bytes = policy_file.read(1048577)
            if len(policy_bytes) > 1048576:
                raise ValueError("Execution policy exceeds size limit")
            document = json.loads(policy_bytes)
            if (
                isinstance(document, dict)
                and document.get("schema_version") == "apizr.execution/v2"
            ):
                policy = ExecutionPolicyV2.model_validate_json(policy_bytes)
                if not args.runtime_image or not args.runtime_platform:
                    raise ValueError(
                        "OCI policy requires --runtime-image and --runtime-platform"
                    )
                runtime_image = RuntimeImage(
                    image=args.runtime_image, platform=args.runtime_platform
                )
            else:
                policy = ExecutionPolicy.model_validate_json(policy_bytes)
        if runtime_image is None and (args.runtime_image or args.runtime_platform):
            raise ValueError(
                "Runtime image/platform require an OCI v2 execution policy"
            )
        names = generate(
            inspected,
            raw,
            args.output_dir,
            executable=executable,
            select=selected,
            execution_policy=policy,
            runtime_image=runtime_image,
        )
    except (GenerationRefused, ContractError) as error:
        print(f"apizr generate {args.target}: {error}", file=sys.stderr)
        return 1
    except (OSError, ValueError, SyntaxError, UnicodeError, RecursionError) as error:
        message = error.msg if isinstance(error, SyntaxError) else str(error)
        print(f"apizr generate {args.target}: {message}", file=sys.stderr)
        return 2
    print(
        json.dumps(
            {
                "schema_version": f"apizr.{args.target}/v1",
                "files": names,
                **(
                    {
                        "execution": {
                            "mode": "governed",
                            "backend": policy.backend,
                            "policy_version": policy.schema_version,
                            "backend_version": "apizr.oci-container/v1"
                            if runtime_image
                            else "apizr.local-process/v1",
                            **(
                                {
                                    "provider": "docker-engine",
                                    "bundle_version": "apizr.execution-bundle/v2",
                                }
                                if runtime_image
                                else {}
                            ),
                        }
                    }
                    if policy is not None
                    else {"execution": {"mode": "direct"}}
                ),
            },
            sort_keys=True,
        )
    )
    return 0
