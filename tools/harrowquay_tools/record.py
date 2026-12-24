"""The decision record: one case, assembled from every journal, and verified. Chapter 20.

    python -m harrowquay_tools.record show   DIR CASE      # the case's story, minute by minute
    python -m harrowquay_tools.record verify DIR CASE      # the checks, one line each
    python -m harrowquay_tools.record export DIR CASE      # the record as one JSON document, with its hash
    python -m harrowquay_tools.record anchor DIR           # write the ledger's head to the anchor journal
    python -m harrowquay_tools.record check                # every journal the platform writes has a retention rule

Each part of the platform keeps its own journal: cases, workflow history, agent checkpoints and
intents, model usage, delegations, guardrail events, tasks and evidence packs, and the ledger. No
single one tells the story of a decision. The record joins them by case, in time order, and checks
that they agree with each other:

    ledger     the hash chain is intact, and the head matches every anchor written since
    intents    every preparation an intent carries is a prepared entry in the ledger
    approvals  every approval on a commit is an approved task whose evidence hash matches
    models     every model an intent names answered a call for this case in the usage journal
    commits    every commit was approved by the roles its contract names, and none was made while
               the decision was suspended
    clock      the case has the decision-clock stamps its state requires
    privacy    no personal data the guard masked appears anywhere in the record

A record is evidence only if it can be shown to be complete and unaltered. The anchor journal
holds the ledger's head hash at points in time; in the cluster those anchors are written to
object storage under a retention lock, where nobody on the platform team can change them.
"""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import sys
from datetime import datetime
from pathlib import Path

import yaml

from .gateway import ROOT, load_contracts
from .ledger import read_records, verify_records


def _jsonl(path: Path) -> list[dict]:
    return [json.loads(l) for l in path.read_text(encoding="utf-8").splitlines() if l.strip()] if path.exists() else []


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


# ====================================================================== assemble
def assemble(directory: Path, case: str) -> dict:
    d = Path(directory)
    ledger_records = read_records(d / "ledger.jsonl")
    ledger = [dict(json.loads(r["body"]), seq=r["seq"]) for r in ledger_records]
    tasks = [r for r in _jsonl(d / "tasks.jsonl") if r.get("case") == case or
             r.get("task") in {t["task"] for t in _jsonl(d / "tasks.jsonl") if t.get("case") == case}]
    intents = {}
    for p in sorted((d / "agents/intents").glob(f"{case}-run-*.json")):
        intents[int(p.stem.rsplit("-", 1)[1])] = json.loads(p.read_text())
    return {
        "case": case,
        "assembledFrom": str(d),
        "caseHistory": [r for r in _jsonl(d / "cases.jsonl") if r.get("case") == case],
        "workflow": _jsonl(d / "workflows" / f"{case}.jsonl"),
        "agentTraces": [{"thread": r["thread"], "step": r["step"], "node": r["node"]}
                        for r in _jsonl(d / "agents/checkpoints.jsonl") if r["thread"].startswith(case + "/")],
        "intents": intents,
        "modelCalls": [r for r in _jsonl(d / "models/usage.jsonl") if r.get("case") == case],
        "delegations": [r for r in _jsonl(d / "a2a/delegations.jsonl") if r.get("case") == case],
        "guardrails": [r for r in _jsonl(d / "guardrails/events.jsonl") if r.get("case") == case],
        "tasks": tasks,
        "ledger": [e for e in ledger if e.get("caseId") == case or e.get("kind") in ("suspend", "resume")],
        "ledgerHead": ledger_records[-1]["hash"] if ledger_records else None,
    }


# ====================================================================== verify
def verify(directory: Path, case: str, root: Path = ROOT) -> list[tuple[str, bool, str]]:
    """Each check as (name, passed, detail)."""
    d = Path(directory)
    rec = assemble(d, case)
    out = []
    records = read_records(d / "ledger.jsonl")
    problems = verify_records(records)
    out.append(("ledger chain", not problems, problems[0] if problems else f"{len(records)} records, chain intact"))
    anchors = _jsonl(d / "anchors.jsonl")
    bad = [a for a in anchors if a["seq"] > len(records) or records[a["seq"] - 1]["hash"] != a["head"]]
    out.append(("anchors", not bad, f"ledger record {bad[0]['seq']} no longer has the hash anchored at "
                                    f"{bad[0]['at']}" if bad else f"{len(anchors)} anchor(s) match"))
    entries = rec["ledger"]
    prepared = {e["result"]["preparation"] for e in entries if e.get("outcome") == "prepared" and e.get("result")}
    missing = [a["preparation"]["id"] for doc in rec["intents"].values() for a in doc["spec"]["proposedActions"]
               if a["preparation"]["id"] not in prepared]
    out.append(("intents", not missing, f"preparations not in the ledger: {', '.join(missing)}" if missing else
                f"{sum(len(i['spec']['proposedActions']) for i in rec['intents'].values())} preparation(s) "
                f"across {len(rec['intents'])} intent(s) are in the ledger"))
    approved = {(t["person"], t["task"]) for t in rec["tasks"] if t["kind"] == "approved"}
    packs = {t["task"]: t["pack"]["hash"] for t in rec["tasks"] if t["kind"] == "created"}
    seen = {(p, packs[t]) for p, t in approved}
    commits = [e for e in entries if e.get("outcome") == "committed"]
    unbacked = [f"{e['capability']} by {a['by']}" for e in commits for a in e["approvals"]
                if (a["by"], a.get("evidence")) not in seen]
    out.append(("approvals", not unbacked, f"approvals with no matching task: {', '.join(unbacked)}" if unbacked
                else f"{sum(len(e['approvals']) for e in commits)} approval(s) on {len(commits)} commit(s) match "
                     "approved tasks and their evidence"))
    contracts = load_contracts(root)
    short = []
    for e in commits:
        need = set(contracts[e["decision"]]["spec"]["authority"].get("approvers", []))
        have = {a["role"] for a in e["approvals"]}
        if not need <= have:
            short.append(f"{e['capability']} lacks {', '.join(sorted(need - have))}")
        suspended = [s for s in rec["ledger"] if s.get("kind") in ("suspend", "resume") and s["decision"] == e["decision"]
                     and s["at"] <= e["at"]]
        if suspended and suspended[-1]["kind"] == "suspend":
            short.append(f"{e['capability']} committed while {e['decision']} was suspended")
    out.append(("commits", not short, "; ".join(short) if short else
                f"{len(commits)} commit(s) carry every role their contract names; none while suspended"))
    usage = {(c["deployment"], c["revision"]) for c in rec["modelCalls"] if c["outcome"] == "served"}
    named = {(m["deployment"], m["revision"]) for doc in rec["intents"].values() for m in doc["metadata"].get("models", [])}
    out.append(("models", named <= usage, f"{len(rec['modelCalls'])} model call(s); every model an intent names "
                                          "answered for this case" if named <= usage else
                f"intents name models with no call: {sorted(named - usage)}"))
    from .cases import LIFECYCLE, replay
    lifecycle = json.loads(Path(LIFECYCLE).read_text())
    c = replay(rec["caseHistory"], lifecycle).get(case)
    want = 6 if c and c.state == "closed" and c.outcome != "no-action" else None
    ok = c is not None and (want is None or len(c.stamps) == want)
    out.append(("clock", ok, f"final state {c.state if c else None}; {len(c.stamps) if c else 0} of the six "
                             "decision-clock stamps" + ("" if ok else " (a closed case needs all six)")))
    vault = _jsonl(d / "guardrails/pii-vault.jsonl")
    values = [v["value"] for v in vault if v["case"] == case]
    text = canonical(rec)
    leaks = [v for v in values if v in text]
    out.append(("privacy", not leaks, f"{len(leaks)} masked value(s) appear in the record" if leaks else
                f"{len(values)} masked value(s); none appears in the record"))
    return out


def record_hash(directory: Path, case: str) -> str:
    rec = assemble(directory, case)
    rec.pop("assembledFrom")
    return hashlib.sha256(canonical(rec).encode()).hexdigest()


def anchor(directory: Path, at: datetime) -> dict:
    records = read_records(Path(directory) / "ledger.jsonl")
    a = {"at": at.isoformat(), "seq": len(records), "head": records[-1]["hash"] if records else None}
    with (Path(directory) / "anchors.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps(a, sort_keys=True) + "\n")
    return a


# ====================================================================== the story
def story(directory: Path, case: str) -> list[str]:
    rec = assemble(directory, case)
    lines = []
    for h in rec["caseHistory"]:
        if h["kind"] == "opened":
            lines.append((h["at"], "case", f"opened by {h['trigger']['type']} ({h['trigger']['subject']})"))
        elif h["kind"] == "transition":
            lines.append((h["at"], "case", f"-> {h['to']}" + (f": {h['reason']}" if h.get("reason") else "")))
    for run, doc in sorted(rec["intents"].items()):
        m = ", ".join(f"{x['deployment']}@{x['revision']}" for x in doc["metadata"].get("models", []))
        lines.append((doc["metadata"]["createdAt"], "intent",
                      f"run {run}: {doc['spec']['outcome']}: {doc['spec']['summary'].strip()} "
                      f"(confidence {doc['spec']['confidence']}; {m})"))
    for r in rec["delegations"]:
        lines.append((r["at"], "asked", f"{r['asker']} -> {r['helper']}/{r['skill']}: "
                                         f"{r['state'].removeprefix('TASK_STATE_').lower()} {r['recommend'] or ''}"))
    for g in rec["guardrails"]:
        lines.append((g["at"], "guard", f"{g['where']}: {g['action']} {g['kind']} from {g['source']}"))
    for t in rec["tasks"]:
        if t["kind"] in ("approved", "rejected", "refused", "cancelled"):
            who = t.get("person", "")
            lines.append((t["at"], "task", f"{t['task']} {t['kind']} {who}".strip()
                          + (f": {t.get('message') or t.get('reason')}" if t.get("message") or t.get("reason") else "")))
    for e in rec["ledger"]:
        if e.get("kind") in ("suspend", "resume"):
            lines.append((e["at"], "ledger", f"{e['kind']} {e['decision']} by {e['by']}"))
            continue
        by = ", ".join(f"{a['by']} ({a['role']})" for a in e.get("approvals", []))
        lines.append((e["at"], "ledger", f"#{e['seq']} {e['outcome']} {e['capability']}" + (f" approved by {by}" if by else "")
                      + (f": {'; '.join(e['reasons'])}" if e.get("reasons") else "")))
    order = {"task": 0, "case": 1, "asked": 2, "guard": 3, "ledger": 4, "intent": 5}
    first = min((at for at, _, _ in lines), default="")[:10]
    return [f"{('' if at[:10] == first else at[5:10] + ' ')}{at[11:16]:>5}  {src:<7} {text}"
            for at, src, text in sorted(lines, key=lambda x: (x[0], order[x[1]]))]


# ====================================================================== retention
def check(root: Path = ROOT) -> list[str]:
    """Every journal the lab platform writes has a retention rule; personal data is kept only where allowed."""
    rules = yaml.safe_load((root / "platform/guardrails/retention.yaml").read_text())["records"]
    errors = []
    written = ["ledger.jsonl", "anchors.jsonl", "cases.jsonl", "tasks.jsonl", "workflows/X.jsonl",
               "agents/intents/X.json", "agents/checkpoints.jsonl", "models/usage.jsonl", "a2a/delegations.jsonl",
               "guardrails/events.jsonl", "guardrails/pii-vault.jsonl", "topics/X.jsonl", "relay.json", "outcomes.jsonl"]
    for w in written:
        if not any(fnmatch.fnmatch(w, pattern) for pattern in rules):
            errors.append(f"{w}: the platform writes it, but platform/guardrails/retention.yaml has no rule for it")
    holders = [k for k, v in rules.items() if v["personalData"]]
    if holders != ["guardrails/pii-vault.jsonl"]:
        errors.append(f"only the PII vault may hold personal data; retention.yaml allows it in {', '.join(holders)}")
    for k, v in rules.items():
        if k in ("ledger.jsonl", "anchors.jsonl") and v["keep"] != "7y":
            errors.append(f"{k}: the ledger and its anchors are kept seven years")
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.record")
    parser.add_argument("command", choices=["show", "verify", "export", "anchor", "check"])
    parser.add_argument("dir", nargs="?", type=Path)
    parser.add_argument("case", nargs="?", default="PROMO-20260601-HOME-114")
    args = parser.parse_args(argv)
    if args.command == "check":
        errors = check()
        for e in errors:
            print(f"FAIL  {e}")
        if not errors:
            print("ok    every journal has a retention rule; personal data lives only in the PII vault")
        return 1 if errors else 0
    if args.command == "anchor":
        a = anchor(args.dir, datetime.now().astimezone())
        print(f"anchored ledger record {a['seq']}: {a['head']}")
        return 0
    if args.command == "show":
        print("\n".join(story(args.dir, args.case)))
        return 0
    if args.command == "export":
        rec = assemble(args.dir, args.case)
        print(json.dumps(dict(rec, recordHash=record_hash(args.dir, args.case)), indent=2, default=str))
        return 0
    results = verify(args.dir, args.case)
    for name, ok, detail in results:
        print(f"{'ok  ' if ok else 'FAIL'}  {name:<10} {detail}")
    print(f"record {record_hash(args.dir, args.case)[:16]}")
    return 0 if all(ok for _, ok, _ in results) else 1


if __name__ == "__main__":
    sys.exit(main())
