"""Chapter 18: agents asking agents, without lending authority."""

import json
import shutil

import pytest
import yaml

from harrowquay_tools import a2a, agent_runtime, gateway, workflows
from harrowquay_tools.agent_runtime import ScriptedModel
from harrowquay_tools.gateway import ROOT, action, caller_token

CASE = "PROMO-20260601-HOME-114"
PROMO = "spiffe://harrowquay.platform/ns/hq-intelligence/sa/promo-rebalance-agent"
FREIGHT = "spiffe://harrowquay.platform/ns/hq-intelligence/sa/freight-agent"
REPLEN = "spiffe://harrowquay.platform/ns/hq-intelligence/sa/replenishment-agent"
Q = {"origin": "DC-EAST", "destination": "DC-CENTRAL", "units": 500}
META = {"harrowquay.platform/caseId": CASE, "harrowquay.platform/runId": "run-9"}


@pytest.fixture(scope="module")
def morning(tmp_path_factory):
    return workflows.recovery(tmp_path_factory.mktemp("a2a"))


def asks(p):
    return [json.loads(l) for l in (p.dir / "a2a/delegations.jsonl").read_text().splitlines()]


# ------------------------------------------------------------------ on Monday
def test_each_run_asks_the_freight_agent_once_and_it_recommends_premium(morning):
    assert [(r["run"], r["state"], r["recommend"]) for r in asks(morning)] == [
        ("run-1", "TASK_STATE_COMPLETED", "premium"), ("run-2", "TASK_STATE_COMPLETED", "premium")]


def test_the_answer_is_evidence_quoted_twice_over(morning):
    spec = morning.intents[f"{CASE}/run-1"]["spec"]
    answer = next(e for e in spec["evidence"] if e["fact"] == "freight-agent/freight-options")
    assert answer["source"] == "agent:freight-agent"
    assert answer["value"]["answeredBy"] == FREIGHT and answer["value"]["askedBy"] == PROMO
    inner = answer["value"]["evidence"][0]
    assert (inner["fact"], inner["source"]) == ("get-freight-options", "tool:get-freight-options")
    assert [o["service"] for o in inner["value"]["options"]] == ["premium", "contract"]


def test_the_alternative_the_agent_weighed_now_has_numbers_behind_it(morning):
    alternatives = morning.intents[f"{CASE}/run-1"]["spec"]["alternativesConsidered"]
    assert alternatives[1] == {"summary": "Move stock by contract freight",
                               "reasonNotChosen": "arrives 2026-06-04 07:00 for $5,250"}


def test_the_helper_runs_its_own_graph_on_its_own_budget(morning):
    steps = [r["node"] for r in morning.agents.checkpointer.history(f"{CASE}/run-1/ask-1")]
    assert steps == ["observe", "think", "read", "think", "check", "emit"]
    usage = [json.loads(l) for l in (morning.dir / "models/usage.jsonl").read_text().splitlines()]
    assert {c["caller"] for c in usage if c["case"] == CASE} == {"promo-rebalance-agent", "freight-agent"}


def test_nothing_the_helper_did_was_a_preparation(morning):
    prepared = [e for e in morning.ledger.entries() if e["outcome"] == "prepared"]
    assert all(e["caller"] != FREIGHT for e in prepared)


# ------------------------------------------------------------------ authority stays where it was
def test_the_asking_agent_cannot_read_freight_options_itself(morning):
    names = [t["name"] for t in morning.tools.list_tools(caller_token(PROMO, morning.now(), audience="tool-server"))]
    assert "get-freight-options" not in names
    answer = morning.gateway.handle(caller_token(PROMO, morning.now()), action(
        CASE, morning.contracts["DC-PROMO-REBAL"], PROMO, "get-freight-options", "read", Q, f"{CASE}/test/1"))
    assert answer.outcome == "refused"
    assert answer.reasons == ["under DC-PROMO-REBAL, only freight-agent may call get-freight-options"]


def test_the_helper_sees_one_tool_and_cannot_prepare(morning):
    names = [t["name"] for t in morning.tools.list_tools(caller_token(FREIGHT, morning.now(), audience="tool-server"))]
    assert names == ["get-freight-options"]
    move = {"sku": "HOME-114", "units": 10, "from": "DC-EAST", "to": "DC-CENTRAL", "service": "premium"}
    answer = morning.gateway.handle(caller_token(FREIGHT, morning.now()), action(
        CASE, morning.contracts["DC-PROMO-REBAL"], FREIGHT, "transfer-inventory", "prepare", move, f"{CASE}/test/2"))
    assert answer.reasons == [f"{FREIGHT} may not call transfer-inventory"]


def test_an_agent_not_named_by_the_skill_is_turned_away(morning):
    task = morning.hub.ask(REPLEN, "freight-agent", "freight-options", Q, META)
    assert task["status"]["state"] == "TASK_STATE_REJECTED"
    assert task["status"]["message"] == "replenishment-agent may not ask freight-agent for freight-options"


# ------------------------------------------------------------------ limits
def test_a_run_may_ask_twice_and_no_more(morning):
    meta = dict(META, **{"harrowquay.platform/runId": "run-7"})
    states = [a2a.state(morning.hub.ask(PROMO, "freight-agent", "freight-options", Q, meta)) for _ in range(3)]
    assert states == ["TASK_STATE_COMPLETED", "TASK_STATE_COMPLETED", "TASK_STATE_REJECTED"]
    assert morning.hub.records[-1]["code"] == "too-many"


def test_a_helper_asking_again_would_be_a_cycle(morning):
    task = morning.hub.ask(PROMO, "freight-agent", "freight-options", Q, META, chain=("freight-agent",))
    assert task["status"]["message"].startswith("asking freight-agent would make a cycle: "
                                                "freight-agent -> promo-rebalance-agent -> freight-agent")


def test_a_question_two_hops_deep_is_refused(morning):
    task = morning.hub.ask(PROMO, "freight-agent", "freight-options", Q, META, chain=("some-other-agent",))
    assert morning.hub.records[-1]["code"] == "too-deep" and a2a.state(task) == "TASK_STATE_REJECTED"


def test_a_question_that_does_not_match_the_skill_is_refused(morning):
    morning.hub.ask(PROMO, "freight-agent", "freight-options", dict(Q, units=0, carrier="anyone"), META)
    r = morning.hub.records[-1]
    assert r["code"] == "invalid" and "Additional properties are not allowed" in r["message"]


def test_a_delegation_token_works_for_one_helper_and_one_question(morning):
    hub = morning.hub
    token = hub.delegation_token(PROMO, "some-other-helper", "freight-options", CASE, "run-8", ("promo-rebalance-agent",))
    msg = {"messageId": "m", "contextId": CASE, "parts": [{"data": Q}], "metadata": {"harrowquay.platform/skill": "freight-options"}}
    assert hub.deliver(token, "freight-agent", msg, "promo-rebalance-agent", CASE, "run-8", 1)["status"]["message"] \
        .startswith("the delegation could not be verified")
    token = hub.delegation_token(PROMO, "freight-agent", "freight-options", "ANOTHER-CASE", "run-8", ("promo-rebalance-agent",))
    assert hub.deliver(token, "freight-agent", msg, "promo-rebalance-agent", CASE, "run-8", 1)["status"]["message"] \
        == "the delegation is for a different question"


# ------------------------------------------------------------------ when the helper cannot answer
def test_when_the_helper_has_no_model_budget_the_agent_decides_without_it(tmp_path):
    def starve(p):
        p.models.catalog["aliases"]["planner"]["callers"]["freight-agent"]["requestsPerMinute"] = 0
    p = workflows.monday(tmp_path, setup=starve)
    r = asks(p)[0]
    assert r["state"] == "TASK_STATE_FAILED" and "rate-limited" in r["message"]
    spec = p.intents[f"{CASE}/run-1"]["spec"]
    assert "freight-agent/freight-options" not in [e["fact"] for e in spec["evidence"]]
    assert spec["summary"] == "move 500 units from DC-EAST to DC-CENTRAL by premium freight"
    assert p.cases.get(CASE).state == "closed"


def test_a_helpers_answer_gets_the_same_checks_as_a_proposal(tmp_path):
    read = json.dumps({"reads": [{"tool": "get-on-hand-by-dc", "arguments": {"sku": "HOME-114"}}]})
    ask = json.dumps({"reads": [{"tool": "ask:freight-agent/freight-options", "arguments": Q}]})
    helper_read = json.dumps({"reads": [{"tool": "get-freight-options", "arguments": Q}]})
    bad = json.dumps({"summary": "air freight is quickest, for $9,000", "recommend": "air",
                      "cites": ["get-freight-options"], "confidence": 1.0})
    model = ScriptedModel([read, ask, helper_read, bad])
    p = workflows.monday(tmp_path, setup=lambda p: p.agents.models.__setitem__("planner", model))
    checks = [r["state"]["problems"] for r in p.agents.checkpointer.history(f"{CASE}/run-1/ask-1") if r["node"] == "check"]
    assert checks[0] == ["Your summary states 9000, which is not in anything you cited.",
                         "You recommend air, which is not among the options you read."]
    assert checks[1] == [] and asks(p)[0]["recommend"] == "premium"


# ------------------------------------------------------------------ the configuration
def test_delegation_configuration_is_consistent():
    assert a2a.check() == [] and agent_runtime.check() == [] and gateway.check() == []


def test_a_helper_accepts_requests_only_from_its_askers_in_the_mesh():
    doc = yaml.safe_load((ROOT / "platform/agents/mesh-delegations.yaml").read_text())
    assert doc["metadata"]["name"] == "allow-askers-of-freight-agent"
    assert doc["spec"]["rules"][0]["from"][0]["source"]["principals"] == [PROMO.removeprefix("spiffe://")]


def edited(tmp_path, path, change):
    root = tmp_path / "repo"
    for d in ("platform", "decisions", "capabilities", "schemas"):
        shutil.copytree(ROOT / d, root / d)
    f = root / path
    doc = yaml.safe_load(f.read_text())
    change(doc)
    f.write_text(yaml.safe_dump(doc))
    return root


def test_a_helper_that_asks_others_fails_the_check(tmp_path):
    root = edited(tmp_path, "platform/agents/agents.yaml",
                  lambda d: d["agents"]["freight-agent"].__setitem__("delegates", ["freight-agent/freight-options"]))
    assert "freight-agent: a helper may not ask other agents (maxDepth 1)" in agent_runtime.check(root)


def test_a_helper_registered_for_a_decision_that_does_not_allow_its_read_fails(tmp_path):
    def change(d):
        next(c for c in d["callers"] if c["id"] == FREIGHT)["decisions"].append("DC-REPLEN-RELEASE")
    root = edited(tmp_path, "platform/gateway/callers.yaml", change)
    assert f"{FREIGHT}: DC-REPLEN-RELEASE does not allow reading get-freight-options" in gateway.check(root)
