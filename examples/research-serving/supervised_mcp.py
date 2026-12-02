"""Use LangGraph to validate and inspect an operator-selected Apizr job over stdio."""

import argparse
import asyncio
import json
from pathlib import Path
from typing import TypedDict

from langgraph.graph import END, START, StateGraph
from mcp import Client, StdioServerParameters


class State(TypedDict, total=False):
    proposal: dict
    decision: dict
    job: dict
    evaluation: dict
    recommendation: dict


async def checked_call(client: Client, tool: str, arguments: dict) -> dict:
    reply = await client.call_tool(tool, arguments)
    if reply.is_error or reply.structured_content is None:
        raise RuntimeError(f"{tool}: {reply.structured_content}")
    return reply.structured_content


def recommend(job: dict | None, report: dict) -> dict:
    if (
        job is None
        or job["state"] != "succeeded"
        or report["partition"] != "validation"
        or report["training_job_id"] != job["job_id"]
        or report["training_run_digest"] != job["run_digest"]
    ):
        raise ValueError("The validation report must match the retained training Run.")
    scores = report["metrics"]
    cosine = scores["cosine"]["ndcg@10"]
    reranker = scores["reranker"]["ndcg@10"]
    minimum = report["recommendation"]["minimum_gain"]
    if not all(
        type(value) in (float, int) and 0 <= value <= 1
        for value in (cosine, reranker, minimum)
    ):
        raise ValueError("Invalid nDCG@10 scores or minimum gain.")
    gain = reranker - cosine
    decision = {
        "ndcg_at_10_gain": gain,
        "minimum_gain": minimum,
        "candidate": "reranker" if gain >= minimum else "cosine",
    }
    if decision != report["recommendation"]:
        raise ValueError("The recorded recommendation differs from its metrics.")
    return decision


async def run(
    target: StdioServerParameters,
    proposal: dict,
    *,
    execute: bool,
    validation_report: dict | None = None,
) -> State:
    async with Client(target) as client:
        tools = {item.name for item in (await client.list_tools()).tools}

        async def validate(state: State) -> State:
            return {
                "decision": await checked_call(
                    client, "apizr_job_validate", {"request": state["proposal"]}
                )
            }

        async def inspect(state: State) -> State:
            if (
                state["decision"]["stage"] != "validated"
                or "apizr_job_status" not in tools
            ):
                return {}
            job = await checked_call(client, "apizr_job_status", {})
            if job["request_digest"] != state["decision"]["request_digest"]:
                raise RuntimeError("The approved job belongs to a different proposal.")
            if execute and job["state"] == "admitted":
                if "apizr_job_execute" not in tools:
                    raise RuntimeError("The operator has not granted MCP execution.")
                job = await checked_call(
                    client, "apizr_job_execute", {"expected_job_id": job["job_id"]}
                )
            return {"job": job}

        async def evaluate(state: State) -> State:
            job = state.get("job")
            if validation_report is not None:
                return {"recommendation": recommend(job, validation_report)}
            if (
                job is None
                or job["state"] != "succeeded"
                or "apizr_job_evaluation" not in tools
            ):
                return {}
            return {
                "evaluation": await checked_call(
                    client, "apizr_job_evaluation", {"expected_job_id": job["job_id"]}
                )
            }

        graph = StateGraph(State)
        graph.add_node("validate", validate)
        graph.add_node("inspect", inspect)
        graph.add_node("evaluate", evaluate)
        graph.add_edge(START, "validate")
        graph.add_edge("validate", "inspect")
        graph.add_edge("inspect", "evaluate")
        graph.add_edge("evaluate", END)
        state = await graph.compile().ainvoke({"proposal": proposal})
    # A new official SDK connection reads durable evidence after the first closes.
    if "job" in state:
        async with Client(target) as client:
            recovered = await checked_call(client, "apizr_job_status", {})
        if recovered["job_id"] != state["job"]["job_id"]:
            raise RuntimeError("The operator-selected job changed between connections.")
        state["job"] = recovered
    state.pop("proposal")
    return state


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apizr", default="apizr")
    parser.add_argument("--project", type=Path, required=True)
    parser.add_argument("--operator-policy", type=Path, required=True)
    parser.add_argument("--plugins-dir", type=Path, required=True)
    parser.add_argument("--experiment-selection", type=Path, required=True)
    parser.add_argument("--proposal", type=Path, required=True)
    action = parser.add_mutually_exclusive_group()
    action.add_argument("--execute", action="store_true")
    action.add_argument(
        "--validation-report",
        type=Path,
        help="Review an operator-supplied Academy validation report for the retained Run",
    )
    args = parser.parse_args()
    target = StdioServerParameters(
        command=args.apizr,
        args=[
            "mcp",
            "serve",
            "--project",
            str(args.project.resolve()),
            "--operator-policy",
            str(args.operator_policy.resolve()),
            "--plugins-dir",
            str(args.plugins_dir.resolve()),
            "--experiment-selection",
            str(args.experiment_selection.resolve()),
        ],
    )
    proposal = json.loads(args.proposal.read_bytes())
    report = (
        json.loads(args.validation_report.read_bytes())
        if args.validation_report is not None
        else None
    )
    print(
        json.dumps(
            asyncio.run(
                run(target, proposal, execute=args.execute, validation_report=report)
            ),
            indent=2,
        )
    )


if __name__ == "__main__":
    main()
