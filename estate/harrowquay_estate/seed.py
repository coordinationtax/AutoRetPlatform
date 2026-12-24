"""Deterministic synthetic data for the lab.

Random products and stock fill the catalog; the products and facts from the running case
are fixed so every reader's lab reproduces the same Monday and the same Sunday.
"""

from __future__ import annotations

import random
import sqlite3

# category: (SKU prefix, lowest unit cost, highest unit cost)
CATEGORIES = {
    "home": ("HOME", 8, 40), "kitchen": ("KITCH", 5, 30),
    "outdoor-furniture": ("OUTFRN", 60, 400), "outdoor-living": ("OUTLIV", 10, 80),
}
LOCATIONS = [("DC-EAST", "distribution-center", "stores"),
             ("DC-CENTRAL", "distribution-center", "web"),
             ("DC-WEST", "distribution-center", None)]

# The running case, fixed. Unit price minus cost is the $18 contribution from the first book.
FIXED_PRODUCTS = [
    ("HOME-114", "Ceramic serving set, promotion item", "home", 27.0, 45.0),
    ("PATIO-SET-4", "Four-seat patio set", "outdoor-furniture", 250.0, 499.0),
]
FIXED_STOCK = [
    # sku, location, on_hand, reserved
    ("HOME-114", "DC-CENTRAL", 200, 20),
    ("HOME-114", "DC-EAST", 900, 0),
    ("HOME-114", "DC-WEST", 0, 0),
    ("PATIO-SET-4", "DC-CENTRAL", 120, 15),
    ("PATIO-SET-4", "DC-EAST", 340, 22),
    ("PATIO-SET-4", "DC-WEST", 210, 9),
]
FIXED_SUPPLIERS = [("SUP-HOME-03", "Harbor Ceramics"), ("SUP-OUTDOOR-07", "Lakeside Outdoor Works")]
FIXED_SUPPLIER_ITEMS = [("SUP-HOME-03", "HOME-114", 27.0, 21), ("SUP-OUTDOOR-07", "PATIO-SET-4", 250.0, 28)]
FIXED_PURCHASE_ORDERS = [
    ("PO-07781", "SUP-HOME-03", "HOME-114", 3000, 27.0, "DC-CENTRAL", "2026-06-05", "open", None, "2026-05-08T10:00:00-05:00"),
]
# Contract rate 10.50 per unit; premium 30.00 per unit, almost three times, with priority receiving.
FIXED_LANES = [
    ("DC-EAST", "DC-CENTRAL", "contract", 10.50, 48, 0),
    ("DC-EAST", "DC-CENTRAL", "premium", 30.00, 18, 1),
]
# The central DC's receiving dock is booked solid Monday to Wednesday of promotion week.
FIXED_DOCK = [("DC-CENTRAL", "2026-06-01", 0), ("DC-CENTRAL", "2026-06-02", 0),
              ("DC-CENTRAL", "2026-06-03", 0), ("DC-CENTRAL", "2026-06-04", 6)]


def seed(conn: sqlite3.Connection, seed_value: int = 42, products_per_category: int = 15) -> dict:
    rng = random.Random(seed_value)
    if conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]:
        raise RuntimeError("database already seeded")
    conn.execute("BEGIN")
    try:
        _insert(conn, rng, products_per_category)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return {table: conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            for table in ("locations", "products", "stock", "suppliers", "purchase_orders", "lanes")}


def _insert(conn: sqlite3.Connection, rng: random.Random, products_per_category: int) -> None:
    conn.executemany("INSERT INTO locations VALUES (?, ?, ?)", LOCATIONS)
    conn.executemany("INSERT INTO products VALUES (?, ?, ?, ?, ?)", FIXED_PRODUCTS)
    conn.executemany("INSERT INTO suppliers VALUES (?, ?)", FIXED_SUPPLIERS)
    for i, (category, (prefix, low, high)) in enumerate(CATEGORIES.items(), start=1):
        supplier = f"SUP-{prefix}-{i:02d}"
        conn.execute("INSERT INTO suppliers VALUES (?, ?)", (supplier, f"Synthetic supplier {i}"))
        for n in range(1, products_per_category + 1):
            sku = f"{prefix}-{n:03d}"
            cost = round(rng.uniform(low, high), 2)
            conn.execute("INSERT INTO products VALUES (?, ?, ?, ?, ?)",
                         (sku, f"Synthetic {category} item {n}", category, cost, round(cost * rng.uniform(1.4, 2.1), 2)))
            conn.execute("INSERT INTO supplier_items VALUES (?, ?, ?, ?)", (supplier, sku, cost, rng.randint(7, 35)))
            for location, _, _ in LOCATIONS:
                on_hand = rng.randint(0, 600)
                conn.execute("INSERT INTO stock (sku, location, on_hand, reserved) VALUES (?, ?, ?, ?)",
                             (sku, location, on_hand, rng.randint(0, on_hand // 10)))
    conn.executemany("INSERT INTO stock (sku, location, on_hand, reserved) VALUES (?, ?, ?, ?)", FIXED_STOCK)
    conn.executemany("INSERT INTO supplier_items VALUES (?, ?, ?, ?)", FIXED_SUPPLIER_ITEMS)
    conn.executemany("INSERT INTO purchase_orders VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", FIXED_PURCHASE_ORDERS)
    for origin, _, _ in LOCATIONS:
        for destination, _, _ in LOCATIONS:
            if origin != destination and (origin, destination) != ("DC-EAST", "DC-CENTRAL"):
                rate = round(rng.uniform(6, 14), 2)
                conn.execute("INSERT INTO lanes VALUES (?, ?, 'contract', ?, ?, 0)", (origin, destination, rate, rng.choice([36, 48, 72])))
                conn.execute("INSERT INTO lanes VALUES (?, ?, 'premium', ?, ?, 1)", (origin, destination, round(rate * 2.8, 2), 18))
    conn.executemany("INSERT INTO lanes VALUES (?, ?, ?, ?, ?, ?)", FIXED_LANES)
    conn.executemany("INSERT INTO dock_capacity VALUES (?, ?, ?)", FIXED_DOCK)
