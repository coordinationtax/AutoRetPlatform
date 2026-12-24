"""The lab lakehouse: raw events and master data in SQLite, the models built, the contract tested.

In production the raw events live in Iceberg, the models are built by dbt on Trino, and the
measures are served by Cube. The lab runs the same models, generated from the same catalog,
on SQLite, so a reader can see every number end to end on a laptop.

    python -m harrowquay_tools.lake build build/topics --db monday.db --lake build/lake.db
    python -m harrowquay_tools.lake measure units_demanded units_sold fill_rate --by sku --where sku=HOME-114

Every model build writes an OpenLineage run event to build/lineage/, the same event a dbt run
with the OpenLineage integration would send to Marquez or OpenMetadata.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .semantic import (find_measure, load_measures, load_models, model_sql, test_kind)

ROOT = Path(__file__).resolve().parents[2]
PRODUCER = "https://github.com/your-org/harrowquay/tree/main/tools/harrowquay_tools/lake.py"
SCHEMA_URL = "https://openlineage.io/spec/2-0-2/OpenLineage.json#/$defs/RunEvent"
NAMESPACE = "harrowquay-lake"

RAW = """CREATE TABLE events (
  event_id TEXT NOT NULL, source TEXT NOT NULL, type TEXT NOT NULL, subject TEXT NOT NULL,
  event_time TEXT NOT NULL, topic TEXT NOT NULL, kafka_offset INTEGER NOT NULL, data TEXT NOT NULL
)"""


def connect(path: str | Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    return conn


def load_raw(lake: sqlite3.Connection, log_dir: str | Path) -> int:
    """Append every record from every topic, duplicates included, as Iceberg would hold them."""
    sys.path.insert(0, str(ROOT / "estate"))
    from harrowquay_estate.capture import EventLog
    log = EventLog(log_dir)
    lake.execute("DROP TABLE IF EXISTS events")
    lake.execute(RAW)
    rows = 0
    for topic in log.topics():
        for record in log.read(topic):
            e = record["value"]
            lake.execute("INSERT INTO events VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (e["id"], e["source"], e["type"], e["subject"], e["time"], topic,
                          record["offset"], json.dumps(e["data"], sort_keys=True)))
            rows += 1
    lake.commit()
    return rows


def load_master(lake: sqlite3.Connection, estate_db: str | Path, models: dict) -> None:
    """Copy the master tables the models read, as the master-data pipeline would."""
    estate = sqlite3.connect(estate_db)
    for source in models["sources"].values():
        if source["truth"] != "master":
            continue
        columns = ", ".join(source["columns"])
        rows = estate.execute(f"SELECT {columns} FROM {source['estateTable']}").fetchall()
        lake.execute(f"DROP TABLE IF EXISTS {source['table']}")
        lake.execute(f"CREATE TABLE {source['table']} ({columns})")
        lake.executemany(f"INSERT INTO {source['table']} VALUES ({', '.join('?' for _ in source['columns'])})", rows)
    lake.commit()


def inputs_of(models: dict, m: dict) -> list[str]:
    names = [m["from"]] if m["layer"] == "staging" else m["refs"]
    return [models["sources"][n]["table"] if n in models["sources"] else n for n in names]


def lineage_event(models: dict, m: dict, run_at: datetime) -> dict:
    return {
        "eventType": "COMPLETE",
        "eventTime": run_at.isoformat(),
        "run": {"runId": str(uuid.uuid5(uuid.NAMESPACE_URL, f"{m['name']}@{run_at.isoformat()}"))},
        "job": {"namespace": NAMESPACE, "name": f"model.{m['name']}"},
        "inputs": [{"namespace": NAMESPACE, "name": name} for name in inputs_of(models, m)],
        "outputs": [{"namespace": NAMESPACE, "name": m["name"], "facets": {"schema": {
            "_producer": PRODUCER,
            "_schemaURL": "https://openlineage.io/spec/facets/1-1-1/SchemaDatasetFacet.json#/$defs/SchemaDatasetFacet",
            "fields": [{"name": c["name"], "type": c["type"]} for c in m["columns"]]}}}],
        "producer": PRODUCER,
        "schemaURL": SCHEMA_URL,
    }


def build_models(lake: sqlite3.Connection, models: dict, lineage_dir: Path | None = None) -> list[dict]:
    events = []
    run_at = datetime.now(timezone.utc).replace(microsecond=0)
    for m in models["models"]:
        lake.execute(f"DROP TABLE IF EXISTS {m['name']}")
        lake.execute(f"CREATE TABLE {m['name']} AS {model_sql(models, m, 'sqlite')}")
        event = lineage_event(models, m, run_at)
        events.append(event)
        if lineage_dir:
            lineage_dir.mkdir(parents=True, exist_ok=True)
            (lineage_dir / f"{m['name']}.json").write_text(json.dumps(event, indent=2) + "\n", encoding="utf-8")
    lake.commit()
    return events


def contract_failures(lake: sqlite3.Connection, models: dict) -> list[tuple[str, str, str, int]]:
    """Run every column test. Returns (model, column, test, failing rows) for each failure."""
    failures = []
    for m in models["models"]:
        table = m["name"]
        for c in m["columns"]:
            col = c["name"]
            for t in c.get("tests", []):
                kind, arg = test_kind(t)
                if kind == "not_null":
                    sql = f"SELECT COUNT(*) FROM {table} WHERE {col} IS NULL"
                elif kind == "unique":
                    sql = f"SELECT COUNT(*) FROM (SELECT {col} FROM {table} GROUP BY {col} HAVING COUNT(*) > 1)"
                elif kind == "accepted_values":
                    values = ", ".join(f"'{v}'" for v in arg)
                    sql = f"SELECT COUNT(*) FROM {table} WHERE {col} IS NOT NULL AND {col} NOT IN ({values})"
                else:
                    target, _, field = arg.partition(".")
                    ref = models["sources"][target]["table"]
                    sql = (f"SELECT COUNT(*) FROM {table} WHERE {col} IS NOT NULL "
                           f"AND {col} NOT IN (SELECT {field} FROM {ref})")
                bad = lake.execute(sql).fetchone()[0]
                if bad:
                    failures.append((table, col, kind if not arg or kind == "relationships" else kind, bad))
    return failures


# ------------------------------------------------------------------ measures in SQL
def measure_sql(measures: dict, names: list[str], by: list[str], where: dict,
                since: str | None = None, until: str | None = None) -> str:
    cube, _ = find_measure(measures, names[0])
    dims = {d["name"]: d["column"] for d in cube["dimensions"]}
    for b in list(by) + list(where):
        if b not in dims:
            raise KeyError(f"{b} is not a dimension of {cube['name']}")
    parts = {}

    def add(name: str) -> str:
        _, m = find_measure(measures, name)
        if m["type"] == "ratio":
            num, den = add(m["numerator"]), add(m["denominator"])
            parts[name] = f"1.0 * {num} / NULLIF({den}, 0)"
        else:
            expr = m.get("expression", m.get("column"))
            cond = " AND ".join(f"{dims[k]} = '{v}'" for k, v in m.get("filter", {}).items())
            parts[name] = f"COALESCE(SUM(CASE WHEN {cond} THEN {expr} END), 0)" if cond else f"COALESCE(SUM({expr}), 0)"
        return parts[name]

    for n in names:
        add(n)
    select = [dims[b] + f" AS {b}" for b in by] + [f"{parts[n]} AS {n}" for n in names]
    sql = f"SELECT {', '.join(select)} FROM {cube['model']}"
    conditions = [f"{dims[k]} = '{v}'" for k, v in where.items()]
    if since:
        conditions.append(f"event_time >= '{since}'")
    if until:
        conditions.append(f"event_time <= '{until}'")
    if conditions:
        sql += " WHERE " + " AND ".join(conditions)
    if by:
        sql += " GROUP BY " + ", ".join(dims[b] for b in by) + " ORDER BY " + ", ".join(dims[b] for b in by)
    return sql


def query(lake: sqlite3.Connection, measures: dict, names: list[str], by=(), where=None,
          since: str | None = None, until: str | None = None) -> list[dict]:
    """Event times are ISO 8601 strings with one offset in the lab, so they compare as text."""
    sql = measure_sql(measures, names, list(by), where or {}, since, until)
    return [dict(r) for r in lake.execute(sql).fetchall()]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.lake")
    sub = parser.add_subparsers(dest="command", required=True)
    b = sub.add_parser("build")
    b.add_argument("log")
    b.add_argument("--db", required=True, help="the estate database, for master data")
    b.add_argument("--lake", default="build/lake.db")
    q = sub.add_parser("measure")
    q.add_argument("names", nargs="+")
    q.add_argument("--by", action="append", default=[])
    q.add_argument("--where", action="append", default=[], help="dimension=value")
    q.add_argument("--lake", default="build/lake.db")
    args = parser.parse_args(argv)
    models, measures = load_models(), load_measures()

    if args.command == "build":
        Path(args.lake).parent.mkdir(parents=True, exist_ok=True)
        lake = connect(args.lake)
        raw = load_raw(lake, args.log)
        load_master(lake, args.db, models)
        events = build_models(lake, models, Path(args.lake).parent / "lineage")
        lake.commit()
        print(f"raw events: {raw} rows")
        for e in events:
            name = e["job"]["name"].removeprefix("model.")
            count = lake.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]
            print(f"built {name:<18} {count:>4} rows   from {', '.join(i['name'] for i in e['inputs'])}")
        failures = contract_failures(lake, models)
        tests = sum(len(c.get("tests", [])) for m in models["models"] for c in m["columns"])
        for model_name, col, kind, bad in failures:
            print(f"FAIL  {model_name}.{col} {kind}: {bad} rows")
        print(f"contract: {tests - len(failures)} of {tests} tests passed")
        return 1 if failures else 0

    lake = connect(args.lake)
    where = dict(w.split("=", 1) for w in args.where)
    try:
        rows = query(lake, measures, args.names, args.by, where)
    except KeyError as e:
        print(f"FAIL  {e.args[0]}")
        return 1
    columns = args.by + args.names
    print("  ".join(f"{c:>16}" for c in columns))
    for r in rows:
        print("  ".join(f"{(round(r[c], 3) if isinstance(r[c], float) else r[c]):>16}" for c in columns))
    return 0


if __name__ == "__main__":
    sys.exit(main())
