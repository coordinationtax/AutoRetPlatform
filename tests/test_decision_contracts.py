"""Chapter 3: decision contracts compile into policy, routes and conformance cases."""

import copy
from pathlib import Path

import pytest
import yaml

from harrowquay_tools.contract import (
    bump_errors, check, conformance_cases, policy_data, required_bump, routes,
)
from harrowquay_tools.policy import decide, expand, replay

ROOT = Path(__file__).resolve().parents[1]
CONTRACTS = sorted(ROOT.glob("decisions/*/contract.yaml"))


def load(rel):
    return copy.deepcopy(yaml.safe_load((ROOT / rel).read_text()))


def promo():
    return load("decisions/promo-rebalance/contract.yaml")


def replen():
    return load("decisions/replenishment-release/contract.yaml")


# ------------------------------------------------------------------ the contracts themselves
@pytest.mark.parametrize("path", CONTRACTS, ids=lambda p: p.parent.name)
def test_committed_contracts_pass(path):
    assert check(yaml.safe_load(path.read_text())) == []


@pytest.mark.parametrize("path", CONTRACTS, ids=lambda p: p.parent.name)
def test_every_generated_conformance_case_holds(path):
    contract = yaml.safe_load(path.read_text())
    data = policy_data(contract)
    for case in conformance_cases(contract):
        i = case["input"]
        got = decide(data, i["request"], i["context"], i["caseTotals"])
        assert got.allow == (case["expect"] == "allow"), f"{case['name']}: {got.reasons}"


def test_routes_never_expose_recommend_or_unlisted_classes():
    paths = [r["path"] for r in routes(promo())["routes"]]
    assert "/capabilities/transfer-inventory/commit" in paths
    assert not any(p.endswith("/recommend") for p in paths)
    assert "/capabilities/get-on-hand-by-dc/commit" not in paths


# ------------------------------------------------------------------ consistency with the requirement
def test_level_must_match_the_requirement():
    c = promo()
    c["spec"]["authority"]["autonomyLevel"] = 4
    c["spec"]["authority"]["approvers"] = []
    assert any("differs from requirement level 3" in e for e in check(c))


def test_approvers_must_match_the_requirement():
    c = promo()
    c["spec"]["authority"]["approvers"] = ["merchandising-approver"]
    assert any("differ from requirement" in e for e in check(c))


def test_contract_needs_all_three_approvals():
    c = replen()
    c["metadata"]["approvals"] = [a for a in c["metadata"]["approvals"] if a["role"] != "risk"]
    assert any("approval from risk" in e for e in check(c))


def test_state_changing_tools_must_state_limits():
    c = replen()
    del c["spec"]["tools"][1]["limits"]
    assert any("must state its limits" in e for e in check(c))


def test_case_limit_needs_a_per_call_limit():
    c = replen()
    c["spec"]["caseLimits"] = {"quantity": 2000}
    assert any("case limit quantity cannot be enforced" in e for e in check(c))


def test_level_4_has_no_approvers():
    c = replen()
    c["spec"]["authority"]["approvers"] = ["buyer"]
    assert any("approvers belong to the escalation queue" in e for e in check(c))


def test_escalation_must_reach_the_requirement_fallback():
    c = replen()
    c["spec"]["escalation"]["queue"] = "nobody"
    assert any("fallback queue" in e for e in check(c))


# ------------------------------------------------------------------ the reference evaluator
def scenario(rel):
    s = expand(load(rel))
    s["policyData"] = s["policyData"]  # resolved relative to ROOT by replay
    return s


@pytest.fixture(scope="module", autouse=True)
def compiled():
    from harrowquay_tools.contract import compile_contract
    for path in CONTRACTS:
        compile_contract(yaml.safe_load(path.read_text()))


def test_the_patio_order_is_refused_for_three_reasons():
    [(_, decision)] = replay(scenario("examples/decisions/patio-sunday.yaml"))
    assert not decision.allow
    assert len(decision.reasons) == 3
    assert "orderValueUSD 380000 exceeds limit 25000" in decision.reasons


def test_splitting_the_order_stops_at_the_case_limit():
    results = replay(scenario("examples/decisions/patio-split.yaml"))
    assert [d.allow for _, d in results][:4] == [True, True, False, False]
    assert sum(d.allow for _, d in results) == 2


def test_chapter_2_commit_is_allowed_under_the_promo_contract():
    request = load("examples/contracts/promo-rebalance-commit.yaml")
    got = decide(policy_data(promo()), request, {"inventoryConfidence": 0.95}, {})
    assert got.allow, got.reasons


def test_chapter_2_commit_without_one_approval_is_refused():
    request = load("examples/contracts/promo-rebalance-commit.yaml")
    request["spec"]["approvals"] = request["spec"]["approvals"][:1]
    got = decide(policy_data(promo()), request, {"inventoryConfidence": 0.95}, {})
    assert got.reasons == ["approval from merchandising-approver is required at Level 3"]


def test_prepare_needs_no_approval_or_context():
    request = load("examples/contracts/promo-rebalance-commit.yaml")
    request["spec"]["class"] = "prepare"
    request["spec"]["approvals"] = []
    assert decide(policy_data(promo()), request, {}, {}).allow


def test_a_commit_must_reference_its_intent():
    request = load("examples/contracts/promo-rebalance-commit.yaml")
    del request["spec"]["intentRef"]
    got = decide(policy_data(promo()), request, {"inventoryConfidence": 0.95}, {})
    assert "a commit must reference the intent it carries out" in got.reasons


# ------------------------------------------------------------------ versioning and promotion
def test_promotion_is_a_major_change():
    new = promo()
    new["spec"]["authority"] = {"autonomyLevel": 4, "approvers": []}
    level, reasons = required_bump(promo(), new)
    assert level == "major" and "autonomy level 3 -> 4" in reasons


def test_raising_a_limit_is_minor_and_lowering_is_patch():
    up, down = promo(), promo()
    up["spec"]["tools"][2]["limits"]["units"] = 1500
    down["spec"]["tools"][2]["limits"]["units"] = 800
    assert required_bump(promo(), up)[0] == "minor"
    assert required_bump(promo(), down)[0] == "patch"


def test_lowering_a_context_minimum_is_minor():
    new = promo()
    new["spec"]["contextMinimums"]["inventoryConfidence"] = 0.7
    assert required_bump(promo(), new)[0] == "minor"


def test_the_silent_promotion_example_is_refused():
    errors = bump_errors(promo(), load("examples/promotions/promo-rebalance-level4.yaml"))
    assert errors and "needs major" in errors[0]


def test_a_major_change_needs_a_fresh_risk_approval():
    new = promo()
    new["metadata"]["version"] = "3.0.0"
    new["spec"]["authority"] = {"autonomyLevel": 4, "approvers": []}
    assert any("new risk approval" in e for e in bump_errors(promo(), new))
    new["metadata"]["approvals"].append({"role": "risk", "by": "risk-office", "at": "2026-09-01T09:00:00-05:00"})
    assert bump_errors(promo(), new) == []
