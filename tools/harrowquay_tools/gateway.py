"""The capability gateway: the one door between callers and business capabilities.

    python -m harrowquay_tools.gateway check            # callers, people and contracts agree
    python -m harrowquay_tools.gateway render           # Envoy Gateway manifests and the OPA bundle
    python -m harrowquay_tools.gateway demo --ledger build/ledger.jsonl

Every call passes the same checks, in this order, and the first failure refuses it:

    1  request    the ActionRequest matches its schema
    2  identity   the caller's token is valid, for this gateway, and names the caller in requestedBy
    3  standing   the caller is registered for the decision the request names, for this class of call
    4  switch     the decision is not suspended (reads still pass)
    5  capability the capability is active and the parameters match its schema
    6  approvals  each approval is signed, bound to this preparation and these parameters,
                  given by a person who holds the role, and no person approves twice
    7  policy     the decision contract allows it, with the context and case totals the gateway
                  looked up itself, never ones the caller supplied

Prepare is checked twice: on what the request states before anything is held, and on what the
capability prepared before the preparation is handed back. A preparation that fails the second
check is abandoned. Every prepare, every commit and every refusal is written to the decision
ledger before the caller gets an answer, and a commit's authorization is written before the
capability is called, so that nothing is committed that the ledger does not hold.

This module is the reference implementation that the lab and the tests run. In production the
same pipeline runs as the capability gate service behind Envoy Gateway, which verifies the
caller's JWT-SVID first, and the policy step is a query to Open Policy Agent running
platform/policy/harrowquay/capability.rego; the tests hold both to the same conformance cases.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

import yaml
from jsonschema import Draft202012Validator

from . import capabilities as capmod
from .capabilities import CapabilityError, CapabilityLayer
from .contract import conformance_cases, policy_data
from .ledger import Ledger
from .policy import decide
from .tokens import TokenError, sign, verify

ROOT = Path(__file__).resolve().parents[2]
AUDIENCE = "capability-gateway"
REQUEST_SCHEMA = ROOT / "schemas/action-request.schema.json"


def load_yaml(path: Path) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def load_contracts(root: Path = ROOT) -> dict[str, dict]:
    out = {}
    for path in sorted((root / "decisions").glob("*/contract.yaml")):
        contract = load_yaml(path)
        out[contract["metadata"]["id"]] = contract
    return out


def params_hash(params: dict) -> str:
    return hashlib.sha256(json.dumps(params, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


@dataclass
class Keys:
    """Verification keys. Production: the SPIRE trust bundle, the task service's public key
    and the human identity provider's keys. The lab uses shared secrets."""
    identity: bytes = b"lab-spire-key"
    tasks: bytes = b"lab-task-service-key"
    people: bytes = b"lab-keycloak-key"


@dataclass
class Answer:
    allowed: bool
    outcome: str                      # read, prepared, committed, replayed, refused, failed
    reasons: list[str] = field(default_factory=list)
    result: dict | None = None
    ledger: int | None = None         # the sequence number of the ledger record, if one was written


class Gateway:
    def __init__(self, layer: CapabilityLayer, ledger: Ledger,
                 context: Callable[[str, datetime], dict] | None = None,
                 keys: Keys | None = None, root: Path = ROOT):
        self.layer = layer
        self.ledger = ledger
        self.context = context or (lambda case_id, at: {})      # no context service: fail closed
        self.keys = keys or Keys()
        self.contracts = load_contracts(root)
        self.policy = {cid: policy_data(c) for cid, c in self.contracts.items()}
        by_requirement = {c["metadata"]["requirement"]: cid for cid, c in self.contracts.items()}
        self.by_requirement = by_requirement
        callers = load_yaml(root / "platform/gateway/callers.yaml")
        self.kinds = callers["kinds"]
        self.callers = {c["id"]: c for c in callers["callers"]}
        self.people = load_yaml(root / "platform/gateway/people.yaml")["people"]
        self.request_schema = Draft202012Validator(json.loads(REQUEST_SCHEMA.read_text(encoding="utf-8")))

    def now(self) -> datetime:
        return self.layer.now()

    # ------------------------------------------------------------------ the one entry point
    def handle(self, token: str, request: dict) -> Answer:
        now = self.now()
        trail = {"at": now.isoformat(), "kind": "call"}

        errors = sorted(e.message for e in self.request_schema.iter_errors(request))
        if errors:
            return self._refuse(trail, request, None, ["the request is malformed: " + errors[0]])
        meta, spec = request["metadata"], request["spec"]
        cls, name, params = spec["class"], spec["capability"], spec["parameters"]

        # 2 identity
        try:
            claims = verify(token, self.keys.identity, AUDIENCE, now)
        except TokenError as e:
            return self._refuse(trail, request, None, [f"the caller could not be identified: {e}"])
        caller = claims["sub"]
        if caller != meta["requestedBy"]:
            # A delegate (the tool server) may call for the kinds of caller it is registered to act for.
            delegate, acting = self.callers.get(caller), self.callers.get(meta["requestedBy"])
            if not (delegate and delegate["kind"] == "delegate" and acting
                    and acting["kind"] in delegate.get("actsFor", [])):
                return self._refuse(trail, request, caller,
                                    [f"requestedBy names {meta['requestedBy']}, the caller is {caller}"])
            trail["via"] = caller
            caller = meta["requestedBy"]

        # 3 standing
        decision = self.by_requirement.get(meta["requirement"])
        registered = self.callers.get(caller)
        if decision is None:
            return self._refuse(trail, request, caller, [f"no decision contract is in force for {meta['requirement']}"])
        trail["decision"] = decision
        if registered is None or decision not in registered.get("decisions", []):
            return self._refuse(trail, request, caller, [f"{caller} is not registered for {decision}"])
        if "capabilities" in registered and name not in registered["capabilities"]:
            return self._refuse(trail, request, caller, [f"{caller} may not call {name}"])
        via = next((t.get("via") for t in self.contracts[decision]["spec"]["tools"] if t["capability"] == name), None)
        if via and via != caller.rsplit("/", 1)[-1]:
            return self._refuse(trail, request, caller, [f"under {decision}, only {via} may call {name}"])
        if cls not in self.kinds[registered["kind"]]:
            return self._refuse(trail, request, caller, [f"{'an' if registered['kind'][0] in 'aeiou' else 'a'} {registered['kind']} may not {cls}"])

        cap = self.layer.caps.get(name)
        if cls == "abandon":
            return self._abandon(trail, request, caller)

        # A compensation undoes a commit already in the ledger (Chapter 14).
        original = None
        if spec.get("compensates") is not None:
            original, problem = self._compensation(meta, spec, cap)
            if problem:
                return self._refuse(trail, request, caller, [problem])
            trail["compensates"] = original["seq"]

        # 4 switch: a suspended decision may still undo what it did
        if cls != "read" and original is None and self.suspended(decision):
            return self._refuse(trail, request, caller, [f"{decision} is suspended: {self.suspended(decision)}"])

        # 5 capability
        if cap is None or cap["metadata"]["status"] != "active":
            return self._refuse(trail, request, caller, [f"{name} is not an active capability"])
        bad = sorted(e.message for e in Draft202012Validator(cap["spec"]["parameters"]).iter_errors(params))
        if bad:
            return self._refuse(trail, request, caller, ["invalid parameters: " + "; ".join(bad)])

        data = self.policy[decision]
        if cls == "read":
            verdict = decide(data, self._for_policy(request, []), {}, {})
            if not verdict.allow:
                return self._refuse(trail, request, caller, verdict.reasons)
            return self._forward_read(request)
        if cls == "prepare":
            return self._prepare(trail, request, caller, data)
        return self._commit(trail, request, caller, data, now, original)

    # ------------------------------------------------------------------ abandon and compensate (Chapter 14)
    def _abandon(self, trail, request, caller) -> Answer:
        """Release a preparation that will not be committed. Allowed while suspended: it only reduces exposure."""
        spec, meta = request["spec"], request["metadata"]
        row = self.layer.db.execute("SELECT * FROM preparations WHERE id = ?", (spec.get("preparation"),)).fetchone()
        if row is None or row["case_id"] != meta["caseId"] or row["capability"] != spec["capability"]:
            return self._refuse(trail, request, caller, [f"{spec.get('preparation')} is not a preparation of "
                                                         f"{spec['capability']} for this case"])
        if row["status"] != "prepared":
            return self._record(trail, request, caller, "abandoned", [f"already {row['status']}"], None,
                                preparation=row["id"])
        self.layer.abandon(row["id"], spec["parameters"].get("reason", "abandoned by the workflow"))
        return self._record(trail, request, caller, "abandoned", [], None, preparation=row["id"])

    def _compensation(self, meta: dict, spec: dict, cap: dict | None) -> tuple[dict | None, str | None]:
        """The committed entry this request undoes, or why it may not undo it."""
        entry = next((e for e in self.ledger.entries(meta["caseId"]) if e["seq"] == spec["compensates"]), None)
        if entry is None or entry.get("outcome") != "committed" or entry.get("capability") != spec["capability"]:
            return None, f"ledger record {spec['compensates']} is not a commit of {spec['capability']} in this case"
        restore = ((cap or {}).get("spec", {}).get("classes", {}).get("commit", {}).get("compensation") or {}).get("restore")
        if not restore:
            return None, f"{spec['capability']} declares no compensation"
        expected = dict(entry["parameters"], **{p: entry["result"][field] for p, field in restore.items()})
        if spec["parameters"] != expected:
            return None, f"a compensation of record {entry['seq']} must restore {expected}"
        return entry, None

    # ------------------------------------------------------------------ prepare: checked twice
    def _prepare(self, trail, request, caller, data) -> Answer:
        spec, meta = request["spec"], request["metadata"]
        cap_limits = data["capabilities"].get(spec["capability"], {}).get("limits", {})
        # First check: what the request states. Limits it does not state are the capability's to fill.
        stated = dict({p: 0 for p in cap_limits if p not in spec["parameters"]}, **spec["parameters"])
        first = decide(data, self._for_policy(request, [], stated), {}, {})
        if not first.allow:
            return self._refuse(trail, request, caller, first.reasons)
        try:
            prepared = self.layer.call(spec["capability"], "prepare", spec["parameters"], meta["caseId"])
        except CapabilityError as e:
            return self._record(trail, request, caller, "failed", [f"{e.code}: {e}"], None)
        # Second check: what the capability prepared, which is what a commit would carry.
        second = decide(data, self._for_policy(request, [], prepared["commitParameters"]), {}, {})
        if not second.allow:
            self.layer.abandon(prepared["preparation"], "refused by the gateway")
            return self._record(trail, request, caller, "refused", second.reasons, None,
                                parameters=prepared["commitParameters"], preparation=prepared["preparation"])
        return self._record(trail, request, caller, "prepared", [], prepared,
                            parameters=prepared["commitParameters"], preparation=prepared["preparation"])

    # ------------------------------------------------------------------ commit
    def _commit(self, trail, request, caller, data, now, original=None) -> Answer:
        spec, meta = request["spec"], request["metadata"]
        key, prep = meta["idempotencyKey"], spec.get("preparation")
        earlier = [e for e in self.ledger.entries(meta["caseId"])
                   if e.get("idempotencyKey") == key and e.get("outcome") == "committed"]
        if earlier:
            # Already authorized and done: the capability replays the result or refuses a different request.
            return self._call_layer(trail, request, caller, prep, key, [], {}, {}, replay=True)
        if original is not None:
            # Undoing a commit returns the world to a state its approvers already accepted, on the
            # evidence they accepted it on: the original approvals and context stand for it.
            approvals = [dict(a, at=original["at"]) for a in original["approvals"]]
            context = original["context"]
            totals = self.case_totals(meta["caseId"], data)
            verdict = decide(data, self._for_policy(request, approvals), context, totals)
            if not verdict.allow:
                return self._record(trail, request, caller, "refused", verdict.reasons, None,
                                    approvals=approvals, context=context, totals=totals)
            return self._call_layer(trail, request, caller, prep, key, approvals, context, totals)
        approvals, reasons = self._approvals(spec, meta, prep, now)
        if reasons:
            return self._refuse(trail, request, caller, reasons)
        context = self.context(meta["caseId"], now)
        totals = self.case_totals(meta["caseId"], data)
        verdict = decide(data, self._for_policy(request, approvals), context, totals)
        if not verdict.allow:
            return self._record(trail, request, caller, "refused", verdict.reasons, None,
                                approvals=approvals, context=context, totals=totals)
        return self._call_layer(trail, request, caller, prep, key, approvals, context, totals)

    def _call_layer(self, trail, request, caller, prep, key, approvals, context, totals, replay=False) -> Answer:
        spec, meta = request["spec"], request["metadata"]
        if not replay:
            # Write ahead: the authorization is in the ledger before the business changes.
            # If the ledger cannot be written, this raises and nothing is committed.
            self._record(trail, request, caller, "authorized", [], None,
                         approvals=approvals, context=context, totals=totals)
        try:
            result = self.layer.call(spec["capability"], "commit", spec["parameters"], meta["caseId"], prep, key)
        except CapabilityError as e:
            return self._record(trail, request, caller, "failed", [f"{e.code}: {e}"], None,
                                approvals=approvals, context=context, totals=totals)
        outcome = "replayed" if result.get("replayed") else "committed"
        return self._record(trail, request, caller, outcome, [], result,
                            approvals=approvals, context=context, totals=totals)

    def _approvals(self, spec, meta, prep, now) -> tuple[list[dict], list[str]]:
        approvals, reasons, people = [], [], set()
        for item in spec.get("approvals", []):
            try:
                claims = verify(item.get("token", ""), self.keys.tasks, AUDIENCE, now)
            except TokenError as e:
                reasons.append(f"an approval is not valid: {e}")
                continue
            who, role = claims["sub"], claims["role"]
            bound = (claims.get("case"), claims.get("capability"), claims.get("preparation"), claims.get("params"))
            if bound != (meta["caseId"], spec["capability"], prep, params_hash(spec["parameters"])):
                reasons.append(f"approval by {who} was given for a different case, preparation or parameters")
            elif role not in self.people.get(who, []):
                reasons.append(f"{who} does not hold the role {role}")
            elif who in people:
                reasons.append(f"{who} has already approved this commit in another role")
            else:
                people.add(who)
                approval = {"role": role, "by": who,
                            "at": datetime.fromtimestamp(claims["iat"], now.tzinfo).isoformat()}
                if claims.get("evidence"):                    # the evidence pack the person saw (Chapter 15)
                    approval["evidence"] = claims["evidence"]
                approvals.append(approval)
        return approvals, reasons

    def _forward_read(self, request) -> Answer:
        spec = request["spec"]
        try:
            result = self.layer.call(spec["capability"], "read", spec["parameters"], request["metadata"]["caseId"])
        except CapabilityError as e:
            return Answer(False, "failed", [f"{e.code}: {e}"])
        return Answer(True, "read", [], result)

    # ------------------------------------------------------------------ what the gateway looks up itself
    def case_totals(self, case_id: str, data: dict) -> dict:
        totals: dict[str, float] = {}
        for e in self.ledger.entries(case_id):
            if e.get("outcome") == "committed":
                for param in data["caseLimits"]:
                    if param in e.get("parameters", {}):
                        totals[param] = totals.get(param, 0) + e["parameters"][param]
        return totals

    def suspended(self, decision: str) -> str | None:
        """The reason the decision is suspended, from the latest switch record in the ledger, or None."""
        state = None
        for e in self.ledger.entries():
            if e.get("decision") == decision and e["kind"] in ("suspend", "resume"):
                state = e["reason"] if e["kind"] == "suspend" else None
        return state

    def switch(self, token: str, decision: str, suspend: bool, reason: str) -> Answer:
        """Suspend or resume a decision. Only a person holding suspend-decisions may do either."""
        now = self.now()
        try:
            claims = verify(token, self.keys.people, AUDIENCE, now)
        except TokenError as e:
            return Answer(False, "refused", [f"the person could not be identified: {e}"])
        who = claims["sub"]
        if "suspend-decisions" not in self.people.get(who, []):
            return Answer(False, "refused", [f"{who} does not hold the role suspend-decisions"])
        if decision not in self.contracts:
            return Answer(False, "refused", [f"{decision} is not a decision contract"])
        record = self.ledger.append({"at": now.isoformat(), "kind": "suspend" if suspend else "resume",
                                     "decision": decision, "by": who, "reason": reason})
        return Answer(True, "suspended" if suspend else "resumed", [], None, record["seq"])

    # ------------------------------------------------------------------ helpers
    @staticmethod
    def _for_policy(request: dict, approvals: list[dict], parameters: dict | None = None) -> dict:
        spec = dict(request["spec"], approvals=approvals)
        if parameters is not None:
            spec["parameters"] = parameters
        return {"metadata": request["metadata"], "spec": spec}

    def _refuse(self, trail, request, caller, reasons) -> Answer:
        return self._record(trail, request, caller, "refused", reasons, None)

    def _record(self, trail, request, caller, outcome, reasons, result, parameters=None, preparation=None,
                approvals=None, context=None, totals=None) -> Answer:
        meta = request.get("metadata", {}) if isinstance(request, dict) else {}
        spec = request.get("spec", {}) if isinstance(request, dict) else {}
        if spec.get("class") == "read" and outcome != "refused":
            return Answer(True, outcome, reasons, result)
        entry = dict(trail, **{
            "caseId": meta.get("caseId"), "contractVersion": meta.get("contractVersion"),
            "caller": caller or "unidentified", "requestedBy": meta.get("requestedBy"),
            "capability": spec.get("capability"), "class": spec.get("class"),
            "parameters": parameters if parameters is not None else spec.get("parameters"),
            "preparation": preparation or spec.get("preparation"),
            "idempotencyKey": meta.get("idempotencyKey"), "intentRef": spec.get("intentRef"),
            "approvals": [{k: a[k] for k in ("role", "by", "evidence") if k in a} for a in approvals or []],
            "context": context or {}, "caseTotals": totals or {},
            "outcome": outcome, "reasons": reasons, "result": result,
        })
        entry.setdefault("decision", None)
        guard = getattr(self, "guard", None)                  # ledger guardrail (Chapter 20)
        if guard and entry.get("result") is not None:
            entry["result"] = guard.screen_value(entry["result"], entry.get("caseId") or "", "ledger",
                                                 f"capability:{entry.get('capability')}")
        record = self.ledger.append(entry)
        allowed = outcome in ("prepared", "committed", "replayed", "abandoned")
        return Answer(allowed, outcome, reasons, result, record["seq"])


# ---------------------------------------------------------------------- tokens the lab issues
def caller_token(spiffe_id: str, now: datetime, keys: Keys | None = None, ttl: timedelta = timedelta(minutes=5),
                 audience: str = AUDIENCE) -> str:
    """What SPIRE issues to a workload: a short-lived JWT-SVID for one audience, the gateway by default."""
    keys = keys or Keys()
    return sign({"sub": spiffe_id, "aud": audience, "iat": int(now.timestamp()),
                 "exp": int((now + ttl).timestamp())}, keys.identity)


def approval_token(person: str, role: str, case_id: str, capability: str, preparation: str, params: dict | str,
                   now: datetime, keys: Keys | None = None, ttl: timedelta = timedelta(hours=1),
                   evidence: str | None = None) -> str:
    """What the human task service signs when a person approves a prepared commit.
    params is the commit parameters, or their hash; evidence is the hash of the pack the person saw."""
    keys = keys or Keys()
    claims = {"sub": person, "role": role, "aud": AUDIENCE, "case": case_id, "capability": capability,
              "preparation": preparation, "params": params if isinstance(params, str) else params_hash(params),
              "iat": int(now.timestamp()), "exp": int((now + ttl).timestamp())}
    if evidence:
        claims["evidence"] = evidence
    return sign(claims, keys.tasks)


def person_token(person: str, now: datetime, keys: Keys | None = None) -> str:
    keys = keys or Keys()
    return sign({"sub": person, "aud": AUDIENCE, "iat": int(now.timestamp()),
                 "exp": int((now + timedelta(minutes=5)).timestamp())}, keys.people)


def action(case_id: str, contract: dict, caller: str, capability: str, cls: str, params: dict, key: str,
           preparation: str | None = None, intent: str | None = None, approvals: list[str] | None = None) -> dict:
    """Build an ActionRequest."""
    spec = {"capability": capability, "class": cls, "parameters": params}
    if preparation:
        spec["preparation"] = preparation
    if intent:
        spec["intentRef"] = intent
    if approvals:
        spec["approvals"] = [{"token": t} for t in approvals]
    return {"apiVersion": "harrowquay.platform/v1", "kind": "ActionRequest",
            "metadata": {"caseId": case_id, "requirement": contract["metadata"]["requirement"],
                         "contractVersion": contract["metadata"]["version"], "idempotencyKey": key,
                         "requestedBy": caller},
            "spec": spec}


# ---------------------------------------------------------------------- checks and generated files
def check(root: Path = ROOT) -> list[str]:
    errors = []
    contracts = load_contracts(root)
    callers = load_yaml(root / "platform/gateway/callers.yaml")
    people = load_yaml(root / "platform/gateway/people.yaml")["people"]
    kinds = callers["kinds"]
    seen = set()
    for c in callers["callers"]:
        if c["id"] in seen:
            errors.append(f"{c['id']} is registered twice")
        seen.add(c["id"])
        if not c["id"].startswith("spiffe://harrowquay.platform/ns/hq-"):
            errors.append(f"{c['id']} is not a workload identity in the harrowquay.platform trust domain")
        if c["kind"] not in kinds:
            errors.append(f"{c['id']}: unknown kind {c['kind']}")
        for d in c.get("decisions", []):
            if d not in contracts:
                errors.append(f"{c['id']}: {d} is not a decision contract")
        if c["kind"] == "agent" and "/ns/hq-intelligence/" not in c["id"]:
            errors.append(f"{c['id']}: agents run in hq-intelligence")
        if c["kind"] == "workflow" and "/ns/hq-execution/" not in c["id"]:
            errors.append(f"{c['id']}: workflows run in hq-execution")
        if c["kind"] == "delegate":
            if "/ns/hq-capability/" not in c["id"]:
                errors.append(f"{c['id']}: delegates run in hq-capability")
            if set(c.get("actsFor", [])) - {"agent", "helper"}:
                errors.append(f"{c['id']}: a delegate may act only for agents and helpers")
        if c["kind"] == "helper":
            if "/ns/hq-intelligence/" not in c["id"]:
                errors.append(f"{c['id']}: helpers run in hq-intelligence")
            if not c.get("capabilities"):
                errors.append(f"{c['id']}: a helper must list the capabilities it may read")
            for name in c.get("capabilities", []):
                for d in c.get("decisions", []):
                    tools = {t["capability"]: t["classes"] for t in contracts[d]["spec"]["tools"]} if d in contracts else {}
                    if "read" not in tools.get(name, []):
                        errors.append(f"{c['id']}: {d} does not allow reading {name}")
    if kinds.get("delegate"):
        errors.append("a delegate has no classes of its own; it calls with those of the caller it acts for")
    if "commit" in kinds.get("agent", []):
        errors.append("agents may not commit (boundary rule 1)")
    for cid, contract in contracts.items():
        tools = contract["spec"]["tools"]
        mine = [c for c in callers["callers"] if cid in c.get("decisions", [])]
        if any("commit" in t["classes"] for t in tools) and not any(c["kind"] == "workflow" for c in mine):
            errors.append(f"{cid} allows commits but no workflow is registered to make them")
        for role in contract["spec"]["authority"]["approvers"]:
            if not any(role in roles for roles in people.values()):
                errors.append(f"{cid}: nobody holds the approver role {role}")
        level, approvers = contract["spec"]["authority"]["autonomyLevel"], contract["spec"]["authority"]["approvers"]
        if level <= 3 and len(approvers) > 1:
            holders = [{p for p, roles in people.items() if role in roles} for role in approvers]
            if len(set().union(*holders)) < len(approvers):
                errors.append(f"{cid}: {len(approvers)} approver roles need at least {len(approvers)} different people")
    if not any("suspend-decisions" in roles for roles in people.values()):
        errors.append("nobody can suspend a decision")
    return errors


def render(root: Path = ROOT) -> dict[str, str]:
    """Generated files: the Envoy Gateway manifests and the OPA bundle data."""
    caps, _ = capmod.load(root / "capabilities")
    active = sorted(n for n, c in caps.items() if c["metadata"]["status"] == "active")
    ns = "hq-capability"
    docs = [
        {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "GatewayClass",
         "metadata": {"name": "harrowquay"},
         "spec": {"controllerName": "gateway.envoyproxy.io/gatewayclass-controller"}},
        {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "Gateway",
         "metadata": {"name": "capability-gateway", "namespace": ns},
         "spec": {"gatewayClassName": "harrowquay",
                  "listeners": [{"name": "capabilities", "protocol": "HTTP", "port": 8080,
                                 "allowedRoutes": {"namespaces": {"from": "Same"}}}]}},
        {"apiVersion": "gateway.networking.k8s.io/v1", "kind": "HTTPRoute",
         "metadata": {"name": "capabilities", "namespace": ns},
         "spec": {"parentRefs": [{"name": "capability-gateway"}],
                  "rules": [{"matches": [{"path": {"type": "PathPrefix", "value": f"/capabilities/{n}/"}}
                                         for n in active],
                             "backendRefs": [{"name": "capability-gate", "port": 8080}]}]}},
        {"apiVersion": "gateway.envoyproxy.io/v1alpha1", "kind": "SecurityPolicy",
         "metadata": {"name": "callers-must-present-a-jwt-svid", "namespace": ns},
         "spec": {"targetRefs": [{"group": "gateway.networking.k8s.io", "kind": "HTTPRoute", "name": "capabilities"}],
                  "jwt": {"providers": [{
                      "name": "spire",
                      "issuer": "https://oidc.harrowquay.platform",
                      "audiences": [AUDIENCE],
                      "remoteJWKS": {"uri": "https://spire-oidc-discovery.hq-trust.svc.cluster.local/keys"},
                      "claimToHeaders": [{"header": "x-harrowquay-caller", "claim": "sub"}]}]}}},
    ]
    header = ("# Generated by `make gateway` from the capability catalog. Do not edit.\n"
              "# Envoy Gateway verifies every caller's JWT-SVID and routes only active capabilities\n"
              "# to the capability gate, which runs the checks in tools/harrowquay_tools/gateway.py.\n")
    manifests = header + "---\n".join(yaml.safe_dump(d, sort_keys=False) for d in docs)
    callers = load_yaml(root / "platform/gateway/callers.yaml")["callers"]
    principal = lambda c: c["id"].removeprefix("spiffe://")
    mesh = [
        {"apiVersion": "security.istio.io/v1", "kind": "AuthorizationPolicy",
         "metadata": {"name": "allow-registered-callers-of-capability-gateway", "namespace": ns},
         "spec": {"selector": {"matchLabels": {"harrowquay.platform/component": "capability-gateway"}},
                  "action": "ALLOW",
                  "rules": [{"from": [{"source": {"principals": sorted(
                      principal(c) for c in callers if c["kind"] not in ("agent", "helper"))}}]}]}},
        {"apiVersion": "security.istio.io/v1", "kind": "AuthorizationPolicy",
         "metadata": {"name": "allow-registered-agents-to-tool-server", "namespace": ns},
         "spec": {"selector": {"matchLabels": {"harrowquay.platform/component": "tool-server"}},
                  "action": "ALLOW",
                  "rules": [{"from": [{"source": {"principals": sorted(
                      principal(c) for c in callers if c["kind"] in ("agent", "helper"))}}]}]}},
    ]
    mesh_text = ("# Generated by `make gateway` from platform/gateway/callers.yaml. Do not edit.\n"
                 "# Each registered caller's own workload identity, added to the component-level policies of\n"
                 "# platform/mesh: workflows, readers and the tool server may reach the gateway; agents may\n"
                 "# reach only the tool server (Chapter 12).\n"
                 + "---\n".join(yaml.safe_dump(d, sort_keys=False) for d in mesh))
    contracts = load_contracts(root)
    bundle = {"harrowquay": {"contracts": {cid: policy_data(c) for cid, c in contracts.items()}}}
    cases = []
    for cid, contract in contracts.items():
        for case in conformance_cases(contract):
            cases.append({"name": f"{cid}: {case['name']}", "expect": case["expect"],
                          "input": dict(case["input"], contract=cid)})
    return {
        "platform/gateway/envoy-gateway.yaml": manifests,
        "platform/gateway/mesh-callers.yaml": mesh_text,
        "platform/policy/data.json": json.dumps(bundle, indent=2, sort_keys=True) + "\n",
        "platform/policy/conformance.json": json.dumps(cases, indent=2) + "\n",
    }


# ---------------------------------------------------------------------- the demo
AGENT = "spiffe://harrowquay.platform/ns/hq-intelligence/sa/{}-agent"
WORKFLOW = "spiffe://harrowquay.platform/ns/hq-execution/sa/{}-workflow"


def demo(ledger_path: Path) -> list[str]:
    from harrowquay_estate.db import connect
    from harrowquay_estate.domain import Estate
    from harrowquay_estate.scenario import MONDAY
    from harrowquay_estate.seed import seed

    if ledger_path.exists():
        ledger_path.unlink()
    conn = connect(":memory:")
    seed(conn)
    estate = Estate(conn)
    layer = CapabilityLayer(estate)
    context = {"PROMO-20260601-HOME-114": {"inventoryConfidence": 0.93},
               "REPLEN-20260617-PATIO-SET-4": {"forecastConfidence": 0.86}}
    gate = Gateway(layer, Ledger(ledger_path), lambda case, at: context.get(case, {}))
    promo, replen = gate.contracts["DC-PROMO-REBAL"], gate.contracts["DC-REPLEN-RELEASE"]
    lines = []

    def say(label, answer):
        lines.append(f"{label:<44} {answer.outcome:<9} {'; '.join(answer.reasons)}".rstrip())
        return answer

    def at(day, h, m):
        estate.clock.set(MONDAY.replace(day=day, hour=h, minute=m))
        return estate.clock.now()

    # Monday 1 June: the promotion rebalance, Level 3
    case, agent, wf = "PROMO-20260601-HOME-114", AGENT.format("promo-rebalance"), WORKFLOW.format("promo-rebalance")
    move = {"sku": "HOME-114", "units": 500, "from": "DC-EAST", "to": "DC-CENTRAL", "service": "premium"}
    now = at(1, 8, 33)
    p = say("08:33 agent prepares the transfer", gate.handle(
        caller_token(agent, now), action(case, promo, agent, "transfer-inventory", "prepare", move, f"{case}/transfer/prepare/1")))
    prep, params = p.result["preparation"], p.result["commitParameters"]
    tom = approval_token("tom.becker", "transportation-approver", case, "transfer-inventory", prep, params, at(1, 8, 58))
    now = at(1, 9, 1)
    commit = lambda approvals: action(case, promo, wf, "transfer-inventory", "commit", params, f"{case}/transfer/1",
                                      prep, f"{case}/intent/1", approvals)
    say("09:01 workflow commits with one approval", gate.handle(caller_token(wf, now), commit([tom])))
    elena = approval_token("elena.ruiz", "merchandising-approver", case, "transfer-inventory", prep, params, at(1, 9, 3))
    now = at(1, 9, 5)
    say("09:05 workflow commits with both approvals", gate.handle(caller_token(wf, now), commit([tom, elena])))
    say("09:06 workflow retries the same commit", gate.handle(caller_token(wf, at(1, 9, 6)), commit([tom, elena])))

    # Wednesday 17 June: replenishment, Level 4
    case, agent, wf = "REPLEN-20260617-PATIO-SET-4", AGENT.format("replenishment"), WORKFLOW.format("replenishment")
    order = {"supplier": "SUP-OUTDOOR-07", "sku": "PATIO-SET-4", "destination": "DC-CENTRAL"}
    now = at(17, 6, 10)
    say("06:10 old shared credential commits", gate.handle(
        "replen-svc:shared-secret", action(case, replen, agent, "create-purchase-order", "commit",
                                           dict(order, quantity=120, orderValueUSD=24000), f"{case}/po/0",
                                           "PREP-UNKNOWN", f"{case}/intent/0")))
    say("06:10 agent prepares 120 sets", gate.handle(caller_token(agent, now), action(
        case, replen, agent, "create-purchase-order", "prepare", dict(order, quantity=120), f"{case}/po/prepare/1")))
    p = say("06:11 agent prepares 100 sets", gate.handle(caller_token(agent, at(17, 6, 11)), action(
        case, replen, agent, "create-purchase-order", "prepare", dict(order, quantity=100), f"{case}/po/prepare/2")))
    prep, params = p.result["preparation"], p.result["commitParameters"]
    say("06:11 agent commits its own preparation", gate.handle(caller_token(agent, at(17, 6, 11)), action(
        case, replen, agent, "create-purchase-order", "commit", params, f"{case}/po/1", prep, f"{case}/intent/1")))
    say("06:12 workflow commits", gate.handle(caller_token(wf, at(17, 6, 12)), action(
        case, replen, wf, "create-purchase-order", "commit", params, f"{case}/po/1", prep, f"{case}/intent/1")))
    grace = person_token("grace.lin", at(17, 9, 30))
    say("09:30 Grace Lin suspends replenishment", gate.switch(grace, "DC-REPLEN-RELEASE", True,
                                                               "controls review of agent-released orders"))
    say("09:31 agent prepares 40 sets", gate.handle(caller_token(agent, at(17, 9, 31)), action(
        case, replen, agent, "create-purchase-order", "prepare", dict(order, quantity=40), f"{case}/po/prepare/3")))
    return lines


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.gateway")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    r = sub.add_parser("render")
    r.add_argument("--check", action="store_true", help="fail if a generated file is out of date")
    d = sub.add_parser("demo")
    d.add_argument("--ledger", type=Path, default=ROOT / "build/ledger.jsonl")
    args = parser.parse_args(argv)

    if args.command == "check":
        errors = check()
        for e in errors:
            print(f"FAIL  {e}")
        if errors:
            return 1
        callers = load_yaml(ROOT / "platform/gateway/callers.yaml")["callers"]
        print(f"ok    {len(callers)} callers for {len(load_contracts())} decisions; approvers and switch holders present")
        return 0
    if args.command == "render":
        stale = []
        for rel, text in render().items():
            path = ROOT / rel
            if args.check:
                if not path.exists() or path.read_text(encoding="utf-8") != text:
                    stale.append(rel)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            print(f"wrote {rel}")
        for rel in stale:
            print(f"FAIL  {rel} is out of date; run make gateway")
        if args.check and not stale:
            print("ok    Envoy Gateway manifests and OPA bundle data are current")
        return 1 if stale else 0
    for line in demo(args.ledger):
        print(line)
    print(f"ledger: {args.ledger.relative_to(ROOT) if args.ledger.is_relative_to(ROOT) else args.ledger}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
