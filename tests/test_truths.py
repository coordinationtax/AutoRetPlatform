"""Chapter 7: three truths, change capture and the inventory-state model."""

import random
import re
from pathlib import Path

import pytest
import yaml

from harrowquay_estate.capture import EventLog, Relay, topic_for
from harrowquay_estate.db import connect, events as outbox_events
from harrowquay_estate.domain import Estate
from harrowquay_estate.scenario import MONDAY, monday_promotion
from harrowquay_estate.seed import seed
from harrowquay_tools import truths
from harrowquay_tools.blueprint import DEFAULT_BLUEPRINT, load
from harrowquay_tools.inventory import (InventoryState, ProjectionError, compare, project, reconcile)

ROOT = Path(__file__).resolve().parents[1]
NOON = MONDAY.replace(hour=12)


def monday(tmp_path, extra=True):
    """Seed, snapshot at 8:00, replay Monday, optionally exercise every other kind of event, stream."""
    conn = connect(tmp_path / "estate.db")
    seed(conn)
    estate = Estate(conn)
    relay = Relay(conn, EventLog(tmp_path / "topics"))
    relay.snapshot(MONDAY)
    monday_promotion(estate)
    if extra:
        estate.clock.set(NOON.replace(minute=5))
        estate.hold("HOME-114", "DC-EAST", 50, "quality check")
        booking = estate.book("DC-EAST", "DC-CENTRAL", 500, "premium")
        transfer = estate.create_transfer("HOME-114", "DC-EAST", "DC-CENTRAL", 500, booking["booking"])
        estate.create_transfer("HOME-114", "DC-EAST", "DC-WEST", 100)
        estate.clock.advance(hours=18)
        estate.receive_transfer(transfer["transfer"])
        supplier = conn.execute("SELECT supplier, sku FROM supplier_items LIMIT 1").fetchone()
        estate.create_purchase_order(supplier["supplier"], supplier["sku"], 40, "DC-WEST", "2026-06-20")
    relay.poll()
    return conn, relay


@pytest.fixture
def run(tmp_path):
    return monday(tmp_path)


# ------------------------------------------------------------------ the inventory-state model
def test_projection_matches_the_warehouse_after_every_kind_of_event(run):
    conn, relay = run
    state = project(relay.log.all_events())
    assert reconcile(state, conn) == []
    central = state.positions[("HOME-114", "DC-CENTRAL")]
    west = state.positions[("HOME-114", "DC-WEST")]
    assert central.onHand == 700 and central.inTransit == 0          # 500 received
    assert west.inTransit == 100                                      # shipped, not received
    assert state.positions[("HOME-114", "DC-EAST")].held == 50


def test_monday_at_noon_and_at_nine(tmp_path):
    conn, relay = monday(tmp_path, extra=False)
    events = relay.log.all_events()
    noon = project(events).positions[("HOME-114", "DC-CENTRAL")]
    nine = project(events, MONDAY.replace(hour=9)).positions[("HOME-114", "DC-CENTRAL")]
    assert (noon.reserved, noon.available, noon.onOrder) == (200, 0, 1800)
    assert (nine.reserved, nine.available, nine.onOrder) == (82, 118, 3000)
    assert project(events).backordered[("HOME-114", "DC-CENTRAL")] == 62


def test_the_order_of_arrival_does_not_matter(run):
    _, relay = run
    events = relay.log.all_events()
    snapshots = [e for e in events if e["type"].endswith(".snapshot")]
    deltas = [e for e in events if not e["type"].endswith(".snapshot")]
    expected = {k: v.as_dict() for k, v in project(events).positions.items()}
    for seed_value in range(5):
        shuffled = deltas[:]
        random.Random(seed_value).shuffle(shuffled)
        state = InventoryState()
        for e in snapshots + shuffled:
            state.apply(e)
        assert {k: v.as_dict() for k, v in state.positions.items()} == expected


def test_the_same_event_twice_changes_nothing(run):
    conn, relay = run
    state = project(relay.log.all_events())
    assert all(state.apply(e) is False for e in relay.log.all_events())
    assert reconcile(state, conn) == []


def test_a_change_before_any_snapshot_is_refused(run):
    _, relay = run
    delta = next(e for e in relay.log.all_events() if not e["type"].endswith(".snapshot"))
    with pytest.raises(ProjectionError, match="before any snapshot"):
        InventoryState().apply(delta)


def test_history_before_the_snapshot_is_not_invented(run):
    _, relay = run
    with pytest.raises(ProjectionError, match="history before it"):
        project(relay.log.all_events(), MONDAY.replace(hour=7))


# ------------------------------------------------------------------ change capture
def test_snapshot_is_taken_once_and_streaming_resumes_from_the_offset(tmp_path):
    conn, relay = monday(tmp_path, extra=False)
    assert relay.snapshot(NOON) == 0
    assert relay.poll() == 0
    Estate(conn).place_order("web", "HOME-114", 1)
    assert relay.poll() == 1


def test_a_crash_before_commit_redelivers_and_the_projection_still_agrees(tmp_path):
    conn, relay = monday(tmp_path, extra=False)
    estate = Estate(conn)
    for _ in range(3):
        estate.place_order("web", "KITCH-001", 1)
    assert relay.poll(commit=False) == 3       # published, then crashed before saving the offset
    assert relay.poll() == 3                   # restart: the same three again
    events = relay.log.all_events()
    assert len(events) - len({e["id"] for e in events}) == 3
    assert reconcile(project(events), conn) == []


def test_events_already_inside_the_snapshot_are_skipped(tmp_path):
    conn = connect(tmp_path / "estate.db")
    seed(conn)
    estate = Estate(conn)
    estate.clock.set(MONDAY)
    estate.place_order("web", "HOME-114", 5)                # before the snapshot
    relay = Relay(conn, EventLog(tmp_path / "topics"))
    relay.snapshot(MONDAY.replace(minute=1))
    relay.log.append("retail.oms", "replayed", outbox_events(conn)[0])   # a late copy of the earlier order
    estate.place_order("web", "HOME-114", 2)                # after it
    relay.poll()
    state = project(relay.log.all_events())
    assert reconcile(state, conn) == []
    assert state.positions[("HOME-114", "DC-CENTRAL")].reserved == 27


def test_events_route_to_one_topic_per_domain(run):
    conn, relay = run
    assert relay.log.topics() == ["retail.oms", "retail.procurement", "retail.tms", "retail.wms"]
    for row in conn.execute("SELECT source, domain FROM outbox"):
        assert topic_for(row["source"]) == f"retail.{row['domain']}"


def test_the_legacy_feed_is_the_odd_one_out(tmp_path):
    conn, relay = monday(tmp_path, extra=False)
    lines = compare(project(relay.log.all_events()), conn, "HOME-114", "web")
    numbers = [int(re.search(r"\s(\d+)\s{3}", line).group(1)) for line in lines[1:]]
    assert numbers == [0, 0, 1100]


# ------------------------------------------------------------------ the truth catalog
CATALOG = truths.load()


def test_every_estate_table_has_exactly_one_truth():
    assert truths.check(CATALOG) == []


def test_every_event_the_estate_emits_has_a_topic(run):
    _, relay = run
    for event in relay.log.all_events():
        assert truths.topic_for_event(CATALOG, event["type"]) == topic_for(event["source"]), event["type"]


def test_generated_files_are_current():
    for name, text in truths.render(CATALOG).items():
        assert (ROOT / "platform/data" / name).read_text() == text, f"run make truths: {name} is stale"


def test_debezium_routes_by_domain_onto_the_catalog_topics():
    connector = truths.debezium_outbox(CATALOG)["spec"]["config"]
    assert connector["transforms.outbox.route.by.field"] == "domain"
    assert connector["transforms.outbox.route.topic.replacement"] == "retail.${routedByValue}"
    assert connector["table.include.list"] == "public.outbox"
    assert not any("password" in k and not str(v).startswith("${secrets:") for k, v in connector.items())


def test_generated_resources_land_in_the_planes_the_blueprint_assigns():
    namespaces = {p["id"]: p["namespace"] for p in load(DEFAULT_BLUEPRINT)["planes"]}
    components = {c["id"]: c for c in load(DEFAULT_BLUEPRINT)["components"]}
    assert {t["metadata"]["namespace"] for t in truths.kafka_topics(CATALOG)} == {
        namespaces[components["event-backbone"]["plane"]]}
    assert truths.debezium_outbox(CATALOG)["metadata"]["namespace"] == namespaces[components["change-capture"]["plane"]]


def test_the_history_query_uses_only_columns_and_types_that_exist():
    ddl = (ROOT / "platform/data/iceberg-tables.sql").read_text()
    columns = set(re.findall(r"^\s{4}(\w+)\s", ddl, re.MULTILINE))
    query = (ROOT / "platform/data/queries/reserved-as-of.sql").read_text()
    body = "\n".join(line for line in query.splitlines() if not line.startswith("--"))
    for name in ("data", "type", "event_time"):
        assert name in columns and name in body
    for event_type in re.findall(r"'(retail\.[a-z.-]+)'", body):
        assert truths.topic_for_event(CATALOG, event_type)
