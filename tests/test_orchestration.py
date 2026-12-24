"""Chapter 13: a deterministic shell around agent reasoning, and a case for every decision."""

import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from harrowquay_estate.db import connect
from harrowquay_estate.domain import Estate
from harrowquay_estate.scenario import MONDAY
from harrowquay_estate.seed import seed
from harrowquay_tools import durable, workflows
from harrowquay_tools.cases import CaseError, CaseService, load_lifecycle, replay
from harrowquay_tools.decision_workflow import decision_workflow
from harrowquay_tools.durable import ActivityFailed, Crash, NonDeterminismError, Runtime
from harrowquay_tools.workflows import Platform, decision_workflow as wf_from_workflows

ROOT = Path(__file__).resolve().parents[1]
CASE = "PROMO-20260601-HOME-114"


@pytest.fixture(scope="module")
def monday(tmp_path_factory):
    return workflows.monday(decisions=workflows.BEFORE_CHAPTER_23, directory=tmp_path_factory.mktemp("monday"))


# ------------------------------------------------------------------ Monday on the platform
def test_monday_opens_one_case_and_closes_it_verified(monday):
    assert list(monday.cases.cases) == [CASE]
    c = monday.cases.get(CASE)
    assert [h["to"] for h in c.history] == ["opened", "gathering-context", "deciding", "awaiting-approval",
                                            "committing", "verifying", "closed"]
    assert (c.state, c.outcome) == ("closed", "verified")
    assert c.trigger["type"] == "retail.oms.order.reserved" and c.trigger["time"][11:16] == "08:06"


def test_monday_meets_every_decision_clock_target(monday, capsys):
    from harrowquay_tools import cases as casemod
    assert casemod.main(["clock", str(monday.dir / "cases.jsonl")]) == 0
    out = capsys.readouterr().out
    assert "BREACH" not in out and "MISSING" not in out


def test_the_workflow_commits_once_after_both_approvals(monday):
    outcomes = [(e["class"], e["outcome"]) for e in monday.ledger.entries()]
    assert outcomes == [("prepare", "prepared"), ("commit", "authorized"), ("commit", "committed")]
    committed = monday.ledger.entries()[-1]
    assert committed["at"][11:16] == "09:03"
    assert {a["by"] for a in committed["approvals"]} == {"tom.becker", "elena.ruiz"}
    assert committed["caller"].endswith("/hq-execution/sa/promo-rebalance-workflow")
    assert monday.estate.conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 1


def test_later_events_attach_to_the_open_case_instead_of_opening_another(monday):
    assert len(monday.cases.get(CASE).events) > 0
    opened = [r for r in monday.cases.records if r["kind"] == "opened"]
    assert len(opened) == 1


def test_the_short_confirmation_of_a_home_item_opens_no_replenishment_case(monday):
    # PO-07781 for HOME-114 is short-confirmed at 9:40; replenishment's scope is outdoor categories.
    assert not any(c.decision == "DC-REPLEN-RELEASE" for c in monday.cases.cases.values())


# ------------------------------------------------------------------ escalation
def test_a_late_approval_escalates_the_case(tmp_path):
    p = workflows.monday(decisions=workflows.BEFORE_CHAPTER_23, directory=tmp_path, approvers=[("tom.becker", "transportation-approver", 8, 58),
                                              ("elena.ruiz", "merchandising-approver", 10, 30)])
    c = p.cases.get(CASE)
    assert c.state == "escalated" and c.history[-1]["at"][11:16] == "09:06"
    assert c.reason == "approval not given within PT1H: merchandising-approver"
    assert [(t.kind, t.target) for t in p.tasks.open(kind="escalation")] == [("escalation", "merchandising-planners")]
    assert p.estate.conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 0
    assert [t.status for t in p.tasks.tasks.values() if t.kind == "approval"] == ["approved", "cancelled"]
    assert p.runtime.signal(CASE, "approval", {"role": "merchandising-approver"}) is False


def test_context_below_the_minimum_escalates_before_any_agent_runs(tmp_path):
    def stricter(p):
        p.contracts["DC-PROMO-REBAL"]["spec"]["contextMinimums"]["inventoryConfidence"] = 0.99
    p = workflows.monday(decisions=workflows.BEFORE_CHAPTER_23, directory=tmp_path, setup=stricter)
    c = p.cases.get(CASE)
    assert c.state == "escalated" and c.reason.startswith("context below the contract's minimums: inventoryConfidence")
    assert p.ledger.entries() == []


# ------------------------------------------------------------------ durability
def lab(tmp_path):
    conn = connect(tmp_path / "estate.db")
    seed(conn)
    estate = Estate(conn)
    estate.clock.set(MONDAY.replace(hour=8, minute=30))
    return Platform(estate, tmp_path / "platform")


def start(p, case=CASE):
    trigger = {"id": "/estate/oms/test", "type": "retail.oms.order.reserved",
               "time": p.now().isoformat(), "subject": "ORD-TEST"}
    p.cases.open(case, "DC-PROMO-REBAL", "AR-PROMO-REBAL-001", trigger)
    p.runtime.start("decision", case, p.workflow_input(case, "DC-PROMO-REBAL", {"sku": "HOME-114", "location": "DC-CENTRAL"}))


def approve_both(p, case=CASE):
    for person, role in [("tom.becker", "transportation-approver"), ("elena.ruiz", "merchandising-approver")]:
        at = p.now() + timedelta(minutes=2)                 # open the evidence, read it, approve
        workflows.Approver(person, role, at).act(p, at + timedelta(seconds=1))


def test_a_crash_after_the_commit_is_replayed_not_repeated(tmp_path):
    p = lab(tmp_path)
    start(p)
    real = p.a_commit

    def commit_then_die(*args):
        real(*args)                     # the truck is booked and the stock ships...
        raise Crash()                   # ...and the process dies before the result is recorded
    p.runtime.activities["gateway.commit"] = commit_then_die
    with pytest.raises(Crash):
        approve_both(p)
    # A new process: a new runtime over the same history, with the real activities.
    restarted = Runtime(p.dir / "workflows", {"decision": decision_workflow}, p.activities(), p.estate.clock)
    restarted.run(CASE)
    assert [e["outcome"] for e in p.ledger.entries()][-2:] == ["committed", "replayed"]
    assert p.estate.conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 1
    assert p.cases.get(CASE).state == "verifying"


def test_replay_runs_no_activity_again(tmp_path):
    p = lab(tmp_path)
    start(p)
    approve_both(p)
    calls = []
    counting = {name: (lambda *a, name=name: calls.append(name)) for name in p.activities()}
    Runtime(p.dir / "workflows", {"decision": decision_workflow}, counting, p.estate.clock).run(CASE)
    assert calls == []


def test_a_changed_workflow_cannot_replay_an_old_history(tmp_path):
    p = lab(tmp_path)
    start(p)

    def skips_context(ctx, inp):
        yield ctx.activity("case.transition", inp["case"], "gathering-context")
        yield ctx.activity("case.transition", inp["case"], "deciding")
    with pytest.raises(NonDeterminismError) as e:
        Runtime(p.dir / "workflows", {"decision": skips_context}, p.activities(), p.estate.clock).run(CASE)
    assert "step 1: the workflow now asks for activity case.transition, but its history recorded " \
           "activity context.assemble" in str(e.value)


def test_starting_a_workflow_twice_starts_it_once(tmp_path):
    p = lab(tmp_path)
    start(p)
    assert p.runtime.start("decision", CASE, {}) is False


def test_the_workflow_module_is_pure():
    source = (ROOT / "tools/harrowquay_tools/decision_workflow.py").read_text()
    imports = [l for l in source.splitlines() if l.startswith(("import ", "from "))]
    assert imports == ["from __future__ import annotations", "from .durations import parse_duration"]
    assert wf_from_workflows is decision_workflow


def test_an_activity_is_retried_then_fails_into_the_workflow(tmp_path):
    attempts = []

    def flaky():
        attempts.append(1)
        raise RuntimeError("service unavailable")

    def wf(ctx, inp):
        try:
            yield ctx.activity("flaky")
        except ActivityFailed as e:
            return {"caught": e.message}

    estate = Estate(connect(":memory:"))
    rt = Runtime(tmp_path, {"wf": wf}, {"flaky": flaky}, estate.clock)
    rt.start("wf", "W-1", {})
    assert len(attempts) == 3 and rt.result("W-1") == {"caught": "RuntimeError: service unavailable"}


# ------------------------------------------------------------------ level 4, and the case service
def test_level_4_commits_without_approval_and_verifies_on_acknowledgement(tmp_path):
    p = lab(tmp_path)
    case = "REPLEN-20260601-PATIO-SET-4"
    # The lab's fact catalog has no demand forecast yet, so this test supplies the context the
    # context service would, to the workflow and to the gateway alike.
    p.runtime.activities["context.assemble"] = lambda *a: {"complete": True, "problems": [],
                                                           "policyContext": {"forecastConfidence": 0.86}}
    p.gateway.context = lambda case_id, at: {"forecastConfidence": 0.86}
    trigger = {"id": "/estate/procurement/t", "type": "retail.procurement.po.short-confirmed",
               "time": p.now().isoformat(), "subject": "PO-X"}
    p.cases.open(case, "DC-REPLEN-RELEASE", "AR-REPLEN-RELEASE-001", trigger)
    subject = {"sku": "PATIO-SET-4", "supplier": "SUP-OUTDOOR-07", "quantity": 100, "destination": "DC-CENTRAL"}
    p.runtime.start("decision", case, p.workflow_input(case, "DC-REPLEN-RELEASE", subject))
    c = p.cases.get(case)
    assert c.state == "verifying" and "awaiting-approval" not in [h["to"] for h in c.history]
    po = p.ledger.entries()[-1]["result"]["po"]
    p.runtime.signal(case, "verification", {"key": po, "event": "test"})
    assert p.cases.get(case).outcome == "verified"


def test_the_python_case_service_enforces_the_lifecycle(tmp_path):
    s = CaseService(tmp_path / "cases.jsonl", Estate(connect(":memory:")).clock)
    s.open("C-1", "DC-PROMO-REBAL", "AR", {"id": "e1", "type": "t", "time": "2026-06-01T08:00:00-05:00", "subject": "x"})
    with pytest.raises(CaseError, match="cannot move to committing"):
        s.transition("C-1", "committing")
    with pytest.raises(CaseError, match="needs an outcome"):
        for to in ["gathering-context", "deciding"]:
            s.transition("C-1", to)
        s.transition("C-1", "closed")


@pytest.mark.skipif(shutil.which("go") is None, reason="Go is not installed")
def test_the_go_case_service_replays_the_python_journal_identically(monday):
    out = subprocess.run(["go", "run", "./cmd/cases", "replay", "-lifecycle", str(ROOT / "platform/cases/lifecycle.json"),
                          str(monday.dir / "cases.jsonl")], cwd=ROOT / "services/cases",
                         capture_output=True, text=True, check=True)
    go = json.loads(out.stdout)
    python = replay(monday.cases.records, load_lifecycle())
    assert go.keys() == python.keys()
    for cid, c in python.items():
        assert (go[cid]["state"], go[cid].get("outcome"), go[cid]["stamps"]) == (c.state, c.outcome, c.stamps)
        assert len(go[cid]["events"]) == len(c.events)


def test_the_temporal_adapter_drives_the_same_workflow():
    temporalio = pytest.importorskip("temporalio")
    from harrowquay_tools import temporal_adapter
    assert temporal_adapter.decision_workflow is decision_workflow
