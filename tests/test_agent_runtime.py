"""Chapter 16: agents as graphs that end in structured intent."""

import json

import pytest

from harrowquay_tools import agent_runtime, graph, workflows
from harrowquay_tools.agent_runtime import LabModel, ScriptedModel, numbers
from harrowquay_tools.contracts import validate_document

CASE = "PROMO-20260601-HOME-114"


@pytest.fixture(scope="module")
def morning(tmp_path_factory):
    return workflows.monday(decisions=workflows.BEFORE_CHAPTER_23, directory=tmp_path_factory.mktemp("agents"))


def scripted(tmp_path, replies, **kw):
    """Monday with the planner answering from a script first, then as the lab model."""
    model = ScriptedModel(replies)

    def setup(p):
        p.agents.models["planner"] = model
        for name, fn in kw.get("hooks", {}).items():
            p.agents.hooks[name] = fn
    p = workflows.monday(decisions=workflows.BEFORE_CHAPTER_23, directory=tmp_path, setup=setup, approvers=kw.get("approvers"))
    return p, model


def good(**change):
    reply = {"outcome": "act", "summary": "move 500 units from DC-EAST to DC-CENTRAL by premium freight",
             "actions": [{"capability": "transfer-inventory",
                          "parameters": {"sku": "HOME-114", "units": 500, "from": "DC-EAST", "to": "DC-CENTRAL",
                                         "service": "premium"}}],
             "cites": ["get-on-hand-by-dc"], "premises": [], "confidence": 0.9}
    reply.update(change)
    return json.dumps(reply)


READ = json.dumps({"reads": [{"tool": "get-on-hand-by-dc", "arguments": {"sku": "HOME-114"}}]})


def trace(p, run=1):
    return [line for r in p.agents.checkpointer.history(f"{CASE}/run-{run}") for line in [r["node"]]]


def problems(p, run=1):
    return [r["state"]["problems"] for r in p.agents.checkpointer.history(f"{CASE}/run-{run}") if r["node"] == "check"]


# ------------------------------------------------------------------ the graph and its intent
ASKS = ["observe", "think", "read", "think", "read", "think"]      # reads stock, asks the freight agent (Chapter 18)


def test_the_agent_reads_then_proposes_then_prepares(morning):
    assert trace(morning) == ASKS + ["check", "prepare", "emit"]


def test_the_intent_is_a_valid_structured_intent_with_quoted_evidence(morning):
    doc = morning.intents[f"{CASE}/run-1"]
    assert validate_document(doc) == []
    assert doc["metadata"]["agent"] == "spiffe://harrowquay.platform/ns/hq-intelligence/sa/promo-rebalance-agent"
    assert doc["spec"]["outcome"] == "act"
    evidence = {e["fact"]: e for e in doc["spec"]["evidence"]}
    given = morning.agents.checkpointer.history(f"{CASE}/run-1")[0]["state"]["facts"]    # the package the agent got
    assert evidence["get-on-hand-by-dc"]["source"] == "tool:get-on-hand-by-dc"
    assert set(evidence) - {"get-on-hand-by-dc", "freight-agent/freight-options"} <= set(given)
    for name in set(evidence) & set(given):
        assert {k: evidence[name][k] for k in ("value", "source", "asOf", "confidence")} == given[name]


def test_each_proposed_action_carries_its_preparation(morning):
    actions = morning.intents[f"{CASE}/run-1"]["spec"]["proposedActions"]
    prepared = {e["result"]["preparation"] for e in morning.ledger.entries() if e["outcome"] == "prepared"}
    assert [a["capability"] for a in actions] == ["transfer-inventory"]
    assert {a["preparation"]["id"] for a in actions} <= prepared
    assert all(a["class"] == "prepare" for a in actions)


def test_the_evidence_pack_shows_what_the_agent_weighed(morning):
    pack = morning.tasks.tasks["TASK-0001"].pack
    assert [a["summary"] for a in pack["alternatives"]] == ["Wait for open purchase orders to arrive",
                                                            "Move stock by contract freight"]
    assert pack["confidence"] == morning.intents[f"{CASE}/run-1"]["spec"]["confidence"] == 0.6


def test_the_intent_is_no_surer_than_its_least_certain_evidence(morning):
    spec = morning.intents[f"{CASE}/run-1"]["spec"]
    assert spec["confidence"] <= min(e["confidence"] for e in spec["evidence"])


# ------------------------------------------------------------------ the checks, and repair
def test_a_number_from_nowhere_is_sent_back_and_repaired(tmp_path):
    p, model = scripted(tmp_path, [READ, good(summary="DC-EAST has 1,400 spare units; move 500 units to DC-CENTRAL")])
    # the repair goes to the lab model, which asks the freight agent before proposing again
    assert problems(p)[0] == ["Your summary states 1400, which is not in your actions or in anything you cited. "
                              "Use only numbers you were given."]
    assert trace(p) == ["observe", "think", "read", "think", "check", "think", "read", "think", "check", "prepare",
                        "emit"]
    assert p.cases.get(CASE).state == "closed"


def test_a_capability_the_agent_does_not_have_is_refused_by_name(tmp_path):
    p, _ = scripted(tmp_path, [READ, good(actions=[{"capability": "cancel-promotion", "parameters": {"sku": "HOME-114"}}])])
    assert problems(p)[0][0] == ("actions/0: cancel-promotion is not a capability you can prepare; "
                                 "yours are publish-delivery-promise, transfer-inventory.")


def test_a_stated_cost_and_an_amount_over_the_limit_are_refused(tmp_path):
    over = {"sku": "HOME-114", "units": 1500, "from": "DC-EAST", "to": "DC-CENTRAL", "service": "premium",
            "freightCostUSD": 1}
    p, _ = scripted(tmp_path, [READ, good(summary="move 1,500 units from DC-EAST to DC-CENTRAL",
                                          actions=[{"capability": "transfer-inventory", "parameters": over}])])
    found = problems(p)[0]
    assert any("freightCostUSD" in x for x in found)
    assert "actions/0 (transfer-inventory): units 1500 is over the contract's limit of 1000." in found


def test_citing_what_was_not_read_and_overconfidence_are_refused(tmp_path):
    p, _ = scripted(tmp_path, [good(cites=["get-on-hand-by-dc", "supplier-commitment-open-po"], confidence=0.99)])
    found = problems(p)[0]
    assert "You cited get-on-hand-by-dc, which you were not given and did not read." in found
    assert found[-1].startswith("Your confidence 0.99 is higher than your least certain evidence (0.6).")


def test_prose_instead_of_json_is_refused(tmp_path):
    p, _ = scripted(tmp_path, ["I recommend moving 500 units from DC-EAST."])
    assert problems(p)[0] == ["Your reply was not a single JSON object. Answer with exactly one JSON object."]


def test_when_repairs_run_out_the_case_escalates_and_nothing_is_prepared(tmp_path):
    bad = "not json"
    p, _ = scripted(tmp_path, [bad, bad, bad])
    c = p.cases.get(CASE)
    assert c.state == "escalated"
    assert c.reason.startswith("the agent could not produce a proposal the platform accepts: Your reply was not")
    assert not [e for e in p.ledger.entries() if e["caseId"] == CASE and e["outcome"] == "prepared"]
    assert p.intents[f"{CASE}/run-1"]["spec"]["outcome"] == "escalate"


def test_an_agent_that_only_reads_runs_out_of_model_calls(tmp_path):
    p, model = scripted(tmp_path, [READ] * 6)
    assert model.calls == 6
    assert p.cases.get(CASE).reason == "the agent used all 6 model calls without a proposal"


def test_a_no_action_proposal_closes_the_case_without_preparing(tmp_path):
    p, _ = scripted(tmp_path, [json.dumps({"outcome": "no-action", "summary": "DC-CENTRAL can cover demand itself.",
                                           "actions": [], "cites": [], "confidence": 0.8})])
    c = p.cases.get(CASE)
    assert (c.state, c.outcome) == ("closed", "no-action")
    assert not [e for e in p.ledger.entries() if e["caseId"] == CASE]


# ------------------------------------------------------------------ checkpoints
def test_a_crash_during_prepare_repeats_the_node_but_not_the_preparation(tmp_path):
    crashed = []

    def crash_once(state):
        if not crashed:
            crashed.append(True)
            raise RuntimeError("agent pod evicted")
    p, model = scripted(tmp_path, [], hooks={"prepare": crash_once})
    assert crashed and p.cases.get(CASE).state == "closed"
    assert model.calls == 5                  # three for the agent, two for the freight agent; none asked again
    assert trace(p) == ASKS + ["check", "prepare", "emit"]
    prepared = [e for e in p.ledger.entries() if e["caseId"] == CASE and e["outcome"] == "prepared"]
    assert len(prepared) == 1                                # prepare ran twice; the tool server returned the same preparation


def test_a_crash_after_the_checkpoint_does_not_repeat_the_node(tmp_path):
    crashed = []

    def crash_once(state):
        if not crashed:
            crashed.append(True)
            raise RuntimeError("agent pod evicted")
    p, model = scripted(tmp_path, [], hooks={"emit": crash_once})
    assert model.calls == 5
    assert trace(p) == ASKS + ["check", "prepare", "emit"]


# ------------------------------------------------------------------ the engine, the schema, the configuration
def test_the_engine_stops_at_the_recursion_limit():
    g = graph.StateGraph()
    g.add_node("loop", lambda s: {"n": s.get("n", 0) + 1})
    g.add_edge(graph.START, "loop")
    g.add_edge("loop", "loop")
    with pytest.raises(graph.GraphRecursionError, match="recursion limit of 5"):
        g.compile().invoke({}, {"configurable": {"thread_id": "t"}, "recursion_limit": 5})


def test_a_finished_thread_returns_its_final_state_without_running():
    calls = []
    g = graph.StateGraph()
    g.add_node("once", lambda s: calls.append(1) or {"done": True})
    g.add_edge(graph.START, "once")
    g.add_edge("once", graph.END)
    app = g.compile()
    app.invoke({}, {"configurable": {"thread_id": "t"}})
    assert app.invoke({}, {"configurable": {"thread_id": "t"}})["done"] and calls == [1]


def test_a_node_without_a_way_out_does_not_compile():
    g = graph.StateGraph()
    g.add_node("stuck", lambda s: {})
    g.add_edge(graph.START, "stuck")
    with pytest.raises(ValueError, match="node stuck has no way out"):
        g.compile()


def test_an_act_intent_without_actions_is_invalid():
    doc = {"apiVersion": "harrowquay.platform/v1", "kind": "StructuredIntent",
           "metadata": {"caseId": "C-1", "requirement": "AR-PROMO-REBAL-001",
                        "agent": "spiffe://harrowquay.platform/ns/hq-intelligence/sa/a", "createdAt": "2026-06-01T08:31:00-05:00"},
           "spec": {"outcome": "act", "summary": "a summary that is long enough", "proposedActions": [],
                    "evidence": [], "confidence": 0.5}}
    assert any("proposedActions" in e for e in validate_document(doc))
    doc["spec"]["outcome"] = "escalate"
    assert validate_document(doc) == []


def test_numbers_ignore_thousands_separators():
    assert numbers("move 1,500 units; PO-07781 by day 2") == {"1500", "7781", "2"}


def test_every_decision_has_an_agent_with_instructions_and_a_budget():
    assert agent_runtime.check() == []


def test_the_lab_model_follows_its_instructions_without_a_tool_call_first():
    reply = json.loads(LabModel().complete("planner", [
        {"role": "system", "content": ""},
        {"role": "user", "content": json.dumps({"decision": "DC-PROMO-REBAL", "subject": {"sku": "HOME-114",
                                                                                          "location": "DC-CENTRAL"},
                                                "facts": {}})}]))
    assert reply == {"reads": [{"tool": "get-on-hand-by-dc", "arguments": {"sku": "HOME-114"}}]}


def test_the_same_graph_runs_on_langgraph(morning):
    pytest.importorskip("langgraph")
    from harrowquay_tools.langgraph_adapter import build
    assert sorted(build(morning.agents).nodes) == sorted(morning.agents.graph().nodes)
