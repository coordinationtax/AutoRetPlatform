"""Outcomes: was the decision right, measured from what the systems said happened afterwards. Chapter 21.

    python -m harrowquay_tools.outcomes DIR         # measure every closed case in DIR; write DIR/outcomes.jsonl

A case closes when its outcome is verified: for a rebalancing decision, when the transfer is received
(Chapter 13). That proves the actions happened. It does not prove they worked. This job reads the
systems' own event streams after the fact and asks the questions the business asks:

    arrived       did the stock arrive when the booking said it would?
    backorders    how many customers ordered while the shelf was empty, between the case opening and
                  the stock arriving?
    promise       were those customers told the truth: had the delivery promise been extended before
                  they ordered? A backorder under an unextended promise is a broken promise.

The answer is written to outcomes.jsonl (kept seven years, with the ledger) and becomes a metric, a
service level, and the filter for which decisions may become golden evaluation cases: only a decision
whose outcome held is a decision worth teaching to the next model.

The event streams are kept 30 days (Chapter 20), so outcomes are measured within that window; the
lab measures as soon as the transfer is received, the cluster runs this job nightly.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

from .observe import case_view, cases_in
from .record import _jsonl

LATE_AFTER = timedelta(minutes=15)
MEASURES = {"DC-PROMO-REBAL": "promise-kept", "DC-PROMISE-TRUTH": "promise-kept"}     # what a good result is, by decision; Chapter 22's journey reads it


def _events(directory: Path, topic: str) -> list[dict]:
    return [r["value"] for r in _jsonl(Path(directory) / "topics" / f"{topic}.jsonl")]


def measure(directory: Path) -> list[dict]:
    d = Path(directory)
    oms, wms = _events(d, "retail.oms"), _events(d, "retail.wms")
    out = []
    for case in cases_in(d):
        v = case_view(d, case)
        if v["state"] != "closed":
            continue
        rec = v["rec"]
        commits = [e for e in rec["ledger"] if e.get("outcome") == "committed" and e.get("caseId") == case]
        transfer = next((e for e in commits if e["capability"] == "transfer-inventory"), None)
        promise = next((e for e in commits if e["capability"] == "publish-delivery-promise"), None)
        if not transfer and promise:
            out.append(_promise_outcome(case, v, promise, oms))
            continue
        if not transfer:
            continue
        p = transfer["parameters"]
        sku, dest = p["sku"], p["to"]
        booked = transfer["result"]
        received = next((e["time"] for e in wms if e["type"] == "retail.wms.transfer.received"
                         and e["data"]["transfer"] == booked.get("transfer")), None)
        opened = v["stamps"]["change_observed"]
        until = received or rec["caseHistory"][-1]["at"]
        promises = sorted((e["time"], e["data"]["extendDays"]) for e in oms if e["type"] == "retail.oms.promise.published"
                          and e["data"]["sku"] == sku and e["data"]["channel"] == "web")
        back = [e for e in oms if e["type"] == "retail.oms.order.backordered" and e["data"]["sku"] == sku
                and e["data"]["location"] == dest and opened <= e["time"] <= until]

        def extended(at: str) -> int:
            days = 0
            for t, n in promises:
                if t <= at:
                    days = n
            return days
        broken = [e for e in back if extended(e["time"]) == 0]
        late = received is None or datetime.fromisoformat(received) > datetime.fromisoformat(booked["eta"]) + LATE_AFTER
        kept = not broken
        detail = (f"{len(back)} backorder(s) between the case opening and the stock arriving; "
                  + (f"{len(broken)} placed while the website still promised normal delivery" if broken else
                     "every one placed after the delivery promise was extended" if back else "none needed a promise"))
        out.append({"case": case, "decision": v["decision"], "measuredAt": until, "sku": sku, "destination": dest,
                    "committedAt": transfer["at"], "eta": booked["eta"], "received": received, "late": late,
                    "freightCostUSD": booked.get("freightCostUSD"), "backorders": len(back),
                    "backorderedUnits": sum(e["data"]["quantity"] for e in back),
                    "brokenPromises": len(broken), "promiseKept": kept, "runs": v["runs"],
                    "verdict": "promise-kept" if kept and not late else "late" if late else "promise-broken",
                    "detail": detail})
    return out


def _promise_outcome(case: str, v: dict, promise: dict, oms: list[dict]) -> dict:
    """Chapter 23: a decision that only changes the promise is judged on the backorders after it: were they
    placed under the promise it published? Measured to the end of the event stream the job can see."""
    sku = promise["parameters"]["sku"]
    until = max(e["time"] for e in oms)
    promises = sorted((e["time"], e["data"]["extendDays"]) for e in oms if e["type"] == "retail.oms.promise.published"
                      and e["data"]["sku"] == sku and e["data"]["channel"] == "web")
    back = [e for e in oms if e["type"] == "retail.oms.order.backordered" and e["data"]["sku"] == sku
            and promise["at"] <= e["time"] <= until]
    def extended(at: str) -> int:
        days = 0
        for t, n in promises:
            if t <= at:
                days = n
        return days
    broken = [e for e in back if extended(e["time"]) == 0]
    detail = (f"{len(back)} backorder(s) after the promise was published; "
              + (f"{len(broken)} placed under a normal delivery promise" if broken else
                 "every one placed under the extended promise" if back else "none"))
    return {"case": case, "decision": v["decision"], "measuredAt": until, "sku": sku,
            "committedAt": promise["at"], "eta": None, "received": None, "late": False, "freightCostUSD": 0,
            "backorders": len(back), "backorderedUnits": sum(e["data"]["quantity"] for e in back),
            "brokenPromises": len(broken), "promiseKept": not broken, "runs": v["runs"],
            "verdict": "promise-kept" if not broken else "promise-broken", "detail": detail}


def write(directory: Path, results: list[dict]) -> Path:
    path = Path(directory) / "outcomes.jsonl"
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in results))
    return path


def describe(o: dict) -> list[str]:
    if o["eta"] is None:
        return [f"{o['case']}  {o['verdict']}", f"  committed {o['committedAt'][11:16]}", f"  {o['detail']}"]
    return [f"{o['case']}  {o['verdict']}",
            f"  committed {o['committedAt'][11:16]}; booked to arrive {o['eta'][5:16].replace('T', ' ')}; "
            f"received {o['received'][5:16].replace('T', ' ') if o['received'] else 'never'}"
            + (" (late)" if o["late"] else " (on time)"),
            f"  {o['detail']}",
            f"  freight ${o['freightCostUSD']:,.0f}; {o['runs']} agent run(s)"]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.outcomes")
    parser.add_argument("dir", type=Path)
    args = parser.parse_args(argv)
    results = measure(args.dir)
    write(args.dir, results)
    for o in results:
        print("\n".join(describe(o)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
