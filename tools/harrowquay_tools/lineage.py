"""Lineage: from a business measure back to the systems of record it comes from.

    python -m harrowquay_tools.lineage fill_rate

The graph is built from three catalogs, not discovered at run time: measures.yaml (measures and
the model they read), models.yaml (models, their inputs and the event types they read) and
truths.yaml (which topic carries each event type, and which system and tables own it). Because
the catalogs are checked on every build, the lineage cannot describe a path that does not exist.
OpenLineage run events from each model build (build/lineage/) carry the same edges at run
time, for a lineage server such as Marquez or OpenMetadata.
"""

from __future__ import annotations

import sys

from . import truths
from .semantic import find_measure, load_measures, load_models


def upstream(name: str) -> list[tuple[int, str]]:
    """Every node a measure depends on, depth first, each printed once."""
    measures, models, catalog = load_measures(), load_models(), truths.load()
    lines: list[tuple[int, str]] = []
    seen: set[str] = set()

    def emit(depth: int, key: str, label: str) -> bool:
        if key in seen:
            lines.append((depth, f"{label} (see above)"))
            return False
        seen.add(key)
        lines.append((depth, label))
        return True

    def system_tables(system: str, truth: str) -> str:
        names = [t["name"] for t in catalog["tables"] if t["system"] == system and t["truth"] == truth]
        owner = next(t["owner"] for t in catalog["tables"] if t["system"] == system and t["truth"] == truth)
        return f"{', '.join(names)} (owner {owner})"

    def visit_source(depth: int, key: str) -> None:
        source = models["sources"][key]
        if source["truth"] == "master":
            table = next(t for t in catalog["tables"] if t["name"] == source["estateTable"])
            emit(depth, f"master:{key}", f"master data {source['estateTable']} in {table['system'].upper()} "
                                         f"(master truth, owner {table['owner']})")

    def visit_model(depth: int, model_name: str) -> None:
        m = next(x for x in models["models"] if x["name"] == model_name)
        if not emit(depth, f"model:{model_name}", f"model {model_name} ({m['layer']})"):
            return
        if m["layer"] == "staging":
            types = list(m["eventTypes"])
            if emit(depth + 1, f"events:{','.join(types)}", f"raw events {', '.join(types)}"):
                topics = sorted({truths.topic_for_event(catalog, t) for t in types})
                for topic in topics:
                    system = topic.removeprefix("retail.")
                    emit(depth + 2, f"topic:{topic}", f"topic {topic}, captured from the {system.upper()} outbox")
                    emit(depth + 3, f"system:{system}",
                         f"{system.upper()} tables {system_tables(system, 'transactional')}, transactional truth")
        else:
            for ref in m["refs"]:
                if ref in models["sources"]:
                    visit_source(depth + 1, ref)
                else:
                    visit_model(depth + 1, ref)

    def visit_measure(depth: int, measure_name: str) -> None:
        cube, m = find_measure(measures, measure_name)
        if m["type"] == "ratio":
            label = f"measure {measure_name} = {m['numerator']} / {m['denominator']} (owner {m['owner']})"
        else:
            expr = m.get("expression", m.get("column"))
            where = "".join(f" where {k} = {v}" for k, v in m.get("filter", {}).items())
            label = f"measure {measure_name} = sum({expr}){where} (owner {m['owner']})"
        if not emit(depth, f"measure:{measure_name}", label):
            return
        if m["type"] == "ratio":
            visit_measure(depth + 1, m["numerator"])
            visit_measure(depth + 1, m["denominator"])
        else:
            visit_model(depth + 1, cube["model"])

    visit_measure(0, name)
    return lines


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    try:
        lines = upstream(argv[0])
    except KeyError as e:
        print(f"FAIL  {e.args[0]}")
        return 1
    for depth, label in lines:
        print(("    " * depth) + ("\u2514\u2500 " if depth else "") + label)
    return 0


if __name__ == "__main__":
    sys.exit(main())
