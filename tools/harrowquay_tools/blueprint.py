"""Check the platform blueprint against Harrowquay's architecture rules, and render it.

The blueprint in platform/blueprint.yaml is the platform as data. These fitness checks
turn the five boundary rules from Chapter 1 into tests that fail the build:

  F1  Every path to a system of record passes through the capability gateway.
      Only change capture may read a system of record directly, and only its change log.
  F2  The capability gateway consults the policy engine.             (boundary rule 2)
  F3  The capability gateway writes to the decision ledger.          (boundary rule 3)
  F4  The agent runtime takes its facts from the context service.    (boundary rule 4)
  F5  Durable workflows can hand a case to human tasks.              (boundary rule 5)
  F6  The enterprise plane never depends on agents or workflows.
  F7  Every default project carries an OSI-approved license.
  F8  Every runtime component runs in its plane's namespace, so the network can
      enforce the boundaries between planes. Third-party foundation controllers may
      keep the namespace their project installs into.

Usage:
    python -m harrowquay_tools.blueprint check  [platform/blueprint.yaml]
    python -m harrowquay_tools.blueprint render [platform/blueprint.yaml] > docs/components.md
"""

from __future__ import annotations

import argparse
import json
import sys
from collections import deque
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
SCHEMA_PATH = ROOT / "schemas" / "platform-blueprint.schema.json"
DEFAULT_BLUEPRINT = ROOT / "platform" / "blueprint.yaml"

# OSI-approved licenses used in the book, as SPDX identifiers. Extend deliberately.
OSI_APPROVED = {
    "Apache-2.0", "MIT", "BSD-2-Clause", "BSD-3-Clause", "MPL-2.0",
    "PostgreSQL", "AGPL-3.0-only", "AGPL-3.0-or-later", "ISC",
}
# Components allowed to reach a system of record directly, and why.
DIRECT_SOR_ACCESS = {"capability-gateway", "change-capture"}
# Planes the enterprise plane may depend on.
ENTERPRISE_MAY_DEPEND_ON = {"enterprise", "capability", "trust", "foundation"}


def load(path: Path = DEFAULT_BLUEPRINT) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def schema_errors(blueprint: dict) -> list[str]:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    return [
        f"{'/'.join(str(p) for p in e.absolute_path) or '(root)'}: {e.message}"
        for e in Draft202012Validator(schema).iter_errors(blueprint)
    ]


def _index(blueprint: dict) -> tuple[dict, dict]:
    components = {c["id"]: c for c in blueprint["components"]}
    by_role: dict[str, list[str]] = {}
    for c in blueprint["components"]:
        by_role.setdefault(c["role"], []).append(c["id"])
    return components, by_role


def _one(by_role: dict, role: str, errors: list[str]) -> str | None:
    ids = by_role.get(role, [])
    if len(ids) != 1:
        errors.append(f"expected exactly one component with role {role!r}, found {len(ids)}")
        return None
    return ids[0]


def forbidden_path(components: dict, start: str, targets: set[str], skip: set[str]) -> list[str] | None:
    """Breadth-first search for a dependency path from start to any target, avoiding skip."""
    queue = deque([[start]])
    seen = {start}
    while queue:
        path = queue.popleft()
        for nxt in components[path[-1]]["dependsOn"]:
            if nxt in targets:
                return path + [nxt]
            if nxt in seen or nxt in skip:
                continue
            seen.add(nxt)
            queue.append(path + [nxt])
    return None


def fitness_errors(blueprint: dict) -> list[str]:
    errors: list[str] = []
    components, by_role = _index(blueprint)
    planes = {p["id"]: p for p in blueprint["planes"]}

    if len(components) != len(blueprint["components"]):
        errors.append("component ids must be unique")
    for c in components.values():
        if c["plane"] not in planes:
            errors.append(f"{c['id']}: unknown plane {c['plane']!r}")
        for dep in c["dependsOn"]:
            if dep not in components:
                errors.append(f"{c['id']}: depends on unknown component {dep!r}")
    if errors:
        return errors

    # F1: every path to a system of record passes through the gateway.
    records = set(by_role.get("system-of-record", []))
    allowed = {cid for cid in components if components[cid]["role"] in DIRECT_SOR_ACCESS}
    for cid, c in components.items():
        if cid in records or cid in allowed:
            continue
        path = forbidden_path(components, cid, records, skip=allowed)
        if path:
            errors.append("F1 " + " -> ".join(path) + " reaches a system of record without the capability gateway")

    gateway = _one(by_role, "capability-gateway", errors)
    policy = _one(by_role, "policy-engine", errors)
    ledger = _one(by_role, "decision-ledger", errors)
    agents = _one(by_role, "agent-runtime", errors)
    context = _one(by_role, "context-service", errors)
    workflows = _one(by_role, "durable-workflows", errors)
    tasks = _one(by_role, "human-tasks", errors)

    def requires(source, target, code, why):
        if source and target and target not in components[source]["dependsOn"]:
            errors.append(f"{code} {source} must depend on {target}: {why}")

    requires(gateway, policy, "F2", "authority is enforced outside the model")
    requires(gateway, ledger, "F3", "every commit traces to a decision record")
    requires(agents, context, "F4", "agents take facts from the context service")
    requires(workflows, tasks, "F5", "every decision needs a safe fallback to people")

    # F6: the enterprise plane does not know about agents or workflows.
    for cid, c in components.items():
        if c["plane"] != "enterprise":
            continue
        for dep in c["dependsOn"]:
            if components[dep]["plane"] not in ENTERPRISE_MAY_DEPEND_ON:
                errors.append(f"F6 {cid} (enterprise) must not depend on {dep} ({components[dep]['plane']})")

    # F7: open licenses only.
    for cid, c in components.items():
        for project in c["default"]["projects"]:
            if project["license"] not in OSI_APPROVED:
                errors.append(f"F7 {cid}: {project['name']} has license {project['license']!r}, not on the OSI list")

    # F8: runtime components live in their plane's namespace (systems of record in their own).
    for cid, c in components.items():
        if c.get("runtime", True) is False:
            continue
        expected = planes[c["plane"]]["namespace"]
        actual = c.get("namespace", expected)
        if c.get("upstreamNamespace"):
            if c["plane"] != "foundation":
                errors.append(f"F8 {cid}: only foundation controllers may keep an upstream namespace")
            continue
        if c["role"] == "system-of-record":
            if actual == expected:
                errors.append(f"F8 {cid}: systems of record need their own namespace, not {expected}")
        elif actual != expected:
            errors.append(f"F8 {cid}: runs in {actual} but belongs to plane namespace {expected}")
    return errors


def check(blueprint: dict) -> list[str]:
    return schema_errors(blueprint) or fitness_errors(blueprint)


def render(blueprint: dict) -> str:
    planes = {p["id"]: p for p in blueprint["planes"]}
    lines = ["# Harrowquay components", "", "Generated from platform/blueprint.yaml. Do not edit by hand.", ""]
    for plane_id, plane in planes.items():
        members = [c for c in blueprint["components"] if c["plane"] == plane_id]
        title = plane_id.capitalize() + (f" ({plane['tide']})" if plane["tide"] != "none" else "")
        lines += [f"## {title}", "", "| Component | Guarantees | Default (license) | Depends on |", "| --- | --- | --- | --- |"]
        for c in members:
            default = ", ".join(f"{p['name']} ({p['license']})" for p in c["default"]["projects"])
            lines.append(f"| {c['id']} | {'; '.join(c['guarantees'])} | {default} | {', '.join(c['dependsOn']) or '-'} |")
        lines.append("")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check or render the Harrowquay platform blueprint.")
    parser.add_argument("command", choices=["check", "render"])
    parser.add_argument("path", nargs="?", type=Path, default=DEFAULT_BLUEPRINT)
    args = parser.parse_args(argv)
    blueprint = load(args.path)
    if args.command == "render":
        print(render(blueprint))
        return 0
    errors = check(blueprint)
    for message in errors:
        print(f"FAIL  {message}")
    if not errors:
        n = len(blueprint["components"])
        print(f"ok    {args.path.relative_to(ROOT) if args.path.is_absolute() else args.path}: "
              f"{n} components, 8 fitness checks passed")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
