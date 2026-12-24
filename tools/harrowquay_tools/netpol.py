"""Generate Kubernetes network policies from the platform blueprint, and check reachability.

Every Harrowquay namespace denies all traffic by default. Each dependency in the blueprint
opens exactly one path: egress from the dependent component's pods and ingress to the
dependency's pods, selected by the `harrowquay.platform/component` label. Nothing else is
reachable, except DNS.

    python -m harrowquay_tools.netpol render > platform/network/policies.yaml
    python -m harrowquay_tools.netpol can-reach agent-runtime systems-of-record
"""

from __future__ import annotations

import argparse
import sys

import yaml

from .blueprint import DEFAULT_BLUEPRINT, load

COMPONENT_LABEL = "harrowquay.platform/component"
NS_LABEL = "kubernetes.io/metadata.name"


def runtime_components(blueprint: dict) -> dict[str, dict]:
    planes = {p["id"]: p["namespace"] for p in blueprint["planes"]}
    out = {}
    for c in blueprint["components"]:
        if c.get("runtime", True) is False or c.get("upstreamNamespace"):
            continue
        out[c["id"]] = dict(c, namespace=c.get("namespace", planes[c["plane"]]))
    return out


def edges(blueprint: dict) -> list[tuple[str, str]]:
    comps = runtime_components(blueprint)
    return [(c["id"], dep) for c in comps.values() for dep in c["dependsOn"] if dep in comps]


def _peer(comp: dict) -> dict:
    return {"namespaceSelector": {"matchLabels": {NS_LABEL: comp["namespace"]}},
            "podSelector": {"matchLabels": {COMPONENT_LABEL: comp["id"]}}}


def policies(blueprint: dict) -> list[dict]:
    comps = runtime_components(blueprint)
    namespaces = sorted({c["namespace"] for c in comps.values()})
    docs: list[dict] = []
    for ns in namespaces:
        docs.append({
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": "default-deny", "namespace": ns},
            "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]},
        })
        docs.append({
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": "allow-dns", "namespace": ns},
            "spec": {
                "podSelector": {}, "policyTypes": ["Egress"],
                "egress": [{
                    "to": [{"namespaceSelector": {"matchLabels": {NS_LABEL: "kube-system"}},
                            "podSelector": {"matchLabels": {"k8s-app": "kube-dns"}}}],
                    "ports": [{"protocol": "UDP", "port": 53}, {"protocol": "TCP", "port": 53}],
                }],
            },
        })
        docs.append({
            "apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
            "metadata": {"name": "allow-kubelet-probes", "namespace": ns},
            "spec": {
                # In Istio ambient mode, kubelet health probes arrive from this link-local address.
                "podSelector": {}, "policyTypes": ["Ingress"],
                "ingress": [{"from": [{"ipBlock": {"cidr": "169.254.7.127/32"}}]}],
            },
        })
    for cid, c in sorted(comps.items()):
        outgoing = [comps[d] for d in c["dependsOn"] if d in comps]
        incoming = [comps[s] for s, d in edges(blueprint) if d == cid]
        spec: dict = {"podSelector": {"matchLabels": {COMPONENT_LABEL: cid}}, "policyTypes": []}
        if outgoing:
            spec["policyTypes"].append("Egress")
            spec["egress"] = [{"to": [_peer(d) for d in outgoing]}]
        if incoming:
            spec["policyTypes"].append("Ingress")
            spec["ingress"] = [{"from": [_peer(s) for s in incoming]}]
        if spec["policyTypes"]:
            docs.append({"apiVersion": "networking.k8s.io/v1", "kind": "NetworkPolicy",
                         "metadata": {"name": f"component-{cid}", "namespace": c["namespace"],
                                      "labels": {COMPONENT_LABEL: cid}},
                         "spec": spec})
    return docs


# ------------------------------------------------------------------ reachability
def _matches(selector: dict, labels: dict) -> bool:
    return all(labels.get(k) == v for k, v in selector.get("matchLabels", {}).items())


def _peer_matches(peer: dict, pod: dict) -> bool:
    ns_ok = _matches(peer["namespaceSelector"], {NS_LABEL: pod["namespace"]}) if "namespaceSelector" in peer else False
    pod_ok = _matches(peer.get("podSelector", {}), pod["labels"])
    return ns_ok and pod_ok


def allowed(docs: list[dict], source: dict, target: dict) -> bool:
    """Kubernetes semantics for the subset this module generates: a connection needs the
    source's egress and the target's ingress to be allowed by at least one selecting policy."""
    def side(pod: dict, direction: str, peer_pod: dict) -> bool:
        selecting = [d for d in docs if d["metadata"]["namespace"] == pod["namespace"]
                     and direction in d["spec"]["policyTypes"] and _matches(d["spec"]["podSelector"], pod["labels"])]
        if not selecting:
            return True
        key, peers_key = ("egress", "to") if direction == "Egress" else ("ingress", "from")
        return any(_peer_matches(peer, peer_pod)
                   for d in selecting for rule in d["spec"].get(key, []) for peer in rule.get(peers_key, []))
    return side(source, "Egress", target) and side(target, "Ingress", source)


def pod_for(blueprint: dict, cid: str) -> dict:
    c = runtime_components(blueprint)[cid]
    return {"namespace": c["namespace"], "labels": {COMPONENT_LABEL: cid}}


def can_reach(blueprint: dict, source: str, target: str) -> bool:
    return allowed(policies(blueprint), pod_for(blueprint, source), pod_for(blueprint, target))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Network policy from the blueprint.")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("render")
    p = sub.add_parser("can-reach")
    p.add_argument("source")
    p.add_argument("target")
    args = parser.parse_args(argv)
    blueprint = load(DEFAULT_BLUEPRINT)
    if args.command == "render":
        header = "# Generated from platform/blueprint.yaml by `make network`. Do not edit by hand.\n"
        sys.stdout.write(header + yaml.safe_dump_all(policies(blueprint), sort_keys=False))
        return 0
    ok = can_reach(blueprint, args.source, args.target)
    print(f"{'ALLOW' if ok else 'DENY '} {args.source} -> {args.target}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
