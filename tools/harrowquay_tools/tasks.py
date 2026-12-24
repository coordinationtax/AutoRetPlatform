"""The human task service: approvals with evidence, and escalations that reach someone. Chapter 15.

    python -m harrowquay_tools.tasks check                    # queues, rules and contracts agree
    python -m harrowquay_tools.tasks show build/approvals/tasks.jsonl
    python -m harrowquay_tools.tasks report build/approvals/tasks.jsonl

A person is a control only if the decision is really theirs. The service makes it so:

    evidence    every approval task carries an evidence pack: what will happen, in words; the
                facts it rests on; what changed since the person was last asked; and what happens
                if nobody answers. The pack is hashed, and the signed approval names the hash, so
                the ledger records what each approver saw.
    dwell       an approval given faster than the pack can be read is refused.
    attestation each action in the pack comes with a question; the approver must pick the
                sentence that says what they are approving, from sentences that differ by a
                number, a place or a direction.
    report      approvers who approve nearly everything, quickly, or keep failing the questions
                are flagged for the controller's office.
    reminders   halfway and most of the way to the deadline, everyone who can answer is
                reminded; a person who is away is replaced by their delegate.
    escalation  a task the workflow escalates goes to a named queue, and its lead is paged if
                nobody claims it in time.

The service keeps an append-only journal and every task is the replay of its records, like the
case service. This module is the lab's; the Go service in services/tasks keeps the same journal,
applies the same rules from platform/tasks/rules.json and signs the same approvals.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import statistics
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import yaml

from .gateway import ROOT, Keys, approval_token, load_contracts, params_hash

RULES = ROOT / "platform/tasks/rules.json"
QUEUES = ROOT / "platform/tasks/queues.yaml"


class TaskError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


# ====================================================================== evidence packs
def summarize(cap: dict, params: dict) -> str:
    """One call in words, from the capability's summary template."""
    words = cap["spec"]["summary"].format_map({k: _word(v) for k, v in params.items()})
    money = [f"${params[p]:,.0f}" for p in cap["spec"].get("limitable", []) if p.endswith("USD") and p in params]
    return words + (f" ({', '.join(money)})" if money else "")


def _word(v) -> str:
    return f"{v:,}" if isinstance(v, int) and not isinstance(v, bool) else str(v)


def distractors(cap: dict, params: dict) -> list[dict]:
    """Two wrong versions of the parameters: one with a number changed, one with a place or direction changed."""
    out = []
    numbers = [k for k, v in params.items() if isinstance(v, int) and not isinstance(v, bool) and v > 0
               and f"{{{k}}}" in cap["spec"]["summary"]]
    if numbers:
        out.append(dict(params, **{numbers[0]: params[numbers[0]] * 2}))
    if "from" in params and "to" in params:
        out.append(dict(params, **{"from": params["to"], "to": params["from"]}))
    elif "channel" in params:
        out.append(dict(params, channel="marketplace" if params["channel"] == "web" else "web"))
    elif "destination" in params:
        out.append(dict(params, destination="DC-EAST" if params["destination"] != "DC-EAST" else "DC-WEST"))
    if len(out) < 2 and numbers:
        out.append(dict(params, **{numbers[0]: max(1, params[numbers[0]] // 2)}))
    return out[:2]


def build_pack(case: str, contract: dict, caps: dict, intent: dict, role: str, deadline: str,
               evidence: list[dict], changes: list[str], previous: dict | None) -> tuple[dict, list[int]]:
    """The evidence pack for one approver role, and its answer key (the index of the right option per question)."""
    meta, spec = contract["metadata"], contract["spec"]
    actions, questions, key = [], [], []
    for n, prep in enumerate(intent["preparations"], 1):
        cap = caps[prep["capability"]]
        commit = cap["spec"]["classes"]["commit"]
        actions.append({"preparation": prep["preparation"], "capability": prep["capability"],
                        "says": summarize(cap, prep["commitParameters"]),
                        "reversible": not commit.get("irreversible"),
                        "ifReversed": (commit.get("irreversible") or
                                       f"undone by the platform: {commit['steps'][0].get('compensate', 'compensation')}"),
                        "expiresAt": prep["expiresAt"]})
        options = [summarize(cap, prep["commitParameters"])] + [summarize(cap, d) for d in
                                                                 distractors(cap, prep["commitParameters"])]
        seed = int(hashlib.sha256(f"{case}{prep['preparation']}".encode()).hexdigest()[:4], 16)
        shift = seed % len(options)
        options = options[shift:] + options[:shift]
        questions.append({"id": f"q{n}", "preparation": prep["preparation"],
                          "text": "Which of these is what you are approving?", "options": options})
        key.append((len(options) - shift) % len(options))
    what_changed = []
    if previous:
        before = {a["capability"]: a["says"] for a in previous["actions"]}
        now = {a["capability"]: a["says"] for a in actions}
        what_changed = list(changes)
        what_changed += [f"new: {now[c]}" for c in now if c not in before]
        what_changed += [f"changed: {before[c]} is now {now[c]}" for c in now if c in before and before[c] != now[c]]
        what_changed += [f"dropped: {before[c]}" for c in before if c not in now]
        what_changed.append(f"your earlier approval ({previous['hash'][:12]}) does not carry over: "
                            "it was for different preparations")
    pack = {"case": case, "decision": meta["id"], "contractVersion": meta["version"],
            "level": spec["authority"]["autonomyLevel"], "role": role,
            "summary": intent["rationale"], "actions": actions, "evidence": evidence,
            "premises": [p["fact"] for p in intent.get("premises", [])],
            "alternatives": intent.get("alternatives", []),       # what the agent weighed (Chapter 16)
            "assumptions": intent.get("assumptions", []),
            "confidence": intent.get("confidence"),
            "askedBefore": bool(previous), "whatChanged": what_changed,
            "ifNoAnswer": f"At {deadline[11:16]} the case escalates to {spec['escalation']['queue']} "
                          "and the prepared actions are released.",
            "questions": questions}
    pack["hash"] = hashlib.sha256(canonical(pack).encode()).hexdigest()
    return pack, key


# ====================================================================== the service
@dataclass
class Task:
    id: str
    case: str
    kind: str                       # approval | escalation
    target: str                     # approver role, or escalation queue
    created: str
    deadline: str | None
    pack: dict
    key: list[int]
    preparations: list[dict]        # {preparation, capability, paramsHash}: what a signed approval names
    status: str = "open"
    viewed: dict[str, str] = field(default_factory=dict)
    decided_by: str | None = None
    decided_at: str | None = None
    reason: str | None = None
    reminders: list[float] = field(default_factory=list)
    attempts: list[dict] = field(default_factory=list)
    paged: bool = False
    claimed_by: str | None = None


def replay(records: list[dict]) -> tuple[dict[str, Task], dict[str, dict]]:
    tasks: dict[str, Task] = {}
    away: dict[str, dict] = {}
    for r in records:
        k = r["kind"]
        if k == "created":
            tasks[r["task"]] = Task(r["task"], r["case"], r["taskKind"], r["target"], r["at"], r.get("deadline"),
                                    r["pack"], r.get("key", []), r.get("preparations", []))
        elif k == "away":
            away[r["person"]] = {"until": r["until"], "delegate": r["delegate"]}
        elif r.get("task") in tasks:
            t = tasks[r["task"]]
            if k == "viewed":
                t.viewed.setdefault(r["person"], r["at"])
            elif k in ("approved", "rejected", "resolved", "cancelled"):
                t.status, t.decided_by, t.decided_at, t.reason = k, r.get("person"), r["at"], r.get("reason")
            elif k == "refused":
                t.attempts.append({"person": r["person"], "at": r["at"], "code": r["code"]})
            elif k == "reminded":
                t.reminders.append(r["fraction"])
            elif k == "paged":
                t.paged = True
            elif k == "claimed":
                t.claimed_by = r["person"]
    return tasks, away


class TaskService:
    def __init__(self, journal: str | Path, clock, keys: Keys | None = None, root: Path = ROOT,
                 notify: Callable[[str, dict], None] | None = None):
        self.path = Path(journal)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)
        self.clock = clock
        self.keys = keys or Keys()
        self.rules = json.loads((root / "platform/tasks/rules.json").read_text())
        self.queues = yaml.safe_load((root / "platform/tasks/queues.yaml").read_text())["queues"]
        self.people = yaml.safe_load((root / "platform/gateway/people.yaml").read_text())["people"]
        self.notify = notify or (lambda case, payload: None)
        self.records = [json.loads(l) for l in self.path.read_text().splitlines() if l.strip()]
        self.tasks, self.away_list = replay(self.records)

    def now(self) -> datetime:
        return self.clock.now()

    def _append(self, record: dict) -> dict:
        record = {"seq": len(self.records) + 1, "at": self.now().isoformat(), **record}
        with self.path.open("a", encoding="utf-8") as f:
            f.write(canonical(record) + "\n")
        self.records.append(record)
        self.tasks, self.away_list = replay(self.records)
        return record

    def _next_id(self) -> str:
        return f"TASK-{len(self.tasks) + 1:04d}"

    # ------------------------------------------------------------------ creating tasks
    def request_approval(self, case: str, role: str, pack: dict, key: list[int], deadline: str,
                         preparations: list[dict]) -> str:
        for t in self.tasks.values():                       # a retried activity creates nothing new
            if t.case == case and t.target == role and t.pack["hash"] == pack["hash"]:
                return t.id
        task = self._next_id()
        self._append({"kind": "created", "task": task, "case": case, "taskKind": "approval", "target": role,
                      "deadline": deadline, "pack": pack, "key": key,
                      "preparations": [{"preparation": p["preparation"], "capability": p["capability"],
                                        "paramsHash": params_hash(p["commitParameters"])} for p in preparations]})
        return task

    def escalate(self, case: str, queue: str, reason: str, pack: dict) -> str:
        for t in self.open(case=case, kind="approval"):
            self._append({"kind": "cancelled", "task": t.id, "reason": "the case was escalated"})
        for t in self.tasks.values():
            if t.case == case and t.kind == "escalation" and t.target == queue and t.pack.get("reason") == reason:
                return t.id
        task = self._next_id()
        pack = dict(pack, reason=reason)
        pack["hash"] = hashlib.sha256(canonical(pack).encode()).hexdigest()
        self._append({"kind": "created", "task": task, "case": case, "taskKind": "escalation", "target": queue,
                      "pack": pack})
        return task

    def open(self, case: str | None = None, kind: str | None = None, target: str | None = None) -> list[Task]:
        return [t for t in self.tasks.values() if t.status == "open" and (case is None or t.case == case)
                and (kind is None or t.kind == kind) and (target is None or t.target == target)]

    def previous_pack(self, case: str, role: str) -> dict | None:
        packs = [t.pack for t in self.tasks.values() if t.case == case and t.kind == "approval" and t.target == role]
        return packs[-1] if packs else None

    # ------------------------------------------------------------------ a person's actions
    def view(self, task: str, person: str) -> dict:
        t = self._task(task)
        self._eligible(t, person)
        self._append({"kind": "viewed", "task": task, "person": person})
        return {k: v for k, v in t.pack.items()}

    def minimum_dwell(self, t: Task) -> int:
        return self.rules["dwell"]["baseSeconds"] + self.rules["dwell"]["perActionSeconds"] * len(t.pack["actions"])

    def approve(self, task: str, person: str, answers: dict[str, int]) -> dict:
        """Approve, if the person read the pack long enough and answered every question. Returns the signed approvals."""
        t = self._task(task)
        self._eligible(t, person)
        if t.status != "open":
            raise TaskError("closed", f"{task} is {t.status}")
        for other in self.tasks.values():
            if other.case == t.case and other.id != t.id and other.status == "approved" and other.decided_by == person \
                    and {p["preparation"] for p in other.preparations} == {p["preparation"] for p in t.preparations}:
                return self._refuse(t, person, "twice", f"{person} already approved this decision as {other.target}")
        opened = t.viewed.get(person)
        if opened is None:
            return self._refuse(t, person, "not-viewed", f"{person} has not opened the evidence for {task}")
        dwell = (self.now() - datetime.fromisoformat(opened)).total_seconds()
        if dwell < self.minimum_dwell(t):
            return self._refuse(t, person, "too-fast",
                                f"approved {dwell:.0f} seconds after opening; this evidence needs at least "
                                f"{self.minimum_dwell(t)} seconds")
        wrong = [q["id"] for q, right in zip(t.pack["questions"], t.key) if answers.get(q["id"]) != right]
        if wrong:
            return self._refuse(t, person, "attestation", f"{', '.join(wrong)} answered wrongly: "
                                                          "read what the actions do and answer again")
        self._append({"kind": "approved", "task": task, "person": person, "dwellSeconds": round(dwell)})
        tokens = {p["preparation"]: self.sign(t, p, person) for p in t.preparations}
        payload = {"role": t.target, "by": person, "tokens": tokens}
        self.notify(t.case, payload)
        return {"ok": True, "tokens": tokens}

    def sign(self, t: Task, prep: dict, person: str) -> str:
        """The signed approval the gateway checks: person, role, case, preparation, parameters and evidence."""
        return approval_token(person, t.target, t.case, prep["capability"], prep["preparation"], prep["paramsHash"],
                              self.now(), self.keys, evidence=t.pack["hash"])

    def reject(self, task: str, person: str, reason: str) -> dict:
        t = self._task(task)
        self._eligible(t, person)
        if t.status != "open":
            raise TaskError("closed", f"{task} is {t.status}")
        if len(reason.strip()) < 10:
            raise TaskError("reason-required", "a rejection needs a reason the agent's owners can act on")
        self._append({"kind": "rejected", "task": task, "person": person, "reason": reason})
        self.notify(t.case, {"role": t.target, "by": person, "rejected": reason})
        return {"ok": True}

    def claim(self, task: str, person: str) -> None:
        t = self._task(task)
        if t.kind != "escalation" or person not in self.queues[t.target]["members"]:
            raise TaskError("not-a-member", f"{person} does not work the {t.target} queue")
        self._append({"kind": "claimed", "task": task, "person": person})

    def resolve(self, task: str, person: str, reason: str) -> None:
        t = self._task(task)
        if t.claimed_by != person:
            raise TaskError("not-claimed", f"{task} must be claimed by {person} first")
        self._append({"kind": "resolved", "task": task, "person": person, "reason": reason})

    def set_away(self, person: str, until: datetime, delegate: str) -> None:
        self._append({"kind": "away", "person": person, "until": until.isoformat(), "delegate": delegate})

    def _task(self, task: str) -> Task:
        if task not in self.tasks:
            raise TaskError("not-found", f"no task {task}")
        return self.tasks[task]

    def _eligible(self, t: Task, person: str) -> None:
        if t.kind == "approval" and t.target not in self.people.get(person, []):
            raise TaskError("not-eligible", f"{person} does not hold the role {t.target}")
        if t.kind == "escalation" and person not in self.queues[t.target]["members"]:
            raise TaskError("not-eligible", f"{person} does not work the {t.target} queue")

    def _refuse(self, t: Task, person: str, code: str, message: str) -> dict:
        self._append({"kind": "refused", "task": t.id, "person": person, "code": code, "message": message})
        return {"ok": False, "code": code, "message": message}

    # ------------------------------------------------------------------ time passing
    def recipients(self, t: Task) -> list[str]:
        holders = ([p for p, roles in self.people.items() if t.target in roles] if t.kind == "approval"
                   else self.queues[t.target]["members"])
        out = []
        for p in holders:
            away = self.away_list.get(p)
            if away and self.now() < datetime.fromisoformat(away["until"]):
                delegate = away["delegate"]
                if delegate in holders and delegate not in out:
                    out.append(delegate)
            elif p not in out:
                out.append(p)
        return out

    def tick(self) -> list[dict]:
        """Reminders before approval deadlines; a page to the lead when an escalation sits unclaimed."""
        sent = []
        now = self.now()
        for t in self.open():
            if t.kind == "approval" and t.deadline:
                start, end = datetime.fromisoformat(t.created), datetime.fromisoformat(t.deadline)
                elapsed = (now - start) / (end - start)
                for fraction in self.rules["reminders"]:
                    if elapsed >= fraction and fraction not in t.reminders:
                        sent.append(self._append({"kind": "reminded", "task": t.id, "fraction": fraction,
                                                  "to": self.recipients(t)}))
            if t.kind == "escalation" and not t.paged and t.claimed_by is None:
                if (now - datetime.fromisoformat(t.created)).total_seconds() >= self.rules["claimEscalationWithinSeconds"]:
                    sent.append(self._append({"kind": "paged", "task": t.id, "to": self.queues[t.target]["lead"]}))
        return sent


# ====================================================================== the rubber-stamp report
def report(records: list[dict], rules: dict) -> list[dict]:
    """Per approver: decisions, approval rate, median dwell, failed attestations and too-fast attempts, with flags."""
    tasks, _ = replay(records)
    people: dict[str, dict] = {}
    for r in records:
        if r["kind"] in ("approved", "rejected", "refused"):
            p = people.setdefault(r["person"], {"approved": 0, "rejected": 0, "dwell": [], "attestation": 0, "tooFast": 0})
            if r["kind"] == "approved":
                p["approved"] += 1
                p["dwell"].append(r["dwellSeconds"])
            elif r["kind"] == "rejected":
                p["rejected"] += 1
            elif r["code"] == "attestation":
                p["attestation"] += 1
            elif r["code"] == "too-fast":
                p["tooFast"] += 1
    f = rules["flags"]
    out = []
    for person, p in sorted(people.items()):
        decisions = p["approved"] + p["rejected"]
        rate = p["approved"] / decisions if decisions else 0.0
        median = statistics.median(p["dwell"]) if p["dwell"] else None
        flags = []
        if decisions >= f["minimumDecisions"] and rate > f["approvalRateAbove"] and median is not None \
                and median < f["medianDwellBelowSeconds"]:
            flags.append(f"approves {rate:.0%} of {decisions} decisions in a median {median:.0f} seconds")
        if p["attestation"] >= f["attestationFailuresAtLeast"]:
            flags.append(f"answered {p['attestation']} evidence questions wrongly")
        out.append({"person": person, "decisions": decisions, "approvalRate": round(rate, 3),
                    "medianDwellSeconds": median, "attestationFailures": p["attestation"],
                    "tooFastAttempts": p["tooFast"], "flags": flags})
    return out


def roster(root: Path = ROOT) -> dict:
    """What the Go service reads: people and their roles (from the gateway's list) and the queues."""
    return {"people": yaml.safe_load((root / "platform/gateway/people.yaml").read_text())["people"],
            "queues": yaml.safe_load((root / "platform/tasks/queues.yaml").read_text())["queues"]}


def render_roster(root: Path = ROOT) -> str:
    """roster.json is generated (JSON has no comments): `make tasks` writes it, `make tasks-check` compares."""
    return json.dumps(roster(root), indent=2, sort_keys=True) + "\n"


def check(root: Path = ROOT) -> list[str]:
    errors = []
    path = root / "platform/tasks/roster.json"
    if not path.exists() or path.read_text() != render_roster(root):
        errors.append("platform/tasks/roster.json is out of date: run `make tasks`")
    queues = yaml.safe_load((root / "platform/tasks/queues.yaml").read_text())["queues"]
    people = yaml.safe_load((root / "platform/gateway/people.yaml").read_text())["people"]
    for cid, contract in load_contracts(root).items():
        q = contract["spec"]["escalation"]["queue"]
        if q not in queues:
            errors.append(f"{cid}: escalation queue {q} has no members in platform/tasks/queues.yaml")
    for name, q in queues.items():
        for m in q["members"] + [q["lead"]]:
            if m not in people:
                errors.append(f"queue {name}: {m} is not a known person")
        if q["lead"] not in q["members"]:
            errors.append(f"queue {name}: its lead {q['lead']} must also work it")
    if "platform-oncall" not in queues:
        errors.append("there is no platform-oncall queue for failed compensations")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.tasks")
    parser.add_argument("command", choices=["check", "roster", "show", "report"])
    parser.add_argument("journal", type=Path, nargs="?")
    args = parser.parse_args(argv)
    if args.command == "check":
        errors = check()
        for e in errors:
            print(f"FAIL  {e}")
        if not errors:
            q = yaml.safe_load(QUEUES.read_text())["queues"]
            print(f"ok    {len(q)} escalation queues; every contract's queue has members and a lead")
        return 1 if errors else 0
    if args.command == "roster":
        (ROOT / "platform/tasks/roster.json").write_text(render_roster())
        print("wrote platform/tasks/roster.json")
        return 0
    records = [json.loads(l) for l in args.journal.read_text().splitlines() if l.strip()]
    if args.command == "report":
        for r in report(records, json.loads(RULES.read_text())):
            median = f"{r['medianDwellSeconds']:.0f}s" if r["medianDwellSeconds"] is not None else "-"
            print(f"{r['person']:<12} decisions {r['decisions']:>3}  approved {r['approvalRate']:.0%}  "
                  f"median dwell {median:>5}  wrong answers {r['attestationFailures']}  too fast {r['tooFastAttempts']}")
            for flag in r["flags"]:
                print(f"    FLAG  {flag}")
        return 0
    for r in records:
        if r["kind"] == "created":
            print(f"{r['at'][11:19]}  {r['task']}  {r['taskKind']:<10} {r['target']:<24} {r['case']}")
        elif r["kind"] in ("viewed", "approved", "rejected", "refused", "claimed", "resolved", "cancelled"):
            detail = r.get("message") or r.get("reason") or (f"after {r['dwellSeconds']}s" if "dwellSeconds" in r else "")
            print(f"{r['at'][11:19]}  {r['task']}  {r['kind']:<10} {r.get('person', ''):<24} {detail}")
        elif r["kind"] in ("reminded", "paged"):
            to = r["to"] if isinstance(r["to"], str) else ", ".join(r["to"])
            print(f"{r['at'][11:19]}  {r['task']}  {r['kind']:<10} {to}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
