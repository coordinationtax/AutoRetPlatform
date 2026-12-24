"""Chapter 2: the contracts between planes."""

import copy
from pathlib import Path

import pytest
import yaml

from harrowquay_tools.contracts import validate_document

ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = sorted((ROOT / "examples/contracts").glob("*.yaml"))


def example(name):
    return copy.deepcopy(yaml.safe_load((ROOT / "examples/contracts" / name).read_text()))


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.stem)
def test_examples_are_valid(path):
    assert validate_document(yaml.safe_load(path.read_text())) == []


def test_agents_cannot_propose_a_commit():
    intent = example("promo-rebalance-intent.yaml")
    intent["spec"]["proposedActions"][0]["class"] = "commit"
    assert validate_document(intent)


def test_intent_needs_evidence():
    intent = example("promo-rebalance-intent.yaml")
    intent["spec"]["evidence"] = []
    assert validate_document(intent)


def test_evidence_timestamps_need_an_offset():
    intent = example("promo-rebalance-intent.yaml")
    intent["spec"]["evidence"][0]["asOf"] = "2026-06-01T08:24:00"
    assert validate_document(intent)


def test_a_commit_must_trace_to_an_intent():
    request = example("promo-rebalance-commit.yaml")
    del request["spec"]["intentRef"]
    assert validate_document(request)


def test_requests_need_an_idempotency_key():
    request = example("promo-rebalance-commit.yaml")
    del request["metadata"]["idempotencyKey"]
    assert validate_document(request)


def test_requests_come_from_a_workload_identity():
    request = example("promo-rebalance-commit.yaml")
    request["metadata"]["requestedBy"] = "svc-replenishment"
    assert validate_document(request)
