"""Chapter 1: every requirement record must state speed, authority, fallback and evidence."""

import copy
from pathlib import Path

import pytest
import yaml

from harrowquay_tools.validate import load_schema, validate_record

ROOT = Path(__file__).resolve().parents[1]
RECORDS = sorted(ROOT.glob("decisions/*/requirement.yaml"))
SCHEMA = load_schema()


def baseline() -> dict:
    return yaml.safe_load((ROOT / "decisions/promo-rebalance/requirement.yaml").read_text())


@pytest.mark.parametrize("path", RECORDS, ids=lambda p: p.parent.name)
def test_every_committed_record_is_valid(path):
    assert validate_record(yaml.safe_load(path.read_text()), SCHEMA) == []


@pytest.mark.parametrize("section", ["clockTargets", "authority", "fallback", "evidence", "context"])
def test_speed_without_authority_is_rejected(section):
    record = baseline()
    del record["spec"][section]
    assert validate_record(record, SCHEMA), f"a record without {section} must fail"


def test_durations_must_be_iso_8601():
    record = baseline()
    record["spec"]["clockTargets"]["decision"] = "1 hour"
    assert any("decision" in e for e in validate_record(record, SCHEMA))


def test_level_3_may_not_commit():
    record = baseline()
    record["spec"]["authority"]["capabilityClasses"].append("commit")
    assert "Level 3 may prepare but not commit" in validate_record(record, SCHEMA)[0]


def test_level_3_needs_named_approvers():
    record = baseline()
    del record["spec"]["authority"]["commitRequires"]
    assert any("approving roles" in e for e in validate_record(record, SCHEMA))


def test_level_4_needs_limits():
    """The patio order: an agent allowed to commit with no stated limit."""
    record = copy.deepcopy(baseline())
    authority = record["spec"]["authority"]
    authority["autonomyLevel"] = 4
    authority["capabilityClasses"] = ["read", "recommend", "prepare", "commit"]
    assert any("limits" in e for e in validate_record(record, SCHEMA))
    authority["limits"] = {"maxOrderValueUSD": 25000, "minForecastConfidence": 0.8}
    assert validate_record(record, SCHEMA) == []


def test_level_1_cannot_prepare():
    record = baseline()
    record["spec"]["authority"]["autonomyLevel"] = 1
    assert any("Level 1" in e for e in validate_record(record, SCHEMA))
