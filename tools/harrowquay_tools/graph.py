"""A small state-graph engine with checkpoints, shaped like LangGraph's StateGraph. Chapter 16.

Harrowquay builds its agents on LangGraph. The lab cannot assume LangGraph is installed, so it runs
the same graph on this engine, which keeps to the part of LangGraph's API the agents use:

    g = StateGraph()
    g.add_node("think", think)                     # a node takes the state, returns a partial update
    g.add_edge(START, "observe")
    g.add_conditional_edges("think", route, {"read": "read", "check": "check"})
    app = g.compile(checkpointer=JsonlCheckpointer(path))
    final = app.invoke(initial, {"configurable": {"thread_id": "case/run-1"}, "recursion_limit": 25})

`langgraph_adapter.py` builds the same nodes and edges with LangGraph itself; the agent module does
not know which engine runs it.

Semantics kept from LangGraph:
- State is a dict. A node returns the keys it changes; keys not returned keep their value. Keys
  named in `reducers` are combined (lists appended) instead of replaced.
- After every node the checkpointer saves the state and the next node, under the thread id.
  Invoking a thread that has a checkpoint resumes from it: a node that finished is never run again.
  Invoking a finished thread returns its final state.
- `recursion_limit` bounds the number of node runs in one invocation; past it, GraphRecursionError.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Callable

START, END = "__start__", "__end__"


class GraphRecursionError(RuntimeError):
    pass


def append(old: list | None, new: list | None) -> list:
    return list(old or []) + list(new or [])


class JsonlCheckpointer:
    """Checkpoints as JSON lines, one per completed node: {thread, step, node, next, state}."""

    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)

    def latest(self, thread: str) -> dict | None:
        last = None
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                record = json.loads(line)
                if record["thread"] == thread:
                    last = record
        return last

    def history(self, thread: str) -> list[dict]:
        return [r for r in (json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip())
                if r["thread"] == thread]

    def put(self, thread: str, step: int, node: str, next_node: str, state: dict) -> None:
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"thread": thread, "step": step, "node": node, "next": next_node, "state": state},
                               sort_keys=True, default=str) + "\n")


class MemoryCheckpointer(JsonlCheckpointer):
    def __init__(self):
        self.records: list[dict] = []

    def latest(self, thread):
        found = [r for r in self.records if r["thread"] == thread]
        return found[-1] if found else None

    def history(self, thread):
        return [r for r in self.records if r["thread"] == thread]

    def put(self, thread, step, node, next_node, state):
        self.records.append(json.loads(json.dumps({"thread": thread, "step": step, "node": node,
                                                   "next": next_node, "state": state}, default=str)))


class StateGraph:
    def __init__(self, reducers: dict[str, Callable] | None = None):
        self.nodes: dict[str, Callable[[dict], dict]] = {}
        self.edges: dict[str, str] = {}
        self.branches: dict[str, tuple[Callable[[dict], str], dict[str, str]]] = {}
        self.reducers = reducers or {}

    def add_node(self, name: str, fn: Callable[[dict], dict]) -> None:
        if name in self.nodes or name in (START, END):
            raise ValueError(f"node {name} already exists or is reserved")
        self.nodes[name] = fn

    def add_edge(self, source: str, target: str) -> None:
        self.edges[source] = target

    def add_conditional_edges(self, source: str, route: Callable[[dict], str], targets: dict[str, str]) -> None:
        self.branches[source] = (route, targets)

    def compile(self, checkpointer: JsonlCheckpointer | None = None) -> "CompiledGraph":
        for source in list(self.edges) + list(self.branches):
            if source != START and source not in self.nodes:
                raise ValueError(f"edge from unknown node {source}")
        targets = set(self.edges.values()) | {t for _, ts in self.branches.values() for t in ts.values()}
        for t in targets:
            if t != END and t not in self.nodes:
                raise ValueError(f"edge to unknown node {t}")
        for name in self.nodes:
            if name not in self.edges and name not in self.branches:
                raise ValueError(f"node {name} has no way out")
        if START not in self.edges:
            raise ValueError("the graph has no entry: add_edge(START, ...)")
        return CompiledGraph(self, checkpointer or MemoryCheckpointer())

    def describe(self) -> list[tuple[str, str, str]]:
        """Every edge as (source, label, target); a plain edge has label ''."""
        out = [(s, "", t) for s, t in self.edges.items()]
        out += [(s, label, t) for s, (_, ts) in self.branches.items() for label, t in ts.items()]
        return out


class CompiledGraph:
    def __init__(self, graph: StateGraph, checkpointer: JsonlCheckpointer):
        self.graph = graph
        self.checkpointer = checkpointer

    def _next(self, node: str, state: dict) -> str:
        if node in self.graph.branches:
            route, targets = self.graph.branches[node]
            label = route(state)
            if label not in targets:
                raise ValueError(f"{node} routed to {label!r}, which is not one of {sorted(targets)}")
            return targets[label]
        return self.graph.edges[node]

    def invoke(self, state: dict, config: dict) -> dict:
        thread = config["configurable"]["thread_id"]
        limit = config.get("recursion_limit", 25)
        saved = self.checkpointer.latest(thread)
        if saved:
            state, step, node = saved["state"], saved["step"], saved["next"]
        else:
            state, step, node = dict(state), 0, self.graph.edges[START]
        runs = 0
        while node != END:
            runs += 1
            if runs > limit:
                raise GraphRecursionError(f"recursion limit of {limit} reached without finishing (at {node})")
            update = self.graph.nodes[node](state) or {}
            for key, value in update.items():
                state[key] = self.graph.reducers[key](state.get(key), value) if key in self.graph.reducers else value
            step += 1
            nxt = self._next(node, state)
            self.checkpointer.put(thread, step, node, nxt, state)
            state = json.loads(json.dumps(state, default=str))        # what a resumed run would see
            node = nxt
        return state

    def steps(self, thread: str) -> list[str]:
        return [r["node"] for r in self.checkpointer.history(thread)]
