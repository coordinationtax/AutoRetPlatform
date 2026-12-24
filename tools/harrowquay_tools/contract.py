"""Validate, compile and version decision contracts.

A decision contract is written once by the people who own the decision. This module
checks it, then compiles it into the three artifacts the platform consumes:

  policy-data.json   what the policy engine enforces at the capability gateway
  routes.yaml        which capabilities and classes the gateway exposes for the decision
  conformance.yaml   generated allow/deny cases that every policy implementation must pass

Usage:
    python -m harrowquay_tools.contract check   decisions/*/contract.yaml
    python -m harrowquay_tools.contract compile decisions/*/contract.yaml   # writes build/decisions/<id>/
    python -m harrowquay_tools.contract bump-check OLD.yaml NEW.yaml
"""

from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / "schemas" / "decision-contract.schema.json"
BUILD = ROOT / "build" / "decisions"
REQUIRED_APPROVAL_ROLES = {"business-owner", "risk", "platform-architecture"}
BUMP_ORDER = {"none": 0, "patch": 1, "minor": 2, "major": 3}


# ----------------------------------------------------------------------------- loading
def load_yaml(path: Path) -> dict:
    return yaml.safe_load(Path(path).read_text(encoding="utf-8"))


def requirement_for(contract: dict, root: Path = ROOT) -> dict | None:
    wanted = contract["metadata"]["requirement"]
    for path in sorted((root / "decisions").glob("*/requirement.yaml")):
        record = load_yaml(path)
        if record["metadata"]["id"] == wanted:
            return record
    return None


# ----------------------------------------------------------------------------- checking
def schema_errors(contract: dict) -> list[str]:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return [
        f"{'/'.join(str(p) for p in e.absolute_path) or '(root)'}: {e.message}"
        for e in Draft202012Validator(schema).iter_errors(contract)
    ]


def consistency_errors(contract: dict, requirement: dict | None) -> list[str]:
    errors: list[str] = []
    spec = contract["spec"]
    level = spec["authority"]["autonomyLevel"]
    approvers = spec["authority"]["approvers"]

    roles = {a["role"] for a in contract["metadata"]["approvals"]}
    missing = REQUIRED_APPROVAL_ROLES - roles
    if missing:
        errors.append(f"contract needs approval from {', '.join(sorted(missing))}")

    names = [t["capability"] for t in spec["tools"]]
    if len(names) != len(set(names)):
        errors.append("each capability may appear only once in tools")

    for tool in spec["tools"]:
        classes = set(tool["classes"])
        if level == 1 and classes - {"read", "recommend"}:
            errors.append(f"Level 1 may only read and recommend: {tool['capability']} lists {sorted(classes)}")
        if "commit" in classes and level in (2, 3) and not approvers:
            errors.append(f"Level {level} commits need named approvers ({tool['capability']})")
        if classes & {"prepare", "commit"} and not tool.get("limits"):
            errors.append(f"{tool['capability']} changes state and must state its limits")
    committing = [t for t in spec["tools"] if "commit" in t["classes"]]
    for param in spec["caseLimits"]:
        if not any(param in t.get("limits", {}) for t in committing):
            errors.append(f"case limit {param} cannot be enforced: no committing capability limits it per call")
    if level in (4, 5) and approvers:
        errors.append(f"Level {level} acts within limits; approvers belong to the escalation queue, not authority")

    if requirement is None:
        errors.append(f"requirement {contract['metadata']['requirement']} not found under decisions/")
    else:
        if requirement["spec"]["authority"]["autonomyLevel"] != level:
            errors.append(
                f"autonomy level {level} differs from requirement level "
                f"{requirement['spec']['authority']['autonomyLevel']}"
            )
        wanted = set(requirement["spec"]["authority"].get("commitRequires", []))
        if level in (2, 3) and set(approvers) != wanted:
            errors.append(f"approvers {sorted(approvers)} differ from requirement {sorted(wanted)}")
        if requirement["spec"]["fallback"]["queue"] != spec["escalation"]["queue"]:
            errors.append("escalation queue differs from the requirement's fallback queue")
    return errors


PLACEHOLDER = "to-be-agreed"


def placeholder_errors(node, path: str = "spec") -> list[str]:
    """Golden paths leave `to-be-agreed` where only the reviewers can answer; it must not merge."""
    if isinstance(node, dict):
        return [e for k, v in node.items() for e in placeholder_errors(v, f"{path}.{k}")]
    if isinstance(node, list):
        return [e for i, v in enumerate(node) for e in placeholder_errors(v, f"{path}[{i}]")]
    return [f"{path} is still {PLACEHOLDER}"] if node == PLACEHOLDER else []


def check(contract: dict, root: Path = ROOT) -> list[str]:
    return (schema_errors(contract)
            or consistency_errors(contract, requirement_for(contract, root)) + placeholder_errors(contract["spec"]))


# ----------------------------------------------------------------------------- compiling
def policy_data(contract: dict) -> dict:
    spec = contract["spec"]
    return {
        "contract": contract["metadata"]["id"],
        "version": contract["metadata"]["version"],
        "requirement": contract["metadata"]["requirement"],
        "autonomyLevel": spec["authority"]["autonomyLevel"],
        "approvers": sorted(spec["authority"]["approvers"]),
        "capabilities": {
            t["capability"]: {"classes": sorted(t["classes"]), "limits": t.get("limits", {})}
            for t in spec["tools"]
        },
        "caseLimits": spec["caseLimits"],
        "contextMinimums": spec["contextMinimums"],
        "escalationQueue": spec["escalation"]["queue"],
    }


def routes(contract: dict) -> dict:
    ref = f"{contract['metadata']['id']}@{contract['metadata']['version']}"
    return {
        "decisionContract": ref,
        "routes": [
            {"path": f"/capabilities/{t['capability']}/{cls}", "capability": t["capability"], "class": cls}
            for t in contract["spec"]["tools"]
            for cls in sorted(t["classes"])
            if cls != "recommend"
        ],
    }


def _request(data: dict, capability: str, cls: str, params: dict, approvals: list[str] | None = None) -> dict:
    return {
        "apiVersion": "harrowquay.platform/v1",
        "kind": "ActionRequest",
        "metadata": {
            "caseId": "CONFORMANCE",
            "requirement": data["requirement"],
            "contractVersion": data["version"],
            "idempotencyKey": f"CONFORMANCE/{capability}/{cls}",
            "requestedBy": "spiffe://harrowquay.platform/ns/hq-execution/sa/conformance",
        },
        "spec": {
            "capability": capability,
            "class": cls,
            "parameters": params,
            "intentRef": "CONFORMANCE/intent/1",
            "approvals": [{"role": r, "by": "tester", "at": "2026-06-01T09:00:00-05:00"} for r in (approvals or [])],
        },
    }


def conformance_cases(contract: dict) -> list[dict]:
    """Generate the allow/deny cases every implementation of this contract's policy must pass."""
    data = policy_data(contract)
    good_context = {fact: minimum for fact, minimum in data["contextMinimums"].items()}
    approvals = data["approvers"] if data["autonomyLevel"] <= 3 else []
    cases: list[dict] = []

    def case(name, request, expect, context=None, totals=None):
        cases.append({
            "name": name,
            "expect": expect,
            "input": {"request": request, "context": good_context if context is None else context,
                      "caseTotals": totals or {}},
        })

    for capability, cap in data["capabilities"].items():
        limits = cap["limits"]
        at_limit = dict(limits)
        for cls in cap["classes"]:
            if cls == "recommend":
                continue
            if cls == "read":
                case(f"{capability} read is allowed", _request(data, capability, "read", {}), "allow")
                continue
            granted = approvals if cls == "commit" else []
            case(f"{capability} {cls} at every limit is allowed",
                 _request(data, capability, cls, at_limit, granted), "allow")
            for param, limit in limits.items():
                over = dict(at_limit, **{param: limit + 1})
                case(f"{capability} {cls} with {param} over limit is denied",
                     _request(data, capability, cls, over, granted), "deny")
                missing = {k: v for k, v in at_limit.items() if k != param}
                case(f"{capability} {cls} without {param} is denied",
                     _request(data, capability, cls, missing, granted), "deny")
            if cls != "commit":
                continue
            if data["autonomyLevel"] <= 3:
                case(f"{capability} commit without approvals is denied",
                     _request(data, capability, "commit", at_limit, []), "deny")
                for role in data["approvers"]:
                    partial = [r for r in data["approvers"] if r != role]
                    case(f"{capability} commit without {role} is denied",
                         _request(data, capability, "commit", at_limit, partial), "deny")
            for param, case_max in data["caseLimits"].items():
                if param in limits:
                    totals = {param: case_max - limits[param] + 1}
                    case(f"{capability} commit taking the case over its {param} limit is denied",
                         _request(data, capability, "commit", at_limit, granted), "deny", totals=totals)
            for fact, minimum in data["contextMinimums"].items():
                case(f"{capability} commit with {fact} below minimum is denied",
                     _request(data, capability, "commit", at_limit, granted), "deny",
                     context=dict(good_context, **{fact: round(minimum - 0.01, 4)}))
                without = {k: v for k, v in good_context.items() if k != fact}
                case(f"{capability} commit without {fact} is denied",
                     _request(data, capability, "commit", at_limit, granted), "deny", context=without)
        if "commit" not in cap["classes"]:
            case(f"{capability} commit is not in the contract",
                 _request(data, capability, "commit", at_limit, approvals), "deny")

    case("unknown capability is denied", _request(data, "delete-everything", "commit", {}, approvals), "deny")
    stale = _request(data, next(iter(data["capabilities"])), "read", {})
    stale["metadata"]["contractVersion"] = "0.0.1"
    case("a request under another contract version is denied", stale, "deny")
    return cases


def compile_contract(contract: dict, out_dir: Path = BUILD) -> Path:
    target = out_dir / contract["metadata"]["id"]
    target.mkdir(parents=True, exist_ok=True)
    (target / "policy-data.json").write_text(json.dumps(policy_data(contract), indent=2) + "\n")
    (target / "routes.yaml").write_text(yaml.safe_dump(routes(contract), sort_keys=False))
    (target / "conformance.yaml").write_text(yaml.safe_dump(conformance_cases(contract), sort_keys=False))
    return target


# ----------------------------------------------------------------------------- versioning
def required_bump(old: dict, new: dict) -> tuple[str, list[str]]:
    """Classify a contract change. Major changes need risk approval; minor ones the business owner."""
    reasons: dict[str, list[str]] = {"major": [], "minor": [], "patch": []}
    o, n = old["spec"], new["spec"]
    if o["authority"]["autonomyLevel"] != n["authority"]["autonomyLevel"]:
        reasons["major"].append(
            f"autonomy level {o['authority']['autonomyLevel']} -> {n['authority']['autonomyLevel']}")
    if sorted(o["authority"]["approvers"]) != sorted(n["authority"]["approvers"]):
        reasons["major"].append("approvers changed")
    old_tools = {t["capability"]: t for t in o["tools"]}
    new_tools = {t["capability"]: t for t in n["tools"]}
    for name, tool in new_tools.items():
        if name not in old_tools:
            reasons["major"].append(f"capability added: {name}")
            continue
        added = set(tool["classes"]) - set(old_tools[name]["classes"])
        if added:
            reasons["major"].append(f"{name}: classes added {sorted(added)}")
        for param, value in tool.get("limits", {}).items():
            before = old_tools[name].get("limits", {}).get(param)
            if before is None or value > before:
                reasons["minor"].append(f"{name}.{param} limit raised {before} -> {value}")
            elif value < before:
                reasons["patch"].append(f"{name}.{param} limit lowered {before} -> {value}")
    for name in old_tools.keys() - new_tools.keys():
        reasons["patch"].append(f"capability removed: {name}")
    for param, value in n["caseLimits"].items():
        before = o["caseLimits"].get(param)
        if before is None or value > before:
            reasons["minor"].append(f"case limit {param} raised {before} -> {value}")
    for fact, value in o["contextMinimums"].items():
        after = n["contextMinimums"].get(fact)
        if after is None or after < value:
            reasons["minor"].append(f"context minimum {fact} lowered {value} -> {after}")
    if set(n["scope"]["categories"]) - set(o["scope"]["categories"]) or \
       set(n["scope"]["locations"]) - set(o["scope"]["locations"]):
        reasons["minor"].append("scope widened")
    for level in ("major", "minor", "patch"):
        if reasons[level]:
            return level, reasons[level]
    return ("patch" if old != new else "none"), []


def _semver(text: str) -> tuple[int, int, int]:
    major, minor, patch = (int(x) for x in text.split("."))
    return major, minor, patch


def actual_bump(old_version: str, new_version: str) -> str:
    o, n = _semver(old_version), _semver(new_version)
    if n <= o:
        return "none"
    if n[0] > o[0]:
        return "major"
    if n[1] > o[1]:
        return "minor"
    return "patch"


def bump_errors(old: dict, new: dict) -> list[str]:
    needed, reasons = required_bump(old, new)
    got = actual_bump(old["metadata"]["version"], new["metadata"]["version"])
    if BUMP_ORDER[got] < BUMP_ORDER[needed]:
        return [f"version {old['metadata']['version']} -> {new['metadata']['version']} is a {got} bump; "
                f"this change needs {needed}: " + "; ".join(reasons)]
    if needed == "major":
        roles = {a["role"] for a in new["metadata"]["approvals"]
                 if a["at"] > max(x["at"] for x in old["metadata"]["approvals"])}
        if "risk" not in roles:
            return ["a major change needs a new risk approval dated after the previous version's approvals"]
    return []


# ----------------------------------------------------------------------------- command line
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check, compile and version decision contracts.")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("check", "compile"):
        p = sub.add_parser(name)
        p.add_argument("paths", nargs="+", type=Path)
    p = sub.add_parser("bump-check")
    p.add_argument("old", type=Path)
    p.add_argument("new", type=Path)
    args = parser.parse_args(argv)

    if args.command == "bump-check":
        errors = bump_errors(load_yaml(args.old), load_yaml(args.new))
        print("\n".join(f"FAIL  {e}" for e in errors) or f"ok    {args.new}")
        return 1 if errors else 0

    failed = 0
    for path in args.paths:
        contract = load_yaml(path)
        errors = check(contract)
        if errors:
            failed += 1
            print(f"FAIL  {path}")
            print("\n".join(f"      - {e}" for e in errors))
            continue
        if args.command == "compile":
            target = compile_contract(contract)
            n = len(conformance_cases(contract))
            print(f"ok    {path} -> {target.relative_to(ROOT)}/ ({n} conformance cases)")
        else:
            print(f"ok    {path}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
