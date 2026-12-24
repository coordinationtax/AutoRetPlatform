"""Compute the decision clock for each case and compare it with its targets.

Each case is a set of timestamped events, one per line in a JSONL file:
    {"case_id": "...", "requirement": "AR-...", "event": "context_ready", "at": "2026-06-01T08:25:00-05:00"}

Usage:
    python -m harrowquay_tools.clock --requirement decisions/promo-rebalance/requirement.yaml \
        data/cases/promo-rebalance.jsonl
Add --strict to exit with status 1 when any interval breaches or is missing.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from .durations import format_duration, parse_duration

# The six timestamps, in order. Each interval runs from one to the next.
EVENTS = (
    "change_observed",
    "event_registered",
    "context_ready",
    "decision_made",
    "actions_committed",
    "outcome_verified",
)
INTERVALS = ("detection", "context", "decision", "execution", "verification")


@dataclass(frozen=True)
class Interval:
    name: str
    actual: timedelta | None
    target: timedelta

    @property
    def status(self) -> str:
        if self.actual is None:
            return "MISSING"
        return "ok" if self.actual <= self.target else "BREACH"


def load_cases(paths: list[Path]) -> dict[str, dict[str, datetime]]:
    cases: dict[str, dict[str, datetime]] = defaultdict(dict)
    for path in paths:
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            row = json.loads(line)
            if row["event"] not in EVENTS:
                raise ValueError(f"{path}:{number}: unknown event {row['event']!r}")
            at = datetime.fromisoformat(row["at"])
            if at.tzinfo is None:
                raise ValueError(f"{path}:{number}: timestamp needs a UTC offset")
            if row["event"] in cases[row["case_id"]]:
                raise ValueError(f"{path}:{number}: duplicate {row['event']} for {row['case_id']}")
            cases[row["case_id"]][row["event"]] = at
    return dict(cases)


def measure(events: dict[str, datetime], targets: dict[str, str]) -> list[Interval]:
    intervals = []
    for name, start, end in zip(INTERVALS, EVENTS, EVENTS[1:]):
        actual = None
        if start in events and end in events:
            actual = events[end] - events[start]
            if actual < timedelta(0):
                raise ValueError(f"{end} is earlier than {start}")
        intervals.append(Interval(name, actual, parse_duration(targets[name])))
    return intervals


def report(case_id: str, intervals: list[Interval]) -> str:
    lines = [case_id, f"  {'interval':<14}{'actual':>12}{'target':>12}  status"]
    for item in intervals:
        actual = format_duration(item.actual) if item.actual is not None else "-"
        lines.append(f"  {item.name:<14}{actual:>12}{format_duration(item.target):>12}  {item.status}")
    measured = [item.actual for item in intervals if item.actual is not None]
    if measured:
        lines.append(f"  {'measured total':<14}{format_duration(sum(measured, timedelta())):>12}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Measure the decision clock for each case.")
    parser.add_argument("--requirement", required=True, type=Path)
    parser.add_argument("--strict", action="store_true", help="exit 1 on any breach or missing interval")
    parser.add_argument("events", nargs="+", type=Path)
    args = parser.parse_args(argv)

    requirement = yaml.safe_load(args.requirement.read_text(encoding="utf-8"))
    targets = requirement["spec"]["clockTargets"]
    cases = load_cases(args.events)

    problems = 0
    for case_id in sorted(cases):
        intervals = measure(cases[case_id], targets)
        problems += sum(item.status != "ok" for item in intervals)
        print(report(case_id, intervals))
        print()
    return 1 if args.strict and problems else 0


if __name__ == "__main__":
    sys.exit(main())
