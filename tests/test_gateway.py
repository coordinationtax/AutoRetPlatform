"""Chapter 11: one door between every caller and every capability, and a record of everything it decided."""

import json
import os
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from harrowquay_estate.db import connect
from harrowquay_estate.domain import Estate
from harrowquay_estate.scenario import MONDAY
from harrowquay_estate.seed import seed
from harrowquay_tools import gateway as gw
from harrowquay_tools.capabilities import CapabilityLayer
from harrowquay_tools.gateway import Gateway, Keys, action, approval_token, caller_token, person_token
from harrowquay_tools.ledger import Ledger, read_records, verify_records
from harrowquay_tools.policy import decide

ROOT = Path(__file__).resolve().parents[1]
AGENT = "spiffe://harrowquay.platform/ns/hq-intelligence/sa/promo-rebalance-agent"
WORKFLOW = "spiffe://harrowquay.platform/ns/hq-execution/sa/promo-rebalance-workflow"
R_AGENT = "spiffe://harrowquay.platform/ns/hq-intelligence/sa/replenishment-agent"
R_WORKFLOW = "spiffe://harrowquay.platform/ns/hq-execution/sa/replenishment-workflow"
CASE, RCASE = "PROMO-20260601-HOME-114", "REPLEN-20260617-PATIO-SET-4"
MOVE = {"sku": "HOME-114", "units": 500, "from": "DC-EAST", "to": "DC-CENTRAL", "service": "premium"}
ORDER = {"supplier": "SUP-OUTDOOR-07", "sku": "PATIO-SET-4", "destination": "DC-CENTRAL"}
CONTEXT = {CASE: {"inventoryConfidence": 0.93}, RCASE: {"forecastConfidence": 0.86}}


class Lab:
    def __init__(self, tmp_path, context=None):
        conn = connect(tmp_path / "estate.db")
        seed(conn)
        self.estate = Estate(conn)
        self.at(8, 33)
        self.layer = CapabilityLayer(self.estate)
        self.ledger_path = tmp_path / "ledger.jsonl"
        ctx = CONTEXT if context is None else context
        self.gate = Gateway(self.layer, Ledger(self.ledger_path), lambda case, at: ctx.get(case, {}))
        self.promo = self.gate.contracts["DC-PROMO-REBAL"]
        self.replen = self.gate.contracts["DC-REPLEN-RELEASE"]

    def at(self, h, m, day=1):
        self.estate.clock.set(MONDAY.replace(day=day, hour=h, minute=m))
        return self.estate.clock.now()

    def now(self):
        return self.estate.clock.now()

    def call(self, who, request, token=None):
        return self.gate.handle(token or caller_token(who, self.now()), request)

    def prepare(self, params=MOVE):
        a = self.call(AGENT, action(CASE, self.promo, AGENT, "transfer-inventory", "prepare", params, f"{CASE}/prep/1"))
        assert a.allowed, a.reasons
        return a.result["preparation"], a.result["commitParameters"]

    def approve(self, person, role, prep, params, case=CASE):
        return approval_token(person, role, case, "transfer-inventory", prep, params, self.now())

    def commit(self, prep, params, approvals, key=f"{CASE}/transfer/1", who=WORKFLOW):
        return self.call(who, action(CASE, self.promo, who, "transfer-inventory", "commit", params, key,
                                     prep, f"{CASE}/intent/1", approvals))

    def both(self, prep, params):
        return [self.approve("tom.becker", "transportation-approver", prep, params),
                self.approve("elena.ruiz", "merchandising-approver", prep, params)]


@pytest.fixture
def lab(tmp_path):
    return Lab(tmp_path)


def held(estate, location="DC-EAST", sku="HOME-114"):
    return next(r for r in estate.inventory(sku) if r["location"] == location)["held"]


# ------------------------------------------------------------------ registry and generated files
def test_callers_people_and_contracts_agree():
    assert gw.check() == []


def test_generated_gateway_files_are_current():
    for rel, text in gw.render().items():
        assert (ROOT / rel).read_text(encoding="utf-8") == text, f"{rel} is out of date; run make gateway"


def test_only_active_capabilities_are_routed():
    manifests = (ROOT / "platform/gateway/envoy-gateway.yaml").read_text()
    assert "/capabilities/transfer-inventory/" in manifests
    assert "/capabilities/expedite-purchase-order/" not in manifests     # planned, not active


# ------------------------------------------------------------------ identity and standing
def test_a_caller_without_a_valid_identity_is_refused_and_recorded(lab):
    request = action(CASE, lab.promo, AGENT, "transfer-inventory", "prepare", MOVE, f"{CASE}/prep/1")
    forged = caller_token(AGENT, lab.now(), Keys(identity=b"not-the-trust-domain"))
    expired = caller_token(AGENT, lab.now() - timedelta(minutes=10))
    for token, reason in [("replen-svc:shared-secret", "malformed token"), (forged, "key that is not accepted"),
                          (expired, "expired")]:
        a = lab.gate.handle(token, request)
        assert not a.allowed and reason in a.reasons[0]
    assert held(lab.estate) == 0
    assert [e["caller"] for e in lab.gate.ledger.entries()] == ["unidentified"] * 3


def test_a_caller_cannot_claim_to_be_someone_else(lab):
    request = action(CASE, lab.promo, WORKFLOW, "transfer-inventory", "prepare", MOVE, f"{CASE}/prep/1")
    a = lab.gate.handle(caller_token(AGENT, lab.now()), request)
    assert not a.allowed and "the caller is" in a.reasons[0]


def test_a_caller_acts_only_for_its_own_decision(lab):
    order = dict(ORDER, quantity=10)
    a = lab.call(AGENT, action(RCASE, lab.replen, AGENT, "create-purchase-order", "prepare", order, f"{RCASE}/p/1"))
    assert not a.allowed and "not registered for DC-REPLEN-RELEASE" in a.reasons[0]


def test_an_agent_may_prepare_but_never_commit(lab):
    prep, params = lab.prepare()
    a = lab.commit(prep, params, lab.both(prep, params), who=AGENT)
    assert not a.allowed and a.reasons == ["an agent may not commit"]
    assert held(lab.estate) == 500                         # still only held


# ------------------------------------------------------------------ prepare is checked twice
def test_prepare_is_refused_before_anything_is_held_when_the_request_is_over_a_limit(lab):
    a = lab.call(AGENT, action(CASE, lab.promo, AGENT, "transfer-inventory", "prepare",
                               dict(MOVE, units=1200), f"{CASE}/prep/1"))
    assert not a.allowed and a.reasons == ["units 1200 exceeds limit 1000"]
    assert held(lab.estate) == 0


def test_what_was_prepared_is_checked_and_abandoned_if_over_a_limit(lab):
    lab.at(6, 10, day=17)
    a = lab.call(R_AGENT, action(RCASE, lab.replen, R_AGENT, "create-purchase-order", "prepare",
                                 dict(ORDER, quantity=120), f"{RCASE}/p/1"))
    assert not a.allowed and a.reasons == ["orderValueUSD 30000 exceeds limit 25000"]
    entry = lab.gate.ledger.entries()[-1]
    assert entry["parameters"]["orderValueUSD"] == 30000            # the capability's number, not the agent's
    status = lab.layer.db.execute("SELECT status FROM preparations WHERE id = ?", (entry["preparation"],)).fetchone()
    assert status["status"] == "abandoned"


def test_a_transfer_prepared_over_the_freight_limit_releases_its_hold(lab):
    a = lab.call(AGENT, action(CASE, lab.promo, AGENT, "transfer-inventory", "prepare",
                               dict(MOVE, units=700), f"{CASE}/prep/1"))       # 700 x $30 = $21,000
    assert not a.allowed and a.reasons == ["freightCostUSD 21000.0 exceeds limit 20000"]
    assert held(lab.estate) == 0


# ------------------------------------------------------------------ approvals
def test_level_3_needs_both_approvers(lab):
    prep, params = lab.prepare()
    lab.at(9, 1)
    one = lab.commit(prep, params, lab.both(prep, params)[:1])
    assert not one.allowed and one.reasons == ["approval from merchandising-approver is required at Level 3"]
    lab.at(9, 5)
    both = lab.commit(prep, params, lab.both(prep, params))
    assert both.allowed and both.outcome == "committed" and both.result["transfer"] == "TR-00001"


def test_an_approval_is_bound_to_its_preparation_and_parameters(lab):
    prep, params = lab.prepare()
    other = lab.approve("elena.ruiz", "merchandising-approver", prep, dict(params, units=400))
    tom = lab.approve("tom.becker", "transportation-approver", prep, params)
    a = lab.commit(prep, params, [tom, other])
    assert not a.allowed and "different case, preparation or parameters" in a.reasons[0]


def test_an_approver_must_hold_the_role_and_one_person_cannot_approve_twice(lab):
    prep, params = lab.prepare()
    sam = lab.approve("sam.okafor", "transportation-approver", prep, params)
    a = lab.commit(prep, params, [sam, lab.approve("elena.ruiz", "merchandising-approver", prep, params)])
    assert not a.allowed and a.reasons == ["sam.okafor does not hold the role transportation-approver"]
    marcus = [lab.approve("marcus.hale", "transportation-approver", prep, params),
              lab.approve("marcus.hale", "merchandising-approver", prep, params)]
    a = lab.commit(prep, params, marcus)
    assert not a.allowed and "marcus.hale has already approved this commit" in a.reasons[0]


def test_a_forged_approval_is_refused(lab):
    prep, params = lab.prepare()
    forged = approval_token("elena.ruiz", "merchandising-approver", CASE, "transfer-inventory", prep, params,
                            lab.now(), Keys(tasks=b"someone-else"))
    a = lab.commit(prep, params, [lab.both(prep, params)[0], forged])
    assert not a.allowed and "key that is not accepted" in a.reasons[0]


# ------------------------------------------------------------------ what the gateway looks up itself
def test_context_comes_from_the_context_service_not_the_caller(tmp_path):
    lab = Lab(tmp_path, context={CASE: {"inventoryConfidence": 0.6}})
    prep, params = lab.prepare()
    a = lab.commit(prep, params, lab.both(prep, params))
    assert not a.allowed and a.reasons == ["inventoryConfidence 0.6 is below the contract minimum 0.9"]
    assert lab.gate.ledger.entries()[-1]["context"] == {"inventoryConfidence": 0.6}


def test_no_context_service_means_no_commit(tmp_path):
    lab = Lab(tmp_path, context={})
    prep, params = lab.prepare()
    a = lab.commit(prep, params, lab.both(prep, params))
    assert not a.allowed and a.reasons == ["inventoryConfidence is missing from the context"]


def test_case_totals_come_from_the_ledger(lab):
    lab.at(6, 10, day=17)
    def order(n, quantity):
        p = lab.call(R_AGENT, action(RCASE, lab.replen, R_AGENT, "create-purchase-order", "prepare",
                                     dict(ORDER, quantity=quantity), f"{RCASE}/p/{n}"))
        assert p.allowed, p.reasons
        return lab.call(R_WORKFLOW, action(RCASE, lab.replen, R_WORKFLOW, "create-purchase-order", "commit",
                                           p.result["commitParameters"], f"{RCASE}/po/{n}",
                                           p.result["preparation"], f"{RCASE}/intent/{n}"))
    assert order(1, 100).allowed and order(2, 90).allowed                 # $25,000 + $22,500
    third = order(3, 20)                                                   # + $5,000 = $52,500
    assert not third.allowed
    assert third.reasons == ["case total orderValueUSD would be 52500, over the case limit 50000"]


def test_a_retry_is_replayed_not_refused_by_the_case_limit(lab):
    prep, params = lab.prepare()
    approvals = lab.both(prep, params)
    first = lab.commit(prep, params, approvals)
    second = lab.commit(prep, params, approvals)
    assert first.outcome == "committed" and second.outcome == "replayed"
    assert second.result["transfer"] == first.result["transfer"]
    assert lab.gate.case_totals(CASE, lab.gate.policy["DC-PROMO-REBAL"]) == {"freightCostUSD": 15000.0}


# ------------------------------------------------------------------ the switch
def test_only_a_named_person_can_suspend_and_suspension_stops_changes_not_reads(lab):
    refused = lab.gate.switch(person_token("sam.okafor", lab.now()), "DC-PROMO-REBAL", True, "testing")
    assert not refused.allowed and "does not hold the role suspend-decisions" in refused.reasons[0]
    assert lab.gate.switch(person_token("grace.lin", lab.now()), "DC-PROMO-REBAL", True, "controls review").allowed
    a = lab.call(AGENT, action(CASE, lab.promo, AGENT, "transfer-inventory", "prepare", MOVE, f"{CASE}/prep/1"))
    assert not a.allowed and a.reasons == ["DC-PROMO-REBAL is suspended: controls review"]
    read = lab.call(AGENT, action(CASE, lab.promo, AGENT, "get-on-hand-by-dc", "read", {"sku": "HOME-114"},
                                  f"{CASE}/read/1"))
    assert read.allowed
    lab.gate.switch(person_token("priya.nair", lab.now()), "DC-PROMO-REBAL", False, "review complete")
    assert lab.prepare()


# ------------------------------------------------------------------ the ledger
def test_every_prepare_commit_and_refusal_is_in_the_ledger_and_reads_are_not(lab):
    lab.call(AGENT, action(CASE, lab.promo, AGENT, "get-on-hand-by-dc", "read", {"sku": "HOME-114"}, f"{CASE}/read/1"))
    prep, params = lab.prepare()
    lab.commit(prep, params, lab.both(prep, params)[:1])
    lab.commit(prep, params, lab.both(prep, params))
    assert [e["outcome"] for e in lab.gate.ledger.entries()] == ["prepared", "refused", "authorized", "committed"]
    committed = lab.gate.ledger.entries()[-1]
    assert committed["approvals"] == [{"role": "transportation-approver", "by": "tom.becker"},
                                      {"role": "merchandising-approver", "by": "elena.ruiz"}]
    assert committed["contractVersion"] == "2.0.0" and committed["intentRef"] == f"{CASE}/intent/1"


def test_a_commit_is_authorized_in_the_ledger_before_the_business_changes(lab, monkeypatch):
    prep, params = lab.prepare()
    def ledger_down(entry):
        raise OSError("ledger unavailable")
    monkeypatch.setattr(lab.gate.ledger, "append", ledger_down)
    with pytest.raises(OSError):
        lab.commit(prep, params, lab.both(prep, params))
    assert lab.estate.conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 0
    assert held(lab.estate) == 500                         # still only held; it will expire


def test_an_altered_ledger_does_not_verify(lab):
    prep, params = lab.prepare()
    lab.commit(prep, params, lab.both(prep, params))
    assert verify_records(read_records(lab.ledger_path)) == []
    text = lab.ledger_path.read_text()
    lab.ledger_path.write_text(text.replace('\\"units\\":500', '\\"units\\":50', 1))
    assert verify_records(read_records(lab.ledger_path)) == ["record 1: hash does not match its contents"]


@pytest.mark.skipif(shutil.which("go") is None, reason="Go is not installed")
def test_the_go_ledger_service_verifies_a_ledger_the_gateway_wrote(tmp_path):
    lines = gw.demo(tmp_path / "ledger.jsonl")
    assert len(lines) == 11
    env = dict(os.environ, HARROWQUAY_PY_LEDGER=str(tmp_path / "ledger.jsonl"))
    out = subprocess.run(["go", "test", "-count=1", "-run", "TestAPythonLedgerVerifies", "-v", "."],
                         cwd=ROOT / "services/ledger", env=env, capture_output=True, text=True)
    assert out.returncode == 0 and "--- PASS: TestAPythonLedgerVerifies" in out.stdout, out.stdout + out.stderr


# ------------------------------------------------------------------ the policy, two implementations
CASES = json.loads((ROOT / "platform/policy/conformance.json").read_text())
DATA = json.loads((ROOT / "platform/policy/data.json").read_text())["harrowquay"]["contracts"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_the_reference_evaluator_passes_every_conformance_case(case):
    i = case["input"]
    verdict = decide(DATA[i["contract"]], i["request"], i["context"], i["caseTotals"])
    assert ("allow" if verdict.allow else "deny") == case["expect"]


@pytest.mark.skipif(shutil.which("opa") is None, reason="opa is not installed; run make policy-conformance where it is")
def test_opa_gives_the_same_answer_on_every_conformance_case():
    for case in CASES:
        out = subprocess.run(["opa", "eval", "--format", "json", "--data", str(ROOT / "platform/policy/harrowquay"),
                              "--data", str(ROOT / "platform/policy/data.json"), "--stdin-input",
                              "data.harrowquay.capability.allow"],
                             input=json.dumps(case["input"]), capture_output=True, text=True, check=True)
        allowed = json.loads(out.stdout)["result"][0]["expressions"][0]["value"]
        assert ("allow" if allowed else "deny") == case["expect"], case["name"]
