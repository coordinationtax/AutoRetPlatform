"""Chapter 12: one schema per event type, compatibility before publish, and an agent card per agent."""

import copy
import json
from pathlib import Path

import yaml

from harrowquay_estate.capture import EventLog, Relay
from harrowquay_estate.db import connect, events
from harrowquay_estate.domain import Estate
from harrowquay_estate.scenario import MONDAY, monday_promotion
from harrowquay_estate.seed import seed
from harrowquay_tools import agentcards, events as ev
from harrowquay_tools import gateway as gw

ROOT = Path(__file__).resolve().parents[1]


def every_event_type(tmp_path):
    """Run the estate through Monday and every operation that emits an event; return all CloudEvents."""
    conn = connect(tmp_path / "estate.db")
    seed(conn)
    estate = Estate(conn)
    estate.clock.set(MONDAY.replace(hour=7, minute=55))
    relay = Relay(conn, EventLog(tmp_path / "topics"), tmp_path / "relay.json")
    relay.snapshot(estate.clock.now())
    monday_promotion(estate)
    estate.hold("HOME-114", "DC-EAST", 10, "test")
    estate.release_hold("HOME-114", "DC-EAST", 10, "test")
    booking = estate.book("DC-EAST", "DC-CENTRAL", 50, "premium")
    estate.cancel_booking(booking["booking"], "test")
    booking = estate.book("DC-EAST", "DC-CENTRAL", 50, "premium")
    transfer = estate.create_transfer("HOME-114", "DC-EAST", "DC-CENTRAL", 50, booking["booking"])
    estate.receive_transfer(transfer["transfer"])
    po = estate.create_purchase_order("SUP-OUTDOOR-07", "PATIO-SET-4", 10, "DC-CENTRAL", "2026-07-15")
    estate.confirm_purchase_order(po["po"], 10)
    estate.publish_delivery_promise("HOME-114", "web", 2)
    relay.poll()
    log = EventLog(tmp_path / "topics")
    return [r["value"] for t in ("retail.oms", "retail.wms", "retail.procurement", "retail.tms") for r in log.read(t)]


def test_every_event_the_estate_emits_matches_its_schema_and_every_type_is_exercised(tmp_path):
    emitted = every_event_type(tmp_path)
    catalog = ev.load()
    assert {e["type"] for e in emitted} == set(catalog["events"])
    problems = [p for e in emitted for p in ev.validate_event(e, catalog)]
    assert problems == []


def test_the_catalog_the_topics_and_the_released_versions_agree():
    assert ev.check() == []


def test_generated_schemas_and_asyncapi_are_current():
    for rel, text in ev.render().items():
        assert (ROOT / rel).read_text(encoding="utf-8") == text, f"{rel} is out of date; run make events"


def test_asyncapi_describes_every_topic_and_message():
    doc = yaml.safe_load((ROOT / "platform/events/asyncapi.yaml").read_text())
    assert doc["asyncapi"] == "3.0.0"
    assert {c["address"] for c in doc["channels"].values()} == {"retail.oms", "retail.wms", "retail.procurement", "retail.tms"}
    assert set(doc["components"]["messages"]) == set(ev.load()["events"])
    held = doc["components"]["messages"]["retail.wms.stock.held"]
    assert held["headers"]["properties"]["ce_type"] == {"const": "retail.wms.stock.held"}


def test_a_bad_event_is_named_precisely():
    event = {"specversion": "1.0", "id": "x/1", "source": "/estate/wms", "type": "retail.wms.stock.held",
             "data": {"sku": "HOME-114", "location": "DC-EAST", "units": "500"}}
    assert ev.validate_event(event) == ["retail.wms.stock.held data: 'reason' is a required property",
                                        "retail.wms.stock.held units: '500' is not of type 'integer'"]
    assert ev.validate_event(dict(event, type="retail.wms.stock.teleported"))[-1] == \
        "retail.wms.stock.teleported is not in the event catalog"


def _changed(change):
    catalog = ev.load()
    change(catalog["events"]["retail.procurement.po.created"])
    return [e for e in ev.check(catalog) if e.startswith("retail.procurement.po.created")]


def test_an_optional_field_is_a_compatible_change_with_a_new_version():
    def add_optional(spec):
        spec["data"]["properties"]["buyer"] = {"type": "string"}
    assert _changed(add_optional) == ["retail.procurement.po.created: the schema changed, so its version must be 2"]

    def add_optional_and_bump(spec):
        add_optional(spec)
        spec["version"] = 2
    assert _changed(add_optional_and_bump) == []


def test_breaking_changes_are_refused_whatever_the_version():
    def breaks(spec):
        spec["version"] = 2
        spec["data"]["properties"]["valueUSD"] = {"type": "string"}
        spec["data"]["properties"]["buyer"] = {"type": "string"}
        spec["data"]["required"].append("buyer")
        del spec["data"]["properties"]["due"]
        spec["data"]["required"].remove("due")
    [error] = _changed(breaks)
    assert error == ("retail.procurement.po.created: version 2 changes the type of valueUSD from ['number'] to "
                     "['string']; removes field due; makes buyer required, which breaks consumers of version 1. "
                     "Publish a new event type instead.")


def test_unchanged_schemas_keep_their_version():
    def bump(spec):
        spec["version"] = 2
    assert _changed(bump) == ["retail.procurement.po.created: version 2 but the schema is unchanged from version 1"]


def test_the_outbox_connector_sends_cloudevents_in_binary_mode():
    config = yaml.safe_load((ROOT / "platform/data/debezium-outbox.yaml").read_text())["spec"]["config"]
    placement = config["transforms.outbox.table.fields.additional.placement"]
    for attribute in ["id:header:ce_id", "type:header:ce_type", "source:header:ce_source",
                      "subject:header:ce_subject", "time:header:ce_time"]:
        assert attribute in placement
    assert config["transforms.specversion.value.literal"] == "1.0"


# ------------------------------------------------------------------ agent cards
def test_every_registered_agent_has_a_valid_current_card():
    assert agentcards.check() == []
    cards = agentcards.render()
    callers = yaml.safe_load((ROOT / "platform/gateway/callers.yaml").read_text())["callers"]
    assert len(cards) == len([c for c in callers if c["kind"] in ("agent", "helper")])   # helpers too (Chapter 18)


def test_a_card_names_its_decisions_and_never_offers_to_commit():
    card = json.loads((ROOT / "platform/agents/cards/replenishment-agent.json").read_text())
    assert [s["id"] for s in card["skills"]] == ["dc-replen-release"]
    assert card["supportedInterfaces"][0]["url"] == "https://replenishment-agent.hq-intelligence.svc.cluster.local/a2a"
    assert card["supportedInterfaces"][0]["protocolVersion"] == "1.0"
    assert all(s["description"].endswith("It does not commit.") for s in card["skills"])


def test_a_card_for_an_unregistered_agent_fails_the_check(tmp_path):
    import shutil
    for rel in ["decisions", "platform/gateway", "platform/agents", "schemas"]:
        shutil.copytree(ROOT / rel, tmp_path / rel)
    (tmp_path / "platform/agents/cards/rogue-agent.json").write_text("{}")
    assert "platform/agents/cards/rogue-agent.json is a card for an agent that is not registered" in \
        agentcards.check(tmp_path)


# ------------------------------------------------------------------ the mesh follows the registry
def test_agents_can_reach_the_tool_server_and_not_the_gateway():
    docs = list(yaml.safe_load_all((ROOT / "platform/gateway/mesh-callers.yaml").read_text()))
    principals = {d["metadata"]["name"]: d["spec"]["rules"][0]["from"][0]["source"]["principals"] for d in docs}
    gate, tools = principals["allow-registered-callers-of-capability-gateway"], principals["allow-registered-agents-to-tool-server"]
    assert "harrowquay.platform/ns/hq-intelligence/sa/replenishment-agent" in tools
    assert not any("-agent" in p for p in gate)
    assert "harrowquay.platform/ns/hq-capability/sa/tool-server" in gate
