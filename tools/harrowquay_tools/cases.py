"""The case service: one record per decision, its lifecycle and its decision clock.

    python -m harrowquay_tools.cases show build/cases.jsonl
    python -m harrowquay_tools.cases clock build/cases.jsonl

A case is opened by the business event that starts a decision and closed when its outcome is
verified, or handed to people when it cannot be. Its state changes only along the lifecycle in
platform/cases/lifecycle.json, and the six decision-clock timestamps of Chapter 1 are stamped by
those changes, not by anyone's say-so.

The service keeps an append-only journal, one JSON record per line:

    {"seq": 1, "at": "...", "case": "PROMO-20260601-HOME-114", "kind": "opened", "decision": "...",
     "requirement": "...", "trigger": {"id": "...", "type": "...", "time": "...", "subject": "..."}}
    {"seq": 2, "at": "...", "case": "...", "kind": "transition", "to": "gathering-context"}
    {"seq": 9, "at": "...", "case": "...", "kind": "attached", "event": {"id": "...", "type": "..."}}

and every case is the replay of its records. This module is the lab's case service; the Go
service in services/cases keeps the same journal, and the tests check each replays the other's.
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
LIFECYCLE = ROOT / "platform/cases/lifecycle.json"


class CaseError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def load_lifecycle(path: Path = LIFECYCLE) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


@dataclass
class Case:
    id: str
    decision: str
    requirement: str
    trigger: dict
    state: str
    outcome: str | None = None
    reason: str | None = None
    stamps: dict[str, str] = field(default_factory=dict)
    events: list[dict] = field(default_factory=list)
    history: list[dict] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {"id": self.id, "decision": self.decision, "requirement": self.requirement,
                "trigger": self.trigger, "state": self.state, "outcome": self.outcome, "reason": self.reason,
                "stamps": self.stamps, "events": self.events,
                "history": [{"at": h["at"], "to": h["to"], **({"outcome": h["outcome"]} if h.get("outcome") else {})}
                            for h in self.history]}


def replay(records: list[dict], lifecycle: dict) -> dict[str, Case]:
    """Rebuild every case from journal records, checking each against the lifecycle."""
    cases: dict[str, Case] = {}
    for r in records:
        if r["kind"] == "opened":
            cases[r["case"]] = Case(r["case"], r["decision"], r["requirement"], r["trigger"], lifecycle["initial"],
                                    stamps={"change_observed": r["trigger"]["time"], "event_registered": r["at"]},
                                    history=[{"at": r["at"], "to": lifecycle["initial"]}])
        elif r["kind"] == "transition":
            c = cases[r["case"]]
            _check(lifecycle, c.state, r["to"], r.get("outcome"))
            c.state, c.outcome, c.reason = r["to"], r.get("outcome"), r.get("reason")
            stamp = lifecycle["stamps"].get(f"{r['to']}:{r.get('outcome')}") or lifecycle["stamps"].get(r["to"])
            if stamp and stamp not in c.stamps:
                c.stamps[stamp] = r["at"]
            c.history.append({"at": r["at"], "to": r["to"], "outcome": r.get("outcome"), "reason": r.get("reason")})
        elif r["kind"] == "attached":
            cases[r["case"]].events.append(r["event"])
    return cases


def _check(lifecycle: dict, current: str, to: str, outcome: str | None) -> None:
    if to not in lifecycle["states"][current]["next"]:
        raise CaseError("invalid-transition", f"a case in {current} cannot move to {to}")
    outcomes = lifecycle["states"][to].get("outcomes")
    if outcomes and outcome not in outcomes:
        raise CaseError("invalid-outcome", f"a case moving to {to} needs an outcome: {', '.join(outcomes)}")
    if not outcomes and outcome:
        raise CaseError("invalid-outcome", f"{to} takes no outcome")


class CaseService:
    def __init__(self, journal: str | Path, clock, lifecycle: dict | None = None):
        self.path = Path(journal)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)
        self.clock = clock
        self.lifecycle = lifecycle or load_lifecycle()
        self._lock = threading.Lock()
        self.records = [json.loads(l) for l in self.path.read_text(encoding="utf-8").splitlines() if l.strip()]
        self.cases = replay(self.records, self.lifecycle)

    def _append(self, record: dict) -> dict:
        record = {"seq": len(self.records) + 1, "at": self.clock.now().isoformat(), **record}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, sort_keys=True) + "\n")
        self.records.append(record)
        self.cases = replay(self.records, self.lifecycle)
        return record

    def open(self, case_id: str, decision: str, requirement: str, trigger: dict) -> tuple[Case, bool]:
        """Open a case for a triggering event. Returns (case, opened); opening twice returns the same case."""
        with self._lock:
            for c in self.cases.values():
                if c.trigger["id"] == trigger["id"]:
                    return c, False
            if case_id in self.cases:
                c = self.cases[case_id]
                if c.state not in ("closed", "escalated") and trigger["id"] not in {e["id"] for e in c.events}:
                    self._append({"case": case_id, "kind": "attached",
                                  "event": {"id": trigger["id"], "type": trigger["type"]}})
                return self.cases[case_id], False
            self._append({"case": case_id, "kind": "opened", "decision": decision, "requirement": requirement,
                          "trigger": {k: trigger[k] for k in ("id", "type", "time", "subject")}})
            return self.cases[case_id], True

    def transition(self, case_id: str, to: str, outcome: str | None = None, reason: str | None = None) -> Case:
        with self._lock:
            if case_id not in self.cases:
                raise CaseError("not-found", f"no case {case_id}")
            c = self.cases[case_id]
            if c.state == to and c.outcome == outcome:
                return c                                  # a retried activity: already there
            _check(self.lifecycle, c.state, to, outcome)
            record = {"case": case_id, "kind": "transition", "to": to}
            if outcome:
                record["outcome"] = outcome
            if reason:
                record["reason"] = reason
            self._append(record)
            return self.cases[case_id]

    def get(self, case_id: str) -> Case:
        if case_id not in self.cases:
            raise CaseError("not-found", f"no case {case_id}")
        return self.cases[case_id]


def clock_rows(case: Case) -> list[dict]:
    """The case's stamps in the format harrowquay_tools.clock reads (Chapter 1)."""
    from .clock import EVENTS
    return [{"case_id": case.id, "requirement": case.requirement, "event": e, "at": case.stamps[e]}
            for e in EVENTS if e in case.stamps]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.cases")
    parser.add_argument("command", choices=["show", "clock"])
    parser.add_argument("journal", type=Path)
    args = parser.parse_args(argv)
    records = [json.loads(l) for l in args.journal.read_text(encoding="utf-8").splitlines() if l.strip()]
    cases = replay(records, load_lifecycle())
    if args.command == "show":
        for c in cases.values():
            path = " > ".join(h["to"] + (f" ({h['outcome']})" if h.get("outcome") else "") for h in c.history)
            print(f"{c.id}  {c.decision}  {path}")
            if c.reason:
                print(f"    reason: {c.reason}")
        return 0
    import tempfile

    from . import clock as clockmod
    rows = [row for c in cases.values() for row in clock_rows(c)]
    with tempfile.NamedTemporaryFile("w", suffix=".jsonl", delete=False) as f:
        f.write("\n".join(json.dumps(r) for r in rows) + "\n")
    status = 0
    for decision_dir in sorted((ROOT / "decisions").iterdir()):
        req = decision_dir / "requirement.yaml"
        if not req.exists():
            continue
        import yaml
        rid = yaml.safe_load(req.read_text())["metadata"]["id"]
        if any(r["requirement"] == rid for r in rows):
            status |= clockmod.main(["--requirement", str(req), f.name])
    return status


if __name__ == "__main__":
    sys.exit(main())
