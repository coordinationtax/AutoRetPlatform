"""The reference policy evaluator for compiled decision contracts.

This is the specification of what the capability gateway's policy check must decide,
written as plain Python so that it can be read, tested and used as an oracle. Chapter 11
runs the same generated conformance cases against the production policy engine, and the
two must agree on every case.

The evaluator fails closed: a missing parameter, fact or approval is a reason to deny.

Usage:
    python -m harrowquay_tools.policy replay SCENARIO.yaml
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]


@dataclass
class Decision:
    allow: bool
    reasons: list[str] = field(default_factory=list)


def decide(data: dict, request: dict, context: dict, case_totals: dict) -> Decision:
    reasons: list[str] = []
    meta, spec = request["metadata"], request["spec"]
    capability, cls, params = spec["capability"], spec["class"], spec.get("parameters", {})

    if meta.get("contractVersion") != data["version"]:
        return Decision(False, [f"request names contract version {meta.get('contractVersion')}, "
                                f"in force is {data['version']}"])
    cap = data["capabilities"].get(capability)
    if cap is None:
        return Decision(False, [f"{capability} is not a capability of {data['contract']}"])
    if cls not in cap["classes"]:
        return Decision(False, [f"{cls} is not allowed on {capability} under {data['contract']}"])
    if cls == "read":
        return Decision(True)

    for param, limit in cap["limits"].items():
        if param not in params:
            reasons.append(f"{param} is required to check its limit")
        elif params[param] > limit:
            reasons.append(f"{param} {params[param]} exceeds limit {limit}")

    if cls == "commit":
        for param, case_max in data["caseLimits"].items():
            if param in params:
                total = case_totals.get(param, 0) + params[param]
                if total > case_max:
                    reasons.append(f"case total {param} would be {total}, over the case limit {case_max}")
        for fact, minimum in data["contextMinimums"].items():
            if fact not in context:
                reasons.append(f"{fact} is missing from the context")
            elif context[fact] < minimum:
                reasons.append(f"{fact} {context[fact]} is below the contract minimum {minimum}")
        if data["autonomyLevel"] <= 3:
            given = {a["role"] for a in spec.get("approvals", [])}
            for role in data["approvers"]:
                if role not in given:
                    reasons.append(f"approval from {role} is required at Level {data['autonomyLevel']}")
        if not spec.get("intentRef"):
            reasons.append("a commit must reference the intent it carries out")

    return Decision(not reasons, reasons)


def replay(scenario: dict) -> list[tuple[dict, Decision]]:
    """Evaluate a sequence of requests in one case, accumulating committed totals."""
    data = json.loads((ROOT / scenario["policyData"]).read_text(encoding="utf-8"))
    totals: dict[str, float] = {}
    results = []
    for request in scenario["requests"]:
        decision = decide(data, request, scenario.get("context", {}), totals)
        results.append((request, decision))
        if decision.allow and request["spec"]["class"] == "commit":
            for param in data["caseLimits"]:
                if param in request["spec"].get("parameters", {}):
                    totals[param] = totals.get(param, 0) + request["spec"]["parameters"][param]
    return results


def expand(scenario: dict) -> dict:
    """Allow a scenario to repeat one request: `repeat: 16` with `request:` instead of `requests:`."""
    if "requests" in scenario:
        return scenario
    requests = []
    for i in range(1, scenario.get("repeat", 1) + 1):
        request = json.loads(json.dumps(scenario["request"]))
        request["metadata"]["idempotencyKey"] += f"/{i}"
        requests.append(request)
    return dict(scenario, requests=requests)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Replay requests against a compiled decision contract.")
    sub = parser.add_subparsers(dest="command", required=True)
    p = sub.add_parser("replay")
    p.add_argument("scenario", type=Path)
    args = parser.parse_args(argv)

    scenario = expand(yaml.safe_load(args.scenario.read_text(encoding="utf-8")))
    data = json.loads((ROOT / scenario["policyData"]).read_text(encoding="utf-8"))
    for i, (request, decision) in enumerate(replay(scenario), start=1):
        spec = request["spec"]
        label = f"{data['contract']}@{data['version']} {spec['capability']} {spec['class']}"
        if "repeat" in scenario:
            label = f"#{i:<2} " + label
        print(("ALLOW " if decision.allow else "DENY  ") + label)
        for reason in decision.reasons:
            print(f"      - {reason}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
