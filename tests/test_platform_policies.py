"""Chapter 5: network policy, mesh authorization, admission rules and GitOps, all from the repository."""

import copy
from pathlib import Path

import pytest
import yaml

from harrowquay_tools import admission, mesh, netpol
from harrowquay_tools.blueprint import DEFAULT_BLUEPRINT, check, load
from harrowquay_tools.lab import namespaces
from harrowquay_tools.verify import differences

ROOT = Path(__file__).resolve().parents[1]
BP = load(DEFAULT_BLUEPRINT)
COMPONENTS = sorted(netpol.runtime_components(BP))


def committed(rel):
    return [d for d in yaml.safe_load_all((ROOT / rel).read_text()) if d]


# ------------------------------------------------------------------ generated files are current
@pytest.mark.parametrize("rel, generate", [
    ("platform/network/policies.yaml", netpol.policies),
    ("platform/mesh/policies.yaml", mesh.policies),
    ("platform/admission/policies.yaml", admission.policies),
])
def test_generated_files_are_current(rel, generate):
    assert committed(rel) == generate(BP)


# ------------------------------------------------------------------ network policy
def test_every_namespace_denies_by_default_and_allows_dns_and_probes():
    docs = netpol.policies(BP)
    for ns in {c["namespace"] for c in netpol.runtime_components(BP).values()}:
        names = {d["metadata"]["name"] for d in docs if d["metadata"]["namespace"] == ns}
        assert {"default-deny", "allow-dns", "allow-kubelet-probes"} <= names


def test_every_blueprint_dependency_is_reachable():
    for source, target in netpol.edges(BP):
        assert netpol.can_reach(BP, source, target), f"{source} -> {target}"


def test_only_the_gateway_and_change_capture_reach_the_estate():
    reaching = {c for c in COMPONENTS if c != "systems-of-record" and netpol.can_reach(BP, c, "systems-of-record")}
    assert reaching == {"capability-gateway", "change-capture"}


@pytest.mark.parametrize("source, target", [
    ("agent-runtime", "systems-of-record"),
    ("lakehouse", "systems-of-record"),
    ("context-service", "systems-of-record"),
    ("model-serving", "capability-gateway"),
    ("agent-runtime", "decision-ledger"),
])
def test_paths_the_blueprint_does_not_declare_are_denied(source, target):
    assert not netpol.can_reach(BP, source, target)


def test_a_forbidden_edge_is_stopped_by_the_fitness_check_before_it_becomes_policy():
    bp = copy.deepcopy(BP)
    next(c for c in bp["components"] if c["id"] == "agent-runtime")["dependsOn"].append("systems-of-record")
    assert netpol.can_reach(bp, "agent-runtime", "systems-of-record")   # the generator follows the blueprint
    assert any(e.startswith("F1 agent-runtime") for e in check(bp))      # so the blueprint check is the gate


# ------------------------------------------------------------------ mesh
def test_mesh_requires_mutual_tls_and_denies_by_default():
    docs = mesh.policies(BP)
    assert docs[0]["kind"] == "PeerAuthentication" and docs[0]["spec"]["mtls"]["mode"] == "STRICT"
    allow_nothing = {d["metadata"]["namespace"] for d in docs if d["metadata"]["name"] == "allow-nothing"}
    assert allow_nothing == {c["namespace"] for c in netpol.runtime_components(BP).values()}


def test_estate_accepts_exactly_two_identities():
    doc = next(d for d in mesh.policies(BP) if d["metadata"]["name"] == "allow-callers-of-systems-of-record")
    assert doc["spec"]["rules"][0]["from"][0]["source"]["principals"] == [
        "harrowquay.platform/ns/hq-capability/sa/capability-gateway",
        "harrowquay.platform/ns/hq-enterprise/sa/change-capture",
    ]


# ------------------------------------------------------------------ admission
def pod(ns="hq-estate", component="systems-of-record", image="harrowquay/retail-estate:0.4.0", limits=True, labels=True):
    meta = {"labels": {"app.kubernetes.io/name": "x", "harrowquay.platform/component": component}} if labels else {}
    c = {"name": "c", "image": image, "resources": {"limits": {"memory": "64Mi"}} if limits else {}}
    return {"kind": "Pod", "metadata": dict(meta, namespace=ns, name="p"), "spec": {"containers": [c]}}


@pytest.mark.parametrize("path", ["estate/deploy/deployment.yaml", *[f"lab/probes/{p.name}" for p in (ROOT / "lab/probes").glob("*.yaml")]])
def test_repository_workloads_pass_admission(path):
    for doc in committed(path):
        assert admission.check_manifest(BP, doc) == []


@pytest.mark.parametrize("bad, why", [
    (pod(image="harrowquay/retail-estate:latest"), "latest"),
    (pod(image="harrowquay/retail-estate"), "untagged"),
    (pod(limits=False), "memory"),
    (pod(labels=False), "labels"),
    (pod(ns="hq-intelligence"), "wrong namespace for the estate"),
    (pod(ns="hq-estate", component="agent-runtime"), "an agent in the estate namespace"),
])
def test_admission_refuses(bad, why):
    assert admission.check_manifest(BP, bad), why


def test_cel_and_python_share_one_component_map():
    expression = next(r for r in admission.rules(BP) if r["name"] == "harrowquay-component-in-its-plane")["expression"]
    for cid, ns in admission.component_namespaces(BP).items():
        assert f"'{cid}': '{ns}'" in expression


# ------------------------------------------------------------------ GitOps
APPS = {p.stem: yaml.safe_load(p.read_text()) for p in (ROOT / "platform/gitops/apps").glob("*.yaml")}


def app_spec(app):
    """An ApplicationSet stamps out Applications from its template; check the template."""
    return app["spec"]["template"]["spec"] if app["kind"] == "ApplicationSet" else app["spec"]


def test_every_application_points_at_a_real_path_and_heals_itself():
    for name, app in APPS.items():
        if app["kind"] == "ApplicationSet":
            for d in app["spec"]["generators"][0]["git"]["directories"]:
                assert (ROOT / d["path"].removesuffix("/*")).is_dir(), name
        else:
            assert (ROOT / app["spec"]["source"]["path"]).is_dir(), name
        assert app_spec(app)["syncPolicy"]["automated"] == {"prune": True, "selfHeal": True}


def test_applications_sync_in_dependency_order():
    wave = {n: int(a["metadata"]["annotations"]["argocd.argoproj.io/sync-wave"]) for n, a in APPS.items()}
    assert wave["namespaces"] < wave["admission"] < wave["mesh"] < wave["network"] < wave["estate"] < wave["agents"]


def test_one_repository_everywhere():
    root = yaml.safe_load((ROOT / "platform/gitops/root.yaml").read_text())
    urls = {root["spec"]["source"]["repoURL"]} | {app_spec(a)["source"]["repoURL"] for a in APPS.values()}
    urls |= {g["git"]["repoURL"] for a in APPS.values() if a["kind"] == "ApplicationSet" for g in a["spec"]["generators"]}
    assert len(urls) == 1


# ------------------------------------------------------------------ drift
def cluster(drop=None, extra=None):
    items = [{"kind": "Namespace", "metadata": d["metadata"]} for d in namespaces(BP)]
    items += [{"kind": "NetworkPolicy", "metadata": d["metadata"]} for d in netpol.policies(BP)
              if (d["metadata"]["namespace"], d["metadata"]["name"]) != drop]
    if extra:
        items.append({"kind": "NetworkPolicy", "metadata": {"namespace": extra[0], "name": extra[1]}})
    return {"items": items}


def test_a_cluster_that_matches_reports_nothing():
    assert differences(BP, cluster()) == []


def test_a_deleted_policy_is_drift():
    assert differences(BP, cluster(drop=("hq-estate", "default-deny"))) == ["missing network policy hq-estate/default-deny"]


def test_a_hand_made_policy_is_drift():
    assert differences(BP, cluster(extra=("hq-intelligence", "allow-everything"))) == [
        "unexpected network policy hq-intelligence/allow-everything"]
