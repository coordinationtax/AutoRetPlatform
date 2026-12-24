"""Chapter 22: the platform as a product."""

import shutil
from datetime import date

import pytest
import yaml

from harrowquay_tools import outcomes, product, workflows
from harrowquay_tools.gateway import ROOT

TODAY = date(2026, 12, 22)


@pytest.fixture(scope="module")
def mornings(tmp_path_factory):
    base = tmp_path_factory.mktemp("product")
    workflows.monday(decisions=workflows.BEFORE_CHAPTER_23, directory=base / "monday")
    workflows.recovery(base / "recovery")
    for m in ("monday", "recovery"):
        outcomes.write(base / m, outcomes.measure(base / m))
    return base


@pytest.fixture
def repo(tmp_path):
    for d in ("platform", "decisions", "capabilities", "docs"):
        shutil.copytree(ROOT / d, tmp_path / d)
    return tmp_path


def edit(path, change):
    doc = yaml.safe_load(path.read_text())
    change(doc)
    path.write_text(yaml.safe_dump(doc, sort_keys=False))


# ------------------------------------------------------------------ the journey
def test_the_promotion_decision_has_walked_the_whole_journey():
    assert all(ok for ok, _ in product.journey()["DC-PROMO-REBAL"].values())


def test_replenishment_runs_at_level_4_without_the_evidence():
    steps = product.journey()["DC-REPLEN-RELEASE"]
    assert [s for s, (ok, _) in steps.items() if not ok] == ["outcome-measure", "decision-suite", "autonomy-evidence"]
    assert steps["autonomy-evidence"][1] == "level 4, with no outcome measure or suite behind it"


def test_a_gap_nobody_waived_fails_the_check(repo):
    edit(repo / "platform/product/journey.yaml", lambda d: d.update(waivers=[]))
    errors, _ = product.journey_gaps(repo, TODAY)
    assert "DC-REPLEN-RELEASE: decision-suite: no decision suite, and nobody has waived it" in errors
    assert len(errors) == 3


def test_a_waiver_that_ran_out_is_a_warning():
    errors, warnings = product.journey_gaps(today=date(2027, 4, 1))
    assert errors == [] and len(warnings) == 3
    assert warnings[0] == ("DC-REPLEN-RELEASE: outcome-measure: the waiver merchandising-director-outdoor "
                           "agreed ran out on 2027-03-31")


def test_a_suite_the_routed_deployment_fails_is_a_gap(repo):
    def route_c(c):
        c["aliases"]["planner"]["routes"] = [{"deployment": "planner-c", "weight": 100}]
    edit(repo / "platform/models/catalog.yaml", route_c)
    ok, detail = product.journey(repo)["DC-PROMO-REBAL"]["decision-suite"]
    assert not ok and detail == "dc-promo-rebal@1: not passed by planner-c"


# ------------------------------------------------------------------ the scorecard
def test_what_one_decision_costs(mornings):
    card = product.scorecard(mornings / "recovery")["DC-PROMO-REBAL"]
    assert (card["closed"], card["avg_tokens"], card["avg_modelUSD"]) == (1, 11765, 0.0083)
    assert (card["avg_attentionMinutes"], card["avg_peopleUSD"], card["avg_actionsUSD"]) == (8, 11.33, 15000)
    assert card["avg_decisionMinutes"] == 40
    assert card["avg_modelUSD"] < card["avg_peopleUSD"] < card["avg_actionsUSD"]


def test_one_good_morning_is_not_a_case_for_more_autonomy(mornings):
    card = product.scorecard(mornings / "recovery")["DC-PROMO-REBAL"]
    assert card["nextLevel"] == {"ready": False, "missing": ["1 of 30 closed cases"]}
    monday = product.scorecard(mornings / "monday")["DC-PROMO-REBAL"]
    assert monday["nextLevel"]["missing"] == ["1 of 30 closed cases", "outcomes held in 0 of 1"]


def test_support_follows_autonomy(mornings):
    cards = product.scorecard(mornings / "recovery")
    assert cards["DC-PROMO-REBAL"]["support"] == "tier-2" and cards["DC-REPLEN-RELEASE"]["support"] == "tier-1"


def test_the_scorecard_reads_as_a_page(mornings):
    lines = product.describe(product.scorecard(mornings / "recovery")["DC-PROMO-REBAL"])
    assert lines[2] == ("  per decision     models $0.0083 (11,765 tokens); people $11.33 (8 minutes of attention); "
                        "actions $15,000")


# ------------------------------------------------------------------ change without breakage
def test_who_depends_on_what():
    assert product.consumers("deployment", "planner-b") == ["alias planner (fallback)"]
    assert product.consumers("capability", "get-freight-options") == [
        "contract DC-PROMO-REBAL 2.0.0 (read)", "helper freight-agent skill freight-options"]
    assert product.consumers("event", "retail.procurement.po.short-confirmed") == [
        "trigger for DC-REPLEN-RELEASE", "trigger for DC-PROMISE-TRUTH",
        "verification purchase-order-acknowledged for DC-REPLEN-RELEASE"]
    assert product.consumers("skill", "freight-agent/freight-options") == ["agent promo-rebalance-agent"]
    assert product.consumers("capability", "request-shelf-check") == []


def test_retiring_planner_b_waits_for_a_replacement_that_passes():
    errors, warnings = product.deprecation_problems(today=TODAY)
    assert errors == []
    assert warnings == ["deployment planner-b: its replacement planner-c has not passed dc-promo-rebal@1; "
                        "it cannot take over yet"]


def test_too_little_notice_and_a_missed_date_fail(repo):
    def short(d):
        d["deprecations"][0]["removeAfter"] = "2027-01-15"
    edit(repo / "platform/product/deprecations.yaml", short)
    errors, _ = product.deprecation_problems(repo, date(2027, 2, 1))
    assert errors == ["deployment planner-b: 25 days' notice; the policy is 90",
                      "deployment planner-b was due to go on 2027-01-15 and is still used by alias planner (fallback)"]


def test_a_deployment_without_a_rate_cannot_be_priced(repo):
    edit(repo / "platform/product/rates.yaml", lambda d: d["models"].pop("planner-c"))
    errors, _ = product.check(repo, TODAY)
    assert "deployment planner-c has no rate, so decisions it serves cannot be priced" in errors


def test_the_product_page_is_generated_and_current():
    page = (ROOT / "docs/product.md").read_text()
    assert page == product.render()
    assert "| DC-REPLEN-RELEASE | done | done | done | done | done | gap | gap | gap |" in page
    assert "| deployment planner-b | planner-c | 2026-12-21 | 2027-03-31 | alias planner (fallback) |" in page


def test_the_repository_agrees_with_itself():
    errors, _ = product.check(today=TODAY)
    assert errors == []
