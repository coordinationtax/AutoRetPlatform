"""Compare a running cluster with what the repository says it should contain.

    kubectl get namespaces,networkpolicies -A -o json | python -m harrowquay_tools.verify

Reports namespaces and network policies that are missing from the cluster, and network
policies in Harrowquay namespaces that the repository does not contain. Exit status 1 on
any difference.
"""

from __future__ import annotations

import json
import sys

from .blueprint import DEFAULT_BLUEPRINT, load
from .lab import namespaces
from .netpol import policies


def differences(blueprint: dict, cluster: dict) -> list[str]:
    items = cluster.get("items", [])
    want_ns = {d["metadata"]["name"] for d in namespaces(blueprint)}
    want_np = {(d["metadata"]["namespace"], d["metadata"]["name"]) for d in policies(blueprint)}
    have_ns = {i["metadata"]["name"] for i in items if i.get("kind") == "Namespace"}
    have_np = {(i["metadata"]["namespace"], i["metadata"]["name"])
               for i in items if i.get("kind") == "NetworkPolicy"}
    out = [f"missing namespace {n}" for n in sorted(want_ns - have_ns)]
    out += [f"missing network policy {ns}/{n}" for ns, n in sorted(want_np - have_np)]
    out += [f"unexpected network policy {ns}/{n}" for ns, n in sorted(have_np - want_np) if ns in want_ns]
    return out


def main() -> int:
    diffs = differences(load(DEFAULT_BLUEPRINT), json.load(sys.stdin))
    for d in diffs:
        print(f"DRIFT {d}")
    if not diffs:
        print("ok    cluster matches the repository")
    return 1 if diffs else 0


if __name__ == "__main__":
    sys.exit(main())
