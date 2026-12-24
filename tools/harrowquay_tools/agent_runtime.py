"""The agent runtime: agents as graphs that end in structured intent. Chapter 16.

    python -m harrowquay_tools.agent_runtime check            # agents, instructions, models and contracts agree
    python -m harrowquay_tools.agent_runtime graph            # the agent graph's nodes and edges
    python -m harrowquay_tools.agent_runtime trace build/agents/checkpoints.jsonl THREAD

Every Harrowquay agent is the same graph with different instructions, tools and model:

    observe   list the agent's tools from the tool server; take the facts from the case's context package
    think     ask the model for its next move: tools to read, or a proposal
    read      call read tools through the tool server; their results become observations
    check     the platform's checks on the proposal; problems go back to the model, at most `repairs` times
    prepare   call each proposed capability's prepare tool through the tool server
    emit      write the StructuredIntent: the model's words, the platform's quotes of the evidence

The model proposes in a small JSON shape. The runtime, not the model, turns it into intent: it
quotes every cited fact from what was actually observed, attaches the preparations the tool server
returned, and validates the result against schemas/structured-intent.schema.json. A model can be
wrong; it cannot misquote the evidence, invent a capability, state a cost, or leave the run
holding a preparation nobody knows about.

The graph runs on the lab engine in graph.py, or on LangGraph through langgraph_adapter.py. Its
state is checkpointed after every node under the thread "<case>/run-<n>", so a decision workflow's
retried activity resumes the run instead of starting it again.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path
from typing import Callable, Protocol

import yaml
from jsonschema import Draft202012Validator

from .contracts import validate_document
from .gateway import ROOT, caller_token, load_contracts
from .graph import END, START, JsonlCheckpointer, StateGraph, append

AGENTS_FILE = ROOT / "platform/agents/agents.yaml"
SA = "spiffe://harrowquay.platform/ns/{ns}/sa/{name}"

PROPOSAL = {
    "type": "object",
    "additionalProperties": False,
    "required": ["outcome", "summary", "actions", "cites", "confidence"],
    "properties": {
        "outcome": {"enum": ["act", "no-action", "escalate"]},
        "summary": {"type": "string", "minLength": 20},
        "actions": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["capability", "parameters"],
            "properties": {"capability": {"type": "string"}, "parameters": {"type": "object"}}}},
        "cites": {"type": "array", "items": {"type": "string"}},
        "premises": {"type": "array", "items": {"type": "string"}},
        "assumptions": {"type": "array", "items": {"type": "string"}},
        "alternatives": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["summary", "reasonNotChosen"],
            "properties": {"summary": {"type": "string"}, "reasonNotChosen": {"type": "string"}}}},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
}
ANSWER = {                                  # what a helper answers (Chapter 18)
    "type": "object",
    "additionalProperties": False,
    "required": ["summary", "recommend", "cites", "confidence"],
    "properties": {
        "summary": {"type": "string", "minLength": 20},
        "recommend": {"type": "string"},
        "cites": {"type": "array", "minItems": 1, "items": {"type": "string"}},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
    },
}
READS = {"type": "object", "additionalProperties": False, "required": ["reads"],
         "properties": {"reads": {"type": "array", "minItems": 1, "items": {
             "type": "object", "additionalProperties": False, "required": ["tool", "arguments"],
             "properties": {"tool": {"type": "string"}, "arguments": {"type": "object"}}}}}}


class Model(Protocol):
    def complete(self, model: str, messages: list[dict]) -> str: ...


def load_agents(path: Path = AGENTS_FILE) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))["agents"]


def numbers(text: str) -> set[str]:
    """The numbers written in a text, with thousands separators removed: '1,500 units' -> {'1500'}."""
    out = set()
    for n in re.findall(r"\d[\d,]*(?:\.\d+)?", text):
        n = n.replace(",", "")
        if "." in n:
            n = n.rstrip("0").rstrip(".")                 # 15000.0 and 15,000 are the same number
        out.add(n.lstrip("0") or "0")
    return out


def numbers_in(value) -> set[str]:
    return numbers(json.dumps(value, default=str))


# ====================================================================== the lab's model
class LabModel:
    """A deterministic stand-in for the planner model, following the agents' instructions.

    It reads its messages the way a model would: the facts and tools from the first user message,
    tool results from tool messages, problems from the platform's repair messages. Chapter 17 puts
    a served model behind the same alias; nothing else changes."""

    def __init__(self):
        self.calls = 0

    def complete(self, model: str, messages: list[dict]) -> str:
        self.calls += 1
        brief = json.loads(messages[1]["content"])
        seen = {json.loads(m["content"])["tool"]: json.loads(m["content"])["result"]
                for m in messages if m["role"] == "tool"}
        if "skill" in brief:                                                 # a helper's question (Chapter 18)
            return json.dumps(self._freight(brief, seen))
        plan = {"DC-PROMO-REBAL": self._promo, "DC-REPLEN-RELEASE": self._replen,
                "DC-PROMISE-TRUTH": self._promise}[brief["decision"]]
        return json.dumps(plan(brief, seen))

    def _promo(self, brief: dict, seen: dict) -> dict:
        subject, facts = brief["subject"], brief["facts"]
        if "get-on-hand-by-dc" not in seen:
            return {"reads": [{"tool": "get-on-hand-by-dc", "arguments": {"sku": subject["sku"]}}]}
        serving = subject["location"]
        donors = sorted((p for p in seen["get-on-hand-by-dc"]["locations"] if p["location"] != serving),
                        key=lambda p: -p["available"])
        units = min(1000, donors[0]["available"] - 400) if donors else 0
        if units <= 0:
            return {"outcome": "no-action", "summary": "No other distribution center can spare stock and stay above its own safety stock.",
                    "actions": [], "cites": ["get-on-hand-by-dc"], "confidence": 0.9}
        donor = donors[0]["location"]
        ask = "ask:freight-agent/freight-options"
        if any(t["name"] == ask for t in brief["tools"]) and ask not in seen:
            return {"reads": [{"tool": ask, "arguments": {"origin": donor, "destination": serving, "units": units}}]}
        freight = seen.get(ask, {})
        service = freight.get("recommend", "premium") if "error" not in freight else "premium"
        open_pos = facts.get("supplier-commitment-open-po", {}).get("value", [])
        short = [po for po in open_pos if po["destination"] == serving and po["status"] == "short-confirmed"]
        actions = [{"capability": "transfer-inventory",
                    "parameters": {"sku": subject["sku"], "units": units, "from": donor, "to": serving,
                                   "service": service}}]
        summary = f"move {units} units from {donor} to {serving} by {service} freight"
        if short:
            actions.append({"capability": "publish-delivery-promise",
                            "parameters": {"sku": subject["sku"], "channel": "web", "extendDays": 2}})
            summary += f"; {short[0]['po']} is short-confirmed, so extend web delivery promises by 2 days"
        cites = ["get-on-hand-by-dc"] + (["freight-agent/freight-options"] if freight and "error" not in freight
                                         else []) + \
            [f for f in ("supplier-commitment-open-po", "available-to-promise-by-location") if f in facts]
        confidence = min([facts[f]["confidence"] for f in cites if f in facts] +
                         [freight.get("confidence", 1.0) if "error" not in freight else 1.0])
        waiting = (f"{short[0]['po']} is short-confirmed" if short else
                   f"{serving} cannot cover promotion demand from its own stock")
        return {"outcome": "act", "summary": summary, "actions": actions, "cites": cites,
                "premises": ["supplier-commitment-open-po"] if "supplier-commitment-open-po" in facts else [],
                "assumptions": ["Promotion demand continues at the rate the context package shows."],
                "alternatives": [{"summary": "Wait for open purchase orders to arrive", "reasonNotChosen": waiting},
                                 *self._freight_alternatives(freight, service)],
                "confidence": round(confidence, 2)}

    @staticmethod
    def _freight_alternatives(freight: dict, chosen: str) -> list[dict]:
        options = [] if "error" in freight else freight.get("evidence", [{}])[0].get("value", {}).get("options", [])
        if not options:
            return [{"summary": "Move stock by standard freight",
                     "reasonNotChosen": "standard freight arrives later than premium"}]
        return [{"summary": f"Move stock by {o['service']} freight",
                 "reasonNotChosen": f"arrives {o['eta'][:16].replace('T', ' ')} for ${o['costUSD']:,.0f}"}
                for o in options if o["service"] != chosen]

    def _freight(self, brief: dict, seen: dict) -> dict:
        q = brief["question"]
        if "get-freight-options" not in seen:
            return {"reads": [{"tool": "get-freight-options", "arguments": q}]}
        options = seen["get-freight-options"]["options"]
        first, *rest = options
        when = lambda o: o["eta"][:16].replace("T", " ")
        summary = f"{first['service']} arrives first, {when(first)}, for ${first['costUSD']:,.0f}"
        if rest:
            summary += f"; {rest[0]['service']} arrives {when(rest[0])} for ${rest[0]['costUSD']:,.0f}"
        return {"summary": summary, "recommend": first["service"], "cites": ["get-freight-options"], "confidence": 1.0}

    def _promise(self, brief: dict, seen: dict) -> dict:
        """Chapter 23: tell customers when the supply under a committed decision changes."""
        subject, facts = brief["subject"], brief["facts"]
        if "get-available-to-promise" not in seen:
            return {"reads": [{"tool": "get-available-to-promise", "arguments": {"sku": subject["sku"], "channel": "web"}}]}
        serving = seen["get-available-to-promise"].get("location", subject["location"])
        pos = facts.get("supplier-commitment-open-po", {}).get("value", [])
        short = [po for po in pos if po["destination"] == serving and po["status"] == "short-confirmed"]
        conf = facts.get("supplier-commitment-open-po", {}).get("confidence", 0.9)
        if not short:
            return {"outcome": "no-action", "confidence": conf, "actions": [],
                    "summary": f"No open purchase order for {serving} is short-confirmed; delivery promises stand.",
                    "cites": ["supplier-commitment-open-po"]}
        po = short[0]
        return {"outcome": "act",
                "summary": f"extend web delivery promises for {subject['sku']} by 2 days: {po['po']} is short-confirmed, "
                           f"{po['confirmed']} of {po['ordered']} units",
                "actions": [{"capability": "publish-delivery-promise",
                             "parameters": {"sku": subject["sku"], "channel": "web", "extendDays": 2}}],
                "cites": ["supplier-commitment-open-po", "get-available-to-promise"],
                "premises": ["supplier-commitment-open-po"],
                "assumptions": ["The shortfall is not made up by another purchase order before the promotion ends."],
                "alternatives": [{"summary": "Leave delivery promises as they are",
                                  "reasonNotChosen": f"{po['po']} delivers {po['confirmed']} of {po['ordered']} units"}],
                "confidence": round(conf, 2)}

    def _replen(self, brief: dict, seen: dict) -> dict:
        s = brief["subject"]
        if "get-supplier-terms" not in seen:
            return {"reads": [{"tool": "get-supplier-terms", "arguments": {"supplier": s["supplier"], "sku": s["sku"]}}]}
        return {"outcome": "act", "summary": f"order {s['quantity']} from {s['supplier']}",
                "actions": [{"capability": "create-purchase-order",
                             "parameters": {"supplier": s["supplier"], "sku": s["sku"], "quantity": s["quantity"],
                                            "destination": s["destination"]}}],
                "cites": ["get-supplier-terms"], "premises": [], "assumptions": [],
                "alternatives": [{"summary": "Hold the proposal for a buyer",
                                  "reasonNotChosen": "the order is within the limits finance set"}],
                "confidence": 0.9}


class ScriptedModel:
    """Replies from a script first, then from another model: for tests and Break it experiments."""

    def __init__(self, replies: list[str], then: Model | None = None):
        self.replies = list(replies)
        self.then = then or LabModel()
        self.calls = 0

    def complete(self, model, messages):
        self.calls += 1
        return self.replies.pop(0) if self.replies else self.then.complete(model, messages)


# ====================================================================== the graph
class AgentRuntime:
    def __init__(self, toolserver, clock, checkpoints: str | Path | None = None, models: dict | None = None,
                 root: Path = ROOT, contracts: dict | None = None, hub=None, guard=None):
        self.tools = toolserver
        self.guard = guard                                   # guardrails on context and intent (Chapter 20)
        self.hub = hub                                       # the A2A hub, for asking helpers (Chapter 18)
        self.clock = clock
        self.root = root
        self.agents = load_agents(root / "platform/agents/agents.yaml")
        self.helper = lambda state: self.agents[state["agent"]].get("kind") == "helper"
        self.contracts = contracts or load_contracts(root)
        self.models: dict[str, Model] = models or {"planner": LabModel()}
        self.checkpointer = JsonlCheckpointer(checkpoints) if checkpoints else None
        self.hooks: dict[str, Callable[[dict], None]] = {}     # node name -> called after it, for experiments
        self.app = self.graph().compile(self.checkpointer)

    def graph(self) -> StateGraph:
        g = StateGraph(reducers={"messages": append, "trace": append, "served": append})
        for name in ("observe", "think", "read", "check", "prepare", "emit"):
            g.add_node(name, self._hooked(name, getattr(self, f"n_{name}")))
        g.add_edge(START, "observe")
        g.add_edge("observe", "think")
        g.add_conditional_edges("think", self.after_think, {"read": "read", "check": "check", "give-up": "emit"})
        g.add_edge("read", "think")
        g.add_conditional_edges("check", self.after_check, {"prepare": "prepare", "repair": "think", "emit": "emit"})
        g.add_edge("prepare", "emit")
        g.add_edge("emit", END)
        return g

    def _hooked(self, name, fn):
        def run(state):
            update = fn(state)
            if name in self.hooks:
                self.hooks[name](dict(state, **update))
            return update
        return run

    # ------------------------------------------------------------------ entry
    def run(self, agent: str, case: str, run: int, subject: dict, package) -> dict:
        """Run (or resume) one agent run; returns the state, whose `intent` is the StructuredIntent."""
        spec = self.agents[agent]
        facts = {f.fact: {"value": f.value, "source": f.source, "asOf": f.asOf.isoformat(),
                          "confidence": round(f.confidence, 3)} for f in (package.facts if package else [])}
        state = {"agent": agent, "case": case, "run": run, "decision": spec["decision"], "subject": subject,
                 "facts": facts, "observations": dict(facts), "messages": [], "trace": [],
                 "modelCalls": 0, "repairs": 0, "problems": [], "reply": None, "outcome": None, "reasons": [],
                 "prepared": [], "intent": None, "served": [], "answer": None}
        return self.app.invoke(state, {"configurable": {"thread_id": f"{case}/run-{run}"},
                                       "recursion_limit": spec["budget"]["steps"]})

    def answer(self, helper: str, skill: str, question: dict, case: str, run: int, ask: int, asker: str) -> dict:
        """Run (or resume) a helper's answer to one delegated question; returns the final state (Chapter 18)."""
        spec = self.agents[helper]
        state = {"agent": helper, "case": case, "run": run, "ask": ask, "asker": asker, "skill": skill,
                 "decision": None, "subject": question, "facts": {}, "observations": {}, "messages": [], "trace": [],
                 "modelCalls": 0, "repairs": 0, "problems": [], "reply": None, "outcome": None, "reasons": [],
                 "prepared": [], "intent": None, "served": [], "answer": None}
        return self.app.invoke(state, {"configurable": {"thread_id": f"{case}/run-{run}/ask-{ask}"},
                                       "recursion_limit": spec["budget"]["steps"]})

    def identity(self, agent: str) -> str:
        return SA.format(ns="hq-intelligence", name=agent)

    def _token(self, state):
        return caller_token(self.identity(state["agent"]), self.clock.now(), audience="tool-server")

    def _meta(self, state):
        run = f"run-{state['run']}" + (f"/ask-{state['ask']}" if state.get("ask") else "")
        return {"harrowquay.platform/caseId": state["case"], "harrowquay.platform/runId": run}

    # ------------------------------------------------------------------ nodes
    def n_observe(self, state):
        spec = self.agents[state["agent"]]
        listed = self.tools.list_tools(self._token(state))
        tools = [{"name": t["name"], "description": t.get("description", ""), "inputSchema": t["inputSchema"]}
                 for t in listed]
        for ref in spec.get("delegates", []):                         # questions it may ask helpers (Chapter 18)
            helper, skill = ref.split("/")
            s = next(k for k in self.agents[helper]["skills"] if k["id"] == skill)
            tools.append({"name": f"ask:{ref}", "description": f"Ask {helper}: {s['description']}",
                          "inputSchema": s["input"]})
        instructions = (self.root / "platform/agents" / spec["instructions"]).read_text(encoding="utf-8")
        if self.helper(state):
            brief = {"case": state["case"], "skill": state["skill"], "askedBy": state["asker"],
                     "question": state["subject"], "tools": tools, "now": self.clock.now().isoformat()}
        else:
            brief = {"case": state["case"], "decision": state["decision"], "subject": state["subject"],
                     "facts": state["facts"], "tools": tools, "now": self.clock.now().isoformat()}
        return {"tools": tools, "messages": [{"role": "system", "content": instructions},
                                             {"role": "user", "content": json.dumps(brief, default=str)}],
                "trace": [f"observe: {len(tools)} tools, {len(state['facts'])} facts"]}

    def n_think(self, state):
        spec = self.agents[state["agent"]]
        calls = state["modelCalls"] + 1
        if calls > spec["budget"]["modelCalls"]:
            return {"outcome": "escalate", "reply": None,
                    "reasons": [f"the agent used all {spec['budget']['modelCalls']} model calls without a proposal"],
                    "trace": ["think: model call budget spent"]}
        model = self.models[spec["model"]]
        served = []
        if hasattr(model, "complete_as"):                     # the model gateway (Chapter 17)
            from .model_gateway import ModelError
            try:
                answer = model.complete_as(self.identity(state["agent"]), spec["model"], state["messages"],
                                           self._meta(state))
            except ModelError as e:
                return {"outcome": "escalate", "reply": None, "modelCalls": calls,
                        "reasons": [f"the model gateway did not answer ({e.code}): {e}"],
                        "trace": [f"think: model call {calls} refused: {e.code}"]}
            text = answer["text"]
            served = [{k: answer[k] for k in ("alias", "deployment", "revision")}]
        else:
            text = model.complete(spec["model"], state["messages"])
        try:
            reply = json.loads(text)
            if not isinstance(reply, dict):
                raise ValueError("not an object")
        except ValueError:
            reply = {"_unparsed": text[:400]}
        kind = "reads" if "reads" in reply else ("answer" if self.helper(state) else "proposal")
        return {"modelCalls": calls, "reply": reply, "messages": [{"role": "assistant", "content": text}],
                "served": served,
                "trace": [f"think: model call {calls} -> {kind}" + (f" ({served[0]['deployment']})" if served else "")]}

    def after_think(self, state):
        if state["outcome"] == "escalate" and state["reply"] is None:
            return "give-up"
        reply = state["reply"]
        return "read" if "reads" in reply and not list(Draft202012Validator(READS).iter_errors(reply)) else "check"

    def n_read(self, state):
        by_name = {t["name"]: t for t in state["tools"]}
        observations, messages, trace = dict(state["observations"]), [], []
        for r in state["reply"]["reads"]:
            tool = by_name.get(r["tool"])
            if tool is not None and r["tool"].startswith("ask:"):
                result = self._screen(state, self._ask(state, r["tool"][4:], r["arguments"]), f"agent:{r['tool'][4:]}")
                if "error" not in result:
                    observations[r["tool"][4:]] = {"value": result, "source": f"agent:{r['tool'][4:].split('/')[0]}",
                                                   "asOf": self.clock.now().isoformat(),
                                                   "confidence": result["confidence"]}
            elif tool is None or "." in r["tool"]:
                result = {"error": f"{r['tool']} is not one of your read tools"}
            else:
                answer = self.tools.call_tool(self._token(state), r["tool"], r["arguments"], self._meta(state))
                if answer["isError"]:
                    result = {"error": answer["content"][0]["text"]}
                else:
                    result = self._screen(state, answer["structuredContent"]["result"], f"tool:{r['tool']}")
                    observations[r["tool"]] = {"value": result, "source": f"tool:{r['tool']}",
                                               "asOf": self.clock.now().isoformat(), "confidence": 1.0}
            messages.append({"role": "tool", "content": json.dumps({"tool": r["tool"], "result": result}, default=str)})
            trace.append(f"read: {r['tool']}" + (" (error)" if "error" in result else ""))
        return {"observations": observations, "messages": messages, "trace": trace}

    def _screen(self, state, value, source: str):
        """Context guardrails: mask personal data, withhold instruction-like text, before the model sees it."""
        return self.guard.screen_value(value, state["case"], "context", source) if self.guard else value

    def _ask(self, state, ref: str, arguments: dict) -> dict:
        """Ask a helper through the A2A hub. A failed or refused question is a result the model reads."""
        if self.hub is None:
            return {"error": "no A2A hub is configured"}
        helper, skill = ref.split("/")
        task = self.hub.ask(self.identity(state["agent"]), helper, skill, arguments, self._meta(state))
        if task["status"]["state"] != "TASK_STATE_COMPLETED":
            return {"error": f"{helper} did not answer ({task['status']['state']}): {task['status']['message']}"}
        return task["artifacts"][0]["parts"][0]["data"]

    def problems(self, state) -> list[str]:
        """The platform's checks on a proposal. Each problem is a sentence the model can act on."""
        reply = state["reply"]
        if "_unparsed" in reply:
            return ["Your reply was not a single JSON object. Answer with exactly one JSON object."]
        if self.helper(state):
            return self.answer_problems(state, reply)
        problems = [f"{'/'.join(map(str, e.absolute_path)) or 'proposal'}: {e.message}"
                    for e in Draft202012Validator(PROPOSAL).iter_errors(reply)]
        if problems:
            return sorted(problems)
        contract = self.contracts[state["decision"]]
        limits = {t["capability"]: t.get("limits", {}) for t in contract["spec"]["tools"]}
        prepare_tools = {t["name"][:-len(".prepare")]: t for t in state["tools"] if t["name"].endswith(".prepare")}
        if reply["outcome"] == "act" and not reply["actions"]:
            problems.append("An 'act' proposal needs at least one action.")
        if reply["outcome"] != "act" and reply["actions"]:
            problems.append(f"A '{reply['outcome']}' proposal must not carry actions.")
        for i, a in enumerate(reply["actions"]):
            tool = prepare_tools.get(a["capability"])
            if tool is None:
                problems.append(f"actions/{i}: {a['capability']} is not a capability you can prepare; "
                                f"yours are {', '.join(sorted(prepare_tools)) or 'none'}.")
                continue
            for e in Draft202012Validator(tool["inputSchema"]).iter_errors(a["parameters"]):
                problems.append(f"actions/{i} ({a['capability']}): {e.message}.")
            for param, limit in limits.get(a["capability"], {}).items():
                value = a["parameters"].get(param)
                if isinstance(value, (int, float)) and value > limit:
                    problems.append(f"actions/{i} ({a['capability']}): {param} {value} is over the contract's "
                                    f"limit of {limit}.")
        observed = state["observations"]
        missing = [c for c in reply["cites"] if c not in observed]
        if missing:
            problems.append(f"You cited {', '.join(missing)}, which you were not given and did not read.")
        if reply["outcome"] == "act" and not reply["cites"]:
            problems.append("Cite the facts or tool results your proposal rests on.")
        for p in reply.get("premises", []):
            if p not in state["facts"]:
                problems.append(f"Premise {p} is not a fact in the context package; only those can be rechecked.")
        grounded = numbers_in([a["parameters"] for a in reply["actions"]]) | numbers_in(state["subject"]) | \
            numbers_in([observed[c]["value"] for c in reply["cites"] if c in observed])
        loose = sorted(numbers(reply["summary"]) - grounded, key=lambda n: float(n))
        if loose:
            problems.append(f"Your summary states {', '.join(loose)}, which is not in your actions or in anything "
                            "you cited. Use only numbers you were given.")
        cited = [observed[c]["confidence"] for c in reply["cites"] if c in observed]
        if cited and reply["confidence"] > min(cited) + 1e-9:
            problems.append(f"Your confidence {reply['confidence']} is higher than your least certain evidence "
                            f"({min(cited)}). An intent is no surer than what it rests on.")
        return problems

    def answer_problems(self, state, reply) -> list[str]:
        """A helper's answer gets the same discipline as a proposal: cited, grounded, no surer than its evidence."""
        problems = [f"{'/'.join(map(str, e.absolute_path)) or 'answer'}: {e.message}"
                    for e in Draft202012Validator(ANSWER).iter_errors(reply)]
        if problems:
            return sorted(problems)
        observed = state["observations"]
        missing = [c for c in reply["cites"] if c not in observed]
        if missing:
            problems.append(f"You cited {', '.join(missing)}, which you did not read.")
        cited = [observed[c]["value"] for c in reply["cites"] if c in observed]
        loose = sorted(numbers(reply["summary"]) - numbers_in(cited) - numbers_in(state["subject"]), key=float)
        if loose:
            problems.append(f"Your summary states {', '.join(loose)}, which is not in anything you cited.")
        if cited and reply["recommend"] not in json.dumps(cited):
            problems.append(f"You recommend {reply['recommend']}, which is not among the options you read.")
        return problems

    def n_check(self, state):
        problems = self.problems(state)
        spec = self.agents[state["agent"]]
        if not problems:
            return {"problems": [], "outcome": "answer" if self.helper(state) else state["reply"]["outcome"],
                    "trace": ["check: passed"]}
        if state["repairs"] < spec["budget"]["repairs"]:
            return {"problems": problems, "repairs": state["repairs"] + 1,
                    "messages": [{"role": "user", "content": json.dumps({"problems": problems})}],
                    "trace": [f"check: {len(problems)} problem(s), repair {state['repairs'] + 1}"]}
        return {"problems": problems, "outcome": "escalate",
                "reasons": ["the agent could not produce a proposal the platform accepts: " + "; ".join(problems)],
                "trace": [f"check: {len(problems)} problem(s), no repairs left"]}

    def after_check(self, state):
        if not state["problems"]:
            return "prepare" if state["outcome"] == "act" else "emit"
        return "emit" if state["outcome"] == "escalate" else "repair"

    def n_prepare(self, state):
        prepared, trace = [], []
        for a in state["reply"]["actions"]:
            answer = self.tools.call_tool(self._token(state), f"{a['capability']}.prepare", a["parameters"],
                                          self._meta(state))
            if answer["isError"]:
                trace.append(f"prepare: {a['capability']} failed")
                return {"prepared": prepared, "outcome": "escalate", "reasons": [answer["content"][0]["text"]],
                        "trace": trace}
            r = answer["structuredContent"]["result"]
            prepared.append({"capability": a["capability"], "preparation": r["preparation"],
                             "commitParameters": r["commitParameters"], "expiresAt": r["expiresAt"],
                             "parameters": a["parameters"]})
            trace.append(f"prepare: {a['capability']} -> {r['preparation']}")
        return {"prepared": prepared, "trace": trace}

    def n_emit(self, state):
        if self.helper(state):
            if state["outcome"] != "answer":
                return {"answer": {"failed": "; ".join(state["reasons"]) or "no answer"}, "trace": ["emit: failed"]}
            reply = state["reply"]
            answer = {"skill": state["skill"], "askedBy": state["asker"], "summary": reply["summary"],
                      "recommend": reply["recommend"],
                      "evidence": [dict(fact=c, **state["observations"][c]) for c in reply["cites"]],
                      "confidence": min([reply["confidence"]] + [state["observations"][c]["confidence"]
                                                                   for c in reply["cites"]]),
                      "answeredBy": self.identity(state["agent"]),
                      "models": [dict(t) for t in sorted({tuple(sorted(m.items())) for m in state["served"]})]}
            return {"answer": answer, "trace": ["emit: answer"]}
        contract = self.contracts[state["decision"]]
        reply = state["reply"] if state["reply"] and "_unparsed" not in state["reply"] else {}
        outcome = state["outcome"]
        summary = reply.get("summary", "") if outcome != "escalate" or not state["reasons"] else \
            "; ".join(state["reasons"])
        cites = reply.get("cites", []) if not state["problems"] else []
        doc = {"apiVersion": "harrowquay.platform/v1", "kind": "StructuredIntent",
               "metadata": {"caseId": state["case"], "requirement": contract["metadata"]["requirement"],
                            "agent": self.identity(state["agent"]), "createdAt": self.clock.now().isoformat(),
                            "run": state["run"],
                            **({"models": [dict(t) for t in sorted({tuple(sorted(m.items())) for m in state["served"]})]}
                               if state.get("served") else {})},
               "spec": {"outcome": outcome, "summary": summary.ljust(20),
                        "proposedActions": [{"capability": p["capability"], "class": "prepare",
                                             "parameters": p["parameters"],
                                             "preparation": {"id": p["preparation"],
                                                             "commitParameters": p["commitParameters"],
                                                             "expiresAt": p["expiresAt"]}}
                                            for p in state["prepared"]] if outcome == "act" else [],
                        "evidence": [dict(fact=c, **state["observations"][c]) for c in cites],
                        "premises": [{"fact": p, "subject": {"sku": state["subject"]["sku"]},
                                      "value": state["facts"][p]["value"]}
                                     for p in (reply.get("premises", []) if outcome == "act" else [])],
                        "assumptions": reply.get("assumptions", []) if outcome == "act" else [],
                        "alternativesConsidered": reply.get("alternatives", []) if outcome == "act" else [],
                        "confidence": reply.get("confidence", 0.0) if outcome == "act" else 0.0}}
        if self.guard:                                        # intent guardrails (Chapter 20)
            src = f"agent:{state['agent']}"
            for key in ("summary", "assumptions", "alternativesConsidered"):
                doc["spec"][key] = self.guard.screen_value(doc["spec"][key], state["case"], "intent", src)
        errors = validate_document(doc)
        if errors:
            raise ValueError("the runtime built an intent its own schema refuses: " + "; ".join(errors))
        return {"intent": doc, "trace": [f"emit: {outcome}"]}


def workflow_intent(doc: dict, run: int) -> dict:
    """The decision workflow's view of an intent: what Chapters 13 to 15 act on."""
    spec = doc["spec"]
    return {"id": f"{doc['metadata']['caseId']}/intent/{run}", "action": spec["outcome"],
            "rationale": spec["summary"].strip(), "premises": spec["premises"],
            "preparations": [{"capability": a["capability"], "preparation": a["preparation"]["id"],
                              "commitParameters": a["preparation"]["commitParameters"],
                              "expiresAt": a["preparation"]["expiresAt"]} for a in spec["proposedActions"]],
            "alternatives": spec["alternativesConsidered"], "assumptions": spec["assumptions"],
            "confidence": spec["confidence"]}


# ====================================================================== checks and CLI
def check(root: Path = ROOT) -> list[str]:
    errors = []
    agents = load_agents(root / "platform/agents/agents.yaml")
    contracts = load_contracts(root)
    callers = {c["id"].rsplit("/", 1)[-1]: c for c in
               yaml.safe_load((root / "platform/gateway/callers.yaml").read_text())["callers"]}
    deciders = {n: a for n, a in agents.items() if a.get("kind", "agent") == "agent"}
    helpers = {n: a for n, a in agents.items() if a.get("kind") == "helper"}
    covered = {a["decision"] for a in deciders.values()}
    for cid in contracts:
        if cid not in covered:
            errors.append(f"{cid}: no agent in platform/agents/agents.yaml")
    for name, a in agents.items():
        if name in deciders and a["decision"] not in contracts:
            errors.append(f"{name}: decision {a['decision']} has no contract")
        if not (root / "platform/agents/cards" / f"{name}.json").exists():
            errors.append(f"{name}: no agent card in platform/agents/cards (make cards)")
        path = root / "platform/agents" / a["instructions"]
        text = path.read_text(encoding="utf-8") if path.exists() else None
        if text is None:
            errors.append(f"{name}: instructions {a['instructions']} do not exist")
        elif "JSON" not in text or (name in deciders and a["decision"] not in text):
            errors.append(f"{name}: instructions must name the decision and ask for JSON")
        b = a["budget"]
        if not (0 < b["modelCalls"] <= 10 and 0 <= b["repairs"] < b["modelCalls"] and b["steps"] >= 2 * b["modelCalls"]):
            errors.append(f"{name}: budget must allow repairs within model calls, and two steps per model call")
    for name, h in helpers.items():                                           # Chapter 18
        registered = callers.get(name)
        if registered is None or registered["kind"] != "helper":
            errors.append(f"{name}: a helper must be registered as kind helper in platform/gateway/callers.yaml")
            continue
        if h.get("delegates"):
            errors.append(f"{name}: a helper may not ask other agents (maxDepth 1)")
        for skill in h["skills"]:
            for r in skill["reads"]:
                if r not in registered.get("capabilities", []):
                    errors.append(f"{name}/{skill['id']}: reads {r}, which its registration does not list")
            for asker in skill["askedBy"]:
                if f"{name}/{skill['id']}" not in agents.get(asker, {}).get("delegates", []):
                    errors.append(f"{name}/{skill['id']}: {asker} may ask it but does not list it in its delegates")
                elif agents[asker].get("decision") not in registered["decisions"]:
                    errors.append(f"{name}/{skill['id']}: it is not registered for {asker}'s decision, so it "
                                  "could not read in that agent's cases")
    for name, a in deciders.items():
        for ref in a.get("delegates", []):
            helper, _, skill = ref.partition("/")
            if helper not in helpers or not any(k["id"] == skill for k in helpers[helper]["skills"]):
                errors.append(f"{name}: delegates to {ref}, which no helper offers")
            elif name not in next(k for k in helpers[helper]["skills"] if k["id"] == skill)["askedBy"]:
                errors.append(f"{name}: delegates to {ref}, which does not accept questions from it")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.agent_runtime")
    parser.add_argument("command", choices=["check", "graph", "trace"])
    parser.add_argument("path", nargs="?", type=Path)
    parser.add_argument("thread", nargs="?")
    args = parser.parse_args(argv)
    if args.command == "check":
        errors = check()
        for e in errors:
            print(f"FAIL  {e}")
        if not errors:
            print(f"ok    {len(load_agents())} agents; each decision has one, each helper's askers and reads agree, "
                  "with instructions, a card and a budget")
        return 1 if errors else 0
    if args.command == "graph":
        for source, label, target in AgentRuntime.graph(AgentRuntime.__new__(AgentRuntime)).describe():
            print(f"{source:<10} {('[' + label + ']') if label else '':<12} -> {target}")
        return 0
    seen = 0
    for r in JsonlCheckpointer(args.path).history(args.thread):
        trace = r["state"]["trace"]
        print(f"{r['step']:>3}  {r['node']:<8} -> {r['next']:<9} {'; '.join(trace[seen:])}")
        seen = len(trace)
    return 0


if __name__ == "__main__":
    sys.exit(main())
