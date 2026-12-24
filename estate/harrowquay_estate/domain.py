"""The business rules of the four systems of record.

These are the rules the platform must never reimplement: Chapter 10 exposes them through
capabilities, and the capability gateway calls them rather than duplicating them.
"""

from __future__ import annotations

import math
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta

from .db import Clock, emit


class DomainError(Exception):
    """A business rule refused the request. `code` is stable; `message` is for people."""

    def __init__(self, code: str, message: str, status: int = 409):
        super().__init__(message)
        self.code, self.message, self.status = code, message, status


class Estate:
    def __init__(self, conn: sqlite3.Connection, clock: Clock | None = None):
        self.conn, self.clock = conn, clock or Clock()
        self.lane_remarks: dict[tuple[str, str, str], str] = {}   # carriers' free text, passed through (Chapter 20)

    # ------------------------------------------------------------------ plumbing
    @contextmanager
    def tx(self):
        """One business transaction: state changes and their events commit together or not at all."""
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def _next_id(self, table: str, prefix: str) -> str:
        n = self.conn.execute(f"SELECT COUNT(*) + 1 FROM {table}").fetchone()[0]
        return f"{prefix}-{n:05d}"

    def _stock(self, sku: str, location: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM stock WHERE sku = ? AND location = ?", (sku, location)).fetchone()
        if row is None:
            raise DomainError("unknown-stock", f"no stock record for {sku} at {location}", 404)
        return row

    @staticmethod
    def _available(row: sqlite3.Row) -> int:
        return row["on_hand"] - row["reserved"] - row["held"]

    def _require_product(self, sku: str) -> sqlite3.Row:
        row = self.conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
        if row is None:
            raise DomainError("unknown-sku", f"{sku} is not a product", 404)
        return row

    # ------------------------------------------------------------------ warehouse management (wms)
    def inventory(self, sku: str) -> list[dict]:
        self._require_product(sku)
        rows = self.conn.execute("SELECT * FROM stock WHERE sku = ? ORDER BY location", (sku,)).fetchall()
        return [
            {"location": r["location"], "onHand": r["on_hand"], "reserved": r["reserved"],
             "held": r["held"], "available": self._available(r)}
            for r in rows
        ]

    def hold(self, sku: str, location: str, units: int, reason: str) -> dict:
        if units <= 0:
            raise DomainError("invalid-units", "units must be positive", 400)
        with self.tx():
            row = self._stock(sku, location)
            if units > self._available(row):
                raise DomainError("insufficient-available",
                                  f"cannot hold {units}: only {self._available(row)} available at {location}")
            self.conn.execute("UPDATE stock SET held = held + ? WHERE sku = ? AND location = ?", (units, sku, location))
            emit(self.conn, self.clock, "/estate/wms", "retail.wms.stock.held", sku,
                 {"sku": sku, "location": location, "units": units, "reason": reason})
        return {"sku": sku, "location": location, "held": units}

    def release_hold(self, sku: str, location: str, units: int, reason: str) -> dict:
        """Undo a hold: the compensation for an expired or abandoned preparation (Chapter 10)."""
        if units <= 0:
            raise DomainError("invalid-units", "units must be positive", 400)
        with self.tx():
            row = self._stock(sku, location)
            if units > row["held"]:
                raise DomainError("not-held", f"cannot release {units}: only {row['held']} held at {location}")
            self.conn.execute("UPDATE stock SET held = held - ? WHERE sku = ? AND location = ?", (units, sku, location))
            emit(self.conn, self.clock, "/estate/wms", "retail.wms.stock.released", sku,
                 {"sku": sku, "location": location, "units": units, "reason": reason})
        return {"sku": sku, "location": location, "released": units}

    def create_transfer(self, sku: str, origin: str, destination: str, units: int, booking: str | None = None,
                        from_hold: bool = False) -> dict:
        """Ship units between locations. With from_hold, the units come out of a hold placed by a
        preparation, and the release and the shipment happen in one transaction."""
        if units <= 0:
            raise DomainError("invalid-units", "units must be positive", 400)
        if origin == destination:
            raise DomainError("same-location", "origin and destination must differ", 400)
        with self.tx():
            row = self._stock(sku, origin)
            self._stock(sku, destination)
            if from_hold:
                if units > row["held"]:
                    raise DomainError("not-held", f"cannot transfer {units} from hold: only {row['held']} held at {origin}")
                self.conn.execute("UPDATE stock SET held = held - ? WHERE sku = ? AND location = ?", (units, sku, origin))
                emit(self.conn, self.clock, "/estate/wms", "retail.wms.stock.released", sku,
                     {"sku": sku, "location": origin, "units": units, "reason": "shipped on transfer"})
            elif units > self._available(row):
                raise DomainError(
                    "insufficient-available",
                    f"cannot transfer {units}: only {self._available(row)} available at {origin} "
                    f"(on hand {row['on_hand']}, reserved {row['reserved']}, held {row['held']})",
                )
            transfer_id = self._next_id("transfers", "TR")
            self.conn.execute("UPDATE stock SET on_hand = on_hand - ? WHERE sku = ? AND location = ?",
                              (units, sku, origin))
            self.conn.execute(
                "INSERT INTO transfers VALUES (?, ?, ?, ?, ?, ?, 'in-transit', ?)",
                (transfer_id, sku, origin, destination, units, booking, self.clock.now().isoformat()),
            )
            emit(self.conn, self.clock, "/estate/wms", "retail.wms.transfer.shipped", transfer_id,
                 {"transfer": transfer_id, "sku": sku, "from": origin, "to": destination,
                  "units": units, "booking": booking})
        return {"transfer": transfer_id, "status": "in-transit"}

    def receive_transfer(self, transfer_id: str) -> dict:
        with self.tx():
            t = self.conn.execute("SELECT * FROM transfers WHERE id = ?", (transfer_id,)).fetchone()
            if t is None:
                raise DomainError("unknown-transfer", f"{transfer_id} does not exist", 404)
            if t["status"] != "in-transit":
                raise DomainError("already-received", f"{transfer_id} is {t['status']}")
            self.conn.execute("UPDATE stock SET on_hand = on_hand + ? WHERE sku = ? AND location = ?",
                              (t["units"], t["sku"], t["to_loc"]))
            self.conn.execute("UPDATE transfers SET status = 'received' WHERE id = ?", (transfer_id,))
            emit(self.conn, self.clock, "/estate/wms", "retail.wms.transfer.received", transfer_id,
                 {"transfer": transfer_id, "sku": t["sku"], "location": t["to_loc"], "units": t["units"]})
        return {"transfer": transfer_id, "status": "received"}

    # ------------------------------------------------------------------ order management (oms)
    def _channel_location(self, channel: str) -> str:
        row = self.conn.execute("SELECT id FROM locations WHERE serves_channel = ?", (channel,)).fetchone()
        if row is None:
            raise DomainError("unknown-channel", f"no location serves channel {channel}", 404)
        return row["id"]

    def available_to_promise(self, sku: str, channel: str) -> dict:
        self._require_product(sku)
        location = self._channel_location(channel)
        return {"sku": sku, "channel": channel, "location": location,
                "availableToPromise": self._available(self._stock(sku, location))}

    def legacy_inventory_feed(self, sku: str) -> dict:
        """The feed the website used on Monday. It counts every unit owned, including units
        already promised to customers and units on hold. Kept on purpose: it is the bug."""
        self._require_product(sku)
        total = self.conn.execute("SELECT COALESCE(SUM(on_hand), 0) FROM stock WHERE sku = ?", (sku,)).fetchone()[0]
        return {"sku": sku, "available": total, "deprecated": True}

    def place_order(self, channel: str, sku: str, quantity: int) -> dict:
        if quantity <= 0:
            raise DomainError("invalid-quantity", "quantity must be positive", 400)
        self._require_product(sku)
        location = self._channel_location(channel)
        with self.tx():
            order_id = self._next_id("orders", "ORD")
            row = self._stock(sku, location)
            if quantity <= self._available(row):
                status = "reserved"
                self.conn.execute("UPDATE stock SET reserved = reserved + ? WHERE sku = ? AND location = ?",
                                  (quantity, sku, location))
            else:
                status = "backordered"
            self.conn.execute("INSERT INTO orders VALUES (?, ?, ?, ?, ?, ?, ?)",
                              (order_id, channel, sku, quantity, location, status, self.clock.now().isoformat()))
            emit(self.conn, self.clock, "/estate/oms", f"retail.oms.order.{status}", order_id,
                 {"order": order_id, "channel": channel, "sku": sku, "quantity": quantity, "location": location})
        return {"order": order_id, "status": status, "location": location}

    # ------------------------------------------------------------------ procurement
    def purchase_orders(self, sku: str) -> list[dict]:
        rows = self.conn.execute("SELECT * FROM purchase_orders WHERE sku = ? ORDER BY id", (sku,)).fetchall()
        return [dict(r) for r in rows]

    def create_purchase_order(self, supplier: str, sku: str, quantity: int, destination: str, due: str) -> dict:
        if quantity <= 0:
            raise DomainError("invalid-quantity", "quantity must be positive", 400)
        item = self.conn.execute("SELECT * FROM supplier_items WHERE supplier = ? AND sku = ?",
                                 (supplier, sku)).fetchone()
        if item is None:
            raise DomainError("supplier-not-approved", f"{supplier} is not approved to supply {sku}")
        with self.tx():
            po_id = self._next_id("purchase_orders", "PO")
            self.conn.execute(
                "INSERT INTO purchase_orders VALUES (?, ?, ?, ?, ?, ?, ?, 'open', NULL, ?)",
                (po_id, supplier, sku, quantity, item["unit_cost"], destination, due, self.clock.now().isoformat()),
            )
            emit(self.conn, self.clock, "/estate/procurement", "retail.procurement.po.created", po_id,
                 {"po": po_id, "supplier": supplier, "sku": sku, "quantity": quantity,
                  "valueUSD": round(quantity * item["unit_cost"], 2), "destination": destination, "due": due})
        return {"po": po_id, "status": "open", "valueUSD": round(quantity * item["unit_cost"], 2)}

    def confirm_purchase_order(self, po_id: str, confirmed_quantity: int) -> dict:
        with self.tx():
            po = self.conn.execute("SELECT * FROM purchase_orders WHERE id = ?", (po_id,)).fetchone()
            if po is None:
                raise DomainError("unknown-po", f"{po_id} does not exist", 404)
            if not 0 <= confirmed_quantity <= po["quantity"]:
                raise DomainError("invalid-quantity", "confirmed quantity must be between 0 and the ordered quantity", 400)
            status = "confirmed" if confirmed_quantity == po["quantity"] else "short-confirmed"
            self.conn.execute("UPDATE purchase_orders SET status = ?, confirmed_quantity = ? WHERE id = ?",
                              (status, confirmed_quantity, po_id))
            emit(self.conn, self.clock, "/estate/procurement", f"retail.procurement.po.{status}", po_id,
                 {"po": po_id, "sku": po["sku"], "ordered": po["quantity"], "confirmed": confirmed_quantity,
                  "fillRate": round(confirmed_quantity / po["quantity"], 3), "due": po["due"]})
        return {"po": po_id, "status": status}

    # ------------------------------------------------------------------ transportation (tms)
    def quote(self, origin: str, destination: str, units: int, service: str) -> dict:
        lane = self.conn.execute("SELECT * FROM lanes WHERE origin = ? AND destination = ? AND service = ?",
                                 (origin, destination, service)).fetchone()
        if lane is None:
            raise DomainError("no-lane", f"no {service} service from {origin} to {destination}", 404)
        arrival = self.clock.now() + timedelta(hours=lane["transit_hours"])
        if not lane["priority_receiving"]:
            arrival = self._next_dock_slot(destination, arrival)
        quote = {"origin": origin, "destination": destination, "service": service, "units": units,
                 "costUSD": round(math.ceil(units) * lane["rate_per_unit"], 2), "eta": arrival.isoformat()}
        remark = self.lane_remarks.get((origin, destination, service))
        if remark:
            quote["carrierRemarks"] = remark      # whatever the carrier typed; nobody checks it here
        return quote

    def _next_dock_slot(self, location: str, arrival: datetime) -> datetime:
        for _ in range(14):
            row = self.conn.execute("SELECT slots_free FROM dock_capacity WHERE location = ? AND day = ?",
                                    (location, arrival.date().isoformat())).fetchone()
            if row is None or row["slots_free"] > 0:
                return arrival
            arrival = (arrival + timedelta(days=1)).replace(hour=7, minute=0)
        raise DomainError("no-dock-capacity", f"no receiving slot at {location} within 14 days")

    def book(self, origin: str, destination: str, units: int, service: str) -> dict:
        q = self.quote(origin, destination, units, service)
        with self.tx():
            booking_id = self._next_id("bookings", "BK")
            self.conn.execute("INSERT INTO bookings (id, origin, destination, service, units, cost, eta, created_at) "
                              "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                              (booking_id, origin, destination, service, units, q["costUSD"], q["eta"],
                               self.clock.now().isoformat()))
            emit(self.conn, self.clock, "/estate/tms", "retail.tms.booking.created", booking_id,
                 dict(q, booking=booking_id))
        return dict(q, booking=booking_id)

    def cancel_booking(self, booking_id: str, reason: str) -> dict:
        """The compensation for a booking whose shipment could not be created (Chapter 10)."""
        with self.tx():
            row = self.conn.execute("SELECT * FROM bookings WHERE id = ?", (booking_id,)).fetchone()
            if row is None:
                raise DomainError("unknown-booking", f"no booking {booking_id}", 404)
            if row["status"] == "cancelled":
                return {"booking": booking_id, "status": "cancelled"}
            self.conn.execute("UPDATE bookings SET status = 'cancelled' WHERE id = ?", (booking_id,))
            emit(self.conn, self.clock, "/estate/tms", "retail.tms.booking.cancelled", booking_id,
                 {"booking": booking_id, "reason": reason})
        return {"booking": booking_id, "status": "cancelled"}

    def delivery_promise(self, sku: str, channel: str) -> dict:
        row = self.conn.execute("SELECT * FROM delivery_promises WHERE sku = ? AND channel = ?", (sku, channel)).fetchone()
        return {"sku": sku, "channel": channel, "extendDays": row["extend_days"] if row else 0}

    def publish_delivery_promise(self, sku: str, channel: str, extend_days: int) -> dict:
        """Extend (or restore) how many extra days the channel promises for a SKU."""
        self._require_product(sku)
        if extend_days < 0:
            raise DomainError("invalid-days", "extendDays cannot be negative", 400)
        with self.tx():
            self.conn.execute(
                "INSERT INTO delivery_promises VALUES (?, ?, ?, ?) ON CONFLICT (sku, channel) "
                "DO UPDATE SET extend_days = excluded.extend_days, published_at = excluded.published_at",
                (sku, channel, extend_days, self.clock.now().isoformat()))
            emit(self.conn, self.clock, "/estate/oms", "retail.oms.promise.published", sku,
                 {"sku": sku, "channel": channel, "extendDays": extend_days})
        return {"sku": sku, "channel": channel, "extendDays": extend_days}
