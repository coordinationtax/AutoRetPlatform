"""The inventory-state model: one definition of every inventory number, built from events.

Six numbers describe a SKU at a location, and each has exactly one definition:

    onHand      units physically in the building
    reserved    units promised to customer orders and not yet shipped
    held        units set aside for a reason other than a customer order (released when the reason ends)
    available   onHand - reserved - held            (what can be promised now)
    inTransit   units shipped to this location and not yet received
    onOrder     units confirmed by suppliers for this location and not yet received

The model is a projection. It starts from a snapshot and applies change events, and every
event is a delta, so the result does not depend on the order events arrive in across topics,
and applying the same event twice changes nothing. Both properties are tested.

    python -m harrowquay_tools.inventory project build/topics --sku HOME-114
    python -m harrowquay_tools.inventory project build/topics --sku HOME-114 --as-of 2026-06-01T09:00:00-05:00
    python -m harrowquay_tools.inventory reconcile build/topics --db monday.db
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

NUMBERS = ("onHand", "reserved", "held", "available", "inTransit", "onOrder")


@dataclass
class Position:
    onHand: int = 0
    reserved: int = 0
    held: int = 0
    inTransit: int = 0
    onOrder: int = 0

    @property
    def available(self) -> int:
        return self.onHand - self.reserved - self.held

    def as_dict(self) -> dict:
        return dict(asdict(self), available=self.available)


class ProjectionError(Exception):
    pass


@dataclass
class InventoryState:
    positions: dict[tuple[str, str], Position] = field(default_factory=dict)
    po_open: dict[str, tuple[str, str, int]] = field(default_factory=dict)   # po -> (sku, location, units)
    seen: set[str] = field(default_factory=set)
    snapshot_offset: int | None = None
    backordered: dict[tuple[str, str], int] = field(default_factory=dict)
    ignored: int = 0

    def at(self, sku: str, location: str) -> Position:
        return self.positions.setdefault((sku, location), Position())

    # ------------------------------------------------------------------ applying events
    def apply(self, event: dict) -> bool:
        """Apply one event. Returns False if it changed nothing (a duplicate, or already in the snapshot)."""
        if event["id"] in self.seen:
            return False
        kind = event["type"]
        if kind.endswith(".snapshot"):
            self._snapshot(event)
        else:
            if self.snapshot_offset is None:
                raise ProjectionError(f"{event['id']} arrived before any snapshot")
            if event.get("sequence", 0) <= self.snapshot_offset:
                self.seen.add(event["id"])
                return False
            self._delta(event)
        self.seen.add(event["id"])
        return True

    def _snapshot(self, event: dict) -> None:
        offset = event["snapshotoffset"]
        if self.snapshot_offset is not None and offset != self.snapshot_offset:
            raise ProjectionError("snapshot events from two different snapshots")
        self.snapshot_offset = offset
        d = event["data"]
        if event["type"] == "retail.wms.stock.snapshot":
            p = self.at(d["sku"], d["location"])
            p.onHand, p.reserved, p.held, p.inTransit = d["onHand"], d["reserved"], d["held"], d["inTransit"]
        elif event["type"] == "retail.procurement.po.snapshot":
            units = d["ordered"] if d["confirmed"] is None else d["confirmed"]
            self._set_po(d["po"], d["sku"], d["destination"], units)

    def _set_po(self, po: str, sku: str, location: str, units: int) -> None:
        old = self.po_open.get(po)
        if old:
            self.at(old[0], old[1]).onOrder -= old[2]
        self.po_open[po] = (sku, location, units)
        self.at(sku, location).onOrder += units

    def _delta(self, event: dict) -> None:
        d, kind = event["data"], event["type"]
        if kind == "retail.oms.order.reserved":
            self.at(d["sku"], d["location"]).reserved += d["quantity"]
        elif kind == "retail.oms.order.backordered":
            key = (d["sku"], d["location"])
            self.backordered[key] = self.backordered.get(key, 0) + d["quantity"]
        elif kind == "retail.wms.stock.held":
            self.at(d["sku"], d["location"]).held += d["units"]
        elif kind == "retail.wms.stock.released":
            self.at(d["sku"], d["location"]).held -= d["units"]
        elif kind == "retail.wms.transfer.shipped":
            self.at(d["sku"], d["from"]).onHand -= d["units"]
            self.at(d["sku"], d["to"]).inTransit += d["units"]
        elif kind == "retail.wms.transfer.received":
            p = self.at(d["sku"], d["location"])
            p.onHand += d["units"]
            p.inTransit -= d["units"]
        elif kind == "retail.procurement.po.created":
            self._set_po(d["po"], d["sku"], d["destination"], d["quantity"])
        elif kind in ("retail.procurement.po.confirmed", "retail.procurement.po.short-confirmed"):
            sku, location, _ = self.po_open.get(d["po"], (d["sku"], None, 0))
            if location is None:
                raise ProjectionError(f"{d['po']} confirmed but never seen")
            self._set_po(d["po"], sku, location, d["confirmed"])
        else:
            self.ignored += 1      # an event that does not move inventory, such as a freight booking


def project(events: list[dict], as_of: datetime | None = None) -> InventoryState:
    """Snapshot events first, then deltas; optionally stop at a point in time."""
    state = InventoryState()
    snapshots = [e for e in events if e["type"].endswith(".snapshot")]
    if as_of and snapshots and min(datetime.fromisoformat(e["time"]) for e in snapshots) > as_of:
        raise ProjectionError("the log starts at its snapshot; history before it is not in the log")
    deltas = [e for e in events if not e["type"].endswith(".snapshot")]
    for e in snapshots + deltas:
        if as_of and datetime.fromisoformat(e["time"]) > as_of and not e["type"].endswith(".snapshot"):
            continue
        state.apply(e)
    return state


# ------------------------------------------------------------------ the three truths, compared
def transactional_truth(conn: sqlite3.Connection) -> dict[tuple[str, str], dict]:
    rows = conn.execute("SELECT * FROM stock").fetchall()
    return {(r["sku"], r["location"]): {"onHand": r["on_hand"], "reserved": r["reserved"], "held": r["held"],
                                        "available": r["on_hand"] - r["reserved"] - r["held"]}
            for r in rows}


def reconcile(state: InventoryState, conn: sqlite3.Connection) -> list[str]:
    """Every difference between the projection and the warehouse's own tables."""
    truth = transactional_truth(conn)
    differences = []
    for key in sorted(set(truth) | set(state.positions)):
        expected = truth.get(key)
        got = state.positions.get(key)
        if expected is None:
            differences.append(f"{key[0]}@{key[1]}: in the projection, not in the warehouse")
            continue
        got_d = got.as_dict() if got else Position().as_dict()
        for number in ("onHand", "reserved", "held", "available"):
            if got_d[number] != expected[number]:
                differences.append(f"{key[0]}@{key[1]} {number}: warehouse {expected[number]}, projection {got_d[number]}")
    return differences


def compare(state: InventoryState, conn: sqlite3.Connection, sku: str, channel: str) -> list[str]:
    """Three answers to one question: how many can this channel promise now?"""
    from harrowquay_estate.domain import Estate
    estate = Estate(conn)
    atp = estate.available_to_promise(sku, channel)
    legacy = estate.legacy_inventory_feed(sku)["available"]
    projected = state.positions.get((sku, atp["location"]), Position()).available
    return [
        f"How many {sku} can the {channel} channel promise now?",
        f"  {'order management, available to promise':<46}{atp['availableToPromise']:>6}   transactional truth, {atp['location']}",
        f"  {'projection from events, available':<46}{projected:>6}   analytical truth, {atp['location']}",
        f"  {'legacy inventory feed':<46}{legacy:>6}   no declared truth: on hand, every location",
    ]


def load_events(log_dir: str | Path) -> list[dict]:
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "estate"))
    from harrowquay_estate.capture import EventLog
    return EventLog(log_dir).all_events()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.inventory")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("project")
    p.add_argument("log")
    p.add_argument("--sku", required=True)
    p.add_argument("--as-of")
    r = sub.add_parser("reconcile")
    r.add_argument("log")
    r.add_argument("--db", required=True)
    c = sub.add_parser("compare")
    c.add_argument("log")
    c.add_argument("--db", required=True)
    c.add_argument("--sku", required=True)
    c.add_argument("--channel", default="web")
    args = parser.parse_args(argv)

    events = load_events(args.log)
    if args.command == "project":
        as_of = datetime.fromisoformat(args.as_of) if args.as_of else None
        try:
            state = project(events, as_of)
        except ProjectionError as e:
            print(f"FAIL  {e}")
            return 1
        print(f"{args.sku}" + (f" as of {args.as_of}" if args.as_of else ""))
        print(f"  {'location':<12}" + "".join(f"{n:>11}" for n in NUMBERS))
        for (sku, location), pos in sorted(state.positions.items()):
            if sku == args.sku:
                d = pos.as_dict()
                print(f"  {location:<12}" + "".join(f"{d[n]:>11}" for n in NUMBERS))
        back = {loc: n for (sku, loc), n in state.backordered.items() if sku == args.sku}
        if back:
            print("  backordered: " + ", ".join(f"{n} units at {loc}" for loc, n in sorted(back.items())))
        return 0

    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "estate"))
    from harrowquay_estate.db import connect
    conn = connect(args.db)
    state = project(events)
    if args.command == "compare":
        for line in compare(state, conn, args.sku, args.channel):
            print(line)
        return 0
    differences = reconcile(state, conn)
    print(f"events: {len(events)} ({len(state.seen)} distinct), positions compared: {len(transactional_truth(conn))}")
    if differences:
        for d in differences:
            print(f"DIFF  {d}")
        return 1
    print("ok    the projection matches the warehouse on every SKU and location")
    return 0


if __name__ == "__main__":
    sys.exit(main())
