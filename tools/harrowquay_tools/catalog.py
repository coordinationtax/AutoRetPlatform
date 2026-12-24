"""Generate the developer portal's software catalog from the blueprint and the decisions.

    python -m harrowquay_tools.catalog > catalog/platform.yaml

The catalog is Harrowquay's registry: every platform component, with its owner, plane and
dependencies, and every delegated decision with its autonomy level and contract.
"""

from __future__ import annotations

import sys
from pathlib import Path

import yaml

from .blueprint import DEFAULT_BLUEPRINT, ROOT, load


def entities(blueprint: dict, root: Path = ROOT) -> list[dict]:
    docs: list[dict] = [{
        "apiVersion": "backstage.io/v1alpha1", "kind": "System",
        "metadata": {"name": "harrowquay", "description": "The Harrowquay reference platform"},
        "spec": {"owner": "platform-team"},
    }]
    for c in blueprint["components"]:
        docs.append({
            "apiVersion": "backstage.io/v1alpha1", "kind": "Component",
            "metadata": {
                "name": c["id"],
                "description": "; ".join(c["guarantees"]),
                "tags": [c["plane"], c["role"]],
                "annotations": {"harrowquay.platform/default": ", ".join(p["name"] for p in c["default"]["projects"])},
            },
            "spec": {"type": "platform-component", "lifecycle": "production", "owner": "platform-team",
                     "system": "harrowquay", "dependsOn": [f"component:{d}" for d in c["dependsOn"]]},
        })
    for path in sorted((root / "decisions").glob("*/contract.yaml")):
        contract = yaml.safe_load(path.read_text(encoding="utf-8"))
        level = contract["spec"]["authority"]["autonomyLevel"]
        docs.append({
            "apiVersion": "backstage.io/v1alpha1", "kind": "Component",
            "metadata": {
                "name": f"decision-{path.parent.name}",
                "description": contract["spec"]["purpose"],
                "tags": ["delegated-decision", f"level-{level}"],
                "annotations": {"harrowquay.platform/requirement": contract["metadata"]["requirement"],
                                "harrowquay.platform/contract": f"{contract['metadata']['id']}@{contract['metadata']['version']}"},
            },
            "spec": {"type": "delegated-decision", "lifecycle": "production" if level >= 3 else "experimental",
                     "owner": contract["metadata"]["owner"], "system": "harrowquay"},
        })
    return docs


def main() -> int:
    header = "# Generated from the blueprint and decisions/ by `make catalog`. Do not edit by hand.\n"
    sys.stdout.write(header + yaml.safe_dump_all(entities(load(DEFAULT_BLUEPRINT)), sort_keys=False, width=1000))
    return 0


if __name__ == "__main__":
    sys.exit(main())
