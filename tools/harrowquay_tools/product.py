"""The platform as a product: the journey onto it, a scorecard per decision, and change without breakage. Chapter 22.

    python -m harrowquay_tools.product journey                  # every decision against the onboarding journey
    python -m harrowquay_tools.product scorecard DIR            # cost, speed, outcomes and readiness per decision
    python -m harrowquay_tools.product consumers SURFACE NAME   # who depends on a capability, alias, deployment, event or skill
    python -m harrowquay_tools.product render [DIR]             # docs/product.md, the page decision teams read
    python -m harrowquay_tools.product check                    # journey gaps are waived; deprecations follow the policy

The platform's users are the teams that own decisions. This module answers the questions they ask
before, during and after they build on it: how far along am I, what does each decision cost and is
it working, and what are you about to change under me. Everything is computed from the repository
and the journals; nothing here is a separate record someone has to keep up to date.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime
from pathlib import Path

import yaml

from .gateway import ROOT, load_contracts
from .observe import case_view, cases_in, load_slos, slo_report
from .record import _jsonl

PRODUCT = "platform/product"


def _yaml(root: Path, rel: str) -> dict:
    return yaml.safe_load((root / rel).read_text())


# ====================================================================== the journey
def journey(root: Path = ROOT) -> dict[str, dict[str, tuple[bool, str]]]:
    """For each decision: step id -> (done, detail)."""
    from .outcomes import MEASURES
    contracts = load_contracts(root)
    agents = _yaml(root, "platform/agents/agents.yaml")["agents"]
    triggers = _yaml(root, "platform/cases/triggers.yaml")
    catalog = _yaml(root, "platform/models/catalog.yaml")
    caps = {p.stem: yaml.safe_load(p.read_text()) for p in (root / "capabilities").glob("*.yaml") if p.stem != "map"}
    suites = [yaml.safe_load(p.read_text()) for p in sorted((root / "platform/evals").glob("*.yaml"))]
    out = {}
    for did, c in sorted(contracts.items()):
        steps: dict[str, tuple[bool, str]] = {}
        req = next((p for p in (root / "decisions").glob("*/requirement.yaml")
                    if yaml.safe_load(p.read_text())["metadata"]["id"] == c["metadata"]["requirement"]), None)
        steps["requirement"] = (req is not None, c["metadata"]["requirement"] if req else "no requirement record")
        roles = {a["role"] for a in c["metadata"].get("approvals", [])}
        need = {"business-owner", "platform-architecture", "risk"}
        steps["contract"] = (need <= roles, f"{did} {c['metadata']['version']}" if need <= roles
                             else f"missing approvals: {', '.join(sorted(need - roles))}")
        missing = [t["capability"] for t in c["spec"]["tools"]
                   if t["capability"] not in caps or caps[t["capability"]]["metadata"]["status"] != "active"]
        steps["capabilities"] = (not missing, f"{len(c['spec']['tools'])} active" if not missing
                                 else f"not active: {', '.join(missing)}")
        agent = next((n for n, a in agents.items() if a.get("decision") == did), None)
        ok = agent is not None and (root / "platform/agents" / agents[agent]["instructions"]).exists()
        steps["agent"] = (ok, agent or "no agent registered")
        opens = [t for t in triggers["triggers"] if t["decision"] == did]
        verifies = c["spec"]["verification"]["event"] in triggers["verifications"]
        steps["triggers"] = (bool(opens) and verifies, f"opened by {', '.join(opens[0]['events'])}" if opens else
                             "no trigger opens its cases")
        steps["outcome-measure"] = (did in MEASURES, MEASURES.get(did, "no outcome measure"))
        suite = next((s for s in suites if s["metadata"]["decision"] == did), None)
        if suite is None:
            steps["decision-suite"] = (False, "no decision suite")
        else:
            name = f"{suite['metadata']['name']}@{suite['metadata']['version']}"
            alias = catalog["aliases"][agents[agent]["model"]] if agent else {"routes": []}
            routed = [r["deployment"] for r in alias["routes"] if r.get("weight", 1) > 0] + alias.get("fallbacks", [])
            failing = []
            from .evaluate import load_result
            for dep in routed:
                r = load_result(root, name, dep)
                if not r or r["suite"] != name or not r["passed"]:
                    failing.append(dep)
            enough = len(suite["spec"]["cases"]) >= 5
            steps["decision-suite"] = (enough and not failing,
                                       f"{name}, {len(suite['spec']['cases'])} cases, passed by {', '.join(routed)}"
                                       if enough and not failing else
                                       f"{name}: " + ("fewer than five cases" if not enough else
                                                      f"not passed by {', '.join(failing)}"))
        level = c["spec"]["authority"]["autonomyLevel"]
        evidence = steps["outcome-measure"][0] and steps["decision-suite"][0]
        steps["autonomy-evidence"] = (level < 4 or evidence,
                                      f"level {level}" + ("" if level < 4 or evidence else
                                                          ", with no outcome measure or suite behind it"))
        out[did] = steps
    return out


def journey_gaps(root: Path = ROOT, today: date | None = None) -> tuple[list[str], list[str]]:
    """(errors, warnings): a gap with no waiver is an error; an expired waiver is a warning."""
    today = today or date.today()
    doc = _yaml(root, f"{PRODUCT}/journey.yaml")
    known = [s["id"] for s in doc["steps"]]
    errors, warnings = [], []
    for did, steps in journey(root).items():
        if list(steps) != known:
            errors.append(f"{did}: the journey and its checks disagree on the steps")
        for step, (done, detail) in steps.items():
            if done:
                continue
            w = next((w for w in doc.get("waivers", []) if w["decision"] == did and step in w["steps"]), None)
            if w is None:
                errors.append(f"{did}: {step}: {detail}, and nobody has waived it")
            elif date.fromisoformat(w["until"]) < today:
                warnings.append(f"{did}: {step}: the waiver {w['owner']} agreed ran out on {w['until']}")
    for w in doc.get("waivers", []):
        for step in w["steps"]:
            if step not in known:
                errors.append(f"waiver for {w['decision']} names {step}, which is not a journey step")
    return errors, warnings


# ====================================================================== the scorecard
def _attention_minutes(tasks: list[dict], case: str) -> float:
    """From first opening a task to answering it, summed over the case's tasks."""
    mine = [t for t in tasks if t.get("case") == case or t.get("task") in
            {x["task"] for x in tasks if x.get("case") == case}]
    total = 0.0
    for t in mine:
        if t["kind"] in ("approved", "rejected"):
            views = [v["at"] for v in mine if v["kind"] == "viewed" and v["task"] == t["task"] and v["at"] <= t["at"]]
            if views:
                total += (datetime.fromisoformat(t["at"]) - datetime.fromisoformat(min(views))).total_seconds() / 60
    return total


def scorecard(directory: Path, root: Path = ROOT) -> dict[str, dict]:
    d = Path(directory)
    rates = _yaml(root, f"{PRODUCT}/rates.yaml")
    contracts = load_contracts(root)
    journal = _yaml(root, f"{PRODUCT}/journey.yaml")
    needs = journal["autonomy"]["nextLevelNeeds"]
    tasks = _jsonl(d / "tasks.jsonl")
    usage = _jsonl(d / "models/usage.jsonl")
    got_outcomes = {o["case"]: o for o in _jsonl(d / "outcomes.jsonl")}
    steps = journey(root)
    out: dict[str, dict] = {}
    for did, c in sorted(contracts.items()):
        out[did] = {"decision": did, "owner": c["metadata"]["owner"], "autonomyLevel": c["spec"]["authority"]["autonomyLevel"],
                    "contract": c["metadata"]["version"], "cases": [], "journey": steps[did]}
    for case in cases_in(d):
        v = case_view(d, case)
        if v["state"] != "closed" or v["decision"] not in out:
            continue
        model_usd = sum(c["inputTokens"] * rates["models"].get(c["deployment"], {}).get("input", 0) / 1e6 +
                        c["outputTokens"] * rates["models"].get(c["deployment"], {}).get("output", 0) / 1e6
                        for c in usage if c.get("case") == case and c["outcome"] == "served")
        tokens = sum(c["inputTokens"] + c["outputTokens"] for c in usage if c.get("case") == case)
        minutes = _attention_minutes(tasks, case)
        actions = sum((e.get("result") or {}).get("freightCostUSD", 0) or 0 for e in v["rec"]["ledger"]
                      if e.get("outcome") == "committed" and e.get("caseId") == case)
        answered = [t for t in tasks if t["kind"] in ("approved", "rejected") and
                    t["task"] in {x["task"] for x in tasks if x.get("case") == case}]
        st = v["stamps"]
        mins = lambda a, b: (datetime.fromisoformat(st[b]) - datetime.fromisoformat(st[a])).total_seconds() / 60 \
            if a in st and b in st else None
        out[v["decision"]]["cases"].append({
            "case": case, "modelUSD": round(model_usd, 4), "tokens": tokens,
            "peopleUSD": round(minutes / 60 * rates["people"]["approverHour"], 2), "attentionMinutes": round(minutes, 1),
            "actionsUSD": actions, "runs": v["runs"],
            "approvals": len(answered), "rejections": sum(1 for t in answered if t["kind"] == "rejected"),
            "proposalMinutes": mins("change_observed", "first_proposal"),
            "decisionMinutes": mins("change_observed", "decision_made"),
            "outcome": got_outcomes.get(case, {}).get("verdict", "not measured")})
    for did, card in out.items():
        cs = card["cases"]
        n = len(cs)
        card["closed"] = n
        if n:
            for k in ("modelUSD", "peopleUSD", "actionsUSD", "tokens", "attentionMinutes", "decisionMinutes"):
                vals = [x[k] for x in cs if x[k] is not None]
                card[f"avg_{k}"] = round(sum(vals) / len(vals), 4) if vals else None
        kept = sum(1 for x in cs if x["outcome"] == "promise-kept")
        measured = sum(1 for x in cs if x["outcome"] != "not measured")
        answered = sum(x["approvals"] for x in cs)
        rejected = sum(x["rejections"] for x in cs)
        suite_ok = card["journey"]["decision-suite"][0]
        missing = []
        if n < needs["closedCases"]:
            missing.append(f"{n} of {needs['closedCases']} closed cases")
        if measured == 0 or kept / measured < needs["promiseKept"]:
            missing.append(f"outcomes held in {kept} of {measured}" if measured else "no outcomes measured")
        if answered and rejected / answered > needs["rejectionRate"]:
            missing.append(f"{rejected} of {answered} approvals were rejections")
        if needs["suitePassed"] and not suite_ok:
            missing.append("no passing decision suite")
        card["nextLevel"] = {"ready": not missing, "missing": missing}
        level = card["autonomyLevel"]
        tiers = _yaml(root, f"{PRODUCT}/support.yaml")["tiers"]
        card["support"] = next(t["name"] for t in tiers if level >= t["when"]["autonomyLevelAtLeast"])
    return out


def describe(card: dict) -> list[str]:
    lines = [f"{card['decision']}  contract {card['contract']}, autonomy level {card['autonomyLevel']}, "
             f"owner {card['owner']}, support {card['support']}"]
    if not card["closed"]:
        lines.append("  no closed cases in this run")
    else:
        verdicts: dict[str, int] = {}
        for x in card["cases"]:
            verdicts[x["outcome"]] = verdicts.get(x["outcome"], 0) + 1
        lines += [
            f"  closed cases     {card['closed']}; outcomes: " + ", ".join(f"{k} {v}" for k, v in sorted(verdicts.items())),
            f"  per decision     models ${card['avg_modelUSD']:.4f} ({card['avg_tokens']:,.0f} tokens); "
            f"people ${card['avg_peopleUSD']:,.2f} ({card['avg_attentionMinutes']:g} minutes of attention); "
            f"actions ${card['avg_actionsUSD']:,.0f}",
            f"  decision time    {card['avg_decisionMinutes']:g} minutes from change to decision"]
    gaps = [f"{k} ({d})" for k, (ok, d) in card["journey"].items() if not ok]
    lines.append("  journey          " + ("complete" if not gaps else "gaps: " + "; ".join(gaps)))
    nl = card["nextLevel"]
    lines.append(f"  next level       " + ("ready to propose" if nl["ready"] else "not yet: " + "; ".join(nl["missing"])))
    return lines


# ====================================================================== consumers and deprecations
def consumers(surface: str, name: str, root: Path = ROOT) -> list[str]:
    """Everything in the repository that depends on one platform surface."""
    contracts = load_contracts(root)
    agents = _yaml(root, "platform/agents/agents.yaml")["agents"]
    catalog = _yaml(root, "platform/models/catalog.yaml")
    triggers = _yaml(root, "platform/cases/triggers.yaml")
    out = []
    if surface == "capability":
        for did, c in sorted(contracts.items()):
            for t in c["spec"]["tools"]:
                if t["capability"] == name:
                    out.append(f"contract {did} {c['metadata']['version']} ({', '.join(t['classes'])})")
        for a, spec in sorted(agents.items()):
            for s in spec.get("skills", []):
                if name in s.get("reads", []) or name in json.dumps(s):
                    out.append(f"helper {a} skill {s['id']}")
    elif surface == "alias":
        out = [f"agent {a}" for a, spec in sorted(agents.items()) if spec.get("model") == name]
    elif surface == "deployment":
        for alias, spec in sorted(catalog["aliases"].items()):
            if any(r["deployment"] == name and r.get("weight", 1) > 0 for r in spec["routes"]):
                out.append(f"alias {alias} (route)")
            if name in spec.get("fallbacks", []):
                out.append(f"alias {alias} (fallback)")
    elif surface == "event":
        for t in triggers["triggers"]:
            if name in t["events"]:
                out.append(f"trigger for {t['decision']}")
        for v, spec in triggers["verifications"].items():
            if name in spec["types"]:
                out += [f"verification {v} for {did}" for did, c in sorted(contracts.items())
                        if c["spec"]["verification"]["event"] == v]
    elif surface == "skill":
        out = [f"agent {a}" for a, spec in sorted(agents.items()) if name in spec.get("delegates", [])]
    else:
        raise ValueError(f"unknown surface {surface}")
    return out


def deprecation_problems(root: Path = ROOT, today: date | None = None) -> tuple[list[str], list[str]]:
    today = today or date.today()
    doc = _yaml(root, f"{PRODUCT}/deprecations.yaml")
    notice = doc["policy"]["minimumNoticeDays"]
    errors, warnings = [], []
    for d in doc["deprecations"]:
        announced, remove = date.fromisoformat(d["announced"]), date.fromisoformat(d["removeAfter"])
        if (remove - announced).days < notice:
            errors.append(f"{d['surface']} {d['name']}: {(remove - announced).days} days' notice; the policy is {notice}")
        users = consumers(d["surface"], d["name"], root)
        if users and today > remove:
            errors.append(f"{d['surface']} {d['name']} was due to go on {d['removeAfter']} and is still used by "
                          + "; ".join(users))
        if d["surface"] == "deployment" and d.get("replacedBy"):
            from .evaluate import load_result
            for path in sorted((root / "platform/evals").glob("*.yaml")):
                meta = yaml.safe_load(path.read_text())["metadata"]
                ref = f"{meta['name']}@{meta['version']}"
                r = load_result(root, ref, d["replacedBy"])
                if not r or not r["passed"]:
                    warnings.append(f"deployment {d['name']}: its replacement {d['replacedBy']} has not passed "
                                    f"{ref}; it cannot take over yet")
    return errors, warnings


# ====================================================================== the product page
def render(directory: Path | None = None, root: Path = ROOT) -> str:
    slos = load_slos(root / "platform/observability/slos.yaml")["slos"]
    support = _yaml(root, f"{PRODUCT}/support.yaml")
    deps = _yaml(root, f"{PRODUCT}/deprecations.yaml")
    steps = _yaml(root, f"{PRODUCT}/journey.yaml")["steps"]
    lines = ["# Harrowquay for decision teams", "",
             "Generated by `make product` from the repository. Do not edit by hand.", "",
             "## What the platform promises", "", "| Service level | Objective | Owner |", "|---|---|---|"]
    lines += [f"| {s['name']}: {s.get('description', '')} | {s['objective']:.1%} | {s['owner']} |" for s in slos]
    lines += ["", "| Support tier | When | Hours | First response | Where |", "|---|---|---|---|---|"]
    lines += [f"| {t['name']} | autonomy level {t['when']['autonomyLevelAtLeast']} and above | {t['hours']} | "
              f"{t['respond']} | {t['channel']} |" for t in support["tiers"]]
    lines += ["", *[f"- {p}" for p in support["promises"]], "", "## Where each decision stands", ""]
    header = "| Decision | " + " | ".join(s["id"] for s in steps) + " |"
    lines += [header, "|---" * (len(steps) + 1) + "|"]
    for did, st in journey(root).items():
        lines.append(f"| {did} | " + " | ".join("done" if st[s["id"]][0] else "gap" for s in steps) + " |")
    lines += ["", "## What is changing", "", "| Surface | Replaced by | Announced | Removed after | Used by |",
              "|---|---|---|---|---|"]
    for d in deps["deprecations"]:
        lines.append(f"| {d['surface']} {d['name']} | {d.get('replacedBy', '-')} | {d['announced']} | "
                     f"{d['removeAfter']} | {'; '.join(consumers(d['surface'], d['name'], root)) or 'nothing'} |")
    return "\n".join(lines) + "\n"


def check(root: Path = ROOT, today: date | None = None) -> tuple[list[str], list[str]]:
    errors, warnings = journey_gaps(root, today)
    e2, w2 = deprecation_problems(root, today)
    errors += e2
    warnings += w2
    rates = _yaml(root, f"{PRODUCT}/rates.yaml")
    catalog = _yaml(root, "platform/models/catalog.yaml")
    for dep in catalog["deployments"]:
        if dep not in rates["models"]:
            errors.append(f"deployment {dep} has no rate, so decisions it serves cannot be priced")
    page = root / "docs/product.md"
    if page.exists() and page.read_text() != render(root=root):
        errors.append("docs/product.md is out of date: run make product")
    return errors, warnings


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.product")
    parser.add_argument("command", choices=["journey", "scorecard", "consumers", "render", "check"])
    parser.add_argument("args", nargs="*")
    a = parser.parse_args(argv)
    if a.command == "journey":
        for did, steps in journey().items():
            print(did)
            for step, (ok, detail) in steps.items():
                print(f"  {'done' if ok else 'GAP '}  {step:<18} {detail}")
        return 0
    if a.command == "scorecard":
        for card in scorecard(Path(a.args[0])).values():
            print("\n".join(describe(card)))
        return 0
    if a.command == "consumers":
        users = consumers(a.args[0], a.args[1])
        print("\n".join(users) if users else "nothing in the repository uses it")
        return 0
    if a.command == "render":
        (ROOT / "docs/product.md").write_text(render())
        print("wrote docs/product.md")
        return 0
    errors, warnings = check()
    for w in warnings:
        print(f"WARN  {w}")
    for e in errors:
        print(f"FAIL  {e}")
    if not errors:
        print("ok    every journey gap is waived; deprecations give the notice the policy asks; every deployment has a rate")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
