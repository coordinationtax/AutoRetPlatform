"""Chapter 1: the decision clock reproduces Monday and flags every breach."""

from datetime import timedelta
from pathlib import Path

import pytest
import yaml

from harrowquay_tools.clock import load_cases, measure
from harrowquay_tools.durations import format_duration, parse_duration

ROOT = Path(__file__).resolve().parents[1]
TARGETS = yaml.safe_load((ROOT / "decisions/promo-rebalance/requirement.yaml").read_text())["spec"]["clockTargets"]


def monday():
    cases = load_cases([ROOT / "data/cases/promo-rebalance.jsonl"])
    return {item.name: item for item in measure(cases["PROMO-20260601-HOME-114"], TARGETS)}


@pytest.mark.parametrize(
    "text, expected",
    [("PT15M", timedelta(minutes=15)), ("P1DT4H", timedelta(days=1, hours=4)), ("PT30S", timedelta(seconds=30))],
)
def test_parse_duration(text, expected):
    assert parse_duration(text) == expected


@pytest.mark.parametrize("text", ["P", "PT", "15M", "PT1.5H", "P1W"])
def test_parse_duration_rejects(text):
    with pytest.raises(ValueError):
        parse_duration(text)


def test_monday_detection_was_fast():
    assert monday()["detection"].actual == timedelta(minutes=15)
    assert monday()["detection"].status == "ok"


def test_monday_lost_two_days_in_context_and_decision():
    clock = monday()
    lost = clock["context"].actual + clock["decision"].actual
    assert lost > timedelta(days=2)
    assert clock["context"].status == clock["decision"].status == "BREACH"


def test_monday_was_never_verified():
    assert monday()["verification"].status == "MISSING"


def test_coordinated_replay_meets_every_target():
    cases = load_cases([ROOT / "data/cases/promo-rebalance-coordinated.jsonl"])
    clock = measure(cases["PROMO-20260601-HOME-114-REPLAY"], TARGETS)
    assert [item.status for item in clock] == ["ok"] * 5


def test_duplicate_events_are_refused(tmp_path):
    path = tmp_path / "dup.jsonl"
    row = '{"case_id": "C1", "requirement": "AR-X", "event": "decision_made", "at": "2026-06-01T09:00:00-05:00"}\n'
    path.write_text(row * 2)
    with pytest.raises(ValueError, match="duplicate"):
        load_cases([path])


def test_timestamps_need_an_offset(tmp_path):
    path = tmp_path / "naive.jsonl"
    path.write_text('{"case_id": "C1", "requirement": "AR-X", "event": "decision_made", "at": "2026-06-01T09:00:00"}\n')
    with pytest.raises(ValueError, match="UTC offset"):
        load_cases([path])


def test_format_duration():
    assert format_duration(timedelta(days=1, hours=2, minutes=13)) == "1d 02h 13m"
