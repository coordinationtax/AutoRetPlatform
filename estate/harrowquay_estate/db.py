"""Storage for the estate: schema, connections, the outbox and a controllable clock."""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path

CENTRAL = timezone(timedelta(hours=-5))

SCHEMA = """
CREATE TABLE IF NOT EXISTS locations (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, serves_channel TEXT
);
CREATE TABLE IF NOT EXISTS products (
  sku TEXT PRIMARY KEY, name TEXT NOT NULL, category TEXT NOT NULL,
  unit_cost REAL NOT NULL, unit_price REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS stock (
  sku TEXT NOT NULL REFERENCES products(sku), location TEXT NOT NULL REFERENCES locations(id),
  on_hand INTEGER NOT NULL, reserved INTEGER NOT NULL DEFAULT 0, held INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (sku, location),
  CHECK (on_hand >= 0 AND reserved >= 0 AND held >= 0 AND reserved + held <= on_hand)
);
CREATE TABLE IF NOT EXISTS orders (
  id TEXT PRIMARY KEY, channel TEXT NOT NULL, sku TEXT NOT NULL, quantity INTEGER NOT NULL,
  location TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS transfers (
  id TEXT PRIMARY KEY, sku TEXT NOT NULL, from_loc TEXT NOT NULL, to_loc TEXT NOT NULL,
  units INTEGER NOT NULL, booking TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS suppliers (id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS supplier_items (
  supplier TEXT NOT NULL REFERENCES suppliers(id), sku TEXT NOT NULL REFERENCES products(sku),
  unit_cost REAL NOT NULL, lead_days INTEGER NOT NULL, PRIMARY KEY (supplier, sku)
);
CREATE TABLE IF NOT EXISTS purchase_orders (
  id TEXT PRIMARY KEY, supplier TEXT NOT NULL, sku TEXT NOT NULL, quantity INTEGER NOT NULL,
  unit_cost REAL NOT NULL, destination TEXT NOT NULL, due TEXT NOT NULL, status TEXT NOT NULL,
  confirmed_quantity INTEGER, created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS lanes (
  origin TEXT NOT NULL, destination TEXT NOT NULL, service TEXT NOT NULL,
  rate_per_unit REAL NOT NULL, transit_hours INTEGER NOT NULL, priority_receiving INTEGER NOT NULL,
  PRIMARY KEY (origin, destination, service)
);
CREATE TABLE IF NOT EXISTS dock_capacity (
  location TEXT NOT NULL, day TEXT NOT NULL, slots_free INTEGER NOT NULL, PRIMARY KEY (location, day)
);
CREATE TABLE IF NOT EXISTS bookings (
  id TEXT PRIMARY KEY, origin TEXT NOT NULL, destination TEXT NOT NULL, service TEXT NOT NULL,
  units INTEGER NOT NULL, cost REAL NOT NULL, eta TEXT NOT NULL, created_at TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'booked'
);
CREATE TABLE IF NOT EXISTS delivery_promises (
  sku TEXT NOT NULL REFERENCES products(sku), channel TEXT NOT NULL, extend_days INTEGER NOT NULL,
  published_at TEXT NOT NULL, PRIMARY KEY (sku, channel)
);
CREATE TABLE IF NOT EXISTS outbox (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, id TEXT UNIQUE NOT NULL, source TEXT NOT NULL,
  domain TEXT NOT NULL, type TEXT NOT NULL, subject TEXT NOT NULL, time TEXT NOT NULL, data TEXT NOT NULL
);
"""


class Clock:
    """Real time by default; a scenario sets and advances it explicitly."""

    def __init__(self, at: datetime | None = None):
        self._at = at

    def now(self) -> datetime:
        return self._at or datetime.now(CENTRAL).replace(microsecond=0)

    def set(self, at: datetime) -> None:
        self._at = at

    def advance(self, **delta) -> None:
        self._at = self.now() + timedelta(**delta)


def connect(path: str | Path = ":memory:") -> sqlite3.Connection:
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    return conn


def emit(conn: sqlite3.Connection, clock: Clock, source: str, type_: str, subject: str, data: dict) -> None:
    """Write one CloudEvents record to the outbox. Call only inside a transaction.

    `domain` (wms, oms, procurement, tms) is the column change capture routes by: it becomes
    the Kafka topic retail.<domain> (Chapter 7)."""
    seq = conn.execute("SELECT COALESCE(MAX(seq), 0) + 1 FROM outbox").fetchone()[0]
    conn.execute(
        "INSERT INTO outbox (id, source, domain, type, subject, time, data) VALUES (?, ?, ?, ?, ?, ?, ?)",
        (f"{source}/{seq}", source, source.rsplit("/", 1)[-1], type_, subject, clock.now().isoformat(),
         json.dumps(data, sort_keys=True)),
    )


def events(conn: sqlite3.Connection, after: int = 0) -> list[dict]:
    """Read the outbox as CloudEvents 1.0 documents, in commit order."""
    rows = conn.execute("SELECT * FROM outbox WHERE seq > ? ORDER BY seq", (after,)).fetchall()
    return [
        {
            "specversion": "1.0", "id": r["id"], "source": r["source"], "type": r["type"],
            "subject": r["subject"], "time": r["time"], "datacontenttype": "application/json",
            "sequence": r["seq"], "data": json.loads(r["data"]),
        }
        for r in rows
    ]
