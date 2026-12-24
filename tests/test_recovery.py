"""Chapter 14: decisions recheck their premises, commits run as sagas, and every failure has a named owner."""

import copy
from pathlib import Path

import pytest

from harrowquay_estate.domain import DomainError
from harrowquay_tools import capabilities as capmod
from harrowquay_tools import workflows
from harrowquay_tools.durable import NonRetryable, Runtime
from harrowquay_tools.gateway import action, caller_token, person_token

CASE = "PROMO-20260601-HOME-114"
WORKFLOW = "spiffe://harrowquay.platform/ns/hq-execution/sa/promo-rebalance-workflow"
AGENT = "spiffe://harrowquay.platform/ns/hq-intelligence/sa/promo-rebalance-agent"


def ledger(p):
    return [(e["capability"], e["class"], e["outcome"]) for e in p.ledger.entries()]


@pytest.fixture(scope="module")
def recovered(tmp_path_factory):
    return workflows.recovery(tmp_path_factory.mktemp("recovery"))


# ------------------------------------------------------------------ did it change?
def test_a_changed_purchase_order_makes_the_workflow_decide_again(recovered):
    c = recovered.cases.get(CASE)
    path = [(h["at"][11:16], h["to"]) for h in c.history]
    assert path == [("09:15", "opened"), ("09:15", "gathering-context"), ("09:15", "deciding"),
                    ("09:15", "awaiting-approval"), ("09:44", "deciding"), ("09:44", "awaiting-approval"),
                    ("09:55", "committing"), ("09:55", "verifying"), ("03:56", "closed")]
    assert c.history[4]["reason"] == ("decide again: supplier-commitment-open-po changed: "
                                      "PO-07781 open -/3000 is now PO-07781 short-confirmed 1800/3000")
    assert c.outcome == "verified"


def test_the_stale_preparation_is_abandoned_and_the_new_decision_carries_a_promise(recovered):
    assert ledger(recovered) == [
        ("transfer-inventory", "prepare", "prepared"),
        ("transfer-inventory", "abandon", "abandoned"),
        ("transfer-inventory", "prepare", "prepared"),
        ("publish-delivery-promise", "prepare", "prepared"),
        ("publish-delivery-promise", "commit", "authorized"),
        ("publish-delivery-promise", "commit", "committed"),
        ("transfer-inventory", "commit", "authorized"),
        ("transfer-inventory", "commit", "committed")]
    assert recovered.estate.delivery_promise("HOME-114", "web")["extendDays"] == 2
    assert recovered.estate.conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 1


def test_four_approvals_were_needed_because_the_first_two_approved_a_different_decision(recovered):
    assert [(t.target, t.status) for t in recovered.tasks.tasks.values()] == [
        ("transportation-approver", "approved"), ("merchandising-approver", "approved"),
        ("transportation-approver", "approved"), ("merchandising-approver", "approved")]
    committed = [e for e in recovered.ledger.entries() if e["outcome"] == "committed"]
    assert all(e["at"][11:16] == "09:55" for e in committed)


def test_premises_that_keep_changing_escalate_after_three_decisions(tmp_path):
    def unsettled(p):
        p.runtime.activities["decision.recheck"] = lambda case, intent: {"ok": False, "reasons": ["the world moved"]}
    quick = [(who, role, 9, m) for m, (who, role) in enumerate(
        [("tom.becker", "transportation-approver"), ("elena.ruiz", "merchandising-approver")] * 3, start=20)]
    p = workflows.recovery(tmp_path, setup=unsettled, approvers=quick, decisions=workflows.BEFORE_CHAPTER_23)
    c = p.cases.get(CASE)
    assert c.state == "escalated" and c.reason == "premises changed on each of 3 decisions: the world moved"
    assert [o for _, cls, o in ledger(p) if cls == "abandon"] == ["abandoned"] * 3
    assert p.estate.conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 0


def test_a_preparation_about_to_expire_is_a_reason_to_decide_again(recovered):
    soon = (recovered.now()).isoformat()
    check = recovered.a_recheck(CASE, {"premises": [], "preparations": [{"preparation": "PREP-X", "expiresAt": soon}]})
    assert check == {"ok": False, "reasons": [f"PREP-X expires at {soon[11:16]}"]}


# ------------------------------------------------------------------ sagas
def failing_transfer(p):
    def refuse(*args, **kwargs):
        raise DomainError("dock-closed", "DC-EAST outbound dock is closed")
    p.estate.create_transfer = refuse


def test_a_failed_transfer_compensates_the_promise_already_published(tmp_path):
    p = workflows.recovery(tmp_path, setup=failing_transfer)
    rows = ledger(p)
    assert rows[-5:] == [("transfer-inventory", "commit", "authorized"),
                         ("transfer-inventory", "commit", "failed"),
                         ("publish-delivery-promise", "prepare", "prepared"),
                         ("publish-delivery-promise", "commit", "authorized"),
                         ("publish-delivery-promise", "commit", "committed")]
    promise_commit = next(e for e in p.ledger.entries() if e["capability"] == "publish-delivery-promise"
                          and e["outcome"] == "committed" and "compensates" not in e)
    compensation = p.ledger.entries()[-1]
    assert compensation["compensates"] == promise_commit["seq"]
    assert p.estate.delivery_promise("HOME-114", "web")["extendDays"] == 0
    c = p.cases.get(CASE)
    assert c.state == "escalated"
    assert c.reason == (f"transfer-inventory failed: compensated: transfer failed and the booking was cancelled: "
                        f"DC-EAST outbound dock is closed; compensated publish-delivery-promise (ledger {promise_commit['seq']})")
    assert p.estate.conn.execute("SELECT status FROM bookings").fetchall()[-1]["status"] == "cancelled"
    east = next(r for r in p.estate.inventory("HOME-114") if r["location"] == "DC-EAST")
    assert east["held"] == 0                       # the failed transfer's hold was released


def test_a_compensation_that_fails_is_handed_to_people_by_name(tmp_path):
    def both_fail(p):
        failing_transfer(p)
        real = p.estate.publish_delivery_promise
        calls = []

        def second_fails(*args, **kwargs):
            calls.append(1)
            if len(calls) > 1:
                raise DomainError("oms-down", "order management is not answering")
            return real(*args, **kwargs)
        p.estate.publish_delivery_promise = second_fails
    p = workflows.recovery(tmp_path, setup=both_fail)
    c = p.cases.get(CASE)
    assert c.state == "escalated"
    assert "Compensation failed for publish-delivery-promise (ledger" in c.reason and c.reason.endswith("restore by hand")
    assert p.estate.delivery_promise("HOME-114", "web")["extendDays"] == 2      # still wrong, and someone knows


# ------------------------------------------------------------------ the gateway's rules for abandon and compensate
def test_a_compensation_must_restore_exactly_what_was_there(recovered):
    g = recovered.gateway
    promise = next(e for e in g.ledger.entries() if e["capability"] == "publish-delivery-promise" and e["outcome"] == "committed")
    contract = g.contracts["DC-PROMO-REBAL"]
    wrong = action(CASE, contract, WORKFLOW, "publish-delivery-promise", "prepare",
                   {"sku": "HOME-114", "channel": "web", "extendDays": 1}, f"{CASE}/comp/x")
    wrong["spec"]["compensates"] = promise["seq"]
    a = g.handle(caller_token(WORKFLOW, recovered.now()), wrong)
    assert not a.allowed and a.reasons == [f"a compensation of record {promise['seq']} must restore "
                                           "{'channel': 'web', 'extendDays': 0, 'sku': 'HOME-114'}"]
    transfer = next(e for e in g.ledger.entries() if e["capability"] == "transfer-inventory" and e["outcome"] == "committed")
    back = action(CASE, contract, WORKFLOW, "transfer-inventory", "prepare", dict(transfer["parameters"]), f"{CASE}/comp/y")
    back["spec"]["compensates"] = transfer["seq"]
    a = g.handle(caller_token(WORKFLOW, recovered.now()), back)
    assert not a.allowed and a.reasons == ["transfer-inventory declares no compensation"]


def test_a_suspended_decision_may_still_undo_what_it_did(recovered):
    g = recovered.gateway
    g.switch(person_token("grace.lin", recovered.now()), "DC-PROMO-REBAL", True, "review")
    try:
        promise = next(e for e in g.ledger.entries() if e["capability"] == "publish-delivery-promise" and e["outcome"] == "committed")
        undo = recovered.a_compensate(CASE, "DC-PROMO-REBAL", {"capability": "publish-delivery-promise",
                                                               "commitParameters": promise["parameters"],
                                                               "result": promise["result"], "ledger": promise["seq"]},
                                      f"{CASE}/compensate/test")
        assert undo["outcome"] == "committed"
        fresh = action(CASE, g.contracts["DC-PROMO-REBAL"], WORKFLOW, "publish-delivery-promise", "prepare",
                       {"sku": "HOME-114", "channel": "web", "extendDays": 3}, f"{CASE}/fresh")
        assert g.handle(caller_token(WORKFLOW, recovered.now()), fresh).reasons == ["DC-PROMO-REBAL is suspended: review"]
    finally:
        g.switch(person_token("grace.lin", recovered.now()), "DC-PROMO-REBAL", False, "done")


def test_only_the_workflow_abandons_and_only_its_own_case(recovered):
    g = recovered.gateway
    prep = next(e for e in g.ledger.entries() if e["class"] == "abandon")["preparation"]
    request = action(CASE, g.contracts["DC-PROMO-REBAL"], AGENT, "transfer-inventory", "abandon", {}, f"{CASE}/ab/1", prep)
    assert g.handle(caller_token(AGENT, recovered.now()), request).reasons == ["an agent may not abandon"]
    other = action("PROMO-20260601-HOME-999", g.contracts["DC-PROMO-REBAL"], WORKFLOW, "transfer-inventory",
                   "abandon", {}, f"{CASE}/ab/2", prep)
    assert g.handle(caller_token(WORKFLOW, recovered.now()), other).reasons == \
        [f"{prep} is not a preparation of transfer-inventory for this case"]


def test_a_reversible_commit_must_declare_its_compensation():
    caps, cmap = capmod.load()
    caps = copy.deepcopy(caps)
    del caps["publish-delivery-promise"]["spec"]["classes"]["commit"]["compensation"]
    assert "publish-delivery-promise: a reversible commit must declare its compensation, so a workflow can undo it" \
        in capmod.check(caps, cmap)


# ------------------------------------------------------------------ retries
def test_a_non_retryable_failure_is_not_retried(tmp_path):
    attempts = []

    def refused():
        attempts.append(1)
        raise NonRetryable("a case in opened cannot move to committing")

    def wf(ctx, inp):
        yield ctx.activity("refused")

    from harrowquay_estate.db import connect
    from harrowquay_estate.domain import Estate
    rt = Runtime(tmp_path, {"wf": wf}, {"refused": refused}, Estate(connect(":memory:")).clock)
    rt.start("wf", "W-1", {})
    assert len(attempts) == 1 and rt.status("W-1") == "failed"


def test_the_go_case_service_accepts_a_decision_taken_twice(recovered):
    import json
    import shutil
    import subprocess
    if shutil.which("go") is None:
        pytest.skip("Go is not installed")
    root = Path(__file__).resolve().parents[1]
    out = subprocess.run(["go", "run", "./cmd/cases", "replay", "-lifecycle", str(root / "platform/cases/lifecycle.json"),
                          str(recovered.dir / "cases.jsonl")], cwd=root / "services/cases",
                         capture_output=True, text=True, check=True)
    case = json.loads(out.stdout)[CASE]
    assert (case["state"], case["outcome"]) == ("closed", "verified")
    assert case["stamps"] == recovered.cases.get(CASE).stamps


def test_without_the_recheck_the_stale_decision_commits_at_944(tmp_path):
    """The chapter's opening scene: the Chapter 13 workflow, which never asked whether anything changed."""
    def trusting(p):
        p.runtime.activities["decision.recheck"] = lambda case, intent: {"ok": True, "reasons": []}
    p = workflows.recovery(tmp_path, setup=trusting)
    committed = [e for e in p.ledger.entries() if e["outcome"] == "committed"]
    assert [(e["capability"], e["at"][11:16]) for e in committed] == [("transfer-inventory", "09:44")]
    assert p.estate.delivery_promise("HOME-114", "web")["extendDays"] == 0
