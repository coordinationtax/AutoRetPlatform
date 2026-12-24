"""Replaying Monday: the same morning three ways, measured the same way. Chapter 23.

    python -m harrowquay_tools.replay [DIR]      # run both platform Mondays into DIR and print the comparison

    as it was     Chapter 1's record of the real Monday: emails, calls, a decision on Wednesday afternoon
                  (data/cases/promo-rebalance.jsonl, timestamps from the people who were there)
    chapter 22    the lab's Monday on the platform as Chapter 22 left it: one decision, promotion rebalancing
    today         the lab's Monday on the whole platform, with Chapter 23's promise decision live

Each Monday is reduced to the same measures: the decision clock against the requirement's targets,
the outcome (Chapter 21), and the cost of the decision (Chapter 22). The first comes from people's
timestamps and the other two from the platform's journals, so the comparison is of clocks, not of
money: the lab's estate is a scaled model of the retailer's, and the first book's $48,000 is the
retailer's own figure.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

import yaml

from .gateway import ROOT
from .observe import case_view, cases_in
from .outcomes import measure, write
from .product import scorecard

INTERVALS = [("detection", "change_observed", "event_registered"), ("context", "event_registered", "context_ready"),
             ("decision", "context_ready", "decision_made"), ("execution", "decision_made", "actions_committed"),
             ("verification", "actions_committed", "outcome_verified")]


def _minutes(stamps: dict, a: str, b: str) -> float | None:
    if a in stamps and b in stamps:
        return (datetime.fromisoformat(stamps[b]) - datetime.fromisoformat(stamps[a])).total_seconds() / 60
    return None


def as_it_was(root: Path = ROOT) -> dict:
    stamps = {}
    for line in (root / "data/cases/promo-rebalance.jsonl").read_text().splitlines():
        if line.strip():
            r = json.loads(line)
            stamps[r["event"]] = r["at"]
    return {"name": "as it was", "stamps": stamps, "verdict": "promise-broken",
            "note": "decided Wednesday; the website promise extended by three days after the backorders began"}


def platform_monday(directory: Path, decisions=None) -> dict:
    from .workflows import monday
    shutil.rmtree(directory, ignore_errors=True)
    monday(directory, decisions=decisions)
    got = measure(directory)
    write(directory, got)
    promo = case_view(directory, "PROMO-20260601-HOME-114")
    other = [c for c in cases_in(directory) if c != "PROMO-20260601-HOME-114"]
    card = scorecard(directory)
    return {"stamps": promo["stamps"], "cases": cases_in(directory), "later": other,
            "outcomes": {o["case"]: o for o in got}, "cards": card, "dir": str(directory)}


def report(base: Path, root: Path = ROOT) -> dict:
    from .workflows import BEFORE_CHAPTER_23
    targets = yaml.safe_load((root / "decisions/promo-rebalance/requirement.yaml").read_text())["spec"]["clockTargets"]
    before = platform_monday(base / "chapter-22", BEFORE_CHAPTER_23)
    today = platform_monday(base / "today")
    return {"targets": targets, "as it was": as_it_was(root), "chapter 22": before, "today": today}


def _fmt(m: float | None) -> str:
    if m is None:
        return "-"
    m = int(round(m))
    d, h, mm = m // 1440, m % 1440 // 60, m % 60
    return f"{d}d {h:02d}h {mm:02d}m" if d else f"{h}h {mm:02d}m" if h else f"{mm}m"


def lines(r: dict) -> list[str]:
    from .durations import parse_duration
    out = [f"{'interval':<14}{'target':>12}{'as it was':>14}{'chapter 22':>14}{'today':>14}"]
    for name, a, b in INTERVALS:
        target = parse_duration(r["targets"][name]).total_seconds() / 60
        out.append(f"{name:<14}{_fmt(target):>12}" + "".join(
            f"{_fmt(_minutes(r[k]['stamps'], a, b)):>14}" for k in ("as it was", "chapter 22", "today")))
    out.append(f"{'to commit':<14}{'':>12}" + "".join(
        f"{_fmt(_minutes(r[k]['stamps'], 'change_observed', 'actions_committed')):>14}"
        for k in ("as it was", "chapter 22", "today")))
    out.append("")
    for k in ("chapter 22", "today"):
        m = r[k]
        out.append(f"{k}: {len(m['cases'])} case(s): " + ", ".join(m["cases"]))
        for case, o in m["outcomes"].items():
            out.append(f"  {case}  {o['verdict']}: {o['detail']}")
        card = m["cards"]["DC-PROMO-REBAL"]
        out.append(f"  promotion decision: models ${card['avg_modelUSD']:.4f}, attention {card['avg_attentionMinutes']:g} "
                   f"minutes, freight ${card['avg_actionsUSD']:,.0f}")
        if "DC-PROMISE-TRUTH" in m["cards"] and m["cards"]["DC-PROMISE-TRUTH"]["closed"]:
            pc = m["cards"]["DC-PROMISE-TRUTH"]
            out.append(f"  promise decision: models ${pc['avg_modelUSD']:.4f}, attention {pc['avg_attentionMinutes']:g} "
                       f"minutes, {_fmt(pc['avg_decisionMinutes'])} from change to decision")
    out.append(f"as it was: {r['as it was']['note']}")
    return out


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.replay")
    parser.add_argument("dir", nargs="?", type=Path, default=ROOT / "build/replay")
    a = parser.parse_args(argv)
    print("\n".join(lines(report(a.dir))))
    return 0


if __name__ == "__main__":
    sys.exit(main())
