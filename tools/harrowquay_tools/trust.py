"""Identity, authorization and secrets: one inventory, checked and rendered. Chapter 19.

    python -m harrowquay_tools.trust check            # identities, secrets, duties and rendered files agree
    python -m harrowquay_tools.trust render           # SPIRE, OpenBao and Keycloak configuration
    python -m harrowquay_tools.trust access           # who can do what: every workload and every person
    python -m harrowquay_tools.trust leaver           # the leaver replay: Tom leaves between approving and commit

Three rules, each checked here:

    Every caller is a named identity. Workloads get SPIFFE IDs from SPIRE, one per service
    account, listed in platform/gateway/callers.yaml or platform/trust/workloads.yaml. People sign
    in through Keycloak with the roles in platform/gateway/people.yaml. Nothing else calls anything.

    Every grant is written down. What an identity may do is derived from files in the repository:
    callers, contracts, people, queues, agents, the model catalog, the secret inventory. `access`
    prints the result, so the access review is a reading of the repository, not a survey.

    No secret is copied. Every secret is in platform/trust/secrets.yaml, held by OpenBao, with an
    owner, a list of workloads that may read it, and a lifetime. Anything on the platform that
    refers to a secret not in the inventory fails the check.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml

from .gateway import ROOT, load_contracts

TRUST = ROOT / "platform/trust"


def _yaml(path: Path):
    return yaml.safe_load(path.read_text(encoding="utf-8"))


# ====================================================================== the inventory
def identities(root: Path = ROOT) -> dict[str, dict]:
    """Every workload identity: name -> {id, namespace, kind, source}."""
    out = {}
    for c in _yaml(root / "platform/gateway/callers.yaml")["callers"]:
        ns, name = re.match(r"spiffe://[^/]+/ns/([^/]+)/sa/(.+)", c["id"]).groups()
        out[name] = {"id": c["id"], "namespace": ns, "kind": c["kind"], "source": "platform/gateway/callers.yaml"}
    doc = _yaml(root / "platform/trust/workloads.yaml")
    for w in doc["workloads"]:
        out[w["name"]] = {"id": f"spiffe://{doc['trustDomain']}/ns/{w['namespace']}/sa/{w['name']}",
                          "namespace": w["namespace"], "kind": "platform", "source": "platform/trust/workloads.yaml"}
    return out


def people(root: Path = ROOT) -> dict[str, list[str]]:
    return _yaml(root / "platform/gateway/people.yaml")["people"]


def secrets(root: Path = ROOT) -> list[dict]:
    return _yaml(root / "platform/trust/secrets.yaml")["secrets"]


def known_roles(root: Path = ROOT) -> set[str]:
    roles = {"suspend-decisions", "platform-admin"}
    for c in load_contracts(root).values():
        roles |= set(c["spec"]["authority"].get("approvers", []))
    return roles


REFERENCE = [re.compile(r"os\.environ/[A-Z_]+"), re.compile(r"\$\{secrets:[a-z0-9-]+/[a-z0-9-]+:"),
             re.compile(r'Getenv\("([A-Z_]+)"\)')]


def references(root: Path = ROOT) -> dict[str, list[str]]:
    """Every place the platform refers to a secret: reference -> files."""
    found: dict[str, list[str]] = {}
    files = [*root.glob("platform/**/*.yaml"), *root.glob("platform/**/*.json"),
             *[p for p in root.glob("services/**/*.go") if not p.name.endswith("_test.go")],
             *root.glob("tools/harrowquay_tools/*.py")]
    for path in files:
        if "platform/trust" in str(path) or path.name == "trust.py":
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in REFERENCE:
            for m in pattern.finditer(text):
                ref = m.group(1) if pattern.groups else m.group(0)
                found.setdefault(ref, []).append(str(path.relative_to(root)))
    return found


# ====================================================================== checks
def check(root: Path = ROOT) -> list[str]:
    errors = []
    who = identities(root)
    staff = people(root)
    inventory = secrets(root)
    agents = _yaml(root / "platform/agents/agents.yaml")["agents"]
    catalog = _yaml(root / "platform/models/catalog.yaml")
    systems = sorted({_yaml(p)["metadata"]["system"] for p in root.glob("capabilities/*.yaml")
                      if _yaml(p).get("kind") == "Capability"})
    # --- identities
    names = [w["name"] for w in _yaml(root / "platform/trust/workloads.yaml")["workloads"]]
    for n in names:
        if n in {k for k, v in who.items() if v["source"].startswith("platform/gateway")}:
            errors.append(f"{n}: declared in both callers.yaml and workloads.yaml")
    for name in agents:
        if name not in who:
            errors.append(f"{name}: an agent with no workload identity")
    # --- secrets
    by_name = {}
    for s in inventory:
        if s["name"] in by_name:
            errors.append(f"secret {s['name']}: listed twice")
        by_name[s["name"]] = s
        for r in s["readers"]:
            if r not in who:
                errors.append(f"secret {s['name']}: reader {r} is not a workload identity")
            elif who[r]["kind"] in ("agent", "helper"):
                own = s["name"] == f"model-key-{r}" or (s["name"] == "a2a-delegations" and who[r]["kind"] == "agent")
                if own and s["name"] == "a2a-delegations" and not agents.get(r, {}).get("delegates"):
                    errors.append(f"secret a2a-delegations: {r} asks no helpers, so it needs no delegation key")
                elif not own:
                    errors.append(f"secret {s['name']}: {r} is an agent; agents read only their own model key "
                                  "and, to ask helpers, the delegation key")
        if s["owner"] not in staff:
            errors.append(f"secret {s['name']}: owner {s['owner']} is not a person")
        if s["kind"] == "dynamic":
            if not re.fullmatch(r"\d+[mh]", str(s.get("ttl", ""))) or \
                    (str(s["ttl"]).endswith("h") and int(str(s["ttl"])[:-1]) > 24):
                errors.append(f"secret {s['name']}: a dynamic secret needs a ttl of at most 24h")
        elif s.get("rotateDays", 999) > 90:
            errors.append(f"secret {s['name']}: rotate at least every 90 days")
        if s["path"].startswith("harrowquay/systems/") and s["readers"] != ["capability-gateway"]:
            errors.append(f"secret {s['name']}: only the capability gateway may hold system credentials")
    for system in systems:
        if f"{system}-api" not in by_name:
            errors.append(f"system {system}: capabilities call it but no credentials are in the inventory")
    for alias in catalog["aliases"].values():
        for caller in alias["callers"]:
            s = by_name.get(f"model-key-{caller}")
            if s is None or s["readers"] != [caller]:
                errors.append(f"{caller}: needs a model key that only it can read (model-key-{caller})")
    referenced = [r for s in inventory for r in s.get("referencedAs", [])]
    for ref, files in sorted(references(root).items()):
        if not any(ref.startswith(r) or r.startswith(ref) for r in referenced):
            errors.append(f"{', '.join(sorted(set(files)))}: refers to {ref}, which is not in the secret inventory")
    # --- people and duties
    roles = known_roles(root)
    for person, held in staff.items():
        for r in held:
            if r not in roles:
                errors.append(f"{person}: holds {r}, which no contract or platform rule uses")
    for rule in _yaml(root / "platform/trust/duties.yaml")["conflicts"]:
        for person, held in staff.items():
            if set(rule["roles"]) <= set(held):
                errors.append(f"{person}: holds {' and '.join(rule['roles'])}; {rule['reason']}")
    for role in roles - {"platform-admin"}:
        if not any(role in held for held in staff.values()):
            errors.append(f"role {role}: nobody holds it")
    # --- rendered
    for rel, text in render(root).items():
        p = root / rel
        if not p.exists() or p.read_text() != text:
            errors.append(f"{rel} is out of date: run make trust")
    return errors


# ====================================================================== render
def render(root: Path = ROOT) -> dict[str, str]:
    who = identities(root)
    inventory = secrets(root)
    header = "# Generated by `make trust` from the identity and secret inventory. Do not edit. Chapter 19.\n"
    # SPIRE: one registration per workload; a pod not listed here gets no identity.
    entries = [{"apiVersion": "spire.spiffe.io/v1alpha1", "kind": "ClusterSPIFFEID",
                "metadata": {"name": f"{w['namespace']}-{name}"},
                "spec": {"spiffeIDTemplate": w["id"],
                         "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": w["namespace"]}},
                         "podSelector": {"matchLabels": {"app.kubernetes.io/name": name}}}}
               for name, w in sorted(who.items())]
    # OpenBao: one policy and one JWT role per workload that reads anything.
    policies, roles = {}, {}
    for s in inventory:
        for r in s["readers"]:
            if s["kind"] == "signing":
                path, caps = s["path"].replace("transit/keys/", "transit/sign/"), ["update"]
            elif s["kind"] == "static":
                path, caps = s["path"].replace("secret/", "secret/data/", 1), ["read"]
            else:
                path, caps = s["path"], ["read"]
            policies.setdefault(r, []).append(f'path "{path}" {{\n  capabilities = {json.dumps(caps)}\n}}\n')
    for r in sorted(policies):
        roles[r] = {"role_type": "jwt", "bound_audiences": ["openbao"], "bound_subject": who[r]["id"],
                    "user_claim": "sub", "token_policies": [r], "token_ttl": "15m", "token_max_ttl": "1h"}
    out = {"platform/trust/spire/cluster-spiffe-ids.yaml": header + "---\n".join(
        yaml.safe_dump(e, sort_keys=False) for e in entries),
        "platform/trust/openbao/jwt-roles.json": json.dumps(roles, indent=2, sort_keys=True) + "\n"}
    for r, blocks in sorted(policies.items()):
        out[f"platform/trust/openbao/policies/{r}.hcl"] = (
            f"# Generated by `make trust`. What {r} may read from OpenBao. Chapter 19.\n" + "\n".join(blocks))
    # Keycloak: the realm's roles and the clients people sign in through; users come from HR, not git.
    realm = {"realm": "harrowquay", "enabled": True,
             "accessTokenLifespan": 300, "ssoSessionIdleTimeout": 1800, "ssoSessionMaxLifespan": 36000,
             "roles": {"realm": [{"name": r, "description": ROLE_TEXT.get(r, "approves decisions under "
                                                                          "contracts that name this role")}
                                 for r in sorted(known_roles(root))]},
             "clients": [{"clientId": "harrowquay-tasks", "publicClient": True, "standardFlowEnabled": True,
                          "redirectUris": ["https://tasks.harrowquay.platform/*"],
                          "attributes": {"pkce.code.challenge.method": "S256"}},
                         {"clientId": "harrowquay-gateway", "bearerOnly": True}]}
    out["platform/trust/keycloak-realm.json"] = json.dumps(realm, indent=2) + "\n"
    out["docs/access.md"] = access(root)
    return out


ROLE_TEXT = {"suspend-decisions": "suspends or resumes a decision (Chapter 11)",
             "platform-admin": "changes the platform's rules; may not approve decisions (Chapter 19)"}


# ====================================================================== who can do what
def access(root: Path = ROOT) -> str:
    who = identities(root)
    staff = people(root)
    contracts = load_contracts(root)
    callers = {c["id"].rsplit("/", 1)[-1]: c for c in _yaml(root / "platform/gateway/callers.yaml")["callers"]}
    kinds = _yaml(root / "platform/gateway/callers.yaml")["kinds"]
    agents = _yaml(root / "platform/agents/agents.yaml")["agents"]
    catalog = _yaml(root / "platform/models/catalog.yaml")
    queues = _yaml(root / "platform/tasks/queues.yaml")["queues"]
    reads = {}
    for s in secrets(root):
        for r in s["readers"]:
            reads.setdefault(r, []).append(s["name"])
    lines = ["# Who can do what", "",
             "Generated by `make access` from the repository. Every grant on the platform is one of these lines.",
             "Chapter 19.", "", "## Workloads", "",
             "| Identity | Kind | May call | Model budget | May ask | Reads secrets |", "| --- | --- | --- | --- | --- | --- |"]
    for name, w in sorted(who.items()):
        c = callers.get(name, {})
        calls = []
        for d in c.get("decisions", []):
            classes = set(kinds.get(c["kind"], []))
            for t in contracts[d]["spec"]["tools"]:
                if c.get("capabilities") and t["capability"] not in c["capabilities"]:
                    continue
                if t.get("via") and t["via"] != name:
                    continue
                allowed = sorted(classes & set(t["classes"]))
                if allowed:
                    calls.append(f"{t['capability']} ({', '.join(allowed)})")
        if c.get("kind") == "delegate":
            calls = [f"for {', '.join(c['actsFor'])}"]
        budget = [f"{alias}: {lim['requestsPerMinute']}/min, {lim['tokensPerDay']:,} tokens/day"
                  for alias, spec in catalog["aliases"].items() for n, lim in spec["callers"].items() if n == name]
        asks = agents.get(name, {}).get("delegates", [])
        lines.append(f"| `{w['id'].removeprefix('spiffe://harrowquay.platform/')}` | {w['kind']} | "
                     f"{'; '.join(sorted(set(calls))) or '-'} | {'; '.join(budget) or '-'} | {', '.join(asks) or '-'} | "
                     f"{', '.join(sorted(reads.get(name, []))) or '-'} |")
    lines += ["", "## People", "", "| Person | Roles | May approve under | Works queues | Owns secrets |",
              "| --- | --- | --- | --- | --- |"]
    owns = {}
    for s in secrets(root):
        owns.setdefault(s["owner"], []).append(s["name"])
    for person, held in sorted(staff.items()):
        approve = sorted(cid for cid, c in contracts.items() if set(held) & set(c["spec"]["authority"].get("approvers", [])))
        works = sorted(q + (" (lead)" if v["lead"] == person else "") for q, v in queues.items() if person in v["members"])
        lines.append(f"| {person} | {', '.join(held) or '-'} | {', '.join(approve) or '-'} | {', '.join(works) or '-'} | "
                     f"{len(owns.get(person, []))} |")
    return "\n".join(lines) + "\n"


# ====================================================================== leavers
def leave(platform, person: str) -> list[str]:
    """Someone leaves: Keycloak disables them, their sessions end, and their roles are gone everywhere at once.
    Returns what they held. In the lab the gateway and task service read people in memory."""
    held = platform.gateway.people.pop(person, [])
    platform.tasks.people.pop(person, None)
    return held


def leaver_replay(directory: Path):
    """The Chapter 14 recovery morning, with Tom leaving the company at 9:53: after his approval, before commit."""
    from . import workflows
    from datetime import datetime

    def setup(p):
        original = p.tasks.tick

        def tick():
            if p.now() >= datetime.fromisoformat("2026-06-01T09:53:00-05:00") and "tom.becker" in p.gateway.people:
                leave(p, "tom.becker")
            return original()
        p.tasks.tick = tick
    return workflows.recovery(directory, setup=setup)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.trust")
    parser.add_argument("command", choices=["check", "render", "access", "leaver"])
    parser.add_argument("--dir", type=Path, default=ROOT / "build/trust")
    args = parser.parse_args(argv)
    if args.command == "check":
        errors = check()
        for e in errors:
            print(f"FAIL  {e}")
        if not errors:
            print(f"ok    {len(identities())} workload identities, {len(people())} people, {len(secrets())} secrets; "
                  "every reference is inventoried, every reader known, no duty conflicts")
        return 1 if errors else 0
    if args.command == "render":
        for rel, text in render().items():
            path = ROOT / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        print(f"wrote {len(render())} files: platform/trust/ and docs/access.md")
        return 0
    if args.command == "access":
        print(access(), end="")
        return 0
    import shutil
    shutil.rmtree(args.dir, ignore_errors=True)
    p = leaver_replay(args.dir)
    c = p.cases.get("PROMO-20260601-HOME-114")
    for e in p.ledger.entries():
        if e["caseId"] == c.id and e["outcome"] in ("refused", "committed", "abandoned"):
            print(f"{e['at'][11:16]}  {e['outcome']:<10} {e['capability']:<26} {'; '.join(e.get('reasons', []))}")
    print(f"case {c.id}: {c.state}" + (f" ({c.reason})" if c.reason else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
