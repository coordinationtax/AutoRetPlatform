"""Chapter 2: the blueprint is the platform, and the fitness checks keep it honest."""

import copy

import pytest

from harrowquay_tools.blueprint import DEFAULT_BLUEPRINT, ROOT, check, load, render


def blueprint():
    return copy.deepcopy(load(DEFAULT_BLUEPRINT))


def component(bp, cid):
    return next(c for c in bp["components"] if c["id"] == cid)


def test_committed_blueprint_passes_every_check():
    assert check(blueprint()) == []


def test_generated_component_table_is_current():
    assert (ROOT / "docs/components.md").read_text() == render(blueprint()) + "\n"


def test_agent_with_a_database_connection_is_refused():
    """The patio agent's design: a direct connection to a system of record."""
    bp = blueprint()
    component(bp, "agent-runtime")["dependsOn"].append("systems-of-record")
    errors = check(bp)
    assert any(e.startswith("F1 agent-runtime -> systems-of-record") for e in errors)


def test_indirect_shortcut_through_the_data_plane_is_refused():
    """A nightly extract straight from the order system looks harmless until an agent reads it."""
    bp = blueprint()
    component(bp, "lakehouse")["dependsOn"].append("systems-of-record")
    errors = check(bp)
    assert any("context-service -> lakehouse -> systems-of-record" in e for e in errors)


def test_gateway_without_policy_is_refused():
    bp = blueprint()
    component(bp, "capability-gateway")["dependsOn"].remove("policy-engine")
    assert any(e.startswith("F2") for e in check(bp))


def test_gateway_without_ledger_is_refused():
    bp = blueprint()
    component(bp, "capability-gateway")["dependsOn"].remove("decision-ledger")
    assert any(e.startswith("F3") for e in check(bp))


def test_agents_without_context_service_are_refused():
    bp = blueprint()
    component(bp, "agent-runtime")["dependsOn"].remove("context-service")
    assert any(e.startswith("F4") for e in check(bp))


def test_workflows_without_a_fallback_are_refused():
    bp = blueprint()
    component(bp, "durable-workflows")["dependsOn"].remove("human-tasks")
    assert any(e.startswith("F5") for e in check(bp))


def test_enterprise_plane_must_not_know_about_agents():
    bp = blueprint()
    component(bp, "semantic-layer")["dependsOn"].append("agent-runtime")
    assert any(e.startswith("F6 semantic-layer") for e in check(bp))


@pytest.mark.parametrize("license_id", ["BUSL-1.1", "SSPL-1.0", "Proprietary"])
def test_non_open_licenses_are_refused(license_id):
    bp = blueprint()
    component(bp, "secrets")["default"]["projects"][0]["license"] = license_id
    assert any(e.startswith("F7 secrets") for e in check(bp))


def test_components_stay_in_their_plane_namespace():
    bp = blueprint()
    component(bp, "capability-gateway")["namespace"] = "hq-intelligence"
    assert any(e.startswith("F8 capability-gateway") for e in check(bp))


def test_systems_of_record_need_their_own_namespace():
    bp = blueprint()
    del component(bp, "systems-of-record")["namespace"]
    assert any(e.startswith("F8 systems-of-record") for e in check(bp))


def test_unknown_dependencies_are_refused():
    bp = blueprint()
    component(bp, "agent-runtime")["dependsOn"].append("vector-db")
    assert any("unknown component 'vector-db'" in e for e in check(bp))


def test_one_word_guarantees_are_refused():
    bp = blueprint()
    component(bp, "event-backbone")["guarantees"] = ["Durable"]
    assert check(bp)
