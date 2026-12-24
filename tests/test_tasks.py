"""Chapter 15: approvals with evidence, defenses against rubber-stamping, and escalation that reaches someone."""

import json
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import pytest

from harrowquay_estate.scenario import MONDAY
from harrowquay_tools import capabilities, tasks, workflows
from harrowquay_tools.gateway import ROOT, Keys
from harrowquay_tools.tokens import verify

CASE = "PROMO-20260601-HOME-114"


@pytest.fixture(scope="module")
def morning(tmp_path_factory):
    return workflows.humans(tmp_path_factory.mktemp("humans"))


def records(p):
    return p.tasks.records


# ------------------------------------------------------------------ evidence
def test_the_second_request_says_what_changed_and_what_is_new(morning):
    pack = morning.tasks.tasks["TASK-0003"].pack
    assert pack["askedBefore"] is True
    assert pack["whatChanged"][:2] == [
        "supplier-commitment-open-po changed: PO-07781 open -/3000 is now PO-07781 short-confirmed 1800/3000",
        "new: tell web customers that HOME-114 arrives 2 days later than standard"]
    assert [a["says"] for a in pack["actions"]] == [
        "move 500 units of HOME-114 from DC-EAST to DC-CENTRAL by premium freight ($15,000)",
        "tell web customers that HOME-114 arrives 2 days later than standard"]
    assert pack["ifNoAnswer"] == ("At 10:44 the case escalates to merchandising-planners "
                                  "and the prepared actions are released.")


def test_the_first_request_has_nothing_changed(morning):
    pack = morning.tasks.tasks["TASK-0001"].pack
    assert pack["askedBefore"] is False and pack["whatChanged"] == []


def test_each_question_has_one_true_sentence_and_wrong_ones_that_differ_by_a_detail(morning):
    pack = morning.tasks.tasks["TASK-0003"].pack
    key = morning.tasks.tasks["TASK-0003"].key
    for q, right, action in zip(pack["questions"], key, pack["actions"]):
        assert q["options"][right] == action["says"]
        assert len(set(q["options"])) == 3


def test_the_pack_hash_covers_everything_the_person_saw(morning):
    pack = dict(morning.tasks.tasks["TASK-0003"].pack)
    digest = pack.pop("hash")
    import hashlib
    assert hashlib.sha256(tasks.canonical(pack).encode()).hexdigest() == digest


def test_the_ledger_records_which_evidence_each_approver_saw(morning):
    committed = [e for e in morning.ledger.entries() if e["outcome"] == "committed"]
    seen = {(a["by"], a["evidence"]) for e in committed for a in e["approvals"]}
    packs = {(t.decided_by, t.pack["hash"]) for t in morning.tasks.tasks.values() if t.id in ("TASK-0003", "TASK-0004")}
    assert seen == packs


def test_a_signed_approval_names_the_evidence(morning):
    t = morning.tasks.tasks["TASK-0003"]
    token = morning.tasks.sign(t, t.preparations[0], "tom.becker")
    claims = verify(token, Keys().tasks, "capability-gateway", morning.now())
    assert claims["evidence"] == t.pack["hash"] and claims["preparation"] == t.preparations[0]["preparation"]


# ------------------------------------------------------------------ rubber-stamping
def test_a_tap_three_seconds_after_opening_is_refused(morning):
    refused = [r for r in records(morning) if r["kind"] == "refused"]
    assert [(r["at"][11:19], r["person"], r["code"]) for r in refused] == [("09:50:03", "tom.becker", "too-fast")]
    assert refused[0]["message"] == "approved 3 seconds after opening; this evidence needs at least 40 seconds"


def test_the_decision_still_commits_once_he_has_read_it(morning):
    assert morning.cases.get(CASE).state == "closed"
    assert morning.estate.delivery_promise("HOME-114", "web")["extendDays"] == 2


def service(tmp_path, clock):
    return tasks.TaskService(tmp_path / "tasks.jsonl", clock)


class Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t


PACK = {"case": "C-1", "actions": [{"preparation": "P-1", "says": "move 500"}],
        "questions": [{"id": "q1", "preparation": "P-1", "text": "?", "options": ["move 1,000", "move 500", "move back"]}]}


def pack(n=1):
    p = json.loads(json.dumps(PACK))
    p["case"] = f"C-{n}"
    p["hash"] = f"h{n}"
    return p


def ask(svc, role="transportation-approver", n=1):
    deadline = (svc.now() + timedelta(hours=1)).isoformat()
    return svc.request_approval(f"C-{n}", role, pack(n), [1], deadline,
                                [{"preparation": f"P-{n}", "capability": "transfer-inventory", "commitParameters": {}}])


def test_wrong_answers_are_refused(tmp_path):
    clock = Clock(MONDAY.replace(hour=9))
    svc = service(tmp_path, clock)
    t = ask(svc)
    svc.view(t, "tom.becker")
    clock.t += timedelta(minutes=1)
    out = svc.approve(t, "tom.becker", {"q1": 0})
    assert out == {"ok": False, "code": "attestation",
                   "message": "q1 answered wrongly: read what the actions do and answer again"}
    assert svc.approve(t, "tom.becker", {"q1": 1})["ok"]


def test_approving_without_opening_the_evidence_is_refused(tmp_path):
    svc = service(tmp_path, Clock(MONDAY.replace(hour=9)))
    out = svc.approve(ask(svc), "tom.becker", {"q1": 1})
    assert out["code"] == "not-viewed"


def test_one_person_cannot_approve_in_both_roles(tmp_path):
    clock = Clock(MONDAY.replace(hour=9))
    svc = service(tmp_path, clock)
    a, b = ask(svc), ask(svc, "merchandising-approver")
    svc.view(a, "marcus.hale")
    svc.view(b, "marcus.hale")
    clock.t += timedelta(minutes=1)
    assert svc.approve(a, "marcus.hale", {"q1": 1})["ok"]
    assert svc.approve(b, "marcus.hale", {"q1": 1})["code"] == "twice"


def test_people_without_the_role_cannot_see_the_evidence(tmp_path):
    svc = service(tmp_path, Clock(MONDAY.replace(hour=9)))
    with pytest.raises(tasks.TaskError, match="sam.okafor does not hold the role transportation-approver"):
        svc.view(ask(svc), "sam.okafor")


def test_the_report_flags_fast_approvers_who_approve_everything(tmp_path):
    clock = Clock(MONDAY.replace(hour=9))
    svc = service(tmp_path, clock)
    for n in range(12):
        t = ask(svc, n=n)
        svc.view(t, "tom.becker")
        clock.t += timedelta(seconds=31)
        svc.approve(t, "tom.becker", {"q1": 1})
    for n in range(12, 15):
        t = ask(svc, "merchandising-approver", n=n)
        svc.view(t, "elena.ruiz")
        clock.t += timedelta(minutes=3)
        svc.approve(t, "elena.ruiz", {"q1": 0})
        svc.approve(t, "elena.ruiz", {"q1": 1})
    lines = {r["person"]: r for r in tasks.report(svc.records, svc.rules)}
    assert lines["tom.becker"]["flags"] == ["approves 100% of 12 decisions in a median 31 seconds"]
    assert lines["elena.ruiz"]["flags"] == ["answered 3 evidence questions wrongly"]


# ------------------------------------------------------------------ rejection, reminders, escalation
def test_a_rejection_abandons_the_preparations_and_escalates_with_the_reason(tmp_path):
    def reject_it(p):
        def first(case, *a):
            ids = real(case, *a)
            p.tasks.view(ids[0], "tom.becker")
            p.tasks.reject(ids[0], "tom.becker", "DC-EAST needs that stock for its own promotion on Thursday")
            return ids
        real = p.runtime.activities["tasks.request_approval"]
        p.runtime.activities["tasks.request_approval"] = first
    p = workflows.recovery(decisions=workflows.BEFORE_CHAPTER_23, directory=tmp_path, setup=reject_it)
    c = p.cases.get(CASE)
    assert c.state == "escalated"
    assert c.reason == ("rejected by tom.becker (transportation-approver): "
                        "DC-EAST needs that stock for its own promotion on Thursday")
    assert [e["outcome"] for e in p.ledger.entries()] == ["prepared", "abandoned"]
    assert [t.status for t in p.tasks.tasks.values()] == ["rejected", "cancelled", "open"]


def test_a_rejection_needs_a_reason(tmp_path):
    svc = service(tmp_path, Clock(MONDAY.replace(hour=9)))
    with pytest.raises(tasks.TaskError, match="needs a reason"):
        svc.reject(ask(svc), "tom.becker", "no")


def test_reminders_at_half_and_most_of_the_window_go_to_a_delegate_when_someone_is_away(tmp_path):
    clock = Clock(MONDAY.replace(hour=9))
    svc = service(tmp_path, clock)
    svc.set_away("tom.becker", MONDAY.replace(hour=18), "marcus.hale")
    ask(svc)
    clock.t += timedelta(minutes=31)
    assert [(r["fraction"], r["to"]) for r in svc.tick()] == [(0.5, ["marcus.hale"])]
    clock.t += timedelta(minutes=18)
    assert [(r["fraction"], r["to"]) for r in svc.tick()] == [(0.8, ["marcus.hale"])]
    assert svc.tick() == []


def test_a_late_approval_escalates_to_the_queue_and_pages_its_lead(tmp_path):
    p = workflows.monday(decisions=workflows.BEFORE_CHAPTER_23, directory=tmp_path, approvers=[("tom.becker", "transportation-approver", 8, 58),
                                              ("elena.ruiz", "merchandising-approver", 10, 30)])
    sent = [r for r in p.tasks.records if r["kind"] in ("reminded", "paged")]
    assert [(r["at"][11:16], r["task"], r["kind"], r.get("fraction")) for r in sent] == [
        ("08:36", "TASK-0001", "reminded", 0.5), ("08:36", "TASK-0002", "reminded", 0.5),
        ("08:54", "TASK-0001", "reminded", 0.8), ("08:54", "TASK-0002", "reminded", 0.8),
        ("09:36", "TASK-0003", "paged", None)]
    assert sent[-1]["to"] == "elena.ruiz"
    escalation = p.tasks.open(kind="escalation")[0]
    assert escalation.pack["reason"] == "approval not given within PT1H: merchandising-approver"
    assert escalation.pack["history"][-1] == "08:06 awaiting-approval"


def test_an_escalation_must_be_claimed_before_it_is_resolved(tmp_path):
    svc = service(tmp_path, Clock(MONDAY.replace(hour=9)))
    t = svc.escalate("C-1", "merchandising-planners", "approval not given", {"case": "C-1"})
    with pytest.raises(tasks.TaskError, match="must be claimed"):
        svc.resolve(t, "elena.ruiz", "done")
    with pytest.raises(tasks.TaskError, match="does not work"):
        svc.claim(t, "tom.becker")
    svc.claim(t, "elena.ruiz")
    svc.resolve(t, "elena.ruiz", "moved 300 units by hand")
    assert svc.tasks[t].status == "resolved"


# ------------------------------------------------------------------ the configuration
def test_queues_and_contracts_agree():
    assert tasks.check() == []


def test_a_contract_whose_queue_has_nobody_fails_the_check(tmp_path):
    root = tmp_path / "repo"
    for d in ("decisions", "platform"):
        shutil.copytree(ROOT / d, root / d)
    q = root / "platform/tasks/queues.yaml"
    q.write_text(q.read_text().replace("  buyers-outdoor: {members: [ana.torres], lead: ana.torres}\n", ""))
    assert "DC-REPLEN-RELEASE: escalation queue buyers-outdoor has no members in platform/tasks/queues.yaml" in tasks.check(root)


def test_an_active_capability_needs_a_summary():
    caps, cmap = capabilities.load()
    del caps["transfer-inventory"]["spec"]["summary"]
    assert "transfer-inventory: an active capability needs a summary people can read" in capabilities.check(caps, cmap)


@pytest.mark.skipif(shutil.which("go") is None, reason="Go is not installed")
def test_the_go_service_replays_the_labs_journal(morning):
    out = subprocess.run(["go", "run", "./cmd/tasks", "report", "-rules", str(ROOT / "platform/tasks/rules.json"),
                          str(morning.dir / "tasks.jsonl")], cwd=ROOT / "services/tasks",
                         capture_output=True, text=True, check=True)
    go = {r["person"]: r for r in json.loads(out.stdout)}
    py = {r["person"]: r for r in tasks.report(morning.tasks.records, morning.tasks.rules)}
    assert {k: (v["decisions"], v["tooFastAttempts"]) for k, v in go.items()} == \
           {k: (v["decisions"], v["tooFastAttempts"]) for k, v in py.items()}
