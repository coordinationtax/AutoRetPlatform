"""Chapter 4: the simulated estate enforces the business rules the platform must never bypass."""

import io
import json

import pytest

from harrowquay_estate.api import make_app
from harrowquay_estate.db import Clock, connect, events
from harrowquay_estate.domain import DomainError, Estate
from harrowquay_estate.scenario import MONDAY, monday_promotion
from harrowquay_estate.seed import seed


@pytest.fixture
def estate():
    conn = connect()
    seed(conn)
    return Estate(conn, Clock(MONDAY))


def call(app, method, path, body=None):
    data = json.dumps(body).encode() if body is not None else b""
    environ = {"REQUEST_METHOD": method, "PATH_INFO": path.split("?")[0],
               "QUERY_STRING": path.split("?")[1] if "?" in path else "",
               "CONTENT_LENGTH": str(len(data)), "wsgi.input": io.BytesIO(data)}
    captured = {}
    payload = b"".join(app(environ, lambda status, headers: captured.update(status=status)))
    return int(captured["status"].split()[0]), json.loads(payload)


# ------------------------------------------------------------------ seed
def test_seed_is_deterministic():
    a, b = connect(), connect()
    seed(a), seed(b)
    dump = lambda c: list(c.execute("SELECT * FROM stock ORDER BY sku, location").fetchall())
    assert [tuple(r) for r in dump(a)] == [tuple(r) for r in dump(b)]


def test_the_running_case_is_fixed(estate):
    by_dc = {r["location"]: r for r in estate.inventory("HOME-114")}
    assert by_dc["DC-CENTRAL"]["available"] == 180 and by_dc["DC-EAST"]["available"] == 900


def test_seeding_twice_is_refused(estate):
    with pytest.raises(RuntimeError):
        seed(estate.conn)


# ------------------------------------------------------------------ warehouse rules
def test_transfer_cannot_exceed_available(estate):
    with pytest.raises(DomainError) as e:
        estate.create_transfer("HOME-114", "DC-EAST", "DC-CENTRAL", 950)
    assert e.value.code == "insufficient-available"


def test_held_stock_cannot_move(estate):
    estate.hold("HOME-114", "DC-EAST", 100, "quality inspection")
    with pytest.raises(DomainError):
        estate.create_transfer("HOME-114", "DC-EAST", "DC-CENTRAL", 850)
    assert estate.create_transfer("HOME-114", "DC-EAST", "DC-CENTRAL", 800)["status"] == "in-transit"


def test_reserved_stock_cannot_move(estate):
    with pytest.raises(DomainError):
        estate.create_transfer("HOME-114", "DC-CENTRAL", "DC-EAST", 181)


def test_transfer_then_receipt_moves_stock(estate):
    t = estate.create_transfer("HOME-114", "DC-EAST", "DC-CENTRAL", 500, "BK-00001")
    estate.receive_transfer(t["transfer"])
    by_dc = {r["location"]: r for r in estate.inventory("HOME-114")}
    assert by_dc["DC-EAST"]["onHand"] == 400 and by_dc["DC-CENTRAL"]["onHand"] == 700
    with pytest.raises(DomainError):
        estate.receive_transfer(t["transfer"])


# ------------------------------------------------------------------ order management
def test_legacy_feed_counts_promised_units_but_atp_does_not(estate):
    assert estate.legacy_inventory_feed("HOME-114")["available"] == 1100
    assert estate.available_to_promise("HOME-114", "web")["availableToPromise"] == 180


def test_orders_beyond_atp_are_backordered(estate):
    assert estate.place_order("web", "HOME-114", 180)["status"] == "reserved"
    assert estate.place_order("web", "HOME-114", 1)["status"] == "backordered"


# ------------------------------------------------------------------ procurement
def test_only_approved_suppliers_can_supply(estate):
    with pytest.raises(DomainError) as e:
        estate.create_purchase_order("SUP-OUTDOOR-07", "HOME-114", 100, "DC-CENTRAL", "2026-06-20")
    assert e.value.code == "supplier-not-approved"


def test_the_patio_order_is_valid_to_the_procurement_system(estate):
    """The system of record would have accepted it: the limit was never its job."""
    po = estate.create_purchase_order("SUP-OUTDOOR-07", "PATIO-SET-4", 1520, "DC-CENTRAL", "2026-07-05")
    assert po["valueUSD"] == 380000.0


# ------------------------------------------------------------------ transportation
def test_contract_freight_waits_for_the_booked_dock(estate):
    estate.clock.set(MONDAY.replace(hour=9, minute=5))
    q = estate.quote("DC-EAST", "DC-CENTRAL", 500, "contract")
    assert q["costUSD"] == 5250.0 and q["eta"].startswith("2026-06-04T07:00")


def test_premium_freight_costs_almost_three_times_and_arrives_tomorrow(estate):
    estate.clock.set(MONDAY.replace(hour=9, minute=5))
    q = estate.quote("DC-EAST", "DC-CENTRAL", 500, "premium")
    assert q["costUSD"] == 15000.0 and q["eta"].startswith("2026-06-02T03:05")


# ------------------------------------------------------------------ the outbox
def test_every_commit_writes_one_event_in_the_same_transaction(estate):
    estate.create_transfer("HOME-114", "DC-EAST", "DC-CENTRAL", 500)
    [event] = events(estate.conn)
    assert event["type"] == "retail.wms.transfer.shipped" and event["specversion"] == "1.0"


def test_a_refused_change_writes_no_event(estate):
    with pytest.raises(DomainError):
        estate.create_transfer("HOME-114", "DC-EAST", "DC-CENTRAL", 5000)
    assert events(estate.conn) == []


# ------------------------------------------------------------------ the Monday scenario
def test_monday_reproduces_the_case(estate):
    result = monday_promotion(estate)
    assert result["orders"]["reserved"]["units"] == 180
    assert result["orders"]["backordered"]["orders"] > 0
    assert result["availableToPromiseWeb"] == 0
    assert result["legacyFeedAtNoon"] == 1100
    types = [e["type"] for e in events(estate.conn)]
    assert "retail.procurement.po.short-confirmed" in types


def test_monday_is_deterministic():
    runs = []
    for _ in range(2):
        conn = connect()
        seed(conn)
        monday_promotion(Estate(conn, Clock()))
        runs.append([(e["type"], e["time"], e["data"]) for e in events(conn)])
    assert runs[0] == runs[1]


# ------------------------------------------------------------------ the API
def test_api_reads_and_refuses_like_the_domain(estate):
    app = make_app(estate)
    assert call(app, "GET", "/healthz") == (200, {"status": "ok"})
    status, body = call(app, "GET", "/oms/available-to-promise/HOME-114?channel=web")
    assert status == 200 and body["availableToPromise"] == 180
    status, body = call(app, "POST", "/wms/transfers", {"sku": "HOME-114", "from": "DC-EAST", "to": "DC-CENTRAL", "units": 950})
    assert status == 409 and body["error"] == "insufficient-available"
    status, body = call(app, "POST", "/wms/transfers", {"sku": "HOME-114", "from": "DC-EAST"})
    assert status == 400 and body["error"] == "missing-fields"
    assert call(app, "GET", "/nowhere")[0] == 404
