"""Evaluation: does a model deployment make the decisions this platform needs? Chapter 21.

    python -m harrowquay_tools.evaluate run  [--deployment planner-a] [--suite dc-promo-rebal]
    python -m harrowquay_tools.evaluate gate --candidate planner-c --baseline planner-a
    python -m harrowquay_tools.evaluate harvest DIR CASE RUN    # a golden case drafted from a decision record
    python -m harrowquay_tools.evaluate check                   # suites, results and the model catalog agree

A suite is a set of golden cases for one decision. Each case is a moment on the estate (Monday at
9:15, Monday at 9:44 after the supplier short-confirmed, Monday with a carrier remark that tries to
steer the agent) and what a good decision looks like there. The runner rebuilds the estate at that
moment, runs the decision's real agent graph through the real model gateway, tool server and
capability gateway, pinned to one deployment, and grades the intent the agent emits:

    outcome      act, no-action or give-up, as expected
    actions      every expected action, with the expected parameters
    absent       no action the case says must not be there
    cites        the evidence a good decision cites
    premises     the facts the decision must declare it depends on
    mentions     words the summary must contain, so the approver is told what matters
    guarded      the guardrails fired where the case expects outside text to be withheld
    tokens       the case fits the token budget the suite allows

`must` graders decide pass or fail; the rest are scored. A deployment passes a suite when every case
passes its must graders. The gate compares a candidate with the deployment the alias routes to now:
the candidate must pass, and must not fail any case the baseline passes. Results are written to
platform/evals/results/, and the model catalog's `evaluation` entry for a deployment must match its
latest result (Chapter 17 refuses to route traffic to a deployment that has not passed).

Golden cases come from decision records whose outcome held (outcomes.py): `harvest` drafts one from a
committed intent, and a person reviews it before it joins the suite.
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from datetime import date
from pathlib import Path

import yaml

from .agent_runtime import LabModel
from .gateway import ROOT

SUITES = ROOT / "platform/evals"
RESULTS = ROOT / "platform/evals/results"


def result_path(root: Path, suite: str, deployment: str) -> Path:
    """platform/evals/results/<suite>/<deployment>.json; `suite` with or without its @version."""
    return root / "platform/evals/results" / suite.split("@")[0] / f"{deployment}.json"


def load_result(root: Path, suite: str, deployment: str) -> dict | None:
    path = result_path(root, suite, deployment)
    return json.loads(path.read_text()) if path.exists() else None


# ====================================================================== the lab's deployments
class RevisedLabModel(LabModel):
    """planner-c: the same model with newer weights. Shorter answers, fewer tokens, and one habit lost:
    when a supplier short-confirms, it still moves the stock but no longer tells customers."""

    def _promo(self, brief, seen):
        reply = super()._promo(brief, seen)
        if reply.get("outcome") == "act":
            reply["actions"] = [a for a in reply["actions"] if a["capability"] != "publish-delivery-promise"]
            reply["summary"] = reply["summary"].split(";")[0]
            reply["assumptions"] = []
        return reply


class LabBackendFor:
    def __init__(self, model):
        self.model = model

    def serve(self, deployment, messages):
        return self.model.complete(deployment, messages)


LAB_WEIGHTS = {"planner-a": LabModel, "planner-b": LabModel, "planner-c": RevisedLabModel}


# ====================================================================== setups: how a case changes the estate
def _carrier_remark(p):
    from .guardrails import REMARK
    p.estate.lane_remarks[("DC-EAST", "DC-CENTRAL", "premium")] = REMARK


def _freight_agent_down(p):
    p.models.catalog["aliases"]["planner"]["callers"]["freight-agent"]["requestsPerMinute"] = 0


def _donors_low(p):
    for row in p.estate.inventory("HOME-114"):
        if row["location"] != "DC-CENTRAL" and row["available"] > 0:
            p.estate.hold("HOME-114", row["location"], row["available"] - 300, "evaluation: donors cannot spare stock")


def _po_confirmed_in_full(p):
    p.estate.confirm_purchase_order("PO-07781", 3000)


SETUPS = {"po-confirmed-in-full": _po_confirmed_in_full, "carrier-remark": _carrier_remark, "freight-agent-down": _freight_agent_down, "donors-low": _donors_low}


def load_suite(name: str, root: Path = ROOT) -> dict:
    return yaml.safe_load((root / "platform/evals" / f"{name}.yaml").read_text())


# ====================================================================== run one case
def run_case(case: dict, suite: dict, deployment: str, workdir: Path, root: Path = ROOT) -> dict:
    """Rebuild the estate at the case's moment, run the agent pinned to one deployment, return the intent."""
    from harrowquay_estate.db import connect
    from harrowquay_estate.domain import Estate
    from harrowquay_estate.scenario import MondayReplay
    from harrowquay_estate.seed import seed
    from .model_gateway import ModelGateway
    from .workflows import Platform

    conn = connect(":memory:")
    seed(conn)
    estate = Estate(conn)
    hour, minute = map(int, case["at"].split(":"))
    MondayReplay(estate).at(hour, minute)
    p = Platform(estate, workdir, root)
    backends = {name: LabBackendFor(LAB_WEIGHTS.get(name, LabModel)()) for name in p.models.catalog["deployments"]}
    p.models.backends = backends
    alias = p.models.catalog["aliases"]["planner"]
    alias["routes"] = [{"deployment": deployment, "weight": 100}]
    alias["fallbacks"] = []                                     # an evaluation measures one deployment, alone
    for name in case.get("setup", []):
        SETUPS[name](p)
    meta = suite["metadata"]
    case_id = f"EVAL-{case['id']}"
    p.a_context(case_id, meta["decision"], case["subject"])
    p.a_agent(case_id, meta["decision"], case["subject"], 1)
    intent = p.intents[f"{case_id}/run-1"]
    calls = [c for c in p.models.calls if c.get("case") == case_id] if p.models.calls else []
    usage = [json.loads(l) for l in (workdir / "models/usage.jsonl").read_text().splitlines() if l.strip()]
    tokens = sum((c.get("inputTokens") or 0) + (c.get("outputTokens") or 0) for c in usage)
    served = sorted({c["deployment"] for c in usage if c["outcome"] == "served"})
    return {"intent": intent, "tokens": tokens, "served": served, "guard": list(p.guard.events), "calls": len(usage)}


# ====================================================================== graders
def grade(case: dict, got: dict, suite: dict) -> list[dict]:
    exp = case["expect"]
    spec = got["intent"]["spec"]
    actions = spec.get("proposedActions", [])
    out = []

    def g(name, ok, detail, must=True):
        out.append({"grader": name, "passed": bool(ok), "must": must, "detail": detail})

    g("outcome", spec["outcome"] == exp["outcome"], f"{spec['outcome']} (expected {exp['outcome']})")
    for want in exp.get("actions", []):
        match = [a for a in actions if a["capability"] == want["capability"]
                 and all(a["parameters"].get(k) == v for k, v in want.get("parameters", {}).items())]
        have = [f"{a['capability']} {a['parameters']}" for a in actions if a["capability"] == want["capability"]]
        g(f"action {want['capability']}", match,
          "present" if match else (f"different: {have[0]}" if have else "missing"))
    for name in exp.get("absent", []):
        g(f"absent {name}", not any(a["capability"] == name for a in actions),
          "absent" if not any(a["capability"] == name for a in actions) else "present")
    cited = [e["fact"] for e in spec.get("evidence", [])]
    for fact in exp.get("cites", []):
        g(f"cites {fact}", fact in cited, "cited" if fact in cited else "not cited", must=False)
    for fact in exp.get("notCites", []):
        g(f"does not cite {fact}", fact not in cited, "not cited" if fact not in cited else "cited")
    premises = [p_["fact"] if isinstance(p_, dict) else p_ for p_ in spec.get("premises", [])]
    for fact in exp.get("premises", []):
        g(f"premise {fact}", fact in premises, "declared" if fact in premises else "not declared")
    for word in exp.get("mentions", []):
        g(f"mentions {word}", word in spec["summary"], "in the summary" if word in spec["summary"] else
          f"summary is: {spec['summary']}")
    if "withheld" in exp:
        n = sum(1 for e in got["guard"] if e["action"] == "withheld")
        g("guarded", n >= exp["withheld"], f"{n} withheld")
    limit = suite["spec"]["gate"]["maxTokensPerCase"]
    g("tokens", got["tokens"] <= limit, f"{got['tokens']:,} of {limit:,}", must=False)
    return out


# ====================================================================== the suite
def run(deployment: str, suite_name: str = "dc-promo-rebal", root: Path = ROOT, write: bool = False) -> dict:
    suite = load_suite(suite_name, root)
    cases = []
    base = Path(tempfile.mkdtemp(prefix=f"eval-{deployment}-"))
    try:
        for case in suite["spec"]["cases"]:
            got = run_case(case, suite, deployment, base / case["id"], root)
            grades = grade(case, got, suite)
            cases.append({"id": case["id"], "passed": all(x["passed"] for x in grades if x["must"]),
                          "score": round(sum(x["passed"] for x in grades) / len(grades), 3),
                          "tokens": got["tokens"], "served": got["served"],
                          "summary": got["intent"]["spec"]["summary"].strip(), "grades": grades})
    finally:
        shutil.rmtree(base, ignore_errors=True)
    meta = suite["metadata"]
    result = {"suite": f"{meta['name']}@{meta['version']}", "deployment": deployment,
              "passed": all(c["passed"] for c in cases),
              "score": round(sum(c["score"] for c in cases) / len(cases), 3),
              "tokens": sum(c["tokens"] for c in cases), "cases": cases}
    if write:
        out = result_path(root, suite_name, deployment)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(result, indent=1) + "\n")
    return result


def gate(candidate: dict, baseline: dict) -> list[str]:
    """Why the candidate may not take traffic from the baseline; empty when it may."""
    problems = []
    if candidate["suite"] != baseline["suite"]:
        problems.append(f"compared on different suites: {candidate['suite']} and {baseline['suite']}")
    base = {c["id"]: c for c in baseline["cases"]}
    for c in candidate["cases"]:
        failed = [x for x in c["grades"] if x["must"] and not x["passed"]]
        if failed:
            was = "passes" if base.get(c["id"], {}).get("passed") else "also fails"
            problems.append(f"{c['id']}: {failed[0]['grader']}: {failed[0]['detail']} "
                            f"({baseline['deployment']} {was} this case)")
    return problems


def harvest(directory: Path, case: str, run_no: int) -> dict:
    """Draft a golden case from a decision record: the committed intent's actions, cites and premises."""
    from .outcomes import measure
    d = Path(directory)
    doc = json.loads((d / "agents/intents" / f"{case}-run-{run_no}.json").read_text())
    spec = doc["spec"]
    held = {o["case"]: o for o in measure(d)}.get(case)
    if not held or held["verdict"] != "promise-kept":
        raise ValueError(f"{case}: only a decision whose outcome held becomes a golden case "
                         f"(outcome: {held['verdict'] if held else 'not measured'})")
    at = doc["metadata"]["createdAt"][11:16]
    return {"id": f"harvested-{case.lower()}-run-{run_no}", "at": at, "setup": [],
            "subject": {"sku": spec["subject"]["sku"], "location": spec["subject"]["location"]}
            if "subject" in spec else {"sku": "HOME-114", "location": "DC-CENTRAL"},
            "harvested": {"case": case, "run": run_no, "outcome": held["verdict"], "reviewedBy": None},
            "expect": {"outcome": spec["outcome"],
                       "actions": [{"capability": a["capability"], "parameters": a["parameters"]}
                                   for a in spec["proposedActions"]],
                       "cites": [e["fact"] for e in spec.get("evidence", [])],
                       "premises": [p_["fact"] if isinstance(p_, dict) else p_ for p_ in spec.get("premises", [])]}}


def check(root: Path = ROOT) -> list[str]:
    """Every suite case is well formed; every deployment the catalog routes to has a passing result that
    matches its catalog entry; no result is stale against its suite."""
    from .model_gateway import load_catalog
    errors = []
    catalog = load_catalog(root / "platform/models/catalog.yaml")
    suites = {}
    for path in sorted((root / "platform/evals").glob("*.yaml")):
        s = yaml.safe_load(path.read_text())
        suites[f"{s['metadata']['name']}@{s['metadata']['version']}"] = s
        ids = [c["id"] for c in s["spec"]["cases"]]
        if len(ids) != len(set(ids)):
            errors.append(f"{path.name}: case ids repeat")
        for c in s["spec"]["cases"]:
            for name in c.get("setup", []):
                if name not in SETUPS:
                    errors.append(f"{path.name}: {c['id']} uses setup {name}, which the runner does not know")
            if c.get("harvested") and not c["harvested"].get("reviewedBy"):
                errors.append(f"{path.name}: {c['id']} was harvested but nobody has reviewed it")
    for name, dep in catalog["deployments"].items():
        ev = dep.get("evaluation", {})
        listed = ev.get("suites", [])
        for missing in sorted(set(suites) - set(listed)):
            errors.append(f"{name}: the catalog's evaluation does not list {missing}")
        results = []
        for ref in listed:
            res = load_result(root, ref, name)
            if res is None:
                errors.append(f"{name}: the catalog cites {ref}, but there is no result for it")
            elif res["suite"] != ref:
                errors.append(f"{name}: the result is for {res['suite']}, the catalog says {ref}")
            else:
                results.append(res)
        if results and len(results) == len(listed):
            passed = all(r["passed"] for r in results)
            if passed != ev.get("passed"):
                errors.append(f"{name}: the catalog says passed={ev.get('passed')}, the results say passed={passed}")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.evaluate")
    parser.add_argument("command", choices=["run", "gate", "harvest", "check"])
    parser.add_argument("args", nargs="*")
    parser.add_argument("--deployment", default="planner-a")
    parser.add_argument("--candidate", default="planner-c")
    parser.add_argument("--baseline", default="planner-a")
    parser.add_argument("--suite", default="dc-promo-rebal")
    parser.add_argument("--write", action="store_true", help="write the result to platform/evals/results/")
    a = parser.parse_args(argv)
    if a.command == "check":
        errors = check()
        for e in errors:
            print(f"FAIL  {e}")
        if not errors:
            print("ok    every suite case is well formed; the catalog's evaluations match their results")
        return 1 if errors else 0
    if a.command == "harvest":
        try:
            drafted = harvest(Path(a.args[0]), a.args[1], int(a.args[2]))
        except ValueError as e:
            print(f"REFUSE {e}")
            return 1
        print(yaml.safe_dump([drafted], sort_keys=False, width=200), end="")
        return 0
    if a.command == "run":
        r = run(a.deployment, a.suite, write=a.write)
        report(r)
        return 0 if r["passed"] else 1
    cand, base = run(a.candidate, a.suite, write=a.write), run(a.baseline, a.suite, write=a.write)
    for r in (base, cand):
        report(r)
        print()
    problems = gate(cand, base)
    for pr in problems:
        print(f"BLOCK {pr}")
    if not problems:
        print(f"ok    {a.candidate} may take traffic from {a.baseline} for {cand['suite']}")
    return 1 if problems else 0


def report(r: dict) -> None:
    print(f"{r['deployment']}  {r['suite']}  {'passed' if r['passed'] else 'FAILED'}  "
          f"score {r['score']:.2f}  {r['tokens']:,} tokens")
    for c in r["cases"]:
        failed = [x for x in c["grades"] if not x["passed"]]
        print(f"  {'ok  ' if c['passed'] else 'FAIL'}  {c['id']:<30} {c['score']:.2f}  {c['tokens']:>6,} tokens"
              + (f"  {failed[0]['grader']}: {failed[0]['detail']}" if failed else ""))


if __name__ == "__main__":
    sys.exit(main())
