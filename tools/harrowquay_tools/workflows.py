"""The decision workflow's activities, the case starter, and Monday on the platform. Chapter 13.

    python -m harrowquay_tools.workflows monday     # Monday, 8:00 to the next morning, on the platform

The workflow itself is in decision_workflow.py. Every step it takes that touches the world is an
activity defined here: the case service, the context service, the agent, the human task service
and the capability gateway.

The lab wires the activities to the lab's own services. The agent is the Chapter 16 agent graph
(agent_runtime.py), calling the planner alias through the Chapter 17 model gateway
(model_gateway.py), whose lab deployments answer as LabModel. The human task service is the real one from Chapter 15 (tasks.py), worked by scripted people who open the
evidence, read it for a while and answer its questions.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from .capabilities import CapabilityLayer
from .cases import CaseService
from .context import ContextService, largest_change
from .decision_workflow import decision_workflow
from .durable import NonRetryable, Runtime
from .cases import CaseError
from .gateway import ROOT, Gateway, action, caller_token, load_contracts
from .tasks import TaskService, build_pack
from .inventory import InventoryState
from .ledger import Ledger
from .toolserver import ToolServer
from .agent_runtime import AgentRuntime, workflow_intent
from .model_gateway import ModelGateway
from .a2a import A2AHub
from .guardrails import Guard

SA = "spiffe://harrowquay.platform/ns/{ns}/sa/{name}"
AGENTS = {"DC-PROMO-REBAL": "promo-rebalance", "DC-REPLEN-RELEASE": "replenishment", "DC-PROMISE-TRUTH": "promise-truth"}
UNDECIDED = {"opened", "gathering-context", "deciding", "awaiting-approval"}     # before anything is committed


# ====================================================================== the platform the lab runs
class Platform:
    def __init__(self, estate, directory: str | Path, root: Path = ROOT):
        self.estate = estate
        self.dir = Path(directory)
        self.dir.mkdir(parents=True, exist_ok=True)
        self.root = root
        self.contracts = load_contracts(root)
        self.requirements = {yaml.safe_load(p.read_text())["metadata"]["id"]: yaml.safe_load(p.read_text())
                             for p in (root / "decisions").glob("*/requirement.yaml")}
        self.triggers = yaml.safe_load((root / "platform/cases/triggers.yaml").read_text())
        self.cases = CaseService(self.dir / "cases.jsonl", estate.clock)
        self.context_service = ContextService(estate)
        self.packages: dict = {}
        self.layer = CapabilityLayer(estate)
        self.ledger = Ledger(self.dir / "ledger.jsonl")
        self.gateway = Gateway(self.layer, self.ledger, self._policy_context)
        self.tools = ToolServer(self.gateway)
        self.guard = Guard(estate.clock, self.dir / "guardrails", root)
        self.gateway.guard = self.guard
        self.models = ModelGateway(estate.clock, self.dir / "models/usage.jsonl", root, guard=self.guard)
        self.hub = A2AHub(estate.clock, self.dir / "a2a/delegations.jsonl", root)
        self.agents = AgentRuntime(self.tools, estate.clock, self.dir / "agents/checkpoints.jsonl",
                                   models={"planner": self.models}, contracts=self.contracts, hub=self.hub,
                                   guard=self.guard)
        self.hub.runtime = self.agents
        self.subjects: dict[str, dict] = {}                # case -> its subject, as the case starter opened it
        self.intents: dict[str, dict] = {}                 # "<case>/run-<n>" -> the StructuredIntent
        self.runtime = Runtime(self.dir / "workflows", {"decision": decision_workflow}, self.activities(), estate.clock)
        self.tasks = TaskService(self.dir / "tasks.jsonl", estate.clock,
                                 notify=lambda case, payload: self.runtime.signal(case, "approval", payload))

    def now(self) -> datetime:
        return self.estate.clock.now()

    def _policy_context(self, case_id: str, at: datetime) -> dict:
        """What the gateway asks at commit: the case's context, revalidated now (Chapter 9)."""
        package = self.packages.get(case_id)
        if package is None:
            return {}
        package, _ = self.context_service.revalidate(package)
        self.packages[case_id] = package
        return package.policy_context(at)

    def workflow_input(self, case_id: str, decision: str, subject: dict) -> dict:
        c = self.contracts[decision]["spec"]
        verification = dict(self.triggers["verifications"][c["verification"]["event"]],
                            within=c["verification"]["within"])
        irreversible = sorted(n for n, cap in self.layer.caps.items()
                              if cap["spec"]["classes"].get("commit", {}).get("irreversible"))
        return {"case": case_id, "decision": decision, "subject": subject, "irreversible": irreversible,
                "autonomyLevel": c["authority"]["autonomyLevel"], "approvers": c["authority"]["approvers"],
                "approvalWithin": c["escalation"]["respondWithin"], "queue": c["escalation"]["queue"],
                "verification": {"correlate": verification["correlate"], "within": verification["within"]}}

    # ------------------------------------------------------------------ activities
    def activities(self) -> dict:
        return {
            "case.transition": self.a_transition,
            "context.assemble": self.a_context,
            "agent.run": self.a_agent,
            "tasks.request_approval": self.a_request_approval,
            "tasks.escalate": self.a_escalate,
            "gateway.commit": self.a_commit,
            "decision.recheck": self.a_recheck,
            "gateway.abandon": self.a_abandon,
            "gateway.compensate": self.a_compensate,
        }

    def a_transition(self, case, to, outcome=None, reason=None):
        try:
            return self.cases.transition(case, to, outcome, reason).state
        except CaseError as e:                      # a move the lifecycle forbids will never succeed
            raise NonRetryable(str(e)) from e

    def a_context(self, case, decision, subject):
        contract = self.contracts[decision]
        requirement = self.requirements[contract["metadata"]["requirement"]]
        package = self.context_service.assemble(case, contract, requirement, {"sku": subject["sku"]})
        self.packages[case] = package
        problems = list(package.gaps) + [f"{m['name']} {m['actual']} below {m['required']}"
                                         for m in package.minimums() if not m["met"]]
        return {"complete": not problems, "problems": problems, "policyContext": package.policy_context()}

    def a_agent(self, case, decision, subject, run):
        """Run the decision's agent graph (Chapter 16); a retried activity resumes the same run."""
        state = self.agents.run(f"{AGENTS[decision]}-agent", case, run, subject, self.packages.get(case))
        doc = state["intent"]
        self.intents[f"{case}/run-{run}"] = doc
        out = self.dir / "agents/intents" / f"{case}-run-{run}.json"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(doc, indent=2, default=str) + "\n")
        return workflow_intent(doc, run)

    def _fact(self, case, name):
        package = self.packages.get(case)
        return next((f.value for f in package.facts if f.fact == name), []) if package else []

    def a_recheck(self, case, intent):
        """Before committing: has any premise of the intent changed, or is a preparation about to lapse?"""
        reasons = []
        for premise in intent.get("premises", []):
            spec = self.context_service.catalog[premise["fact"]]
            now = self.context_service.read(premise["fact"], premise["subject"]).value
            delta = largest_change(premise["value"], now, spec.get("compareOn"))
            if spec.get("changeTolerance") is not None and delta > spec["changeTolerance"]:
                reasons.append(f"{premise['fact']} changed: {_summary(premise['value'])} is now {_summary(now)}")
        soon = (self.now() + timedelta(minutes=5)).isoformat()
        for prep in intent["preparations"]:
            if prep["expiresAt"] <= soon:
                reasons.append(f"{prep['preparation']} expires at {prep['expiresAt'][11:16]}")
        return {"ok": not reasons, "reasons": reasons}

    def _workflow_call(self, case, decision, capability, cls, params, key, **spec):
        workflow = SA.format(ns="hq-execution", name=f"{AGENTS[decision]}-workflow")
        request = action(case, self.contracts[decision], workflow, capability, cls, params, key,
                         spec.pop("preparation", None), spec.pop("intent", None), spec.pop("approvals", None))
        request["spec"].update(spec)
        return self.gateway.handle(caller_token(workflow, self.now()), request)

    def a_abandon(self, case, decision, preparations, reason):
        out = []
        for prep in preparations:
            a = self._workflow_call(case, decision, prep["capability"], "abandon", {"reason": reason},
                                    f"{case}/abandon/{prep['preparation']}", preparation=prep["preparation"])
            out.append(a.outcome)
        return out

    def a_compensate(self, case, decision, earlier, key):
        """Undo a committed change: prepare and commit its declared compensation, citing the original commit."""
        restore = self.layer.caps[earlier["capability"]]["spec"]["classes"]["commit"].get("compensation", {}).get("restore")
        if not restore:
            return {"outcome": "refused", "reasons": [f"{earlier['capability']} declares no compensation"]}
        params = dict(earlier["commitParameters"], **{p: earlier["result"][f] for p, f in restore.items()})
        prepared = self._workflow_call(case, decision, earlier["capability"], "prepare", params, key + "/prepare",
                                       compensates=earlier["ledger"])
        if not prepared.allowed:
            return {"outcome": prepared.outcome, "reasons": prepared.reasons}
        committed = self._workflow_call(case, decision, earlier["capability"], "commit",
                                        prepared.result["commitParameters"], key,
                                        preparation=prepared.result["preparation"], intent=f"{case}/compensation",
                                        compensates=earlier["ledger"])
        return {"outcome": committed.outcome, "reasons": committed.reasons, "ledger": committed.ledger}

    def a_request_approval(self, case, decision, roles, intent, deadline, changed):
        """One task per approver role, each with its evidence pack."""
        contract = self.contracts[decision]
        package = self.packages.get(case)
        evidence = [{"fact": f.fact, "value": _readable(f.value), "source": f.source, "asOf": f.asOf.isoformat(),
                     "confidence": round(f.confidence, 3)} for f in package.facts] if package else []
        out = []
        for role in roles:
            pack, key = build_pack(case, contract, self.layer.caps, intent, role, deadline, evidence, changed,
                                   self.tasks.previous_pack(case, role))
            out.append(self.tasks.request_approval(case, role, pack, key, deadline, intent["preparations"]))
        return out

    def a_escalate(self, case, queue, reason):
        c = self.cases.get(case)
        pack = {"case": case, "decision": c.decision, "queue": queue,
                "history": [f"{h['at'][11:16]} {h['to']}" + (f": {h['reason']}" if h.get("reason") else "")
                            for h in c.history]}
        return self.tasks.escalate(case, queue, reason, pack)

    def a_commit(self, case, decision, prep, approvals, intent, key):
        answer = self._workflow_call(case, decision, prep["capability"], "commit", prep["commitParameters"], key,
                                     preparation=prep["preparation"], intent=intent, approvals=approvals)
        return {"outcome": answer.outcome, "reasons": answer.reasons, "result": answer.result, "ledger": answer.ledger}


# ====================================================================== events in: the case starter
class CaseStarter:
    """Reads the event stream; opens cases and starts workflows; routes verification events."""

    def __init__(self, platform: Platform):
        self.p = platform
        self.state = InventoryState()
        self.offsets: dict[str, int] = {}
        self.verify_types = {t: (name, v["correlate"]) for name, v in platform.triggers["verifications"].items()
                             for t in v["types"]}

    def consume(self, log) -> list[str]:
        """Read every topic from where it left off. Returns the cases it opened."""
        opened = []
        for topic in ("retail.oms", "retail.wms", "retail.procurement", "retail.tms"):
            records = log.read(topic)
            for record in records[self.offsets.get(topic, 0):]:
                opened += self.on_event(record["value"])
            self.offsets[topic] = len(records)
        return opened

    def on_event(self, event: dict) -> list[str]:
        self.state.apply(event)
        opened = []
        for trigger in self.p.triggers["triggers"]:
            if event["type"] in trigger["events"] and self._when(trigger, event):
                opened += self._open(trigger, event)
        if event["type"] in self.verify_types:
            self._verify(event)
        return opened

    def _when(self, trigger, event) -> bool:
        when, data = trigger.get("when", {}), event["data"]
        if "availableBelow" in when:
            if self.state.at(data["sku"], data["location"]).available >= when["availableBelow"]:
                return False
        if when.get("inScope"):
            # Master data, not a transaction: the product's category, checked against the contract's scope.
            row = self.p.estate.conn.execute("SELECT category FROM products WHERE sku = ?", (data["sku"],)).fetchone()
            scope = self.p.contracts[trigger["decision"]]["spec"].get("scope", {}).get("categories", [])
            if row is None or row["category"] not in scope:
                return False
        if "unlessDeciding" in when:
            # Chapter 23: a case of that decision for the same SKU that has not committed yet will see
            # the change itself, at its recheck; only after its commit does this trigger take over.
            for c in self.p.cases.cases.values():
                if c.decision == when["unlessDeciding"] and c.state in UNDECIDED \
                        and self.p.subjects.get(c.id, {}).get("sku") == data["sku"]:
                    return False
        return True

    def _open(self, trigger, event) -> list[str]:
        data = event["data"]
        case_id = trigger["caseId"].format(date=event["time"][:10].replace("-", ""), sku=data["sku"])
        contract = self.p.contracts[trigger["decision"]]
        case, opened = self.p.cases.open(case_id, trigger["decision"], contract["metadata"]["requirement"], event)
        if not opened:
            return []
        location = data.get("location") or data.get("destination")
        if location is None and "po" in data:              # a purchase-order event: the PO's destination
            row = self.p.estate.conn.execute("SELECT destination FROM purchase_orders WHERE id = ?",
                                             (data["po"],)).fetchone()
            location = row["destination"] if row else None
        subject = {"sku": data["sku"], "location": location}
        self.p.subjects[case_id] = subject
        self.p.runtime.start("decision", case_id, self.p.workflow_input(case_id, trigger["decision"], subject))
        return [case_id]

    def _verify(self, event) -> None:
        _, correlate = self.verify_types[event["type"]]
        key = event["data"].get(correlate)
        for e in self.p.ledger.entries():
            if e.get("outcome") == "committed" and (e.get("result") or {}).get(correlate) == key:
                if self.p.runtime.status(e["caseId"]) == "running":
                    self.p.runtime.signal(e["caseId"], "verification", {"key": key, "event": event["id"]})


# ====================================================================== scripted people and places
@dataclass
class Approver:
    """A scripted person working their approval tasks in the task service.

    They open each new task for their role `reads` seconds before `at`, and approve at `at`,
    answering the evidence questions the way a reader does: by picking the sentence that matches
    what the pack says will happen. A `hurried` person first tries to approve three seconds after
    opening, picking the first sentence, the way one taps Yes on a chat message."""
    person: str
    role: str
    at: datetime
    reads: int = 120
    hurried: bool = False
    done: bool = False

    def steps(self, p: Platform) -> list[tuple[datetime, str]]:
        if self.done:
            return []
        opens = self.at - timedelta(seconds=self.reads)
        out = [(opens, "open")]
        if self.hurried:
            out.append((opens + timedelta(seconds=3), "tap"))
        return out + [(self.at, "approve")]

    def act(self, p: Platform, until: datetime | None = None) -> None:
        """Do every step due before `until` (default: now), setting the clock to each step's moment."""
        until = until or p.now() + timedelta(microseconds=1)
        for when, step in self.steps(p):
            if when >= until or (step, when) in getattr(self, "_did", set()):
                continue
            tasks = p.tasks.open(kind="approval", target=self.role)
            if not tasks:
                continue
            if when > p.now():
                p.estate.clock.set(when)
            self.__dict__.setdefault("_did", set()).add((step, when))
            for task in tasks:
                if step == "open":
                    p.tasks.view(task.id, self.person)
                elif step == "tap":
                    p.tasks.approve(task.id, self.person, {q["id"]: 0 for q in task.pack["questions"]})
                else:
                    if self.person not in task.viewed:
                        p.tasks.view(task.id, self.person)
                    if p.tasks.approve(task.id, self.person, read_answers(task.pack))["ok"]:
                        self.done = True


def read_answers(pack: dict) -> dict:
    """What a person who read the pack answers: the option that says what the action says."""
    says = {a["preparation"]: a["says"] for a in pack["actions"]}
    return {q["id"]: q["options"].index(says[q["preparation"]]) for q in pack["questions"]}


def _readable(value) -> str:
    """A fact's value as a line a person reads in an evidence pack."""
    if isinstance(value, dict) and value and all(isinstance(v, dict) and "available" in v for v in value.values()):
        return "; ".join(f"{k} available {v['available']} (on hand {v['onHand']}, reserved {v['reserved']})"
                         for k, v in value.items())
    if isinstance(value, dict):
        return ", ".join(f"{k} {v}" for k, v in value.items())
    return _summary(value) if value != [] else "none"


def _summary(value) -> str:
    if isinstance(value, list) and value and isinstance(value[0], dict) and "po" in value[0]:
        return ", ".join(f"{v['po']} {v['status']} {v['confirmed'] if v['confirmed'] is not None else '-'}/{v['ordered']}"
                         for v in value)
    return str(value)


def receive_due_transfers(estate) -> list[str]:
    """The receiving dock: transfers whose freight has arrived are received."""
    rows = estate.conn.execute("SELECT t.id FROM transfers t JOIN bookings b ON b.id = t.booking "
                               "WHERE t.status = 'in-transit' AND b.eta <= ?", (estate.clock.now().isoformat(),)).fetchall()
    return [estate.receive_transfer(r["id"])["transfer"] for r in rows]


BEFORE_CHAPTER_23 = ("DC-PROMO-REBAL", "DC-REPLEN-RELEASE")   # the decisions live before the promise decision


def monday(directory: Path, approvers: list[tuple[str, str, int, int]] | None = None,
           setup=None, decisions=None) -> Platform:
    """Monday 1 June on the platform, minute by minute, then the next morning's receiving.
    `decisions` limits which decisions' triggers are live, to replay the platform as an earlier chapter left it."""
    from harrowquay_estate.capture import EventLog, Relay
    from harrowquay_estate.db import connect
    from harrowquay_estate.scenario import MONDAY, MondayReplay
    from harrowquay_estate.seed import seed

    conn = connect(":memory:")
    seed(conn)
    from harrowquay_estate.domain import Estate
    estate = Estate(conn)
    p = Platform(estate, directory)
    if decisions is not None:
        p.triggers["triggers"] = [t for t in p.triggers["triggers"] if t["decision"] in decisions]
    if setup:
        setup(p)
    log = EventLog(p.dir / "topics")
    relay = Relay(conn, log, p.dir / "relay.json")
    estate.clock.set(MONDAY.replace(hour=8))
    relay.snapshot(estate.clock.now())
    starter = CaseStarter(p)
    people = [Approver(who, role, MONDAY.replace(hour=h, minute=m), **(extra[0] if extra else {}))
              for who, role, h, m, *extra in (approvers or [("tom.becker", "transportation-approver", 8, 58),
                                                    ("elena.ruiz", "merchandising-approver", 9, 3)])]
    replay = MondayReplay(estate)
    for minute in range(8 * 60, 12 * 60 + 1):
        replay.at(minute // 60, minute % 60)
        relay.poll()
        starter.consume(log)
        end = p.now() + timedelta(minutes=1)
        for person in people:                                   # people act within the minute, to the second
            person.act(p, end)
        p.tasks.tick()
        p.runtime.tick()
    for minute in range(12 * 60 + 1, (24 + 9) * 60, 5):          # the afternoon, the night, the next morning
        estate.clock.set(MONDAY + timedelta(minutes=minute))
        receive_due_transfers(estate)
        relay.poll()
        starter.consume(log)
        p.tasks.tick()
        p.runtime.tick()
    return p


RECOVERY_APPROVERS = [("tom.becker", "transportation-approver", 9, 38), ("elena.ruiz", "merchandising-approver", 9, 44),
                      ("tom.becker", "transportation-approver", 9, 52), ("elena.ruiz", "merchandising-approver", 9, 55)]


def recovery(directory: Path, setup=None, approvers=None, decisions=None) -> Platform:
    """Chapter 14: Monday with the planners' threshold at one day's cover (110 units), so the case
    opens later and PO-07781's short confirmation at 9:40 lands while approvals are pending."""
    def lower_threshold(p):
        p.triggers["triggers"][0]["when"]["availableBelow"] = 110
        if setup:
            setup(p)
    return monday(directory, approvers=approvers or RECOVERY_APPROVERS, setup=lower_threshold, decisions=decisions)


HUMANS_APPROVERS = RECOVERY_APPROVERS[:2] + [("tom.becker", "transportation-approver", 9, 52, {"hurried": True}),
                                            RECOVERY_APPROVERS[3]]


def humans(directory: Path) -> Platform:
    """Chapter 15: the recovery morning, with Tom answering the second request the way he answered chat messages."""
    return recovery(directory, approvers=HUMANS_APPROVERS)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.workflows")
    parser.add_argument("command", choices=["monday", "recovery", "humans"])
    parser.add_argument("--dir", type=Path, default=ROOT / "build/orchestration")
    parser.add_argument("--decisions", help="comma-separated decisions whose triggers are live (default: all)")
    args = parser.parse_args(argv)
    import shutil
    shutil.rmtree(args.dir, ignore_errors=True)
    only = args.decisions.split(",") if args.decisions else None
    p = (monday(args.dir, decisions=only) if args.command == "monday" else
         recovery(args.dir, decisions=only) if args.command == "recovery" else humans(args.dir))
    for c in p.cases.cases.values():
        print(f"case {c.id}  {c.decision}  opened by {c.trigger['type']} {c.trigger['id']} at {c.trigger['time'][11:16]}")
        for h in c.history:
            print(f"  {h['at'][5:16].replace('T', ' ')}  {h['to']}" + (f" ({h['outcome']})" if h.get("outcome") else ""))
            if h.get("reason") and h["to"] == "deciding":
                print(f"      {h['reason']}")
        if c.reason:
            print(f"  reason: {c.reason}")
        print(f"  events attached: {len(c.events)}")
    for t in p.tasks.tasks.values():
        print(f"task {t.id}  {t.kind:<10} {t.target:<24} {t.status}" + (f" by {t.decided_by}" if t.decided_by else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
