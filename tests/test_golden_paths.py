"""Chapter 6: golden paths produce work that passes every gate, and the catalog follows the blueprint."""

import shutil
from pathlib import Path

import pytest
import yaml

from harrowquay_tools import admission, catalog, netpol
from harrowquay_tools.blueprint import DEFAULT_BLUEPRINT, load
from harrowquay_tools.contract import check, compile_contract, conformance_cases, policy_data
from harrowquay_tools.policy import decide
from harrowquay_tools.scaffold import GoldenPathError, load_template, render_text, run, validate_answers
from harrowquay_tools.validate import load_schema, validate_record

ROOT = Path(__file__).resolve().parents[1]
DECISION = {
    "name": "markdown-release",
    "decision": "Release clearance markdowns for slow-moving seasonal items",
    "owner": "pricing-director",
    "purpose": "Clear seasonal stock before it loses value, without giving away margin on items that are still selling.",
    "capability": "publish-markdown", "limitParameter": "markdownPercent", "limitValue": 40,
    "contextFact": "sell-through-by-sku", "contextAuthority": "order-management", "fallbackQueue": "pricing-analysts",
}
AGENT = {"name": "markdown-agent", "decision": "markdown-release", "owner": "pricing-team",
         "image": "registry.local/pricing/markdown-agent", "version": "0.1.0"}


@pytest.fixture
def repo(tmp_path):
    shutil.copytree(ROOT / "decisions", tmp_path / "decisions")
    return tmp_path


def read(path):
    return yaml.safe_load(Path(path).read_text())


# ------------------------------------------------------------------ the new-decision path
def test_new_decision_writes_three_files(repo):
    written = {p.name for p in run("new-decision", DECISION, repo)}
    assert written == {"requirement.yaml", "contract.yaml", "catalog-info.yaml"}


def test_generated_requirement_is_valid(repo):
    run("new-decision", DECISION, repo)
    record = read(repo / "decisions/markdown-release/requirement.yaml")
    assert validate_record(record, load_schema()) == []
    assert record["spec"]["authority"]["autonomyLevel"] == 1


def test_generated_contract_waits_only_for_its_reviewers(repo):
    run("new-decision", DECISION, repo)
    errors = check(read(repo / "decisions/markdown-release/contract.yaml"), repo)
    assert errors == [
        "contract needs approval from business-owner, platform-architecture, risk",
        "spec.scope.categories[0] is still to-be-agreed",
        "spec.scope.locations[0] is still to-be-agreed",
        "spec.verification.event is still to-be-agreed",
    ]


def test_once_reviewed_the_contract_compiles_and_cannot_commit(repo):
    run("new-decision", DECISION, repo)
    contract = read(repo / "decisions/markdown-release/contract.yaml")
    contract["spec"]["scope"].update(categories=["seasonal"], locations=["DC-EAST", "DC-CENTRAL"])
    contract["spec"]["verification"]["event"] = "markdown-published"
    contract["metadata"]["approvals"] = [
        {"role": r, "by": "reviewer", "at": "2026-12-22T10:00:00-06:00"}
        for r in ("business-owner", "platform-architecture", "risk")]
    assert check(contract, repo) == []
    data = policy_data(contract)
    for case in conformance_cases(contract):
        i = case["input"]
        assert decide(data, i["request"], i["context"], i["caseTotals"]).allow == (case["expect"] == "allow")
    assert "commit" not in data["capabilities"]["publish-markdown"]["classes"]


def test_a_decision_is_never_overwritten(repo):
    run("new-decision", DECISION, repo)
    with pytest.raises(GoldenPathError, match="already exists"):
        run("new-decision", DECISION, repo)


@pytest.mark.parametrize("field, bad", [("name", "Markdown Release"), ("limitValue", 0), ("owner", "Pricing Director")])
def test_bad_answers_are_refused(field, bad):
    answers = dict(DECISION, **{field: bad})
    assert validate_answers(load_template("new-decision"), answers)


# ------------------------------------------------------------------ the new-agent path
def test_new_agent_passes_admission_and_gets_agent_network_rules(repo):
    run("new-decision", DECISION, repo)
    run("new-agent", AGENT, repo)
    deployment = read(repo / "agents/markdown-agent/deployment.yaml")
    bp = load(DEFAULT_BLUEPRINT)
    assert admission.check_manifest(bp, deployment) == []
    labels = deployment["spec"]["template"]["metadata"]["labels"]
    pod = {"namespace": deployment["metadata"]["namespace"], "labels": labels}
    estate = netpol.pod_for(bp, "systems-of-record")
    assert not netpol.allowed(netpol.policies(bp), pod, estate)
    assert netpol.allowed(netpol.policies(bp), pod, netpol.pod_for(bp, "tool-server"))


def test_new_agent_gets_the_default_memory_limit(repo):
    run("new-decision", DECISION, repo)
    run("new-agent", AGENT, repo)
    container = read(repo / "agents/markdown-agent/deployment.yaml")["spec"]["template"]["spec"]["containers"][0]
    assert container["resources"]["limits"]["memory"] == "512Mi"
    assert container["image"] == "registry.local/pricing/markdown-agent:0.1.0"


def test_an_agent_needs_an_existing_decision(repo):
    with pytest.raises(GoldenPathError, match="does not exist"):
        run("new-agent", dict(AGENT, decision="price-war"), repo)


@pytest.mark.parametrize("field, bad", [("name", "pricing"), ("version", "latest"), ("memoryLimit", "lots")])
def test_bad_agent_answers_are_refused(field, bad):
    assert validate_answers(load_template("new-agent"), dict(AGENT, **{field: bad}))


# ------------------------------------------------------------------ the renderer
@pytest.mark.parametrize("name", ["new-decision", "new-agent"])
def test_every_expression_in_every_skeleton_has_an_answer(name, tmp_path):
    answers = DECISION if name == "new-decision" else AGENT
    values = dict(answers, memoryLimit="512Mi")
    for f in (ROOT / "templates" / name / "skeleton").rglob("*"):
        if f.is_file():
            render_text(f.read_text(), values)


def test_unsupported_expressions_are_refused():
    with pytest.raises(GoldenPathError, match="unsupported"):
        render_text("${{ values.name | replace('-', '_') }}", {"name": "x"})


# ------------------------------------------------------------------ the catalog
def test_catalog_file_is_current():
    committed = [d for d in yaml.safe_load_all((ROOT / "catalog/platform.yaml").read_text()) if d]
    assert committed == catalog.entities(load(DEFAULT_BLUEPRINT))


def test_catalog_lists_every_component_and_decision_and_every_dependency_resolves():
    docs = catalog.entities(load(DEFAULT_BLUEPRINT))
    names = {d["metadata"]["name"] for d in docs if d["kind"] == "Component"}
    bp_ids = {c["id"] for c in load(DEFAULT_BLUEPRINT)["components"]}
    assert bp_ids <= names
    assert {"decision-promo-rebalance", "decision-replenishment-release"} <= names
    for d in docs:
        for ref in d.get("spec", {}).get("dependsOn", []):
            assert ref.removeprefix("component:") in names


def test_agents_applicationset_deploys_each_folder_into_the_intelligence_plane():
    appset = read(ROOT / "platform/gitops/apps/agents.yaml")
    assert appset["kind"] == "ApplicationSet"
    template = read(ROOT / "templates/new-agent/template.yaml")
    target = next(s for s in template["spec"]["steps"] if s["action"] == "fetch:template")["input"]["targetPath"]
    assert target.startswith("./agents/")
    assert appset["spec"]["generators"][0]["git"]["directories"] == [{"path": "agents/*"}]
    assert appset["spec"]["template"]["spec"]["destination"]["namespace"] == "hq-intelligence"


def test_every_committed_agent_serves_a_decision_that_exists():
    for deployment in (ROOT / "agents").glob("*/deployment.yaml"):
        decision = read(deployment)["metadata"]["labels"]["harrowquay.platform/decision"]
        assert (ROOT / "decisions" / decision / "contract.yaml").exists(), deployment
