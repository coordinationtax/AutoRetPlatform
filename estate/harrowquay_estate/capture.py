"""Change capture for the lab estate: a snapshot, then the outbox, delivered at least once.

In production, Debezium does this job (Chapter 7, platform/data/). The lab estate runs on
SQLite, which Debezium does not read, so this relay reproduces the three behaviors the rest
of the platform depends on, and nothing more:

1. An initial snapshot. Before streaming, the relay reads current stock and open purchase
   orders in one read transaction, together with the outbox position at that moment. Every
   snapshot event carries that position as `snapshotoffset`, so a consumer knows which
   outbox events the snapshot already includes.
2. Routing. Each outbox row goes to the topic `retail.<domain>`, keyed by its subject, which
   is what Debezium's outbox event router does with `route.by.field: domain`.
3. At-least-once delivery. The relay publishes first and records its offset second. A crash
   between the two re-publishes events on restart, so every consumer must deduplicate by
   event id. The lab makes that crash easy to cause (`commit=False`).

The topics are JSON Lines files, one per topic, standing in for Kafka in tests and on a
laptop. `EventLog` keeps Kafka's essentials: an append-only log per topic, an offset per
record, and a key.

    python -m harrowquay_estate.capture --db monday.db --log build/topics --at 2026-06-01T08:00:00-05:00
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime
from pathlib import Path

from .db import connect, events

SNAPSHOT_SOURCES = {"stock": "/estate/wms", "purchase_orders": "/estate/procurement"}


def topic_for(source: str) -> str:
    return f"retail.{source.rsplit('/', 1)[-1]}"


class EventLog:
    """An append-only log per topic, in a directory: Kafka's shape, on a laptop."""

    def __init__(self, directory: str | Path):
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)

    def _path(self, topic: str) -> Path:
        return self.directory / f"{topic}.jsonl"

    def append(self, topic: str, key: str, value: dict) -> int:
        offset = len(self.read(topic))
        with self._path(topic).open("a", encoding="utf-8") as f:
            f.write(json.dumps({"topic": topic, "offset": offset, "key": key, "value": value}, sort_keys=True) + "\n")
        return offset

    def read(self, topic: str) -> list[dict]:
        path = self._path(topic)
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line]

    def topics(self) -> list[str]:
        return sorted(p.stem for p in self.directory.glob("*.jsonl"))

    def all_events(self) -> list[dict]:
        """Every event on every topic, as a consumer of all topics would receive them."""
        return [record["value"] for topic in self.topics() for record in self.read(topic)]


class Relay:
    """Snapshot once, then stream the outbox. State lives in a small JSON file."""

    def __init__(self, conn: sqlite3.Connection, log: EventLog, state_path: str | Path | None = None):
        self.conn = conn
        self.log = log
        self.state_path = Path(state_path) if state_path else log.directory / "_relay-state.json"

    # ------------------------------------------------------------------ state
    def state(self) -> dict:
        if self.state_path.exists():
            return json.loads(self.state_path.read_text(encoding="utf-8"))
        return {"snapshotOffset": None, "offset": 0}

    def _save(self, state: dict) -> None:
        self.state_path.write_text(json.dumps(state, sort_keys=True) + "\n", encoding="utf-8")

    # ------------------------------------------------------------------ snapshot
    def _read_snapshot(self) -> tuple[int, list[sqlite3.Row], list[sqlite3.Row], dict]:
        """One read transaction, so the rows and the outbox position agree."""
        self.conn.execute("BEGIN")
        try:
            position = self.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox").fetchone()[0]
            stock = self.conn.execute("SELECT * FROM stock ORDER BY sku, location").fetchall()
            pos = self.conn.execute(
                "SELECT * FROM purchase_orders WHERE status != 'received' ORDER BY id").fetchall()
            in_transit = {
                (r["sku"], r["to_loc"]): r["units"]
                for r in self.conn.execute(
                    "SELECT sku, to_loc, SUM(units) units FROM transfers WHERE status = 'in-transit' "
                    "GROUP BY sku, to_loc").fetchall()
            }
        finally:
            self.conn.execute("COMMIT")
        return position, stock, pos, in_transit

    def snapshot(self, at: datetime) -> int:
        """Publish the initial snapshot. Returns the number of snapshot events."""
        state = self.state()
        if state["snapshotOffset"] is not None:
            return 0
        position, stock, pos, in_transit = self._read_snapshot()
        count = 0
        for r in stock:
            subject = f"{r['sku']}@{r['location']}"
            self._publish({
                "specversion": "1.0", "id": f"snapshot/{position}/stock/{subject}",
                "source": SNAPSHOT_SOURCES["stock"], "type": "retail.wms.stock.snapshot",
                "subject": subject, "time": at.isoformat(), "datacontenttype": "application/json",
                "snapshotoffset": position,
                "data": {"sku": r["sku"], "location": r["location"], "onHand": r["on_hand"],
                         "reserved": r["reserved"], "held": r["held"],
                         "inTransit": in_transit.get((r["sku"], r["location"]), 0)},
            })
            count += 1
        for r in pos:
            self._publish({
                "specversion": "1.0", "id": f"snapshot/{position}/po/{r['id']}",
                "source": SNAPSHOT_SOURCES["purchase_orders"], "type": "retail.procurement.po.snapshot",
                "subject": r["id"], "time": at.isoformat(), "datacontenttype": "application/json",
                "snapshotoffset": position,
                "data": {"po": r["id"], "sku": r["sku"], "destination": r["destination"],
                         "ordered": r["quantity"], "confirmed": r["confirmed_quantity"],
                         "status": r["status"], "due": r["due"]},
            })
            count += 1
        self._save({"snapshotOffset": position, "offset": position})
        return count

    # ------------------------------------------------------------------ streaming
    def poll(self, commit: bool = True) -> int:
        """Publish every outbox event after the stored offset. With commit=False the offset is
        not saved, which is exactly what a crash between publish and commit looks like."""
        state = self.state()
        if state["snapshotOffset"] is None:
            raise RuntimeError("take the snapshot before streaming")
        published = 0
        last = state["offset"]
        for event in events(self.conn, after=state["offset"]):
            self._publish(event)
            last = event["sequence"]
            published += 1
        if commit:
            self._save(dict(state, offset=last))
        return published

    def _publish(self, event: dict) -> None:
        self.log.append(topic_for(event["source"]), event["subject"], event)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_estate.capture", description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True)
    parser.add_argument("--log", required=True, help="directory of topic files")
    parser.add_argument("--at", help="snapshot time, ISO 8601; defaults to now")
    args = parser.parse_args(argv)
    relay = Relay(connect(args.db), EventLog(args.log))
    at = datetime.fromisoformat(args.at) if args.at else datetime.now().astimezone()
    snapped = relay.snapshot(at)
    if snapped:
        print(f"snapshot: {snapped} events at outbox position {relay.state()['snapshotOffset']}")
    streamed = relay.poll()
    print(f"streamed: {streamed} events, offset {relay.state()['offset']}")
    for topic in relay.log.topics():
        print(f"  {topic:<24} {len(relay.log.read(topic)):>4} records")
    return 0


if __name__ == "__main__":
    sys.exit(main())
