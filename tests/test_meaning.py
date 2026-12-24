"""Chapter 8: shared meaning. Measures defined once, contracts tested, lineage traced, products matched."""

import copy
import json
import re
from pathlib import Path

import pytest

from harrowquay_estate.capture import EventLog, Relay
from harrowquay_estate.db import connect as estate_connect
from harrowquay_estate.domain import Estate
from harrowquay_estate.scenario import MONDAY, monday_promotion
from harrowquay_estate.seed import seed
from harrowquay_tools import lake, lineage, master, semantic

ROOT = Path(__file__).resolve().parents[1]
MODELS, MEASURES = semantic.load_models(), semantic.load_measures()
ALL = ["units_demanded", "units_sold", "units_backordered", "fill_rate", "gross_margin_usd"]


@pytest.fixture(scope="module")
def monday(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("monday")
    conn = estate_connect(tmp / "estate.db")
    seed(conn)
    relay = Relay(conn, EventLog(tmp / "topics"))
    relay.snapshot(MONDAY)
    estate = Estate(conn)
    monday_promotion(estate)
    for sku in ("KITCH-003", "HOME-007"):                      # a little demand beyond the promotion
        estate.place_order("web", sku, 2)
    relay.poll()
    return tmp, conn, relay


def build(tmp, events_dir, name="lake.db"):
    db = lake.connect(tmp / name)
    lake.load_raw(db, events_dir)
    lake.load_master(db, tmp / "estate.db", MODELS)
    lake.build_models(db, MODELS, tmp / "lineage")
    return db


def products(conn):
    return {r["sku"]: dict(r) for r in conn.execute("SELECT * FROM products")}


# ------------------------------------------------------------------ catalogs
def test_catalogs_are_consistent():
    assert semantic.check(MODELS, MEASURES) == []


def test_generated_dbt_and_cube_files_are_current():
    for path, text in semantic.render().items():
        assert path.read_text() == text, f"run make meaning: {path.relative_to(ROOT)} is stale"


def test_the_two_dialects_differ_only_in_json_functions_and_relations():
    for m in MODELS["models"]:
        trino = semantic.model_sql(MODELS, m, "trino")
        lab = semantic.model_sql(MODELS, m, "sqlite")
        trino = trino.replace("json_extract_scalar(", "json_extract(").replace(" AS integer)", " AS INTEGER)")
        trino = re.sub(r"\{\{ source\('retail_raw', 'events'\) \}\}", "events", trino)
        trino = re.sub(r"\{\{ source\('retail_master', '(\w+)'\) \}\}", r"master_\1", trino)
        trino = re.sub(r"\{\{ ref\('(\w+)'\) \}\}", r"\1", trino)
        assert trino == lab, m["name"]


@pytest.mark.parametrize("change, message", [
    (lambda ms, mo: ms["cubes"][0]["measures"][0].pop("owner"), "needs an owner"),
    (lambda ms, mo: ms["cubes"][0]["measures"][1].update(filter={"colour": "red"}), "unknown dimension colour"),
    (lambda ms, mo: ms["cubes"][0]["measures"][3].update(numerator="units_shipped"), "unknown measure units_shipped"),
    (lambda ms, mo: mo["models"][0]["eventTypes"].update({"retail.oms.order.cancelled": "cancelled"}),
     "not in the truth catalog"),
    (lambda ms, mo: ms["cubes"][0]["measures"][0].update(name="sell_through"), "this name is rejected"),
])
def test_the_catalog_check_catches_bad_definitions(change, message):
    measures, models = copy.deepcopy(MEASURES), copy.deepcopy(MODELS)
    change(measures, models)
    assert any(message in e for e in semantic.check(models, measures))


# ------------------------------------------------------------------ the lab lakehouse
def test_the_contract_holds_on_monday(monday):
    tmp, _, relay = monday
    db = build(tmp, relay.log.directory)
    assert lake.contract_failures(db, MODELS) == []


def test_mondays_measures(monday):
    tmp, _, relay = monday
    db = build(tmp, relay.log.directory)
    row, = lake.query(db, MEASURES, ALL, by=["sku"], where={"sku": "HOME-114"})
    assert (row["units_demanded"], row["units_sold"], row["units_backordered"]) == (242, 180, 62)
    assert row["fill_rate"] == pytest.approx(180 / 242)
    assert row["gross_margin_usd"] == pytest.approx(180 * 18)


def test_sql_and_the_reference_evaluator_agree_on_every_measure_and_sku(monday):
    tmp, conn, relay = monday
    db = build(tmp, relay.log.directory)
    rows = semantic.reference_rows(relay.log.all_events(), products(conn))
    for r in lake.query(db, MEASURES, ALL, by=["sku", "location"]):
        for name in ALL:
            expected = semantic.evaluate(MEASURES, name, rows, {"sku": r["sku"], "location": r["location"]})
            assert r[name] == pytest.approx(expected), (name, r["sku"])


def test_duplicate_deliveries_do_not_inflate_any_measure(monday, tmp_path):
    tmp, conn, relay = monday
    doubled = EventLog(tmp_path / "doubled")
    for topic in relay.log.topics():
        for record in relay.log.read(topic) * 2:
            doubled.append(topic, record["key"], record["value"])
    assert (tmp / "estate.db").exists()
    db = lake.connect(tmp_path / "lake.db")
    lake.load_raw(db, doubled.directory)
    lake.load_master(db, tmp / "estate.db", MODELS)
    lake.build_models(db, MODELS)
    assert db.execute("SELECT COUNT(*) FROM events").fetchone()[0] == 2 * len(relay.log.all_events())
    assert lake.contract_failures(db, MODELS) == []
    row, = lake.query(db, MEASURES, ["units_demanded"], where={"sku": "HOME-114"})
    assert row["units_demanded"] == 242


def test_the_contract_catches_a_bad_channel_and_an_unknown_product(monday, tmp_path):
    tmp, _, relay = monday
    bad = EventLog(tmp_path / "bad")
    for e in relay.log.all_events():
        bad.append("retail.oms" if "oms" in e["source"] else "retail.wms", e["subject"], e)
    template = next(e for e in relay.log.all_events() if e["type"] == "retail.oms.order.reserved")
    for i, change in enumerate([{"channel": "phone"}, {"sku": "HOME-999"}]):
        event = copy.deepcopy(template)
        event["id"], event["data"]["order"] = f"/estate/oms/bad-{i}", f"ORD-BAD-{i}"
        event["data"].update(change)
        bad.append("retail.oms", event["subject"], event)
    db = build(tmp, bad.directory, "bad-lake.db")
    failures = {(m, c, k) for m, c, k, _ in lake.contract_failures(db, MODELS)}
    assert ("stg_order_lines", "channel", "accepted_values") in failures
    assert ("stg_order_lines", "sku", "relationships") in failures


def test_a_rejected_measure_name_explains_itself(monday):
    tmp, _, relay = monday
    db = build(tmp, relay.log.directory)
    with pytest.raises(KeyError, match="Ambiguous across teams"):
        lake.query(db, MEASURES, ["sell_through"])


# ------------------------------------------------------------------ lineage
def test_lineage_reaches_the_systems_of_record():
    text = "\n".join(label for _, label in lineage.upstream("fill_rate"))
    for expected in ("measure units_sold", "measure units_demanded", "model fct_order_lines", "model stg_order_lines",
                     "topic retail.oms", "OMS tables orders", "master data products"):
        assert expected in text


def test_openlineage_events_name_real_inputs_and_outputs(monday):
    tmp, _, relay = monday
    db = build(tmp, relay.log.directory)
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    for path in sorted((tmp / "lineage").glob("*.json")):
        event = json.loads(path.read_text())
        for key in ("eventType", "eventTime", "run", "job", "producer", "schemaURL"):
            assert key in event
        assert {i["name"] for i in event["inputs"]} <= tables
        assert {o["name"] for o in event["outputs"]} <= tables


# ------------------------------------------------------------------ master data
FEED = ROOT / "examples/master/harbor-ceramics-2026-06.csv"


def test_the_supplier_feed_matches_one_row_and_sends_three_to_a_steward(monday):
    _, conn, _ = monday
    outcomes = {o.row["supplier_item"]: o for o in master.match_feed(FEED, conn)}
    assert outcomes["HC-SS-12"].result == "matched" and outcomes["HC-SS-12"].sku == "HOME-114"
    assert [outcomes[i].result for i in ("HC-SS-12-BL", "HC-BWL-6", "HC-PS-4")] == ["steward"] * 3
    assert outcomes["HC-SS-12X"].result == "rejected"


def test_a_similar_name_is_evidence_never_a_match(monday):
    _, conn, _ = monday
    blue = next(o for o in master.match_feed(FEED, conn) if o.row["supplier_item"] == "HC-SS-12-BL")
    assert blue.result == "steward" and blue.sku is None
    assert blue.candidates[0][0] == "HOME-114"


def test_a_known_gtin_from_the_wrong_supplier_is_a_conflict(monday):
    _, conn, _ = monday
    patio = next(o for o in master.match_feed(FEED, conn) if o.row["supplier_item"] == "HC-PS-4")
    assert "does not supply" in patio.reason


def test_gtin_check_digits():
    for gtin in master.load_crosswalk():
        assert master.gtin_valid(gtin)
    assert not master.gtin_valid("00850001140127")
    assert not master.gtin_valid("12345")
