"""The truth catalog: which truth each table holds, and the change-capture plumbing built from it.

    python -m harrowquay_tools.truths check
    python -m harrowquay_tools.truths render     # writes the three generated files in platform/data/

Generated from platform/data/truths.yaml:

    kafka-topics.yaml        Strimzi KafkaTopic resources, one per topic
    debezium-outbox.yaml     a Strimzi KafkaConnector running Debezium's outbox event router
    iceberg-tables.sql       Trino DDL for the raw event history in Iceberg
"""

from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "platform/data/truths.yaml"
OUT = ROOT / "platform/data"
TRUTHS = {"transactional", "master", "analytical", "capture"}
HEADER = "# Generated from platform/data/truths.yaml by `make truths`. Do not edit by hand.\n"


def load(path: Path = CATALOG) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def estate_tables() -> set[str]:
    sys.path.insert(0, str(ROOT / "estate"))
    from harrowquay_estate.db import SCHEMA
    conn = sqlite3.connect(":memory:")
    conn.executescript(SCHEMA)
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
            if not r[0].startswith("sqlite_")}


def topic_for_event(catalog: dict, event_type: str) -> str | None:
    return next((t["name"] for t in catalog["topics"] if event_type in t["events"]), None)


def check(catalog: dict) -> list[str]:
    errors = []
    declared = {t["name"] for t in catalog["tables"]}
    for table in sorted(estate_tables() - declared):
        errors.append(f"table {table} has no truth assigned")
    for table in sorted(declared - estate_tables()):
        errors.append(f"table {table} is in the catalog but not in the estate")
    for t in catalog["tables"]:
        if t["truth"] not in TRUTHS:
            errors.append(f"table {t['name']}: unknown truth {t['truth']}")
    seen: dict[str, str] = {}
    for topic in catalog["topics"]:
        domain = topic["name"].removeprefix("retail.")
        for event in topic["events"]:
            if event in seen:
                errors.append(f"{event} is on two topics: {seen[event]} and {topic['name']}")
            seen[event] = topic["name"]
            if not event.startswith(f"retail.{domain}."):
                errors.append(f"{event} does not belong on {topic['name']}")
    return errors


# ------------------------------------------------------------------ generators
def kafka_topics(catalog: dict) -> list[dict]:
    return [{
        "apiVersion": "kafka.strimzi.io/v1",
        "kind": "KafkaTopic",
        "metadata": {"name": t["name"], "namespace": "hq-capability",
                     "labels": {"strimzi.io/cluster": "harrowquay-events", "app.kubernetes.io/part-of": "harrowquay"}},
        "spec": {"partitions": t["partitions"], "replicas": 3,
                 "config": {"retention.ms": t["retentionDays"] * 86_400_000, "cleanup.policy": "delete",
                            "min.insync.replicas": 2}},
    } for t in catalog["topics"]]


def debezium_outbox(catalog: dict) -> dict:
    return {
        "apiVersion": "kafka.strimzi.io/v1",
        "kind": "KafkaConnector",
        "metadata": {"name": "retail-estate-outbox", "namespace": "hq-enterprise",
                     "labels": {"strimzi.io/cluster": "harrowquay-connect", "app.kubernetes.io/part-of": "harrowquay"}},
        "spec": {
            "class": "io.debezium.connector.postgresql.PostgresConnector",
            "tasksMax": 1,
            "config": {
                "database.hostname": "retail-estate-db.hq-estate.svc",
                "database.port": 5432,
                "database.dbname": "estate",
                "database.user": "${secrets:hq-enterprise/estate-cdc:username}",
                "database.password": "${secrets:hq-enterprise/estate-cdc:password}",
                "plugin.name": "pgoutput",
                "topic.prefix": "retail-estate",
                "table.include.list": "public.outbox",
                "tombstones.on.delete": False,
                # Chapter 12: CloudEvents Kafka binding, binary mode. The event's attributes travel as
                # ce_ headers and the record value is the event's data.
                "transforms": "outbox,specversion,contenttype",
                "transforms.outbox.type": "io.debezium.transforms.outbox.EventRouter",
                "transforms.outbox.table.field.event.id": "id",
                "transforms.outbox.table.field.event.key": "subject",
                "transforms.outbox.table.field.event.payload": "data",
                "transforms.outbox.table.expand.json.payload": True,
                "transforms.outbox.route.by.field": "domain",
                "transforms.outbox.route.topic.replacement": "retail.${routedByValue}",
                "transforms.outbox.table.fields.additional.placement":
                    "id:header:ce_id,type:header:ce_type,source:header:ce_source,"
                    "subject:header:ce_subject,time:header:ce_time",
                "transforms.specversion.type": "org.apache.kafka.connect.transforms.InsertHeader",
                "transforms.specversion.header": "ce_specversion",
                "transforms.specversion.value.literal": "1.0",
                "transforms.contenttype.type": "org.apache.kafka.connect.transforms.InsertHeader",
                "transforms.contenttype.header": "content-type",
                "transforms.contenttype.value.literal": "application/json",
            },
        },
    }


def iceberg_sql(catalog: dict) -> str:
    h = catalog["history"]
    fq = f"{h['catalog']}.{h['schema']}.{h['table']}"
    topics = ", ".join(f"'{t['name']}'" for t in catalog["topics"])
    return f"""-- Generated from platform/data/truths.yaml by `make truths`. Do not edit by hand.
-- The analytical truth: every business event, kept forever, partitioned by day and type.
-- Loaded from the topics {topics}.

CREATE SCHEMA IF NOT EXISTS {h['catalog']}.{h['schema']};

CREATE TABLE IF NOT EXISTS {fq} (
    event_id     varchar   NOT NULL,
    source       varchar   NOT NULL,
    type         varchar   NOT NULL,
    subject      varchar   NOT NULL,
    event_time   timestamp(6) with time zone NOT NULL,
    topic        varchar   NOT NULL,
    kafka_offset bigint    NOT NULL,
    data         varchar   NOT NULL
)
WITH (
    format = 'PARQUET',
    partitioning = ARRAY['day(event_time)', 'type']
);
"""


def render(catalog: dict, out: Path = OUT) -> dict[str, str]:
    files = {
        "kafka-topics.yaml": HEADER + yaml.safe_dump_all(kafka_topics(catalog), sort_keys=False),
        "debezium-outbox.yaml": HEADER + yaml.safe_dump(debezium_outbox(catalog), sort_keys=False, width=200),
        "iceberg-tables.sql": iceberg_sql(catalog),
    }
    return files


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    command = argv[0] if argv else "check"
    catalog = load()
    errors = check(catalog)
    if errors:
        for e in errors:
            print(f"FAIL  {e}")
        return 1
    if command == "render":
        for name, text in render(catalog).items():
            (OUT / name).write_text(text, encoding="utf-8")
            print(f"wrote platform/data/{name}")
        return 0
    counts = {}
    for t in catalog["tables"]:
        counts[t["truth"]] = counts.get(t["truth"], 0) + 1
    print("ok    " + ", ".join(f"{n} {truth}" for truth, n in sorted(counts.items())) + " tables; "
          f"{sum(len(t['events']) for t in catalog['topics'])} event types on {len(catalog['topics'])} topics")
    return 0


if __name__ == "__main__":
    sys.exit(main())
