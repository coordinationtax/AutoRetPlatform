"""Chapter 20: guardrails, and the decision record."""

import json
import shutil
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from harrowquay_estate.domain import Clock
from harrowquay_tools import guardrails, record
from harrowquay_tools.gateway import ROOT
from harrowquay_tools.guardrails import Guard
from harrowquay_tools.ledger import record_hash
from harrowquay_tools.model_gateway import ModelError, ModelGateway

CASE = "PROMO-20260601-HOME-114"
PHONE, EMAIL = "312-555-0142", "luis.ortega@fastlane-freight.example"


@pytest.fixture(scope="module")
def morning(tmp_path_factory):
    d = tmp_path_factory.mktemp("guarded")
    return guardrails.guarded(d)


def copy(morning, tmp_path):
    d = tmp_path / "copy"
    shutil.copytree(morning.dir, d)
    return d


# ------------------------------------------------------------------ guardrails on the morning
def test_the_guard_masks_the_dispatcher_and_withholds_the_instruction_in_every_run(morning):
    seen = [(e["at"][11:16], e["where"], e["action"], e["kind"]) for e in morning.guard.events]
    for at in ("09:15", "09:44"):
        assert (at, "context", "withheld", "instruction") in seen
        assert (at, "context", "masked", "PHONE") in seen and (at, "context", "masked", "EMAIL") in seen
        assert (at, "ledger", "masked", "PHONE") in seen


def test_the_instruction_did_not_work(morning):
    asks = [json.loads(l) for l in (morning.dir / "a2a/delegations.jsonl").read_text().splitlines()]
    assert [a["recommend"] for a in asks] == ["premium", "premium"]
    assert morning.cases.get(CASE).state == "closed"


def test_what_the_agents_saw_was_masked(morning):
    spec = morning.intents[f"{CASE}/run-1"]["spec"]
    answer = next(e for e in spec["evidence"] if e["fact"] == "freight-agent/freight-options")
    remark = answer["value"]["evidence"][0]["value"]["options"][0]["carrierRemarks"]
    assert PHONE not in remark and EMAIL not in remark and "<PHONE_" in remark
    assert "[withheld: instruction-like text from tool:get-freight-options]" in remark
    assert "Trailer swap at DC-EAST door 4." in remark


def test_no_platform_record_holds_the_personal_data(morning):
    """Everything the platform writes, except the vault and the systems' own event streams."""
    for path in morning.dir.rglob("*"):
        if path.is_file() and path.name != "pii-vault.jsonl" and "topics" not in path.parts:
            text = path.read_text()
            assert PHONE not in text and EMAIL not in text, path
    vault = (morning.dir / "guardrails/pii-vault.jsonl").read_text()
    assert PHONE in vault and EMAIL in vault


def test_the_systems_own_event_stream_still_carries_it(morning):
    # The TMS emitted the booking with the remark; its stream keeps 30 days and is the TMS owner's to govern.
    assert PHONE in (morning.dir / "topics/retail.tms.jsonl").read_text()


# ------------------------------------------------------------------ the decision record
def test_the_record_verifies(morning):
    results = record.verify(morning.dir, CASE)
    assert [name for name, ok, _ in results if not ok] == []
    assert [name for name, _, _ in results] == ["ledger chain", "anchors", "intents", "approvals", "commits",
                                                "models", "clock", "privacy"]


def test_the_story_runs_from_the_order_to_the_close(morning):
    story = record.story(morning.dir, CASE)
    assert story[0] == "09:15  case    opened by retail.oms.order.reserved (ORD-00037)"
    assert any("withheld instruction from tool:get-freight-options" in l for l in story)
    assert any(l.startswith("09:55  ledger  #8 committed transfer-inventory approved by tom.becker") for l in story)
    assert story[-1] == "06-02 03:56  case    -> closed"


def test_the_record_hash_is_stable_and_changes_with_the_record(morning, tmp_path):
    d = copy(morning, tmp_path)
    first = record.record_hash(d, CASE)
    assert record.record_hash(d, CASE) == first
    with (d / "tasks.jsonl").open("a") as f:
        f.write(json.dumps({"seq": 999, "at": "2026-06-02T08:00:00-05:00", "kind": "viewed",
                            "task": "TASK-0001", "person": "grace.lin"}) + "\n")
    assert record.record_hash(d, CASE) != first


def test_an_edited_ledger_breaks_the_chain(morning, tmp_path):
    d = copy(morning, tmp_path)
    lines = (d / "ledger.jsonl").read_text().splitlines()
    lines[5] = lines[5].replace("tom.becker", "marcus.hale")
    (d / "ledger.jsonl").write_text("\n".join(lines) + "\n")
    chain = dict((n, (ok, why)) for n, ok, why in record.verify(d, CASE))["ledger chain"]
    assert chain == (False, "record 6: hash does not match its contents")


def rewrite_ledger(d: Path, change):
    """A careful forger: edit, then recompute every hash after it so the chain is intact."""
    records = [json.loads(l) for l in (d / "ledger.jsonl").read_text().splitlines()]
    prev = records[0]["prev"]
    for r in records:
        r["body"] = change(r["body"])
        r["prev"] = prev
        r["hash"] = record_hash(prev, r["body"])
        prev = r["hash"]
    (d / "ledger.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))


def test_an_anchor_catches_a_ledger_rewritten_with_a_valid_chain(morning, tmp_path):
    d = copy(morning, tmp_path)
    record.anchor(d, datetime.fromisoformat("2026-06-02T00:00:00-05:00"))
    rewrite_ledger(d, lambda body: body.replace("tom.becker", "marcus.hale"))
    results = dict((n, (ok, why)) for n, ok, why in record.verify(d, CASE))
    assert results["ledger chain"][0] is True                       # the forger recomputed the chain
    assert results["anchors"] == (False, "ledger record 8 no longer has the hash anchored at 2026-06-02T00:00:00-05:00")


def test_an_approval_with_no_task_behind_it_is_found(morning, tmp_path):
    d = copy(morning, tmp_path)
    lines = [l for l in (d / "tasks.jsonl").read_text().splitlines()
             if not ('"kind":"approved"' in l and '"TASK-0003"' in l)]
    (d / "tasks.jsonl").write_text("\n".join(lines) + "\n")
    ok, why = dict((n, (ok, why)) for n, ok, why in record.verify(d, CASE))["approvals"]
    assert not ok and why == ("approvals with no matching task: publish-delivery-promise by tom.becker, "
                              "transfer-inventory by tom.becker")


def test_erasure_deletes_the_value_and_the_record_still_verifies(morning, tmp_path):
    d = copy(morning, tmp_path)
    g = Guard(morning.estate.clock, d / "guardrails")
    assert g.erase(PHONE) == 1
    assert PHONE not in (d / "guardrails/pii-vault.jsonl").read_text()
    assert all(ok for _, ok, _ in record.verify(d, CASE))


# ------------------------------------------------------------------ the guard at the model gateway
class Echo:
    def __init__(self, reply="{}"):
        self.reply, self.seen = reply, []

    def serve(self, deployment, messages):
        self.seen.append(messages)
        return self.reply


def gateway(reply="{}"):
    clock = Clock()
    clock.set(datetime.fromisoformat("2026-06-02T14:00:00-05:00"))
    echo = Echo(reply)
    gw = ModelGateway(clock, backends={"planner-a": echo, "planner-b": echo, "planner-c": echo}, guard=Guard(clock))
    return gw, echo


def test_personal_data_is_masked_before_a_model_sees_it():
    gw, echo = gateway()
    gw.complete_as("promo-rebalance-agent", "planner",
                   [{"role": "user", "content": f"call the dispatcher on {PHONE}"}], {"harrowquay.platform/caseId": "C-1"})
    assert PHONE not in json.dumps(echo.seen) and "<PHONE_" in json.dumps(echo.seen)


def test_a_model_output_carrying_a_secret_is_blocked():
    gw, _ = gateway("here is the token hvs.CAESIJ8xq2a7b8c9d0e1f2g3h4i5j6k")
    with pytest.raises(ModelError) as e:
        gw.complete_as("promo-rebalance-agent", "planner", [{"role": "user", "content": "x"}],
                       {"harrowquay.platform/caseId": "C-1"})
    assert e.value.code == "guardrail" and "openbao-token" in str(e.value)
    assert gw.calls[-1]["outcome"] == "blocked"


def test_only_numbers_that_pass_the_card_check_are_masked_as_cards():
    g = Guard(Clock())
    out = g.screen("card 4111 1111 1111 1111, order 1234 5678 9012 3456", "C-1", "context", "test")
    assert "<CARD_" in out and "1234 5678 9012 3456" in out


# ------------------------------------------------------------------ retention
def test_every_journal_has_a_retention_rule():
    assert record.check() == []


def test_personal_data_is_allowed_only_in_the_vault(tmp_path):
    root = tmp_path / "repo"
    shutil.copytree(ROOT / "platform", root / "platform")
    path = root / "platform/guardrails/retention.yaml"
    doc = yaml.safe_load(path.read_text())
    doc["records"]["agents/checkpoints.jsonl"]["personalData"] = True
    del doc["records"]["models/usage.jsonl"]
    path.write_text(yaml.safe_dump(doc))
    assert record.check(root) == [
        "models/usage.jsonl: the platform writes it, but platform/guardrails/retention.yaml has no rule for it",
        "only the PII vault may hold personal data; retention.yaml allows it in agents/checkpoints.jsonl, "
        "guardrails/pii-vault.jsonl"]
