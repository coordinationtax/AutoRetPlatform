"""Agent memory: what an agent may keep between steps, and what it may never keep.

    memory = Memory("build/memory.db", clock)
    memory.remember("PROMO-...", "DC-PROMO-REBAL", "case", "Planner asked to avoid DC-WEST this week")

Three rules, each enforced here rather than left to the agent:

1. Every entry has a scope. A case entry lives until its case closes; a decision entry lives
   across cases of one decision, for at most the scope's maximum age. There is no global memory.
2. Every entry expires. Recall never returns an expired entry, and purge deletes them.
3. Memory is not a source of facts. Entries come back as notes, labeled as memory, and the
   context service never uses them to satisfy a fact or a contract minimum. An agent that
   wants a number asks the context service again. Entries that look like inventory numbers
   or contain personal contact details are refused outright.
"""

from __future__ import annotations

import re
import sqlite3
from datetime import datetime, timedelta

SCOPES = {"case": timedelta(days=14), "decision": timedelta(days=30)}
NUMBERISH = re.compile(r"\b(on hand|available|reserved|in stock|units? (?:left|available))\b.*\d|\d+\s*units?\b",
                       re.IGNORECASE)
CONTACT = re.compile(r"[\w.+-]+@[\w-]+\.[\w.]+|\+?\d[\d\s().-]{8,}\d")


class MemoryError(Exception):
    pass


class Memory:
    def __init__(self, path, clock):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.clock = clock
        self.conn.execute("""CREATE TABLE IF NOT EXISTS memory (
            id INTEGER PRIMARY KEY, scope TEXT NOT NULL, case_id TEXT, decision TEXT NOT NULL,
            note TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, closed INTEGER DEFAULT 0)""")

    def remember(self, case_id: str, decision: str, scope: str, note: str, ttl: timedelta | None = None) -> int:
        if scope not in SCOPES:
            raise MemoryError(f"unknown scope {scope}; use one of {', '.join(SCOPES)}")
        if NUMBERISH.search(note):
            raise MemoryError("memory may not hold inventory or quantity facts; ask the context service")
        if CONTACT.search(note):
            raise MemoryError("memory may not hold personal contact details")
        ttl = min(ttl or SCOPES[scope], SCOPES[scope])
        now = self.clock.now()
        cur = self.conn.execute(
            "INSERT INTO memory (scope, case_id, decision, note, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
            (scope, case_id if scope == "case" else None, decision, note, now.isoformat(), (now + ttl).isoformat()))
        self.conn.commit()
        return cur.lastrowid

    def recall(self, case_id: str, decision: str) -> list[dict]:
        now = self.clock.now().isoformat()
        rows = self.conn.execute(
            "SELECT * FROM memory WHERE decision = ? AND expires_at > ? AND closed = 0 "
            "AND (scope = 'decision' OR case_id = ?) ORDER BY id", (decision, now, case_id)).fetchall()
        return [{"truth": "memory", "scope": r["scope"], "note": r["note"], "createdAt": r["created_at"],
                 "expiresAt": r["expires_at"]} for r in rows]

    def close_case(self, case_id: str) -> int:
        cur = self.conn.execute("UPDATE memory SET closed = 1 WHERE scope = 'case' AND case_id = ?", (case_id,))
        self.conn.commit()
        return cur.rowcount

    def purge(self) -> int:
        cur = self.conn.execute("DELETE FROM memory WHERE expires_at <= ? OR closed = 1",
                                (self.clock.now().isoformat(),))
        self.conn.commit()
        return cur.rowcount
