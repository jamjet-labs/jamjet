"""Compile a streaming research agent configuration without invoking it."""

from __future__ import annotations

import json
from typing import Any

from jamjet.agent_tool import agent_tool
from jamjet.workflow.graph import WorkflowGraph


def build_workflow() -> dict[str, Any]:
    """Configure a long research pass with a budget and timeout."""
    researcher = agent_tool(
        agent="jamjet://research/source-analyst",
        description="Analyze sources for a research brief with progress updates.",
        mode="streaming",
        budget={"max_cost_usd": 2.0},
        timeout_ms=60000,
    )
    graph = WorkflowGraph("research-brief")
    graph.add_agent_tool(
        "analyze_sources",
        agent=researcher.agent_uri,
        mode=researcher.mode,
        budget=researcher.budget,
        timeout_ms=researcher.timeout_ms,
        output_key="analysis",
        input_mapping={"sources": "research_sources"},
    )
    return graph.compile()


if __name__ == "__main__":
    print(json.dumps(build_workflow(), indent=2))
