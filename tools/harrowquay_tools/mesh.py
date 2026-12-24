"""Generate service mesh authorization from the blueprint.

The mesh (Istio in ambient mode) authenticates every workload with mutual TLS and checks
the caller's identity on every connection. Identity is the workload's service account,
named after its component, under the trust domain harrowquay.platform. Each namespace
allows nothing by default; each blueprint dependency allows one caller.

    python -m harrowquay_tools.mesh render > platform/mesh/policies.yaml
"""

from __future__ import annotations

import argparse
import sys

import yaml

from .blueprint import DEFAULT_BLUEPRINT, load
from .netpol import COMPONENT_LABEL, edges, runtime_components

TRUST_DOMAIN = "harrowquay.platform"


def principal(comp: dict) -> str:
    return f"{TRUST_DOMAIN}/ns/{comp['namespace']}/sa/{comp['id']}"


def policies(blueprint: dict) -> list[dict]:
    comps = runtime_components(blueprint)
    docs: list[dict] = [{
        "apiVersion": "security.istio.io/v1", "kind": "PeerAuthentication",
        "metadata": {"name": "default", "namespace": "istio-system"},
        "spec": {"mtls": {"mode": "STRICT"}},
    }]
    for ns in sorted({c["namespace"] for c in comps.values()}):
        docs.append({"apiVersion": "security.istio.io/v1", "kind": "AuthorizationPolicy",
                     "metadata": {"name": "allow-nothing", "namespace": ns}, "spec": {}})
    all_edges = edges(blueprint)
    for cid, c in sorted(comps.items()):
        callers = sorted(principal(comps[s]) for s, d in all_edges if d == cid)
        if not callers:
            continue
        docs.append({
            "apiVersion": "security.istio.io/v1", "kind": "AuthorizationPolicy",
            "metadata": {"name": f"allow-callers-of-{cid}", "namespace": c["namespace"]},
            "spec": {"selector": {"matchLabels": {COMPONENT_LABEL: cid}},
                     "action": "ALLOW",
                     "rules": [{"from": [{"source": {"principals": callers}}]}]},
        })
    return docs


def main(argv: list[str] | None = None) -> int:
    argparse.ArgumentParser(description="Mesh authorization from the blueprint.").parse_args(argv)
    header = "# Generated from platform/blueprint.yaml by `make mesh`. Do not edit by hand.\n"
    sys.stdout.write(header + yaml.safe_dump_all(policies(load(DEFAULT_BLUEPRINT)), sort_keys=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())
