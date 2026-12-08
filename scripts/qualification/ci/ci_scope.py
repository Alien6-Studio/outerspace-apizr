"""Route PR qualification by area; website qualification belongs to gh-pages."""

import json
import os
import re
import subprocess
from pathlib import Path

PROSE_FILES = {
    "README.md",
    "CONTRIBUTING.md",
    "CODE_OF_CONDUCT.md",
    "SECURITY.md",
}


def prose_path(name: str) -> bool:
    return name in PROSE_FILES


def git(*args: str) -> bytes:
    return subprocess.check_output(["git", *args], stderr=subprocess.PIPE, timeout=60)


def changed_files(base: str, head: str) -> list[tuple[str, str, str]]:
    # No rename detection: both sides of a move must qualify as product prose.
    # Raw NUL records preserve unusual filenames and expose symlinks/submodules.
    raw = git("diff", "--no-ext-diff", "--no-renames", "--raw", "-z", base, head, "--")
    if not raw:
        return []
    records = raw.removesuffix(b"\0").split(b"\0")
    if len(records) % 2:
        raise ValueError("Incomplete Git diff")
    result = []
    for header, name in zip(records[::2], records[1::2], strict=True):
        old_mode, new_mode, _, _, status = header.decode("ascii").split()
        if not old_mode.startswith(":") or status not in {"A", "D", "M", "T"}:
            raise ValueError("Unexpected Git diff record")
        result.append((name.decode("utf-8"), old_mode[1:], new_mode))
    return result


def comparison(event_name: str, event: dict) -> list[tuple[str, str, str]] | None:
    """Changed files of a master PR or master push; None means full qualification."""
    if event_name == "pull_request":
        if event["pull_request"]["base"]["ref"] != "master":
            return None
        base = event["pull_request"]["base"]["sha"]
        head = event["pull_request"]["head"]["sha"]
    elif event_name == "push":
        if event["ref"] != "refs/heads/master":
            return None
        base, head = event["before"], event["after"]
    else:
        return None
    if any(
        not isinstance(sha, str)
        or not re.fullmatch(r"[0-9a-f]{40}", sha)
        or sha == "0" * 40
        for sha in (base, head)
    ):
        raise ValueError("Missing comparison commits")
    if event_name == "pull_request":
        base = git("merge-base", base, head).decode("ascii").strip()
    return changed_files(base, head)


def classify(event_name: str, event: dict) -> dict[str, str]:
    full = {"product": "true", "examples": "true", "reason": "Full qualification"}
    if event_name not in {"pull_request", "push"}:
        return full | {"reason": "Manual, scheduled or unsupported event"}
    try:
        changes = comparison(event_name, event)
        if changes is None:
            return full
        if not changes or any(
            not prose_path(name)
            or old not in {"000000", "100644"}
            or new not in {"000000", "100644"}
            for name, old, new in changes
        ):
            return full
        examples = any(name == "README.md" for name, _, _ in changes)
        return {
            "product": "false",
            "examples": str(examples).lower(),
            "reason": "Only product prose changed",
        }
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        return full | {"reason": "Comparison unavailable; full qualification required"}


# A pull request runs quality, Linux tests on the oldest and newest Python, the
# security checks and only the qualification areas it touches. Release-grade
# jobs (macOS, containers, candidates, release targets, delivery, mutations)
# run on master pushes, the nightly schedule, manual runs, or when a PR changes
# a shared input; those runs keep the complete matrices and every area.
FULL_PYTHONS = ["3.11", "3.12", "3.13", "3.14", "3.15"]
FULL_MACOS_PYTHONS = ["3.11", "3.14", "3.15"]
FULL_RELEASE_TARGETS = [
    *({"os": "ubuntu-latest", "python": v} for v in FULL_PYTHONS),
    *({"os": "macos-latest", "python": v} for v in FULL_MACOS_PYTHONS),
]
FULL_MCP_STDIO = [
    *({"os": "ubuntu-latest", "python": v} for v in FULL_PYTHONS),
    {"os": "macos-latest", "python": "3.14"},
    {"os": "macos-latest", "python": "3.15"},
]
PR_PYTHONS = ["3.11", "3.15"]
PR_MACOS_PYTHONS = ["3.14"]
PR_TARGETS = [
    {"os": "ubuntu-latest", "python": "3.11"},
    {"os": "macos-latest", "python": "3.15"},
]

# Any change here can affect every area: qualify everything, on full matrices.
SHARED = (
    "pyproject.toml",
    "uv.lock",
    ".github/workflows/ci.yml",
    ".github/workflows/change-scope.yml",
    ".github/actions/",
    "scripts/qualification/ci/ci_scope.py",
    "scripts/qualification/fixtures/",
    "scripts/qualification/packaging/coordinated_distributions.py",
    "tests/conftest.py",
    "src/apizr/__init__.py",
    "src/apizr/cli/__init__.py",
    "src/apizr/cli/__main__.py",
)
EXTENSIONS = (
    "src/apizr/extension_runtime/",
    "src/apizr/plugins/",
    "src/apizr/cli/commands/plugins.py",
    "src/apizr/cli/commands/plugin_preparation.py",
    "tests/extension_runtime/",
    "tests/local_plugins/",
    "tests/test_extension_probe.py",
    "tests/test_optional.py",
    "tests/test_uv_policy.py",
    "scripts/qualification/extensions/",
    ".github/workflows/extension-cleanup.yml",
    ".github/workflows/extension-packaging.yml",
    ".github/workflows/plugin-preparation-qualification.yml",
)
AREAS = {
    "attest": (
        "plugins/attest/",
        "tests/attest_plugin/",
        "tests/test_attest_release.py",
        "scripts/qualification/delivery/",
        ".github/workflows/attest-delivery-plugin.yml",
    ),
    "client_collections": (
        "src/apizr/client_collections/",
        "src/apizr/cli/commands/clients.py",
        "scripts/client_collection_tools/",
        "tests/client_collections/",
        "scripts/qualification/interfaces/client_collections_proof.py",
        "scripts/qualification/interfaces/prepare_client_tools.py",
        ".github/workflows/client-collections.yml",
    ),
    "extensions": EXTENSIONS,
    "forge": (
        "src/apizr/ci/",
        "src/apizr/cli/commands/ci.py",
        "tests/ci/",
        "tests/fixtures/forge/",
        "action.yml",
        "scripts/qualification/ci/forge_integrations_proof.py",
        ".github/workflows/forge-integrations.yml",
    ),
    "governed_rest": (
        "src/apizr/governed/",
        "src/apizr/execution/",
        "src/apizr/generators/rest/",
        "tests/governed/",
        "tests/execution/",
        "tests/rest/",
        ".github/workflows/governed-rest-qualification.yml",
    ),
    "homebrew": (
        "policy/homebrew-",
        "scripts/homebrew_formula.rb.in",
        "scripts/qualification/packaging/homebrew_",
        "scripts/qualification/packaging/check_homebrew_",
        "scripts/qualification/packaging/prepare_homebrew_",
        "scripts/qualification/packaging/qualify_homebrew_",
        "tests/test_homebrew_",
        ".github/workflows/homebrew-build-inputs.yml",
        ".github/workflows/homebrew-formula.yml",
    ),
    "mcp": (
        *EXTENSIONS,
        "plugins/mcp/",
        "src/apizr/generators/mcp/",
        "src/apizr/interfaces/",
        "src/apizr/cli/commands/mcp.py",
        "tests/mcp_plugin/",
        "tests/mcp_generator/",
        "tests/test_mcp",
        "scripts/mcp_",
        "scripts/qualification/interfaces/",
        "server.json",
        "glama.json",
        ".github/workflows/mcp-server-plugin.yml",
    ),
    "oci_plugin": (
        "plugins/oci/",
        "src/apizr/oci/",
        "src/apizr/governed_oci/",
        "Dockerfile",
        "tests/oci_plugin/",
        "scripts/qualification/delivery/",
        ".github/workflows/oci-service-plugin.yml",
    ),
    "oci_runtime": (
        "src/apizr/subprocess_guard/",
        "src/apizr/oci/",
        "src/apizr/governed_oci/",
        "src/apizr/repository_execution/",
        "src/apizr/governed_repository/",
        "tests/subprocess_guard/",
        "tests/oci/",
        "tests/governed_oci/",
        "tests/repository_execution/",
        "tests/governed_repository/",
        "scripts/qualification/packaging/build_worker_image.py",
        "Dockerfile",
    ),
    "editor": (
        "src/apizr/editor_contracts/",
        "src/apizr/workspace/editor_session.py",
        "src/apizr/cli/commands/editor.py",
        "specs/apizr-editor-",
        "policy/vscode-",
        "scripts/qualification/interfaces/vscode_",
        "scripts/qualification/packaging/vscode_",
        "tests/test_editor_contract.py",
        "tests/test_vscode_source.py",
    ),
    "onboarding": (
        "src/apizr/onboarding/",
        "src/apizr/cli/commands/onboarding.py",
        "tests/onboarding/",
        "scripts/qualification/interfaces/onboarding_proof.py",
        "templates/",
        "examples/",
        "README.md",
        ".github/workflows/onboarding-dx.yml",
    ),
}


def touches(changes: list[tuple[str, str, str]], prefixes: tuple[str, ...]) -> bool:
    return any(name.startswith(prefixes) for name, _, _ in changes)


def route(event_name: str, event: dict) -> dict[str, str]:
    """Scope, qualification areas and matrices; uncertainty selects everything."""
    result = classify(event_name, event)
    product = result["product"] == "true"
    try:
        changes = (
            comparison(event_name, event) if event_name == "pull_request" else None
        )
    except (KeyError, TypeError, ValueError, OSError, subprocess.SubprocessError):
        changes = None
    full = changes is None or touches(changes, SHARED)
    areas = {
        f"area_{name}": str(
            product and (changes is None or full or touches(changes, paths))
        ).lower()
        for name, paths in AREAS.items()
    }
    # Release candidates are built on full runs, or for the areas that qualify them.
    candidate = full or any(
        areas[f"area_{name}"] == "true"
        for name in ("forge", "homebrew", "oci_runtime", "editor")
    )
    return {
        **result,
        "full": str(product and full).lower(),
        "candidate": str(product and candidate).lower(),
        **areas,
        "python_versions": json.dumps(FULL_PYTHONS if full else PR_PYTHONS),
        "macos_python_versions": json.dumps(
            FULL_MACOS_PYTHONS if full else PR_MACOS_PYTHONS
        ),
        "release_targets": json.dumps(FULL_RELEASE_TARGETS if full else PR_TARGETS),
        "mcp_stdio_targets": json.dumps(FULL_MCP_STDIO if full else PR_TARGETS),
    }


def main() -> None:
    try:
        event = json.loads(Path(os.environ["GITHUB_EVENT_PATH"]).read_text())
        if not isinstance(event, dict):
            raise ValueError("Invalid event")
    except (KeyError, ValueError, OSError):
        event = {}
    result = route(os.environ.get("GITHUB_EVENT_NAME", ""), event)
    output = "".join(f"{key}={value}\n" for key, value in result.items())
    print(output, end="")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as stream:
        stream.write(output)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a") as stream:
            stream.write(
                f"{result['reason']}. Product checks: **{result['product']}**; "
                f"installed product examples: **{result['examples']}**; "
                f"full matrices: **{result['full']}**.\n"
            )


if __name__ == "__main__":
    main()
