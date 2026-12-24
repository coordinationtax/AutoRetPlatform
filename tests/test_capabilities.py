"""Chapter 10: capabilities are business verbs on business nouns, and each class of call keeps its promise."""

import copy
import shutil
from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from harrowquay_estate.capture import EventLog, Relay
from harrowquay_estate.db import connect, events
from harrowquay_estate.domain import Estate
from harrowquay_estate.scenario import MONDAY
from harrowquay_estate.seed import seed
from harrowquay_tools import capabilities as capmod
from harrowquay_tools.capabilities import CapabilityError, CapabilityLayer
from harrowquay_tools.contract import policy_data
from harrowquay_tools.inventory import project, reconcile
from harrowquay_tools.policy import decide

ROOT = Path(__file__).resolve().parents[1]
CAPS, CMAP = capmod.load()
MOVE = {"sku": "HOME-114", "units": 500, "from": "DC-EAST", "to": "DC-CENTRAL", "service": "premium"}


@pytest.fixture
def lab(tmp_path):
    conn = connect(tmp_path / "estate.db")
    seed(conn)
    estate = Estate(conn)
    estate.clock.set(MONDAY.replace(hour=8, minute=33))
    relay = Relay(conn, EventLog(tmp_path / "topics"))
    relay.snapshot(estate.clock.now())
    return estate, CapabilityLayer(estate), relay


def stock(estate, location):
    return next(r for r in estate.inventory("HOME-114") if r["location"] == location)


def types_since(estate, seq):
    return [e["type"] for e in events(estate.conn, after=seq)]


def position(estate):
    return estate.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox").fetchone()[0]


# ------------------------------------------------------------------ the catalog
def test_the_catalog_is_consistent():
    assert capmod.check(CAPS, CMAP) == []


@pytest.mark.parametrize("change, message", [
    (lambda c: c["transfer-inventory"]["metadata"].update(name="move-inventory"), "file name and capability name"),
    (lambda c: c.update({"update-stock": dict(copy.deepcopy(c["get-on-hand-by-dc"]),
                                              metadata=dict(c["get-on-hand-by-dc"]["metadata"], name="update-stock"))}),
     "update is not an approved verb"),
    (lambda c: c["get-on-hand-by-dc"]["spec"]["classes"]["read"].update(effects="logs the request"),
     "a read must have no effects"),
    (lambda c: c["transfer-inventory"]["spec"]["classes"].pop("prepare"), "a commit needs a prepare"),
    (lambda c: c["transfer-inventory"]["spec"]["classes"]["commit"]["events"].append("retail.wms.stock.teleported"),
     "not in the truth catalog"),
    (lambda c: c["publish-delivery-promise"]["spec"]["classes"]["commit"]["steps"][0].update(compensate="none"),
     "must be declared irreversible"),
    (lambda c: c["transfer-inventory"]["spec"]["classes"]["commit"]["steps"].reverse(),
     "only the last step may lack a compensation"),
    (lambda c: c["transfer-inventory"]["spec"]["limitable"].append("sku"), "must be a number"),
])
def test_the_check_catches_badly_designed_capabilities(change, message):
    caps = copy.deepcopy(CAPS)
    change(caps)
    assert any(message in e for e in capmod.check(caps, CMAP))


def test_contracts_may_only_use_and_limit_what_capabilities_offer(tmp_path):
    shutil.copytree(ROOT / "decisions", tmp_path / "decisions")
    path = tmp_path / "decisions/promo-rebalance/contract.yaml"
    contract = yaml.safe_load(path.read_text())
    transfer = next(t for t in contract["spec"]["tools"] if t["capability"] == "transfer-inventory")
    transfer["limits"].pop("units")                               # an irreversible commit with a gap in its limits
    transfer["limits"]["sku"] = 1
    contract["spec"]["tools"].append({"capability": "request-shelf-check", "classes": ["recommend"]})
    path.write_text(yaml.safe_dump(contract))
    errors = capmod._check_contracts(CAPS, tmp_path)
    assert any("cannot be limited on sku" in e for e in errors)
    assert any("commits irreversibly, so it must be limited on units" in e for e in errors)
    assert any("request-shelf-check is planned, not active" in e for e in errors)


def test_the_map_must_match_the_contracts():
    cmap = copy.deepcopy(CMAP)
    cmap["decisions"][1]["capabilities"].remove("publish-delivery-promise")
    assert any("promo-rebalance lists" in e for e in capmod.check(CAPS, cmap))


def test_every_active_capability_is_implemented():
    active = {n for n, c in CAPS.items() if c["metadata"]["status"] == "active"}
    assert active == set(capmod.HANDLERS)


# ------------------------------------------------------------------ read
def test_a_read_changes_nothing(lab):
    estate, layer, _ = lab
    before = position(estate)
    assert layer.call("get-available-to-promise", "read", {"sku": "HOME-114", "channel": "web"}, "C1") \
        ["availableToPromise"] == 180
    assert position(estate) == before


def test_parameters_are_checked_before_anything_happens(lab):
    _, layer, _ = lab
    with pytest.raises(CapabilityError) as e:
        layer.call("transfer-inventory", "prepare", dict(MOVE, units=0), "C1")
    assert e.value.code == "invalid-parameters"
    with pytest.raises(CapabilityError, match="has no read class"):
        layer.call("transfer-inventory", "read", MOVE, "C1")


# ------------------------------------------------------------------ prepare and commit
def test_prepare_holds_and_quotes_and_returns_what_to_commit(lab):
    estate, layer, _ = lab
    seq = position(estate)
    prep = layer.call("transfer-inventory", "prepare", MOVE, "C1")
    assert prep["commitParameters"]["freightCostUSD"] == 15000          # 500 units at $30 premium
    assert stock(estate, "DC-EAST")["held"] == 500
    assert types_since(estate, seq) == ["retail.wms.stock.held"]
    assert prep["expiresAt"] == MONDAY.replace(hour=10, minute=33).isoformat()


def test_commit_needs_a_key_and_a_matching_preparation(lab):
    estate, layer, _ = lab
    prep = layer.call("transfer-inventory", "prepare", MOVE, "C1")
    params = prep["commitParameters"]
    with pytest.raises(CapabilityError, match="idempotency key"):
        layer.call("transfer-inventory", "commit", params, "C1", prep["preparation"])
    with pytest.raises(CapabilityError, match="needs a preparation"):
        layer.call("transfer-inventory", "commit", params, "C1", None, "K1")
    with pytest.raises(CapabilityError, match="needs a preparation"):
        layer.call("transfer-inventory", "commit", params, "OTHER-CASE", prep["preparation"], "K1")
    with pytest.raises(CapabilityError, match="differ from what was prepared"):
        layer.call("transfer-inventory", "commit", dict(params, units=600), "C1", prep["preparation"], "K1")


def test_commit_books_then_ships_and_happens_once(lab):
    estate, layer, relay = lab
    prep = layer.call("transfer-inventory", "prepare", MOVE, "C1")
    seq = position(estate)
    first = layer.call("transfer-inventory", "commit", prep["commitParameters"], "C1", prep["preparation"], "C1/transfer/1")
    assert types_since(estate, seq) == ["retail.tms.booking.created", "retail.wms.stock.released",
                                        "retail.wms.transfer.shipped"]
    again = layer.call("transfer-inventory", "commit", prep["commitParameters"], "C1", prep["preparation"], "C1/transfer/1")
    assert again["replayed"] and again["transfer"] == first["transfer"]
    assert estate.conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 1
    assert (stock(estate, "DC-EAST")["onHand"], stock(estate, "DC-EAST")["held"]) == (400, 0)
    relay.poll()
    assert reconcile(project(relay.log.all_events()), estate.conn) == []


def test_one_key_cannot_be_reused_for_a_different_request(lab):
    _, layer, _ = lab
    prep = layer.call("transfer-inventory", "prepare", MOVE, "C1")
    layer.call("transfer-inventory", "commit", prep["commitParameters"], "C1", prep["preparation"], "K1")
    prep2 = layer.call("transfer-inventory", "prepare", dict(MOVE, units=100), "C1")
    with pytest.raises(CapabilityError, match="used for a different request"):
        layer.call("transfer-inventory", "commit", prep2["commitParameters"], "C1", prep2["preparation"], "K1")


def test_an_expired_preparation_is_released_and_cannot_be_committed(lab):
    estate, layer, relay = lab
    prep = layer.call("transfer-inventory", "prepare", MOVE, "C1")
    estate.clock.advance(hours=2)
    seq = position(estate)
    assert layer.sweep() == [prep["preparation"]]
    assert stock(estate, "DC-EAST")["held"] == 0
    assert types_since(estate, seq) == ["retail.wms.stock.released"]
    with pytest.raises(CapabilityError, match="is expired"):
        layer.call("transfer-inventory", "commit", prep["commitParameters"], "C1", prep["preparation"], "K1")
    relay.poll()
    assert reconcile(project(relay.log.all_events()), estate.conn) == []


def test_a_failed_last_step_compensates_the_first(lab):
    estate, layer, relay = lab
    prep = layer.call("transfer-inventory", "prepare", MOVE, "C1")
    estate.release_hold("HOME-114", "DC-EAST", 500, "released by hand")      # someone undoes the hold
    seq = position(estate)
    with pytest.raises(CapabilityError) as e:
        layer.call("transfer-inventory", "commit", prep["commitParameters"], "C1", prep["preparation"], "K1")
    assert e.value.code == "compensated"
    assert types_since(estate, seq) == ["retail.tms.booking.created", "retail.tms.booking.cancelled"]
    assert estate.conn.execute("SELECT status FROM bookings").fetchone()[0] == "cancelled"
    assert estate.conn.execute("SELECT COUNT(*) FROM transfers").fetchone()[0] == 0
    relay.poll()
    assert reconcile(project(relay.log.all_events()), estate.conn) == []


def test_a_delivery_promise_remembers_what_it_replaced(lab):
    estate, layer, _ = lab
    p = {"sku": "HOME-114", "channel": "web", "extendDays": 2}
    prep = layer.call("publish-delivery-promise", "prepare", p, "C1")
    assert prep["detail"] == {"previousExtendDays": 0, "proposedExtendDays": 2}
    assert estate.delivery_promise("HOME-114", "web")["extendDays"] == 0       # prepare published nothing
    done = layer.call("publish-delivery-promise", "commit", prep["commitParameters"], "C1", prep["preparation"], "K2")
    assert done["extendDays"] == 2 and done["previousExtendDays"] == 0


def test_a_purchase_order_is_priced_at_prepare_and_policed_on_its_value(lab):
    estate, layer, _ = lab
    contract = yaml.safe_load((ROOT / "decisions/replenishment-release/contract.yaml").read_text())
    data = policy_data(contract)
    small = layer.call("create-purchase-order", "prepare",
                       {"supplier": "SUP-HOME-03", "sku": "HOME-114", "quantity": 500, "destination": "DC-CENTRAL"}, "R1")
    big = layer.call("create-purchase-order", "prepare",
                     {"supplier": "SUP-HOME-03", "sku": "HOME-114", "quantity": 1000, "destination": "DC-CENTRAL"}, "R1")
    assert (small["commitParameters"]["orderValueUSD"], big["commitParameters"]["orderValueUSD"]) == (13500, 27000)
    assert small["detail"]["due"] == "2026-06-22"                            # 21 days' lead time
    request = lambda prep: {"metadata": {"contractVersion": contract["metadata"]["version"]},
                            "spec": {"capability": "create-purchase-order", "class": "commit",
                                     "parameters": prep["commitParameters"], "intentRef": "R1/intent/1"}}
    context = {"forecastConfidence": 0.9}
    assert decide(data, request(small), context, {}).allow
    refused = decide(data, request(big), context, {})
    assert not refused.allow and "orderValueUSD 27000" in refused.reasons[0]
    po = layer.call("create-purchase-order", "commit", small["commitParameters"], "R1", small["preparation"], "K3")
    assert po["due"] == "2026-06-22" and po["orderValueUSD"] == 13500
