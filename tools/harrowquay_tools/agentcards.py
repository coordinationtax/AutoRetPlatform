"""A2A agent cards: what each registered agent does and how another agent may ask it.

    python -m harrowquay_tools.agentcards render         # platform/agents/cards/<agent>.json
    python -m harrowquay_tools.agentcards check

Every agent registered at the gateway (platform/gateway/callers.yaml) gets an Agent2Agent (A2A)
1.0 agent card, generated from its decision contracts. Each agent serves its card at
/.well-known/agent-card.json on its own address; the copies here are what the platform
publishes and reviews. A card describes what an agent can be asked. It grants nothing: an agent
that receives a request from another agent still acts only under its own decision contract,
through its own tools, and the gateway never sees the asking agent's identity as authority.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from .gateway import ROOT, load_contracts, load_yaml

CARD_SCHEMA = ROOT / "schemas/agent-card.schema.json"
A2A_VERSION = "1.0"


def card(caller: dict, contracts: dict, root: Path = ROOT) -> dict:
    sa = caller["id"].rsplit("/", 1)[-1]
    ns = caller["id"].split("/ns/", 1)[1].split("/", 1)[0]
    skills = []
    for d in caller["decisions"]:
        c = contracts[d]
        level = c["spec"]["authority"]["autonomyLevel"]
        skills.append({
            "id": d.lower(),
            "name": d,
            "description": f"{c['spec']['purpose']} Answers with structured intent under {d} "
                           f"{c['metadata']['version']}, at Level {level}. It does not commit.",
            "tags": sorted({*c["spec"].get("scope", {}).get("categories", []), f"level-{level}", "retail"}),
        })
    return {
        "name": sa,
        "description": f"Harrowquay agent for {', '.join(caller['decisions'])}. It reads and prepares through "
                       f"its own tools and answers with structured intent; it never changes business state.",
        "version": "1.0.0",
        "provider": {"organization": "Harrowquay reference platform", "url": "https://harrowquay.platform"},
        "supportedInterfaces": [{"url": f"https://{sa}.{ns}.svc.cluster.local/a2a",
                                 "protocolBinding": "JSONRPC", "protocolVersion": A2A_VERSION}],
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["application/json"],
        "defaultOutputModes": ["application/json"],
        "skills": skills,
        "securitySchemes": {"spire": {"openIdConnectSecurityScheme": {
            "openIdConnectUrl": "https://oidc.harrowquay.platform/.well-known/openid-configuration"}}},
        "securityRequirements": [{"schemes": {"spire": {"list": []}}}],
    }


def helper_card(caller: dict, spec: dict) -> dict:
    """A helper's card (Chapter 18): its skills are questions it answers, each with who may ask."""
    sa = caller["id"].rsplit("/", 1)[-1]
    base = card(dict(caller, decisions=[]), {}, ROOT)
    base["description"] = (f"Harrowquay helper agent. It answers questions from other agents with quoted evidence, "
                           f"reads only {', '.join(caller['capabilities'])}, and never proposes or changes anything.")
    base["skills"] = [{"id": s["id"], "name": s["id"], "description": s["description"] +
                       f" Asked by {', '.join(s['askedBy'])}.", "tags": ["helper", "read-only", "retail"]}
                      for s in spec["skills"]]
    return base


def render(root: Path = ROOT) -> dict[str, str]:
    contracts = load_contracts(root)
    callers = load_yaml(root / "platform/gateway/callers.yaml")["callers"]
    agents = load_yaml(root / "platform/agents/agents.yaml")["agents"]
    out = {}
    for c in callers:
        name = c["id"].rsplit("/", 1)[-1]
        if c["kind"] == "agent":
            out[f"platform/agents/cards/{name}.json"] = json.dumps(card(c, contracts, root), indent=2) + "\n"
        elif c["kind"] == "helper" and name in agents:
            out[f"platform/agents/cards/{name}.json"] = json.dumps(helper_card(c, agents[name]), indent=2) + "\n"
    return out


def check(root: Path = ROOT) -> list[str]:
    errors = []
    validator = Draft202012Validator(json.loads(CARD_SCHEMA.read_text(encoding="utf-8")))
    expected = render(root)
    present = {str(p.relative_to(root)) for p in (root / "platform/agents/cards").glob("*.json")}
    for rel in sorted(present - set(expected)):
        errors.append(f"{rel} is a card for an agent that is not registered")
    for rel, text in sorted(expected.items()):
        path = root / rel
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            errors.append(f"{rel} is missing or out of date; run make cards")
        for e in validator.iter_errors(json.loads(text)):
            errors.append(f"{rel}: {e.message}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.agentcards")
    parser.add_argument("command", choices=["render", "check"])
    args = parser.parse_args(argv)
    if args.command == "render":
        for rel, text in render().items():
            path = ROOT / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
            print(f"wrote {rel}")
        return 0
    errors = check()
    for e in errors:
        print(f"FAIL  {e}")
    if not errors:
        print(f"ok    {len(render())} agent cards, one per registered agent, valid against A2A {A2A_VERSION}")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
