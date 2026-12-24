"""Master data matching: does a supplier's item belong to a product we already know?

    python -m harrowquay_tools.master match examples/master/harbor-ceramics-2026-06.csv --db monday.db

Three outcomes, and only one of them is automatic:

    matched    the GTIN is in our crosswalk, and this supplier already supplies that product
    steward    anything else that could be a product: a new GTIN, no GTIN, or a GTIN that
               belongs to a product this supplier does not supply. A data steward decides;
               the nearest existing products are offered as candidates.
    rejected   the row breaks the feed's contract, such as an invalid GTIN check digit

Similar names never merge two products on their own. A blue serving set and a white one
share almost every word; they are still two products with two GTINs. The matcher offers the
similarity as evidence for a person, never as a decision.
"""

from __future__ import annotations

import argparse
import csv
import re
import sqlite3
import sys
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
CROSSWALK = ROOT / "data/master/product-identifiers.csv"
SYNONYMS = {"pc": "piece", "pcs": "piece", "pieces": "piece", "seat": "seat", "seats": "seat"}
MIN_SIMILARITY = 0.3          # below this, a name is not evidence of anything
REQUIRED = ("supplier", "supplier_item", "description", "pack_qty", "unit_cost")


def gtin_valid(gtin: str) -> bool:
    """GS1 check digit for GTIN-8, -12, -13 and -14."""
    if not re.fullmatch(r"\d{8}|\d{12,14}", gtin):
        return False
    body, check = gtin[:-1], int(gtin[-1])
    total = sum(int(d) * (3 if i % 2 == 0 else 1) for i, d in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == check


def tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z]+", text.lower())      # numbers are pack sizes and codes, not names
    return {SYNONYMS.get(w, w) for w in words}


def similarity(a: str, b: str) -> float:
    ta, tb = tokens(a), tokens(b)
    return len(ta & tb) / len(ta | tb) if ta | tb else 0.0


@dataclass
class Outcome:
    row: dict
    result: str                      # matched, steward or rejected
    sku: str | None = None
    reason: str = ""
    candidates: list[tuple[str, float]] = field(default_factory=list)


def load_crosswalk(path: Path = CROSSWALK) -> dict[str, dict]:
    with path.open(encoding="utf-8") as f:
        return {r["gtin"]: r for r in csv.DictReader(f)}


def match_row(row: dict, crosswalk: dict, products: dict[str, str], supplies: set[tuple[str, str]]) -> Outcome:
    missing = [k for k in REQUIRED if not row.get(k)]
    if missing:
        return Outcome(row, "rejected", reason=f"missing {', '.join(missing)}")
    gtin = (row.get("gtin") or "").strip()
    if gtin and not gtin_valid(gtin):
        return Outcome(row, "rejected", reason=f"GTIN {gtin} fails its check digit")
    candidates = sorted(((sku, round(similarity(row["description"], name), 2)) for sku, name in products.items()),
                        key=lambda c: (-c[1], c[0]))
    candidates = [c for c in candidates if c[1] >= MIN_SIMILARITY][:3]
    if gtin in crosswalk:
        sku = crosswalk[gtin]["sku"]
        if (row["supplier"], sku) in supplies:
            return Outcome(row, "matched", sku=sku, reason="GTIN in the crosswalk; supplier already supplies it")
        return Outcome(row, "steward", reason=f"GTIN belongs to {sku}, which {row['supplier']} does not supply",
                       candidates=[(sku, 1.0)])
    if gtin:
        return Outcome(row, "steward", reason=f"new GTIN {gtin}: a new product or an unrecorded identifier",
                       candidates=candidates)
    return Outcome(row, "steward", reason="no GTIN", candidates=candidates)


def match_feed(feed: Path, conn: sqlite3.Connection, crosswalk: dict | None = None) -> list[Outcome]:
    crosswalk = crosswalk if crosswalk is not None else load_crosswalk()
    products = {r[0]: r[1] for r in conn.execute("SELECT sku, name FROM products")}
    supplies = {(r[0], r[1]) for r in conn.execute("SELECT supplier, sku FROM supplier_items")}
    with feed.open(encoding="utf-8") as f:
        return [match_row(row, crosswalk, products, supplies) for row in csv.DictReader(f)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.master")
    sub = parser.add_subparsers(dest="command", required=True)
    m = sub.add_parser("match")
    m.add_argument("feed", type=Path)
    m.add_argument("--db", required=True)
    args = parser.parse_args(argv)
    conn = sqlite3.connect(args.db)
    outcomes = match_feed(args.feed, conn)
    for o in outcomes:
        item = o.row["supplier_item"] or "(no item code)"
        head = f"{o.result.upper():<9}{item:<13}"
        if o.result == "matched":
            print(f"{head}-> {o.sku}: {o.reason}")
        else:
            print(f"{head}{o.reason}")
            if o.candidates:
                print(" " * 22 + "nearest: " + ", ".join(f"{s} ({v:.2f})" for s, v in o.candidates))
            elif o.result == "steward":
                print(" " * 22 + "no similar product: likely new")
    counts = {k: sum(o.result == k for o in outcomes) for k in ("matched", "steward", "rejected")}
    print(f"{len(outcomes)} rows: {counts['matched']} matched, {counts['steward']} for a steward, "
          f"{counts['rejected']} rejected")
    return 0


if __name__ == "__main__":
    sys.exit(main())
