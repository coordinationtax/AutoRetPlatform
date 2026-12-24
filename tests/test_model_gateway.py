"""Chapter 17: the model gateway."""

import json
import shutil
from datetime import datetime, timedelta

import pytest
import yaml

from harrowquay_estate.domain import Clock
from harrowquay_tools import model_gateway, workflows
from harrowquay_tools.gateway import ROOT
from harrowquay_tools.model_gateway import DownBackend, ModelError, ModelGateway

CASE = "PROMO-20260601-HOME-114"
T0 = datetime.fromisoformat("2026-06-02T14:00:00-05:00")
MSG = [{"role": "system", "content": "x" * 400},
       {"role": "user", "content": json.dumps({"decision": "DC-PROMO-REBAL",
                                               "subject": {"sku": "HOME-114", "location": "DC-CENTRAL"}, "facts": {}})}]


def gateway(tmp_path=None, **routes):
    clock = Clock()
    clock.set(T0)
    gw = ModelGateway(clock, tmp_path / "usage.jsonl" if tmp_path else None)
    if routes:
        gw.catalog["aliases"]["planner"]["routes"] = [{"deployment": d, "weight": w} for d, w in routes.items()]
    return gw, clock


def call(gw, case="C-1", caller="promo-rebalance-agent"):
    return gw.complete_as(caller, "planner", MSG, {"harrowquay.platform/caseId": case})


# ------------------------------------------------------------------ on Monday
@pytest.fixture(scope="module")
def recovery(tmp_path_factory):
    return workflows.recovery(tmp_path_factory.mktemp("models"))


def test_every_intent_says_which_model_answered(recovery):
    for run in (1, 2):
        assert recovery.intents[f"{CASE}/run-{run}"]["metadata"]["models"] == [
            {"alias": "planner", "deployment": "planner-a", "revision": "2026-11-30"}]


def test_the_usage_journal_records_each_call_with_its_case(recovery):
    calls = [json.loads(l) for l in (recovery.dir / "models/usage.jsonl").read_text().splitlines()]
    mine = [c for c in calls if c["case"] == CASE]
    assert {c["outcome"] for c in mine} == {"served"} and all(c["inputTokens"] > 0 for c in mine)
    # per run: three calls by the agent, two by the freight agent it asked (Chapter 18), each on its own budget
    assert [c["caller"] for c in mine].count("promo-rebalance-agent") == 6
    assert [c["caller"] for c in mine].count("freight-agent") == 4


def test_when_no_model_answers_the_case_escalates_and_nothing_is_prepared(tmp_path):
    def down(p):
        for d in ("planner-a", "planner-b"):
            p.models.backends[d] = DownBackend()
    p = workflows.monday(tmp_path, setup=down)
    c = p.cases.get(CASE)
    assert c.state == "escalated"
    assert c.reason.startswith("the model gateway did not answer (unavailable): no deployment of planner answered: "
                               "planner-a (upstream timed out after 30s); planner-b (upstream timed out after 30s)")
    assert not [e for e in p.ledger.entries() if e["caseId"] == CASE]


def test_a_case_reaches_the_same_deployment_on_every_run_even_during_a_canary(tmp_path):
    def canary(p):
        p.models.catalog["aliases"]["planner"]["routes"] = [{"deployment": "planner-a", "weight": 50},
                                                            {"deployment": "planner-c", "weight": 50}]
    p = workflows.recovery(tmp_path, setup=canary)
    first, second = (p.intents[f"{CASE}/run-{n}"]["metadata"]["models"] for n in (1, 2))
    assert first == second and len(first) == 1


# ------------------------------------------------------------------ who may call, and how much
def test_an_agent_not_listed_on_the_alias_is_refused():
    gw, _ = gateway()
    with pytest.raises(ModelError, match="pricing-agent may not call planner") as e:
        call(gw, caller="pricing-agent")
    assert e.value.code == "not-allowed"


def test_an_unknown_alias_is_refused():
    gw, _ = gateway()
    with pytest.raises(ModelError) as e:
        gw.complete_as("promo-rebalance-agent", "gpt-whatever", MSG)
    assert e.value.code == "unknown-alias"


def test_one_agents_runaway_exhausts_its_own_rate_not_anothers(tmp_path):
    gw = model_gateway.afternoon(tmp_path)
    at_two = [c for c in gw.calls if c["at"].startswith("2026-06-02T14:00")]
    backfill = [c["outcome"] for c in at_two if c["caller"] == "replenishment-agent"]
    assert backfill.count("served") == 30 and backfill.count("rate-limited") == 90
    assert [c["outcome"] for c in at_two if c["caller"] == "promo-rebalance-agent"] == ["served", "served"]


def test_the_rate_resets_each_minute():
    gw, clock = gateway()
    for _ in range(30):
        call(gw)
    with pytest.raises(ModelError):
        call(gw)
    clock.set(T0 + timedelta(minutes=1))
    assert call(gw)["deployment"] == "planner-a"


def test_a_daily_token_budget_refuses_and_resets_the_next_day():
    gw, clock = gateway()
    gw.catalog["aliases"]["planner"]["callers"]["promo-rebalance-agent"]["tokensPerDay"] = 2300
    call(gw)
    with pytest.raises(ModelError, match="promo-rebalance-agent has 2,155 of its 2,300 tokens left today on planner") as e:
        call(gw)
    assert e.value.code == "budget-exhausted"
    clock.set(T0 + timedelta(days=1))
    assert call(gw)["text"]


# ------------------------------------------------------------------ failures and fallbacks
def test_three_failures_take_a_deployment_out_and_the_fallback_answers():
    gw, clock = gateway()
    down = gw.backends["planner-a"] = DownBackend()
    served = []
    for i in range(5):
        clock.set(T0 + timedelta(seconds=10 * i))
        served.append(call(gw, case=f"C-{i}")["deployment"])
    assert served == ["planner-b"] * 5 and down.calls == 3


def test_after_its_time_out_one_trial_request_decides(tmp_path):
    gw, clock = gateway()
    healthy = gw.backends["planner-a"]
    gw.backends["planner-a"] = DownBackend()
    for i in range(3):
        call(gw)
    clock.set(T0 + timedelta(seconds=119))
    assert call(gw)["deployment"] == "planner-b"                  # still out
    clock.set(T0 + timedelta(seconds=121))
    assert call(gw)["deployment"] == "planner-b"                  # the trial failed: out again
    assert gw.backends["planner-a"].calls == 4
    gw.backends["planner-a"] = healthy
    clock.set(T0 + timedelta(seconds=245))
    assert call(gw)["deployment"] == "planner-a"                  # the trial succeeded: back in


def test_when_every_deployment_fails_the_caller_gets_one_clear_refusal():
    gw, _ = gateway()
    for d in gw.backends:
        gw.backends[d] = DownBackend("CUDA out of memory")
    with pytest.raises(ModelError) as e:
        call(gw)
    assert e.value.code == "unavailable" and "planner-b (CUDA out of memory)" in str(e.value)


# ------------------------------------------------------------------ routes
def test_weights_split_cases_and_each_case_keeps_its_deployment():
    gw, _ = gateway(**{"planner-a": 90, "planner-c": 10})
    first = {f"C-{i}": gw.order("planner", f"C-{i}")[0] for i in range(400)}
    share = sum(1 for d in first.values() if d == "planner-c") / 400
    assert 0.05 < share < 0.15
    assert all(gw.order("planner", c)[0] == d for c, d in first.items())


def test_a_route_with_weight_zero_gets_nothing_but_the_fallback_follows_the_routes():
    gw, _ = gateway()
    assert {tuple(gw.order("planner", f"C-{i}")) for i in range(50)} == {("planner-a", "planner-b")}


# ------------------------------------------------------------------ the catalog
def edited(tmp_path, change):
    root = tmp_path / "repo"
    for d in ("platform", "decisions"):
        shutil.copytree(ROOT / d, root / d)
    path = root / "platform/models/catalog.yaml"
    catalog = yaml.safe_load(path.read_text())
    change(catalog)
    path.write_text(yaml.safe_dump(catalog))
    return model_gateway.check(root)


def test_the_catalog_agrees_with_the_agents():
    assert model_gateway.check() == []


def test_an_unevaluated_deployment_cannot_take_traffic(tmp_path):
    def change(c):
        c["deployments"]["planner-c"]["evaluation"]["passed"] = False
        c["aliases"]["planner"]["routes"][1]["weight"] = 10
    assert edited(tmp_path, change) == ["planner: routes traffic to planner-c, which has not passed an evaluation"]


def test_an_agent_without_a_budget_is_refused_by_the_check(tmp_path):
    def change(c):
        del c["aliases"]["planner"]["callers"]["replenishment-agent"]
    assert edited(tmp_path, change) == [
        "replenishment-agent: alias planner does not list it as a caller, so it has no budget"]


def test_a_fallback_cannot_also_be_a_route(tmp_path):
    def change(c):
        c["aliases"]["planner"]["fallbacks"] = ["planner-a"]
    assert "planner: a fallback must not also be a live route" in edited(tmp_path, change)


def test_the_rendered_configuration_is_current():
    for rel, text in model_gateway.render().items():
        assert (ROOT / rel).read_text() == text, f"{rel} is stale: run make models"


def test_litellm_gets_each_deployment_its_fallbacks_and_one_key_per_agent():
    config = yaml.safe_load((ROOT / "platform/models/litellm-config.yaml").read_text())
    names = [(m["model_name"], m["model_info"]["alias"]) for m in config["model_list"]]
    assert names == [("planner-a", "planner"), ("planner-c", "planner"), ("planner-b", "planner")]
    assert config["router_settings"]["fallbacks"] == [{"planner-a": ["planner-b"]}, {"planner-c": ["planner-b"]}]
    keys = json.loads((ROOT / "platform/models/litellm-keys.json").read_text())
    assert [(k["key_alias"], k["rpm_limit"]) for k in keys] == [("promo-rebalance-agent", 30),
                                                                ("replenishment-agent", 30), ("promise-truth-agent", 30),
                                                                ("freight-agent", 30)]


def test_kserve_gets_one_llm_inference_service_per_deployment():
    docs = list(yaml.safe_load_all((ROOT / "platform/models/kserve.yaml").read_text()))
    assert [(d["kind"], d["metadata"]["name"], d["spec"]["template"]["spec"]["containers"][0]["resources"]["limits"]
             ["nvidia.com/gpu"]) for d in docs] == [("LLMInferenceService", "planner-a", "2"),
                                                    ("LLMInferenceService", "planner-b", "1"),
                                                    ("LLMInferenceService", "planner-c", "2")]
