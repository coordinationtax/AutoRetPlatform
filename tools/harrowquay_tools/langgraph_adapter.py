"""The agent graph on LangGraph. Chapter 16.

The lab runs agents on graph.py. In the cluster they run on LangGraph, with checkpoints in
PostgreSQL. This module builds the same nodes and edges from the same AgentRuntime, so the agent's
behaviour is defined once.

    pip install -e ".[agents]"     # langgraph, langgraph-checkpoint-postgres
    from harrowquay_tools.langgraph_adapter import compile_on_langgraph
    app = compile_on_langgraph(runtime, "postgresql://agents@postgres.hq-intelligence/agents")
    app.invoke(initial_state, {"configurable": {"thread_id": "PROMO-20260601-HOME-114/run-1"},
                               "recursion_limit": 24})

Untested in the companion repository's lab, which cannot install LangGraph; `make check` skips
its test when the package is missing. Recheck the API names against the LangGraph release in
platform/versions.yaml before you deploy.
"""

from __future__ import annotations

import operator
from typing import Annotated, Any, TypedDict

from .agent_runtime import AgentRuntime


class AgentState(TypedDict, total=False):
    agent: str
    case: str
    run: int
    decision: str
    subject: dict
    facts: dict
    observations: dict
    tools: list
    messages: Annotated[list, operator.add]      # appended, as graph.append does in the lab
    trace: Annotated[list, operator.add]
    modelCalls: int
    repairs: int
    problems: list
    reply: Any
    outcome: Any
    reasons: list
    prepared: list
    intent: Any
    served: Annotated[list, operator.add]
    ask: int                                      # a helper's question number (Chapter 18)
    asker: str
    skill: str
    answer: Any


def build(runtime: AgentRuntime):
    """The same graph as AgentRuntime.graph(), on LangGraph's StateGraph."""
    from langgraph.graph import END, START, StateGraph

    lab = runtime.graph()
    g = StateGraph(AgentState)
    for name, fn in lab.nodes.items():
        g.add_node(name, fn)
    for source, target in lab.edges.items():
        g.add_edge(START if source == "__start__" else source, END if target == "__end__" else target)
    for source, (route, targets) in lab.branches.items():
        g.add_conditional_edges(source, route, {k: (END if v == "__end__" else v) for k, v in targets.items()})
    return g


def compile_on_langgraph(runtime: AgentRuntime, postgres_url: str | None = None):
    """Compile with a PostgreSQL checkpointer in the cluster, or an in-memory one for a quick try."""
    g = build(runtime)
    if postgres_url is None:
        from langgraph.checkpoint.memory import InMemorySaver
        return g.compile(checkpointer=InMemorySaver())
    from langgraph.checkpoint.postgres import PostgresSaver
    saver = PostgresSaver.from_conn_string(postgres_url).__enter__()     # held for the process's life
    saver.setup()
    return g.compile(checkpointer=saver)
