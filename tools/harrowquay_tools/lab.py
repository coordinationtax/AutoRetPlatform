"""Generate the lab cluster's namespaces from the platform blueprint.

Every plane namespace and the separate systems-of-record namespace come from
platform/blueprint.yaml, so the cluster cannot drift from the architecture in Chapter 2.

Usage:
    python -m harrowquay_tools.lab namespaces > platform/namespaces.yaml
"""

from __future__ import annotations

import argparse
import sys

import yaml

from .blueprint import DEFAULT_BLUEPRINT, load


def namespaces(blueprint: dict) -> list[dict]:
    planes = {p["id"]: p for p in blueprint["planes"]}
    wanted: dict[str, str] = {p["namespace"]: p["id"] for p in blueprint["planes"]}
    for c in blueprint["components"]:
        if c.get("namespace") and c["namespace"] not in wanted and not c.get("upstreamNamespace"):
            wanted[c["namespace"]] = c["plane"]
    docs = []
    for name, plane in wanted.items():
        docs.append({
            "apiVersion": "v1",
            "kind": "Namespace",
            "metadata": {
                "name": name,
                "labels": {
                    "app.kubernetes.io/part-of": "harrowquay",
                    "harrowquay.platform/plane": plane,
                    "harrowquay.platform/tide": planes[plane]["tide"],
                    "pod-security.kubernetes.io/enforce": "restricted",
                    "pod-security.kubernetes.io/warn": "restricted",
                    "istio.io/dataplane-mode": "ambient",
                },
            },
        })
    return docs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Generate lab manifests from the blueprint.")
    parser.add_argument("command", choices=["namespaces"])
    args = parser.parse_args(argv)
    header = "# Generated from platform/blueprint.yaml by `make namespaces`. Do not edit by hand.\n"
    sys.stdout.write(header + yaml.safe_dump_all(namespaces(load(DEFAULT_BLUEPRINT)), sort_keys=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
