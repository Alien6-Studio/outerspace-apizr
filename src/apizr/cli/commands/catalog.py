"""Operator CLI for refreshing and querying the local capability catalog."""

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from apizr.capability_catalog import (
    License,
    RepositoryRevision,
    SearchQuery,
    admitted_repositories,
    project_descriptors,
    refresh,
    remove,
    search,
)
from apizr.capability_catalog.embeddings import (
    DocumentEmbeddings,
    EmbeddingProfile,
    QueryEmbedding,
    SemanticRefused,
    exchange_bytes,
    project_input,
    read_exchange,
)
from apizr.capability_catalog.hybrid import SemanticIndex
from apizr.cli.commands.git_source import add_git_arguments, input_root
from apizr.contracts.json import encode
from apizr.git_source import GitSourceError
from apizr.git_source.models import GitSnapshot
from apizr.graph import graph_repository
from apizr.readiness import State
from apizr.repository import ScanPolicy
from apizr.workspace.operator_policy import AuthorizationDenied, load_operator_policy


def main(argv: Sequence[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="apizr catalog",
        description="Maintain a local index of pinned Git capabilities.",
    )
    subcommands = parser.add_subparsers(dest="command", required=True)
    update = subcommands.add_parser(
        "refresh", help="Acquire and analyze one allowed Git commit"
    )
    add_git_arguments(update)
    update.add_argument(
        "--source-root",
        action="append",
        help="Python root relative to the selected Git subdirectory",
    )
    update.add_argument(
        "--license", help="Operator-declared SPDX license expression for this scope"
    )
    update.set_defaults(root=None)
    discard = subcommands.add_parser(
        "remove", help="Remove one exact repository revision"
    )
    discard.add_argument("--git", required=True, help="Exact repository URL")
    discard.add_argument("--ref", required=True, help="Full indexed commit SHA")
    discard.add_argument("--subdir", default=".")
    lookup = subcommands.add_parser(
        "search", help="Search granted repository revisions offline"
    )
    lookup.add_argument(
        "--query", default="", help="Lexical query, or omit for structured lookup"
    )
    lookup.add_argument("--repository", help="Exact repository URL filter")
    lookup.add_argument("--commit", help="Full Git commit filter")
    lookup.add_argument("--subdir", help="Exact Git subdirectory filter")
    lookup.add_argument("--id", help="Global descriptor SHA-256")
    lookup.add_argument("--local-id", help="Exact Catalog v1 capability ID")
    lookup.add_argument("--readiness", choices=tuple(item.value for item in State))
    lookup.add_argument("--limit", type=int, default=20)
    lookup.add_argument(
        "--semantic-profile",
        type=Path,
        help="Approved provider and document bank digest",
    )
    lookup.add_argument(
        "--document-embeddings", type=Path, help="Bound document vectors"
    )
    lookup.add_argument(
        "--query-embedding", type=Path, help="Vector bound to the exact --query text"
    )
    embedding_input = subcommands.add_parser(
        "embedding-input",
        help="Export granted capability texts for an external encoder",
    )
    for action in (update, discard, lookup, embedding_input):
        action.add_argument("index", type=Path, help="Private index directory")
        action.add_argument("--operator-policy", required=True, type=Path)
    args = parser.parse_args(argv)
    if args.command == "refresh" and (args.git is None or args.ref is None):
        parser.error("catalog refresh requires --git and --ref with a full commit SHA")

    try:
        if args.command == "embedding-input":
            authority = load_operator_policy(args.operator_policy)
            inputs = project_input(admitted_repositories(args.index, policy=authority))
            sys.stdout.buffer.write(exchange_bytes(inputs))
            return 0
        if args.command == "search":
            query = SearchQuery(
                text=args.query,
                repository=args.repository,
                commit=args.commit,
                subdir=args.subdir,
                id=args.id,
                local_id=args.local_id,
                readiness=args.readiness,
                limit=args.limit,
            )
            authority = load_operator_policy(args.operator_policy)
            repositories = admitted_repositories(args.index, policy=authority)
            paths = (
                args.semantic_profile,
                args.document_embeddings,
                args.query_embedding,
            )
            if any(path is not None for path in paths):
                if (
                    not all(path is not None for path in paths)
                    or not query.text.strip()
                ):
                    raise SemanticRefused("semantic_inputs_required")
                profile = read_exchange(args.semantic_profile, EmbeddingProfile)
                bank = read_exchange(
                    args.document_embeddings,
                    DocumentEmbeddings,
                    expected=profile.document_bank_sha256,
                )
                embedding = read_exchange(args.query_embedding, QueryEmbedding)
                if bank.provider != profile.provider:
                    raise SemanticRefused("semantic_provider_mismatch")
                ranked = SemanticIndex(repositories, bank).search(query, embedding)
                result = {
                    "ranking": "rrf-v1",
                    "provider": profile.provider.model_dump(mode="json"),
                    "hits": [item.model_dump(mode="json") for item in ranked],
                }
            else:
                hits = search(repositories, query)
                result = {"hits": [item.model_dump(mode="json") for item in hits]}
        else:
            revision = RepositoryRevision(
                repository=args.git,
                commit=args.ref,
                subdir=args.subdir if args.subdir is not None else ".",
            )
            if args.command == "remove":
                authority = load_operator_policy(args.operator_policy)
                result = {"changed": remove(args.index, revision, policy=authority)}
            else:
                license = (
                    License(expression=args.license)
                    if args.license is not None
                    else None
                )
                policy = ScanPolicy(source_roots=tuple(args.source_root or (".",)))
                with input_root(args) as (source, authority):
                    if (
                        not isinstance(source, GitSnapshot)
                        or source.commit != revision.commit
                        or source.repository != revision.repository
                        or source.subdir != revision.subdir
                        or authority is None
                    ):
                        raise ValueError("catalog_source_revision_mismatch")
                    evidence = graph_repository(
                        source, operator_policy=authority, scan_policy=policy
                    )
                    descriptors = project_descriptors(
                        revision, evidence.catalog, evidence.graph, license=license
                    )
                changed = refresh(args.index, descriptors, policy=authority)
                result = {
                    "changed": changed,
                    "revision": revision.model_dump(mode="json"),
                    "descriptors": len(descriptors.descriptors),
                }
        sys.stdout.buffer.write(encode(result, 32 * 1024 * 1024))
        return 0
    except AuthorizationDenied as error:
        print(error.decision.model_dump_json(by_alias=True), file=sys.stderr)
    except GitSourceError as error:
        print(json.dumps({"code": str(error)}), file=sys.stderr)
    except SemanticRefused as error:
        print(json.dumps({"code": str(error)}), file=sys.stderr)
    except (OSError, ValueError, RecursionError):
        print(json.dumps({"code": "catalog_invalid_input_or_index"}), file=sys.stderr)
    return 2
