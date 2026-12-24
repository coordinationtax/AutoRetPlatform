"""Scenarios replay the running case against the estate on a simulated clock."""

from __future__ import annotations

import random
from datetime import datetime

from .db import CENTRAL, Clock
from .domain import DomainError, Estate

MONDAY = datetime(2026, 6, 1, 8, 0, tzinfo=CENTRAL)


def monday_steps(estate: Estate, seed_value: int = 7):
    """Monday, one order at a time. Yields the minute of the next order before placing it,
    so MondayReplay can stop the morning at any minute and carry on later."""
    rng = random.Random(seed_value)
    estate.clock.set(MONDAY)
    confirmed = False
    while estate.clock.now() < MONDAY.replace(hour=12):
        estate.clock.advance(minutes=rng.choice([1, 2, 2, 3]))
        yield estate.clock.now()
        estate.place_order("web", "HOME-114", rng.choice([1, 1, 2, 2, 3, 4]))
        if estate.clock.now() >= MONDAY.replace(hour=9, minute=40) and not confirmed:
            estate.confirm_purchase_order("PO-07781", 1800)
            confirmed = True


class MondayReplay:
    """Monday morning, stoppable at any minute: replay.at(8, 25) leaves the estate exactly as
    it stood at 8:25, with the clock reading 8:25, and a later call carries on from there."""

    def __init__(self, estate: Estate, seed_value: int = 7):
        self.estate = estate
        self.steps = monday_steps(estate, seed_value)
        self.pending: datetime | None = None
        self.finished = False

    def at(self, hour: int, minute: int = 0) -> datetime:
        target = MONDAY.replace(hour=hour, minute=minute)
        if self.pending is not None:
            if self.pending > target:
                self.estate.clock.set(target)
                return target
            self.estate.clock.set(self.pending)      # the order due at this minute happens now
            self.pending = None
        if not self.finished:
            for minute_due in self.steps:
                if minute_due > target:
                    self.pending = minute_due
                    break
            else:
                self.finished = True
        self.estate.clock.set(target)
        return target


def monday_promotion(estate: Estate, seed_value: int = 7) -> dict:
    """Monday, 8:00 to 12:00: web demand for HOME-114 runs ahead of plan, the supplier
    short-confirms the Friday purchase order at 9:40, and the website keeps reading the
    legacy feed. Nothing here makes a decision; it only reproduces what the systems saw."""
    for _ in monday_steps(estate, seed_value):
        pass
    orders = estate.conn.execute(
        "SELECT status, COUNT(*) n, SUM(quantity) units FROM orders WHERE sku = 'HOME-114' GROUP BY status"
    ).fetchall()
    return {
        "orders": {r["status"]: {"orders": r["n"], "units": r["units"]} for r in orders},
        "availableToPromiseWeb": estate.available_to_promise("HOME-114", "web")["availableToPromise"],
        "legacyFeedAtNoon": estate.legacy_inventory_feed("HOME-114")["available"],
        "inventory": estate.inventory("HOME-114"),
    }


SCENARIOS = {"monday-promotion": monday_promotion}


def run(estate: Estate, name: str, **kwargs) -> dict:
    if name not in SCENARIOS:
        raise DomainError("unknown-scenario", f"no scenario named {name}", 404)
    return SCENARIOS[name](estate, **kwargs)
