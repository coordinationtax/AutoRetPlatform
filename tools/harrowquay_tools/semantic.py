"""Shared meaning: models, data contracts and measures, defined once and rendered three ways.

    python -m harrowquay_tools.semantic check
    python -m harrowquay_tools.semantic render    # dbt project and Cube model under platform/data/

Sources of truth (Chapter 8):

    platform/data/models.yaml      staging and mart models, and the tests that are their contract
    platform/data/measures.yaml    business measures, each defined once

Outputs:

    dbt project for Trino on Iceberg         platform/data/dbt/
    Cube data model                          platform/data/cube/model/
    SQLite SQL for the lab lakehouse         built in memory by harrowquay_tools.lake

The same column definitions produce the Trino and the SQLite SQL, so the lab runs the models
the production platform will run, differing only in two functions: how JSON is read, and
nothing else. A reference evaluator computes every measure straight from the events, with no
SQL at all, so the lab can prove the SQL right.
"""

from __future__ import annotations

import re
import sys
from collections import defaultdict
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
MODELS = ROOT / "platform/data/models.yaml"
MEASURES = ROOT / "platform/data/measures.yaml"
DBT = ROOT / "platform/data/dbt"
CUBE = ROOT / "platform/data/cube/model"
HEADER_YAML = "# Generated from platform/data/models.yaml and measures.yaml by `make meaning`. Do not edit by hand.\n"
HEADER_SQL = "-- Generated from platform/data/models.yaml by `make meaning`. Do not edit by hand.\n"
TRINO_TYPES = {"varchar": "varchar", "integer": "integer", "double": "double",
               "timestamp": "timestamp(6) with time zone"}
TEST_KINDS = {"not_null", "unique", "accepted_values", "relationships"}
REF = re.compile(r"\{\{\s*(\w+)\s*\}\}")


def load_models(path: Path = MODELS) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_measures(path: Path = MEASURES) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def model(models: dict, name: str) -> dict:
    return next(m for m in models["models"] if m["name"] == name)


def test_kind(test) -> tuple[str, object]:
    if isinstance(test, str):
        return test, None
    (kind, arg), = test.items()
    return kind, arg


# ------------------------------------------------------------------ checks
def check(models: dict, measures: dict) -> list[str]:
    errors = []
    sys.path.insert(0, str(ROOT / "tools"))
    from harrowquay_tools import truths
    catalog = truths.load()
    sources, names = models["sources"], {m["name"] for m in models["models"]}
    for m in models["models"]:
        columns = {c["name"] for c in m["columns"]}
        if m["layer"] == "staging":
            if m["from"] not in sources:
                errors.append(f"{m['name']}: unknown source {m['from']}")
            for event_type in m["eventTypes"]:
                if not truths.topic_for_event(catalog, event_type):
                    errors.append(f"{m['name']}: {event_type} is not in the truth catalog")
        else:
            used = set(REF.findall(m["sql"]))
            for ref in used - set(m["refs"]):
                errors.append(f"{m['name']}: uses {ref} without listing it in refs")
            for ref in m["refs"]:
                if ref not in names and ref not in sources:
                    errors.append(f"{m['name']}: unknown ref {ref}")
            selected = set(re.findall(r"\bAS\s+(\w+)|\b\w\.(\w+)\b(?=\s*(?:,|\n|$))", m["sql"]))
            out = {a or b for a, b in selected}
            for c in columns - out:
                errors.append(f"{m['name']}: column {c} is declared but not selected")
        for c in m["columns"]:
            for t in c.get("tests", []):
                kind, arg = test_kind(t)
                if kind not in TEST_KINDS:
                    errors.append(f"{m['name']}.{c['name']}: unknown test {kind}")
                if kind == "relationships":
                    target, _, field = arg.partition(".")
                    if target not in sources or field not in sources[target]["columns"]:
                        errors.append(f"{m['name']}.{c['name']}: relationship to unknown {arg}")
    for cube in measures["cubes"]:
        if cube["model"] not in names:
            errors.append(f"cube {cube['name']}: unknown model {cube['model']}")
            continue
        columns = {c["name"] for c in model(models, cube["model"])["columns"]}
        dims = {d["name"] for d in cube["dimensions"]}
        for d in cube["dimensions"]:
            if d["column"] not in columns:
                errors.append(f"{cube['name']}.{d['name']}: no column {d['column']}")
        defined = {ms["name"] for ms in cube["measures"]}
        for ms in cube["measures"]:
            where = f"{cube['name']}.{ms['name']}"
            if not ms.get("owner") or not ms.get("description"):
                errors.append(f"{where}: every measure needs an owner and a description")
            if ms["type"] == "sum":
                cols = set(re.findall(r"[a-z_]+", ms.get("expression", ms.get("column", ""))))
                for c in cols - columns:
                    errors.append(f"{where}: no column {c}")
            elif ms["type"] == "ratio":
                for part in (ms["numerator"], ms["denominator"]):
                    if part not in defined:
                        errors.append(f"{where}: unknown measure {part}")
            else:
                errors.append(f"{where}: unknown type {ms['type']}")
            for d in ms.get("filter", {}):
                if d not in dims:
                    errors.append(f"{where}: filter on unknown dimension {d}")
            if ms["name"] in cube.get("rejectedNames", {}):
                errors.append(f"{where}: this name is rejected")
    return errors


# ------------------------------------------------------------------ SQL, in two dialects
def column_sql(col: dict, m: dict, dialect: str) -> str:
    if "json" in col:
        if dialect == "trino":
            raw = f"json_extract_scalar(data, '$.{col['json']}')"
            return f"CAST({raw} AS integer)" if col["type"] == "integer" else raw
        raw = f"json_extract(data, '$.{col['json']}')"
        return f"CAST({raw} AS INTEGER)" if col["type"] == "integer" else raw
    if col.get("status"):
        whens = " ".join(f"WHEN '{t}' THEN '{s}'" for t, s in m["eventTypes"].items())
        return f"CASE type {whens} END"
    return col["field"]


def relation(models: dict, name: str, dialect: str) -> str:
    sources = models["sources"]
    if dialect == "dbt":
        if name in sources:
            return f"{{{{ source('{sources[name]['dbt']['source']}', '{sources[name]['dbt']['table']}') }}}}"
        return f"{{{{ ref('{name}') }}}}"
    return sources[name]["table"] if name in sources else name


def model_sql(models: dict, m: dict, dialect: str) -> str:
    """dialect: 'trino' (written for dbt, so relations are dbt references) or 'sqlite' (the lab)."""
    rel_dialect = "dbt" if dialect == "trino" else "sqlite"
    if m["layer"] == "staging":
        types = ", ".join(f"'{t}'" for t in m["eventTypes"])
        select = ",\n".join(f"    {column_sql(c, m, dialect)} AS {c['name']}" for c in m["columns"])
        return (f"WITH ranked AS (\n"
                f"    SELECT e.*, row_number() OVER (PARTITION BY event_id ORDER BY kafka_offset) AS copy_number\n"
                f"    FROM {relation(models, m['from'], rel_dialect)} e\n"
                f"    WHERE type IN ({types})\n"
                f")\n"
                f"SELECT\n{select}\n"
                f"FROM ranked\n"
                f"WHERE copy_number = 1\n")
    return REF.sub(lambda r: relation(models, r.group(1), rel_dialect), m["sql"])


# ------------------------------------------------------------------ dbt
def dbt_files(models: dict) -> dict[str, str]:
    files = {
        "dbt_project.yml": HEADER_YAML + yaml.safe_dump({
            "name": "harrowquay_retail", "version": models["metadata"]["version"], "config-version": 2,
            "profile": "harrowquay", "model-paths": ["models"],
            "models": {"harrowquay_retail": {"staging": {"+materialized": "view"},
                                           "marts": {"+materialized": "table"}}},
        }, sort_keys=False),
    }
    by_source = defaultdict(list)
    for name, s in models["sources"].items():
        by_source[s["dbt"]["source"]].append({"name": s["dbt"]["table"], "description": s["description"]})
    files["models/sources.yml"] = HEADER_YAML + yaml.safe_dump({"version": 2, "sources": [
        {"name": src, "schema": src, "tables": tables} for src, tables in sorted(by_source.items())]},
        sort_keys=False, width=120)
    entries = []
    for m in models["models"]:
        folder = "staging" if m["layer"] == "staging" else "marts"
        files[f"models/{folder}/{m['name']}.sql"] = HEADER_SQL + model_sql(models, m, "trino")
        columns = []
        for c in m["columns"]:
            tests = []
            for t in c.get("tests", []):
                kind, arg = test_kind(t)
                if kind in ("not_null", "unique"):
                    tests.append(kind)
                elif kind == "accepted_values":
                    tests.append({"accepted_values": {"arguments": {"values": arg}}})
                else:
                    target, _, field = arg.partition(".")
                    tests.append({"relationships": {"arguments": {
                        "to": relation(models, target, "dbt").strip("{} "), "field": field}}})
            entry = {"name": c["name"], "data_type": TRINO_TYPES[c["type"]]}
            if tests:
                entry["data_tests"] = tests
            columns.append(entry)
        entries.append({"name": m["name"], "description": m["description"],
                        "config": {"contract": {"enforced": True}}, "columns": columns})
    files["models/schema.yml"] = HEADER_YAML + yaml.safe_dump({"version": 2, "models": entries},
                                                               sort_keys=False, width=120)
    return files


# ------------------------------------------------------------------ Cube
def cube_files(models: dict, measures: dict) -> dict[str, str]:
    files = {}
    for cube in measures["cubes"]:
        dims = []
        for d in cube["dimensions"]:
            entry = {"name": d["name"], "sql": d["column"], "type": d["type"]}
            if d.get("primaryKey"):
                entry["primary_key"] = True
            dims.append(entry)
        ms = []
        for m in cube["measures"]:
            entry = {"name": m["name"], "description": m["description"], "meta": {"owner": m["owner"]}}
            if m["type"] == "sum":
                expr = m.get("expression", m.get("column"))
                entry["sql"] = re.sub(r"\b([a-z_]+)\b", r"{CUBE}.\1", expr)
                entry["type"] = "sum"
                if m.get("filter"):
                    entry["filters"] = [{"sql": f"{{CUBE}}.{k} = '{v}'"} for k, v in m["filter"].items()]
            else:
                entry["sql"] = f"1.0 * {{{m['numerator']}}} / NULLIF({{{m['denominator']}}}, 0)"
                entry["type"] = "number"
            ms.append(entry)
        doc = {"cubes": [{"name": cube["name"], "sql_table": f"retail_marts.{cube['model']}",
                          "description": cube["description"], "meta": {"owner": cube["owner"]},
                          "dimensions": dims, "measures": ms}]}
        files[f"{cube['name']}.yml"] = HEADER_YAML + yaml.safe_dump(doc, sort_keys=False, width=120)
    return files


def render() -> dict[Path, str]:
    models, measures = load_models(), load_measures()
    out = {DBT / k: v for k, v in dbt_files(models).items()}
    out.update({CUBE / k: v for k, v in cube_files(models, measures).items()})
    return out


# ------------------------------------------------------------------ the reference evaluator
def find_measure(measures: dict, name: str) -> tuple[dict, dict]:
    for cube in measures["cubes"]:
        for m in cube["measures"]:
            if m["name"] == name:
                return cube, m
    rejected = {k: v for cube in measures["cubes"] for k, v in cube.get("rejectedNames", {}).items()}
    if name in rejected:
        raise KeyError(f"{name} is not a measure: {rejected[name]}")
    raise KeyError(f"{name} is not a measure in platform/data/measures.yaml")


def reference_rows(events: list[dict], products: dict[str, dict]) -> list[dict]:
    """fct_order_lines, computed in plain Python: no SQL, so it can check the SQL."""
    seen, rows = set(), []
    for e in events:
        if e["id"] in seen or e["type"] not in ("retail.oms.order.reserved", "retail.oms.order.backordered"):
            continue
        seen.add(e["id"])
        d, p = e["data"], products[e["data"]["sku"]]
        rows.append({"order_id": d["order"], "sku": d["sku"], "location": d["location"], "channel": d["channel"],
                     "quantity": d["quantity"], "status": e["type"].rsplit(".", 1)[-1], "event_time": e["time"],
                     "category": p["category"], "unit_price": p["unit_price"], "unit_cost": p["unit_cost"],
                     "unit_margin": p["unit_price"] - p["unit_cost"]})
    return rows


def evaluate(measures: dict, name: str, rows: list[dict], where: dict | None = None):
    _, m = find_measure(measures, name)
    rows = [r for r in rows if all(str(r[k]) == str(v) for k, v in (where or {}).items())]
    if m["type"] == "ratio":
        num, den = evaluate(measures, m["numerator"], rows), evaluate(measures, m["denominator"], rows)
        return None if den == 0 else num / den
    rows = [r for r in rows if all(r[k] == v for k, v in m.get("filter", {}).items())]
    expr = m.get("expression", m.get("column"))
    return sum(eval(expr, {"__builtins__": {}}, r) for r in rows)   # expressions are column arithmetic only


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    models, measures = load_models(), load_measures()
    errors = check(models, measures)
    if errors:
        for e in errors:
            print(f"FAIL  {e}")
        return 1
    if argv and argv[0] == "render":
        for path, text in render().items():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            print(f"wrote {path.relative_to(ROOT)}")
        return 0
    n_tests = sum(len(c.get("tests", [])) for m in models["models"] for c in m["columns"])
    n_measures = sum(len(c["measures"]) for c in measures["cubes"])
    print(f"ok    {len(models['models'])} models, {n_tests} contract tests, {n_measures} measures")
    return 0


if __name__ == "__main__":
    sys.exit(main())
