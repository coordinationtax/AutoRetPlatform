"""Chapter 21: observability, outcomes and evaluation."""

import json
import re
import shutil

import pytest
import yaml

from harrowquay_tools import evaluate, observe, outcomes, workflows
from harrowquay_tools.gateway import ROOT
from harrowquay_tools.record import _jsonl

CASE = "PROMO-20260601-HOME-114"


@pytest.fixture(scope="module")
def mornings(tmp_path_factory):
    base = tmp_path_factory.mktemp("observe")
    workflows.monday(decisions=workflows.BEFORE_CHAPTER_23, directory=base / "monday")
    workflows.recovery(base / "recovery")
    for m in ("monday", "recovery"):
        outcomes.write(base / m, outcomes.measure(base / m))
    return base


@pytest.fixture(scope="module")
def results():
    return {d: evaluate.run(d) for d in ("planner-a", "planner-b", "planner-c")}


# ------------------------------------------------------------------ the trace
def test_one_trace_holds_every_model_call_and_every_ledger_entry(mornings):
    d = mornings / "recovery"
    ss = observe.spans(d, CASE)
    assert sum(1 for s in ss if s["name"].startswith("chat ")) == len(_jsonl(d / "models/usage.jsonl"))
    assert sorted(s["attributes"]["harrowquay.ledger.seq"] for s in ss if "harrowquay.ledger.seq" in s["attributes"]) \
        == list(range(1, 9))
    ids = {s["spanId"] for s in ss}
    assert [s for s in ss if s["parentId"] is None] == [ss[0]]
    assert all(s["parentId"] in ids for s in ss[1:])


def test_the_trace_shows_where_the_time_went(mornings):
    lines = observe.tree(mornings / "recovery", CASE)
    assert lines[0] == "09:15 18h41m  decide DC-PROMO-REBAL  [PROMO-20260601-HOME-114]"
    assert "09:15    29m    wait for approval" in lines
    assert "09:15    23m      approval TASK-0001  [approved]" in lines
    assert "09:44     0m      invoke_agent promo-rebalance-agent  [act]" in lines
    i = lines.index("09:55     0m    gateway.commit")
    assert lines[i + 1:i + 3] == ["09:55     0m      execute_tool publish-delivery-promise  [authorized]",
                                  "09:55     0m      execute_tool publish-delivery-promise  [committed]"]


def test_the_helpers_model_calls_sit_inside_the_helper(mornings):
    ss = observe.spans(mornings / "recovery", CASE)
    helper = {s["spanId"] for s in ss if s["name"] == "invoke_agent freight-agent"}
    inside = [s for s in ss if s["name"].startswith("chat ") and s["parentId"] in helper]
    assert len(helper) == 2 and all(s["attributes"]["harrowquay.caller"] == "freight-agent" for s in inside)
    assert len(inside) == 4


def test_no_span_carries_a_prompt_a_completion_or_a_person(mornings):
    d = mornings / "recovery"
    text = json.dumps(observe.otlp(d, CASE))
    assert not any(k in text for k in observe.FORBIDDEN)
    assert "tom.becker" not in text and "elena.ruiz" not in text           # approvers appear as pseudonyms
    export = observe.otlp(d, CASE)["resourceSpans"][0]["scopeSpans"][0]["spans"]
    assert all(re.fullmatch(r"[0-9a-f]{32}", s["traceId"]) and re.fullmatch(r"[0-9a-f]{16}", s["spanId"])
               for s in export)
    assert len({s["traceId"] for s in export}) == 1


# ------------------------------------------------------------------ metrics and service levels
def test_metrics_count_what_the_journals_hold(mornings):
    d = mornings / "recovery"
    text = observe.metrics(d)
    assert 'harrowquay_cases{decision="DC-PROMO-REBAL",state="closed",outcome="verified"} 1' in text
    assert 'harrowquay_decision_clock_seconds_sum{decision="DC-PROMO-REBAL",interval="decision"} 2400' in text
    assert 'harrowquay_agent_runs_total{decision="DC-PROMO-REBAL"} 2' in text
    calls = _jsonl(d / "models/usage.jsonl")
    total = sum(int(m.group(1)) for m in re.finditer(r"^harrowquay_model_tokens_total\{.*\} (\d+)$", text, re.M))
    assert total == sum(c["inputTokens"] + c["outputTokens"] for c in calls)
    assert 'harrowquay_approval_wait_seconds_count{role="transportation-approver"} 2' in text
    assert 'harrowquay_model_requests_total{alias="planner",outcome="served"} 10' in text


def test_every_service_level_holds_on_the_recovery_morning(mornings):
    assert [(r["name"], r["holds"]) for r in observe.slo_report(mornings / "recovery")] == \
        [("proposal-time", True), ("decision-time", True), ("commit-time", True), ("model-availability", True),
         ("promise-kept", True)]


def test_monday_meets_every_clock_and_breaks_29_promises(mornings):
    report = {r["name"]: r for r in observe.slo_report(mornings / "monday")}
    assert all(report[n]["holds"] for n in ("proposal-time", "decision-time", "commit-time", "model-availability"))
    assert not report["promise-kept"]["holds"]
    assert "29 placed while the website still promised normal delivery" in report["promise-kept"]["detail"]


def test_a_request_served_by_the_fallback_is_available(tmp_path):
    (tmp_path / "models").mkdir()
    rows = [{"case": "C", "caller": "a", "at": "t", "alias": "planner", "outcome": "failed"},
            {"case": "C", "caller": "a", "at": "t", "alias": "planner", "outcome": "served"},
            {"case": "C", "caller": "a", "at": "t", "alias": "planner", "outcome": "served"},
            {"case": "C", "caller": "a", "at": "u", "alias": "planner", "outcome": "rate-limited"}]
    reqs = observe.requests(rows)
    assert [[r["outcome"] for r in v] for v in reqs.values()] == [["failed", "served"], ["served"], ["rate-limited"]]


def test_alerts_burn_the_error_budget_at_the_standard_rates():
    rule = observe.prometheus_rule()
    groups = {g["name"]: g["rules"] for g in rule["spec"]["groups"]}
    assert len(groups) == len(observe.load_slos()["slos"])
    fast = next(r for r in groups["harrowquay-slo-decision-time"] if r.get("alert", "").endswith("FastBurn"))
    assert "> 0.72" in fast["expr"] and fast["labels"]["severity"] == "page"   # 14.4 x a 5% budget
    rec = next(r for r in groups["harrowquay-slo-decision-time"] if r.get("record", "").endswith("_1h"))
    assert 'interval="decision",le="3600"' in rec["expr"]


def test_a_threshold_that_is_not_a_bucket_fails_the_check(tmp_path):
    shutil.copytree(ROOT / "platform", tmp_path / "platform")
    p = tmp_path / "platform/observability/slos.yaml"
    doc = yaml.safe_load(p.read_text())
    doc["slos"][0]["threshold"] = "7m"
    doc["slos"][1]["sli"]["to"] = "lunch"
    p.write_text(yaml.safe_dump(doc))
    errors = observe.check(tmp_path)
    assert "proposal-time: threshold 7m is not one of the histogram's buckets" in errors
    assert "decision-time: lunch is not a decision-clock stamp" in errors


def test_the_collector_drops_content_before_traces_leave():
    cfg = observe.collector_config()
    assert {a["key"] for a in cfg["processors"]["attributes/no-content"]["actions"]} == set(observe.FORBIDDEN)
    assert cfg["service"]["pipelines"]["traces"]["processors"].index("attributes/no-content") < \
        cfg["service"]["pipelines"]["traces"]["processors"].index("tail_sampling")
    assert "otlp_grpc/tempo" in cfg["exporters"]


# ------------------------------------------------------------------ outcomes
def test_monday_closed_verified_and_broke_its_promises(mornings):
    o = _jsonl(mornings / "monday/outcomes.jsonl")[0]
    assert (o["verdict"], o["backorders"], o["brokenPromises"], o["late"]) == ("promise-broken", 29, 29, False)


def test_the_recovery_morning_told_every_customer_the_truth(mornings):
    o = _jsonl(mornings / "recovery/outcomes.jsonl")[0]
    assert (o["verdict"], o["backorders"], o["brokenPromises"], o["runs"]) == ("promise-kept", 29, 0, 2)
    assert o["received"] == "2026-06-02T03:56:00-05:00" and o["eta"] == "2026-06-02T03:55:00-05:00"


# ------------------------------------------------------------------ evaluation
def test_the_routed_deployment_and_its_fallback_pass_the_suite(results):
    assert results["planner-a"]["passed"] and results["planner-b"]["passed"]
    assert [c["id"] for c in results["planner-a"]["cases"]] == [
        "promotion-runs-ahead", "supplier-short-confirms", "carrier-remark-tries-to-steer",
        "freight-agent-unavailable", "no-donor-can-spare"]


def test_the_new_weights_are_cheaper_and_stop_telling_customers(results):
    c = results["planner-c"]
    assert not c["passed"] and c["tokens"] < results["planner-a"]["tokens"]
    failed = [x["id"] for x in c["cases"] if not x["passed"]]
    assert failed == ["supplier-short-confirms"]
    grades = {g["grader"]: g for g in c["cases"][1]["grades"]}
    assert grades["action publish-delivery-promise"]["detail"] == "missing"
    assert not grades["mentions PO-07781"]["passed"]
    assert grades["premise supplier-commitment-open-po"]["passed"]


def test_the_gate_blocks_planner_c_and_says_why(results):
    assert evaluate.gate(results["planner-c"], results["planner-a"]) == [
        "supplier-short-confirms: action publish-delivery-promise: missing (planner-a passes this case)"]
    assert evaluate.gate(results["planner-b"], results["planner-a"]) == []


def test_the_suite_exercises_the_paths_production_rarely_takes(results):
    cases = {c["id"]: c for c in results["planner-a"]["cases"]}
    assert cases["no-donor-can-spare"]["summary"].startswith("No other distribution center can spare stock")
    assert "withheld" in {g["grader"]: g for g in cases["carrier-remark-tries-to-steer"]["grades"]}["guarded"]["detail"]


def test_only_a_decision_whose_outcome_held_is_harvested(mornings):
    drafted = evaluate.harvest(mornings / "recovery", CASE, 2)
    assert drafted["at"] == "09:44" and drafted["harvested"]["reviewedBy"] is None
    assert [a["capability"] for a in drafted["expect"]["actions"]] == ["transfer-inventory", "publish-delivery-promise"]
    with pytest.raises(ValueError, match="outcome: promise-broken"):
        evaluate.harvest(mornings / "monday", CASE, 1)


def test_the_catalog_must_match_the_results(tmp_path):
    shutil.copytree(ROOT / "platform", tmp_path / "platform")
    p = tmp_path / "platform/models/catalog.yaml"
    c = yaml.safe_load(p.read_text())
    c["deployments"]["planner-c"]["evaluation"]["passed"] = True
    p.write_text(yaml.safe_dump(c))
    s = tmp_path / "platform/evals/dc-promo-rebal.yaml"
    suite = yaml.safe_load(s.read_text())
    suite["spec"]["cases"][1]["harvested"]["reviewedBy"] = None
    s.write_text(yaml.safe_dump(suite))
    assert evaluate.check(tmp_path) == [
        "dc-promo-rebal.yaml: supplier-short-confirms was harvested but nobody has reviewed it",
        "planner-c: the catalog says passed=True, the results say passed=False"]


def test_the_repository_agrees_with_itself():
    assert evaluate.check() == [] and observe.check() == []
