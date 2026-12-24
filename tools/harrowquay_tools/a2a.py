"""The A2A hub: agents asking agents, without lending authority. Chapter 18.

    python -m harrowquay_tools.a2a render            # mesh rules: who may reach which helper
    python -m harrowquay_tools.a2a check
    python -m harrowquay_tools.a2a show build/a2a/a2a/delegations.jsonl

An agent may ask a helper agent a question it is allowed to ask, in a case it is working. The hub
stands between them, the way the capability gateway stands between agents and business systems:

    1  the helper offers the skill, and the skill accepts questions from this asker
    2  the asker lists the skill in its delegates (platform/agents/agents.yaml)
    3  the chain stays shallow and has no cycle: a helper may not ask anyone (maxDepth 1)
    4  the asker has questions left in this run (maxPerRun)
    5  the question matches the skill's input schema

Then the hub issues a delegation token for that one question (asker, helper, skill, case, run,
chain, five minutes) and sends the helper an A2A SendMessage. The helper verifies the token and
answers under its own identity: its own tools, its own model budget, its own registration at the
capability gateway. Nothing the asker holds is passed on, and nothing the helper holds comes back
except its answer, which the asking agent can cite as evidence and never as a preparation.

Every question and its outcome is journaled with the case, so the ledger's story of a decision
includes who was asked what.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import timedelta
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from .gateway import ROOT, Keys
from .tokens import TokenError, sign, verify

ISSUER = "a2a-hub"
SA = "spiffe://harrowquay.platform/ns/hq-intelligence/sa/{name}"


def load(root: Path = ROOT) -> dict:
    return yaml.safe_load((root / "platform/agents/agents.yaml").read_text(encoding="utf-8"))


def state(task: dict) -> str:
    return task["status"]["state"]


class A2AHub:
    def __init__(self, clock, journal: str | Path | None = None, root: Path = ROOT, keys: Keys | None = None):
        self.clock = clock
        self.root = root
        self.keys = keys or Keys()
        doc = load(root)
        self.agents, self.limits = doc["agents"], doc["delegation"]
        self.runtime = None                                   # set by the platform: it runs the helpers
        self.journal = Path(journal) if journal else None
        if self.journal:
            self.journal.parent.mkdir(parents=True, exist_ok=True)
            self.journal.touch(exist_ok=True)
        self.records: list[dict] = []
        self.counts: dict[tuple[str, str, str], int] = {}

    # ------------------------------------------------------------------ the asking side
    def ask(self, asker_id: str, helper: str, skill: str, question: dict, meta: dict, chain: tuple = ()) -> dict:
        """Ask `helper` its `skill` with `question`, for the case and run in `meta`. Returns an A2A Task."""
        asker = asker_id.rsplit("/", 1)[-1]
        case, run_id = meta["harrowquay.platform/caseId"], meta["harrowquay.platform/runId"]
        chain = tuple(chain) + (asker,)
        spec = self.agents.get(helper, {})
        offered = next((k for k in spec.get("skills", []) if k["id"] == skill), None) if spec.get("kind") == "helper" else None
        key = (case, run_id, asker)
        if offered is None:
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_REJECTED",
                              f"{helper} offers no skill {skill}", code="unknown-skill")
        if asker not in offered["askedBy"] or f"{helper}/{skill}" not in self.agents.get(asker, {}).get("delegates", []):
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_REJECTED",
                              f"{asker} may not ask {helper} for {skill}", code="not-allowed")
        if helper in chain:
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_REJECTED",
                              f"asking {helper} would make a cycle: {' -> '.join(chain + (helper,))}", code="cycle")
        if len(chain) > self.limits["maxDepth"]:
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_REJECTED",
                              f"a question at depth {len(chain)} is deeper than {self.limits['maxDepth']}",
                              code="too-deep")
        if self.counts.get(key, 0) >= self.limits["maxPerRun"]:
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_REJECTED",
                              f"{asker} has asked its {self.limits['maxPerRun']} questions in this run",
                              code="too-many")
        problems = sorted(e.message for e in Draft202012Validator(offered["input"]).iter_errors(question))
        if problems:
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_REJECTED",
                              "the question does not match the skill: " + "; ".join(problems), code="invalid")
        self.counts[key] = self.counts.get(key, 0) + 1
        ask_no = self.counts[key]
        token = self.delegation_token(asker_id, helper, skill, case, run_id, chain)
        message = {"messageId": hashlib.sha256(f"{case}/{run_id}/{ask_no}".encode()).hexdigest()[:16],
                   "contextId": case, "parts": [{"data": question, "mediaType": "application/json"}],
                   "metadata": {"harrowquay.platform/skill": skill}}
        return self.deliver(token, helper, message, asker, case, run_id, ask_no)

    def delegation_token(self, asker_id, helper, skill, case, run_id, chain) -> str:
        now = self.clock.now()
        return sign({"iss": ISSUER, "sub": asker_id, "aud": SA.format(name=helper), "skill": skill, "case": case,
                     "run": run_id, "chain": list(chain), "iat": int(now.timestamp()),
                     "exp": int((now + timedelta(seconds=self.limits["expiresSeconds"])).timestamp())},
                    self.keys.identity)

    # ------------------------------------------------------------------ the helper's side
    def deliver(self, token: str, helper: str, message: dict, asker: str, case: str, run_id: str, ask_no: int) -> dict:
        """What the helper's A2A endpoint does with a SendMessage: verify, answer under its own identity."""
        skill = message["metadata"]["harrowquay.platform/skill"]
        question = message["parts"][0]["data"]
        try:
            claims = verify(token, self.keys.identity, SA.format(name=helper), self.clock.now())
        except TokenError as e:
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_REJECTED",
                              f"the delegation could not be verified: {e}", code="unverified")
        if claims["iss"] != ISSUER or claims["skill"] != skill or claims["case"] != message["contextId"]:
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_REJECTED",
                              "the delegation is for a different question", code="mismatch")
        run = int(run_id.split("-")[1].split("/")[0])
        try:
            final = self.runtime.answer(helper, skill, question, case, run, ask_no, claims["sub"])
        except Exception as e:                                       # noqa: BLE001 - the helper failed
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_FAILED",
                              f"{helper} failed: {e}", code="failed")
        answer = final["answer"]
        if "failed" in answer:
            return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_FAILED", answer["failed"],
                              code="no-answer")
        return self._done(asker, helper, skill, case, run_id, question, "TASK_STATE_COMPLETED", answer["summary"],
                          answer=answer, ask_no=ask_no)

    # ------------------------------------------------------------------ record
    def _done(self, asker, helper, skill, case, run_id, question, task_state, message, code="answered",
              answer=None, ask_no=None) -> dict:
        now = self.clock.now().isoformat()
        task = {"id": f"{case}/{run_id}/ask-{ask_no}" if ask_no else f"{case}/{run_id}/refused-{len(self.records) + 1}",
                "contextId": case,
                "status": {"state": task_state, "message": message, "timestamp": now},
                "artifacts": [{"artifactId": "answer", "name": "answer",
                               "parts": [{"data": answer, "mediaType": "application/json"}]}] if answer else [],
                "metadata": {"harrowquay.platform/helper": helper, "harrowquay.platform/skill": skill,
                             "harrowquay.platform/askedBy": asker}}
        record = {"at": now, "case": case, "run": run_id, "asker": asker, "helper": helper, "skill": skill,
                  "question": question, "state": task_state, "code": code, "message": message,
                  "recommend": (answer or {}).get("recommend")}
        self.records.append(record)
        if self.journal:
            with self.journal.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, sort_keys=True) + "\n")
        return task


# ====================================================================== mesh rules and checks
def render(root: Path = ROOT) -> dict[str, str]:
    """One AuthorizationPolicy per helper: only the agents its skills accept may reach its A2A port."""
    agents = load(root)["agents"]
    docs = []
    for name, a in agents.items():
        if a.get("kind") != "helper":
            continue
        askers = sorted({x for k in a["skills"] for x in k["askedBy"]})
        docs.append({"apiVersion": "security.istio.io/v1", "kind": "AuthorizationPolicy",
                     "metadata": {"name": f"allow-askers-of-{name}", "namespace": "hq-intelligence"},
                     "spec": {"selector": {"matchLabels": {"app.kubernetes.io/name": name}},
                              "action": "ALLOW",
                              "rules": [{"from": [{"source": {"principals": [
                                  SA.format(name=x).removeprefix("spiffe://") for x in askers]}}],
                                  "to": [{"operation": {"paths": ["/a2a", "/a2a/*"],
                                                        "methods": ["POST"]}}]}]}})
    header = ("# Generated by `make a2a` from platform/agents/agents.yaml. Do not edit. Chapter 18.\n"
              "# Each helper accepts A2A requests only from the agents its skills name.\n")
    return {"platform/agents/mesh-delegations.yaml": header + "---\n".join(yaml.safe_dump(d, sort_keys=False)
                                                                            for d in docs)}


def check(root: Path = ROOT) -> list[str]:
    errors = []
    limits = load(root)["delegation"]
    if limits["maxDepth"] != 1:
        errors.append("delegation.maxDepth must be 1 until a chain of helpers has a reviewed design")
    if not 0 < limits["maxPerRun"] <= 5:
        errors.append("delegation.maxPerRun must be between 1 and 5")
    if not 0 < limits["expiresSeconds"] <= 900:
        errors.append("delegation.expiresSeconds must be at most 15 minutes")
    for rel, text in render(root).items():
        path = root / rel
        if not path.exists() or path.read_text() != text:
            errors.append(f"{rel} is out of date: run make a2a")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.a2a")
    parser.add_argument("command", choices=["render", "check", "show"])
    parser.add_argument("path", nargs="?", type=Path)
    args = parser.parse_args(argv)
    if args.command == "render":
        for rel, text in render().items():
            (ROOT / rel).write_text(text)
            print(f"wrote {rel}")
        return 0
    if args.command == "check":
        errors = check()
        for e in errors:
            print(f"FAIL  {e}")
        if not errors:
            print("ok    delegation limits are within bounds; each helper's mesh rule names only its askers")
        return 1 if errors else 0
    for line in args.path.read_text().splitlines():
        r = json.loads(line)
        q = ", ".join(f"{k}={v}" for k, v in r["question"].items())
        print(f"{r['at'][11:16]}  {r['case']} {r['run']:<12} {r['asker']} -> {r['helper']}/{r['skill']}  "
              f"{r['state'].removeprefix('TASK_STATE_').lower():<9} {r['recommend'] or r['message']}  ({q})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
