"""Admission rules every Harrowquay workload must pass, generated from the blueprint.

The rules are rendered as Kubernetes ValidatingAdmissionPolicy objects, written in CEL and
enforced by the API server itself. The same rules are implemented in Python below, so the
repository's own manifests are checked in the build before they ever reach a cluster.

    python -m harrowquay_tools.admission render > platform/admission/policies.yaml
    python -m harrowquay_tools.admission check estate/deploy/deployment.yaml
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml

from .blueprint import DEFAULT_BLUEPRINT, load
from .netpol import COMPONENT_LABEL, runtime_components

NAME_LABEL = "app.kubernetes.io/name"


def component_namespaces(blueprint: dict) -> dict[str, str]:
    return {cid: c["namespace"] for cid, c in sorted(runtime_components(blueprint).items())}


def _containers(expr: str) -> str:
    """Apply a per-container CEL predicate to containers and init containers."""
    return (f"object.spec.containers.all(c, {expr}) && "
            f"(!has(object.spec.initContainers) || object.spec.initContainers.all(c, {expr}))")


def rules(blueprint: dict) -> list[dict]:
    mapping = json.dumps(component_namespaces(blueprint)).replace('"', "'")
    labels = "has(object.metadata.labels)"
    return [
        {"name": "harrowquay-require-component-label",
         "expression": f"{labels} && '{COMPONENT_LABEL}' in object.metadata.labels && '{NAME_LABEL}' in object.metadata.labels",
         "message": f"every Harrowquay pod needs the {COMPONENT_LABEL} and {NAME_LABEL} labels"},
        {"name": "harrowquay-component-in-its-plane",
         "expression": (f"!{labels} || !('{COMPONENT_LABEL}' in object.metadata.labels) || "
                        f"(object.metadata.labels['{COMPONENT_LABEL}'] in {mapping} && "
                        f"{mapping}[object.metadata.labels['{COMPONENT_LABEL}']] == namespaceObject.metadata.name)"),
         "message": "a component may only run in the namespace the blueprint assigns it"},
        {"name": "harrowquay-pinned-images",
         "expression": _containers("c.image.contains(':') && !c.image.endsWith(':latest')"),
         "message": "images must be pinned to a tag or digest other than latest"},
        {"name": "harrowquay-memory-limits",
         "expression": _containers("has(c.resources) && has(c.resources.limits) && 'memory' in c.resources.limits"),
         "message": "every container needs a memory limit"},
    ]


def policies(blueprint: dict) -> list[dict]:
    docs = []
    for rule in rules(blueprint):
        docs.append({
            "apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicy",
            "metadata": {"name": rule["name"]},
            "spec": {
                "failurePolicy": "Fail",
                "matchConstraints": {"resourceRules": [{
                    "apiGroups": [""], "apiVersions": ["v1"],
                    "operations": ["CREATE", "UPDATE"], "resources": ["pods"]}]},
                "validations": [{"expression": rule["expression"], "message": rule["message"]}],
            },
        })
        docs.append({
            "apiVersion": "admissionregistration.k8s.io/v1", "kind": "ValidatingAdmissionPolicyBinding",
            "metadata": {"name": rule["name"]},
            "spec": {"policyName": rule["name"], "validationActions": ["Deny"],
                     "matchResources": {"namespaceSelector": {
                         "matchLabels": {"app.kubernetes.io/part-of": "harrowquay"}}}},
        })
    return docs


# ------------------------------------------------------------------ the same rules in Python
def check_pod(blueprint: dict, namespace: str, metadata: dict, spec: dict) -> list[str]:
    errors: list[str] = []
    labels = metadata.get("labels", {}) or {}
    mapping = component_namespaces(blueprint)
    if COMPONENT_LABEL not in labels or NAME_LABEL not in labels:
        errors.append(rules(blueprint)[0]["message"])
    elif labels[COMPONENT_LABEL] not in mapping or mapping[labels[COMPONENT_LABEL]] != namespace:
        errors.append(f"{rules(blueprint)[1]['message']}: {labels.get(COMPONENT_LABEL)} in {namespace}")
    for c in spec.get("containers", []) + spec.get("initContainers", []):
        image = c.get("image", "")
        if ":" not in image or image.endswith(":latest"):
            errors.append(f"{c['name']}: {rules(blueprint)[2]['message']}")
        if "memory" not in (c.get("resources", {}).get("limits", {}) or {}):
            errors.append(f"{c['name']}: {rules(blueprint)[3]['message']}")
    return errors


def check_manifest(blueprint: dict, doc: dict) -> list[str]:
    kind = doc.get("kind")
    if kind == "Pod":
        return check_pod(blueprint, doc["metadata"]["namespace"], doc["metadata"], doc["spec"])
    if kind in {"Deployment", "StatefulSet", "DaemonSet", "Job"}:
        template = doc["spec"]["template"]
        return check_pod(blueprint, doc["metadata"]["namespace"], template["metadata"], template["spec"])
    return []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Admission rules from the blueprint.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("render")
    p = sub.add_parser("check")
    p.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args(argv)
    blueprint = load(DEFAULT_BLUEPRINT)
    if args.command == "render":
        header = "# Generated from platform/blueprint.yaml by `make admission`. Do not edit by hand.\n"
        sys.stdout.write(header + yaml.safe_dump_all(policies(blueprint), sort_keys=False, width=1000))
        return 0
    failed = 0
    for path in args.paths:
        for doc in yaml.safe_load_all(path.read_text(encoding="utf-8")):
            if not doc:
                continue
            errors = check_manifest(blueprint, doc)
            name = f"{doc.get('kind')}/{doc.get('metadata', {}).get('name')}"
            print(("FAIL  " if errors else "ok    ") + f"{path} {name}")
            for e in errors:
                print(f"      - {e}")
            failed += bool(errors)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
