"""Chapter 9: the context service assembles trustworthy facts, and knows when they stop being true."""

from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from harrowquay_estate.capture import EventLog, Relay
from harrowquay_estate.db import connect as estate_connect
from harrowquay_estate.domain import Estate
from harrowquay_estate.scenario import MONDAY, MondayReplay, monday_steps
from harrowquay_estate.seed import seed
from harrowquay_tools import lake as lakehouse
from harrowquay_tools.context import ContextError, ContextService, bm25, check, load_documents
from harrowquay_tools.contract import conformance_cases, policy_data
from harrowquay_tools.memory import Memory, MemoryError
from harrowquay_tools.policy import decide
from harrowquay_tools.semantic import load_models

ROOT = Path(__file__).resolve().parents[1]
CONTRACT = yaml.safe_load((ROOT / "decisions/promo-rebalance/contract.yaml").read_text())
REQUIREMENT = yaml.safe_load((ROOT / "decisions/promo-rebalance/requirement.yaml").read_text())
REPLEN_CONTRACT = yaml.safe_load((ROOT / "decisions/replenishment-release/contract.yaml").read_text())
REPLEN_REQUIREMENT = yaml.safe_load((ROOT / "decisions/replenishment-release/requirement.yaml").read_text())
QUESTION = "premium freight short-ship promotion delivery promise"


class Monday:
    """A live estate you can stop at any minute of Monday morning."""

    def __init__(self, tmp_path, with_lake=False):
        self.conn = estate_connect(tmp_path / "estate.db")
        seed(self.conn)
        self.estate = Estate(self.conn)
        self.lake = None
        if with_lake:                                  # the full morning's history, read as of each moment
            relay = Relay(self.conn, EventLog(tmp_path / "topics"))
            relay.snapshot(MONDAY)
            for _ in monday_steps(self.estate):
                pass
            relay.poll()
            self.lake = lakehouse.connect(tmp_path / "lake.db")
            lakehouse.load_raw(self.lake, tmp_path / "topics")
            lakehouse.load_master(self.lake, tmp_path / "estate.db", load_models())
            lakehouse.build_models(self.lake, load_models())
            self.conn = estate_connect(tmp_path / "estate2.db")
            seed(self.conn)
            self.estate = Estate(self.conn)
        self.replay = MondayReplay(self.estate)
        self.service = ContextService(self.estate, self.lake)

    def until(self, hh: int, mm: int):
        return self.replay.at(hh, mm)

    def package(self, extra=(), memory=None):
        return self.service.assemble("CASE-1", CONTRACT, REQUIREMENT, {"sku": "HOME-114"}, list(extra), QUESTION,
                                     memory)


@pytest.fixture
def monday(tmp_path):
    return Monday(tmp_path)


def fact(package, name):
    return next(f for f in package.facts if f.fact == name)


# ------------------------------------------------------------------ assembling
def test_the_package_has_every_required_fact_with_its_source_and_truth(monday):
    monday.until(8, 25)
    p = monday.package()
    assert [f.fact for f in p.facts] == [c["fact"] for c in REQUIREMENT["spec"]["context"]]
    assert fact(p, "available-to-promise-by-location").value == {"web": 158, "location": "DC-CENTRAL"}
    assert {f.truth for f in p.facts} == {"transactional"}
    assert all(f.asOf == monday.estate.clock.now() for f in p.facts)
    assert p.policy_context() == {"inventoryConfidence": 0.97}
    assert p.complete()


def test_an_unconfirmed_purchase_order_is_trusted_less(monday):
    monday.until(8, 25)
    po = fact(monday.package(), "supplier-commitment-open-po")
    assert po.confidence == 0.6 and po.notes == ["PO-07781 is open"]


def test_the_legacy_feed_cannot_be_served(monday):
    monday.until(8, 25)
    with pytest.raises(ContextError, match="not in the fact catalog"):
        monday.service.read("legacy-inventory-feed", {"sku": "HOME-114"})
    p = monday.package(extra=["legacy-inventory-feed"])
    assert p.gaps and not p.complete()


def test_a_stale_package_fails_the_contract_minimum(monday):
    monday.until(8, 25)
    p = monday.package()
    monday.until(9, 5)
    assert p.policy_context(monday.estate.clock.now()) == {"inventoryConfidence": 0.0}
    assert not p.complete(monday.estate.clock.now())


def test_the_gateway_checks_the_package_at_commit(monday):
    data = policy_data(CONTRACT)
    case = next(c for c in conformance_cases(CONTRACT) if c["expect"] == "allow"
                and c["input"]["request"]["spec"]["class"] == "commit")
    request, totals = case["input"]["request"], case["input"]["caseTotals"]
    monday.until(8, 25)
    p = monday.package()
    assert decide(data, request, p.policy_context(), totals).allow
    monday.until(9, 5)
    stale = decide(data, request, p.policy_context(monday.estate.clock.now()), totals)
    assert not stale.allow and any("below the contract minimum" in r for r in stale.reasons)


# ------------------------------------------------------------------ revalidation
def test_revalidation_rereads_stale_facts_and_flags_a_material_change(monday):
    monday.until(8, 25)
    p = monday.package()
    monday.until(9, 5)
    fresh, changes = monday.service.revalidate(p)
    atp = next(c for c in changes if c["fact"] == "available-to-promise-by-location")
    assert (atp["before"]["web"], atp["after"]["web"], atp["material"]) == (158, 116, True)
    assert fresh.complete()


def test_an_event_invalidates_a_fact_before_its_maximum_age(monday):
    monday.until(8, 25)
    p = monday.package()
    monday.until(9, 45)                       # the purchase order fact may be four hours old, but...
    _, changes = monday.service.revalidate(p)
    po = next(c for c in changes if c["fact"] == "supplier-commitment-open-po")
    assert po["reason"].startswith("retail.procurement.po.short-confirmed")
    assert po["after"][0]["confirmed"] == 1800 and po["material"]


def test_nothing_changed_means_nothing_reread(monday):
    monday.until(8, 25)
    p = monday.package()
    _, changes = monday.service.revalidate(p)
    assert changes == []


# ------------------------------------------------------------------ history and guidance
def test_history_is_bounded_by_the_clock_and_loses_confidence_when_it_lags(tmp_path):
    m = Monday(tmp_path, with_lake=True)
    m.until(9, 0)
    demand = m.service.read("demand-since-open", {"sku": "HOME-114"})
    assert demand.value["units_demanded"] < 242 and demand.confidence == 0.95
    m.estate.clock.set(MONDAY.replace(hour=12, minute=30))
    late = m.service.read("demand-since-open", {"sku": "HOME-114"})
    assert late.value == {"units_demanded": 242, "units_sold": 180, "units_backordered": 62}
    assert late.confidence < 0.95 and "lags the present" in late.notes[0]


def test_only_approved_documents_are_served_and_the_best_passage_comes_first(monday):
    monday.until(8, 25)
    guidance = monday.service.read("promotion-guidance", {"sku": "HOME-114"}, "premium freight approval")
    documents = [g["document"] for g in guidance.value]
    assert documents[0] == "premium-freight-policy.md"
    assert "premium-freight-policy-draft.md" not in documents
    assert any(d["status"] == "draft" for d in load_documents())


def test_bm25_prefers_rarer_terms():
    passages = [{"text": "freight freight freight", "document": "a", "passage": 1},
                {"text": "short-ship freight", "document": "b", "passage": 1}]
    assert bm25("short-ship", passages)[0][1]["document"] == "b"


# ------------------------------------------------------------------ memory
def test_memory_is_scoped_expiring_and_never_a_fact(monday, tmp_path):
    monday.until(8, 25)
    memory = Memory(tmp_path / "memory.db", monday.estate.clock)
    memory.remember("CASE-1", "DC-PROMO-REBAL", "case", "The planner prefers premium freight over a promise change")
    memory.remember("CASE-2", "DC-PROMO-REBAL", "case", "Another case's note")
    memory.remember("CASE-9", "DC-PROMO-REBAL", "decision", "East DC dock is slow on Mondays", timedelta(days=90))
    p = monday.package(memory=memory)
    notes = [n["note"] for n in p.notes]
    assert notes == ["The planner prefers premium freight over a promise change", "East DC dock is slow on Mondays"]
    assert all(n["truth"] == "memory" for n in p.notes)
    assert p.policy_context() == {"inventoryConfidence": 0.97}          # notes change no number
    decision_note = next(n for n in p.notes if n["scope"] == "decision")
    assert decision_note["expiresAt"] <= (monday.estate.clock.now() + timedelta(days=30)).isoformat()
    memory.close_case("CASE-1")
    assert [n["note"] for n in memory.recall("CASE-1", "DC-PROMO-REBAL")] == ["East DC dock is slow on Mondays"]
    monday.estate.clock.advance(days=31)
    assert memory.recall("CASE-9", "DC-PROMO-REBAL") == []
    assert memory.purge() == 3


@pytest.mark.parametrize("note, message", [
    ("Central has 157 units available", "inventory or quantity facts"),
    ("Call the planner on +1 312 555 0100", "contact details"),
    ("Email elena.ruiz@example.com before moving stock", "contact details"),
])
def test_memory_refuses_facts_and_contact_details(monday, tmp_path, note, message):
    memory = Memory(tmp_path / "memory.db", monday.estate.clock)
    with pytest.raises(MemoryError, match=message):
        memory.remember("CASE-1", "DC-PROMO-REBAL", "case", note)


# ------------------------------------------------------------------ the catalog
def test_the_fact_catalog_is_consistent_and_reports_coverage():
    errors, coverage = check()
    assert errors == []
    assert any(line.startswith("promo-rebalance") and "3 of 3" in line for line in coverage)
    assert any("demand-forecast-by-sku" in line for line in coverage)


def test_a_decision_without_its_facts_is_not_complete(monday):
    monday.until(8, 25)
    p = monday.service.assemble("CASE-R", REPLEN_CONTRACT, REPLEN_REQUIREMENT, {"sku": "PATIO-SET-4"})
    assert len(p.gaps) == 2 and not p.complete()
    assert p.minimums()[0] == {"name": "forecastConfidence", "required": 0.8, "actual": None, "met": False}
