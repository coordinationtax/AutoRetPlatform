"""Chapter 23: replaying Monday on the whole platform."""

import json
import shutil

import pytest
import yaml

from harrowquay_tools import evaluate, observe, outcomes, product, replay, workflows
from harrowquay_tools.agent_runtime import LabModel
from harrowquay_tools.gateway import ROOT
from harrowquay_tools.record import _jsonl, verify

PROMO, PROMISE = "PROMO-20260601-HOME-114", "PROMISE-20260601-HOME-114"


@pytest.fixture(scope="module")
def mondays(tmp_path_factory):
    return replay.report(tmp_path_factory.mktemp("replay"))


def ledger(directory):
    from harrowquay_tools.ledger import read_records
    return [json.loads(r["body"]) for r in read_records(directory / "ledger.jsonl")]


# ------------------------------------------------------------------ the promise decision
def test_the_promise_decision_walked_the_whole_journey():
    assert all(ok for ok, _ in product.journey()["DC-PROMISE-TRUTH"].values())


def test_monday_today_opens_a_second_case_when_the_supplier_short_confirms(mondays):
    today = mondays["today"]
    assert today["cases"] == [PROMO, PROMISE]
    p = today["dir"]
    from pathlib import Path
    promise = observe.case_view(Path(p), PROMISE)
    assert promise["stamps"]["change_observed"] == "2026-06-01T09:40:00-05:00"
    assert promise["stamps"]["actions_committed"] == "2026-06-01T09:40:00-05:00"
    assert promise["stamps"]["outcome_verified"] == "2026-06-01T09:41:00-05:00"
    commits = [e for e in ledger(Path(p)) if e.get("caseId") == PROMISE and e.get("outcome") == "committed"]
    assert [(e["capability"], e["parameters"]["extendDays"], e["approvals"]) for e in commits] == \
        [("publish-delivery-promise", 2, [])]


def test_every_customer_on_monday_is_now_told_the_truth(mondays):
    got = mondays["today"]["outcomes"]
    assert {c: o["verdict"] for c, o in got.items()} == {PROMO: "promise-kept", PROMISE: "promise-kept"}
    assert got[PROMO]["backorders"] == 29 and got[PROMO]["brokenPromises"] == 0


def test_the_platform_as_chapter_22_left_it_still_breaks_them(mondays):
    o = mondays["chapter 22"]["outcomes"][PROMO]
    assert (o["verdict"], o["brokenPromises"]) == ("promise-broken", 29)


def test_both_records_verify(mondays):
    from pathlib import Path
    d = Path(mondays["today"]["dir"])
    for case in (PROMO, PROMISE):
        assert all(ok for _, ok, _ in verify(d, case)), case


def test_the_recovery_morning_is_unchanged(tmp_path):
    p = workflows.recovery(tmp_path)
    assert list(p.cases.cases) == [PROMO]               # the rebalancing case was still deciding at 9:40
    assert len(ledger(tmp_path)) == 8


def test_the_promise_decision_acts_alone_only_within_its_limit(tmp_path):
    class Greedy(LabModel):
        def _promise(self, brief, seen):
            reply = super()._promise(brief, seen)
            for a in reply.get("actions", []):
                a["parameters"]["extendDays"] = 5
            return reply
    def greedy(p):
        p.models.backends["planner-a"] = evaluate.LabBackendFor(Greedy())
    p = workflows.monday(tmp_path, setup=greedy)
    c = p.cases.get(PROMISE)
    assert c.state == "escalated"
    assert not [e for e in ledger(tmp_path) if e.get("caseId") == PROMISE and e.get("outcome") == "committed"]


# ------------------------------------------------------------------ three Mondays, one clock
def test_three_mondays_on_one_clock(mondays):
    text = replay.lines(mondays)
    assert text[0].split() == ["interval", "target", "as", "it", "was", "chapter", "22", "today"]
    assert text[6].split() == ["to", "commit", "2d", "11h", "43m", "57m", "57m"]
    assert text[3].split() == ["decision", "1h", "00m", "1d", "04h", "40m", "57m", "57m"]


def test_the_promise_decision_costs_a_fraction_of_a_cent_and_no_attention(mondays):
    card = mondays["today"]["cards"]["DC-PROMISE-TRUTH"]
    assert card["closed"] == 1 and card["avg_attentionMinutes"] == 0 and card["avg_modelUSD"] < 0.002
    assert card["support"] == "tier-1"


# ------------------------------------------------------------------ its suite
def test_every_deployment_passes_the_promise_suite():
    for d in ("planner-a", "planner-b", "planner-c"):
        assert evaluate.run(d, "dc-promise-truth")["passed"], d


def test_when_every_deployment_fails_a_case_suspect_the_case(tmp_path):
    shutil.copytree(ROOT / "platform", tmp_path / "platform")
    shutil.copytree(ROOT / "decisions", tmp_path / "decisions")
    shutil.copytree(ROOT / "capabilities", tmp_path / "capabilities")
    p = tmp_path / "platform/evals/dc-promise-truth.yaml"
    suite = yaml.safe_load(p.read_text())
    suite["spec"]["cases"][4] = {"id": "shortfall-at-another-dc", "at": "09:44",
                                 "subject": {"sku": "HOME-114", "location": "DC-EAST"},
                                 "expect": {"outcome": "no-action", "absent": ["publish-delivery-promise"]}}
    p.write_text(yaml.safe_dump(suite, sort_keys=False))
    failed = {d: [c["id"] for c in evaluate.run(d, "dc-promise-truth", root=tmp_path)["cases"] if not c["passed"]]
              for d in ("planner-a", "planner-b", "planner-c")}
    assert failed == {d: ["shortfall-at-another-dc"] for d in failed}


def test_planner_c_is_still_blocked_overall():
    c = yaml.safe_load((ROOT / "platform/models/catalog.yaml").read_text())["deployments"]["planner-c"]
    assert c["evaluation"]["passed"] is False
    assert evaluate.load_result(ROOT, "dc-promise-truth@1", "planner-c")["passed"]
    assert not evaluate.load_result(ROOT, "dc-promo-rebal@1", "planner-c")["passed"]
