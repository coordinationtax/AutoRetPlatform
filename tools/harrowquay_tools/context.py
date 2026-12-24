"""The context service: assembles the facts a decision needs, each saying how far to trust it.

    python -m harrowquay_tools.context replay --assemble-at 08:25 --revalidate-at 09:05

A context package holds facts, never opinions. Every fact names its source, the truth it comes
from (Chapter 7), the moment it was true (asOf), its maximum age and its confidence. The service
also computes the policy context the gateway checks against a contract's minimums, for example
inventoryConfidence, from the facts that feed it. A fact that is too old counts as no fact.

Facts come from four kinds of retrieval, chosen by the fact's question type:

    current-state   a live read of the system of record (through the gateway's read class)
    history         named measures from the semantic layer, bounded by the decision's clock
    identity        the product master
    guidance        approved reference documents, ranked by BM25

The catalog is platform/data/facts.yaml. A fact that is not in it cannot be served.
"""

from __future__ import annotations

import argparse
import math
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

import yaml

from .durations import parse_duration

ROOT = Path(__file__).resolve().parents[2]
FACTS = ROOT / "platform/data/facts.yaml"
REFERENCE = ROOT / "data/reference"
TRUTH_OF = {"current-state": "transactional", "history": "analytical", "identity": "master",
            "guidance": "reference"}


class ContextError(Exception):
    pass


def load_catalog(path: Path = FACTS) -> dict:
    catalog = yaml.safe_load(path.read_text(encoding="utf-8"))
    return {f["name"]: f for f in catalog["facts"]} | {"_types": catalog["questionTypes"]}


@dataclass
class Fact:
    fact: str
    questionType: str
    subject: dict
    value: object
    source: str
    asOf: datetime
    maxAge: timedelta
    confidence: float
    notes: list[str] = field(default_factory=list)

    @property
    def truth(self) -> str:
        return TRUTH_OF[self.questionType]

    def age(self, at: datetime) -> timedelta:
        return at - self.asOf

    def fresh(self, at: datetime) -> bool:
        return self.age(at) <= self.maxAge

    def as_dict(self, at: datetime) -> dict:
        d = {"fact": self.fact, "truth": self.truth, "subject": self.subject, "value": self.value,
             "source": self.source, "asOf": self.asOf.isoformat(), "maxAge": _iso(self.maxAge),
             "ageMinutes": round(self.age(at).total_seconds() / 60, 1), "fresh": self.fresh(at),
             "confidence": round(self.confidence, 3)}
        if self.notes:
            d["notes"] = self.notes
        return d


def _iso(delta: timedelta) -> str:
    minutes = int(delta.total_seconds() // 60)
    if minutes % 1440 == 0:
        return f"P{minutes // 1440}D"
    return f"PT{minutes // 60}H" if minutes % 60 == 0 else f"PT{minutes}M"


@dataclass
class Package:
    case_id: str
    decision: dict                # the decision contract
    assembled_at: datetime
    facts: list[Fact]
    gaps: list[str]
    notes: list[dict] = field(default_factory=list)   # agent memory, never facts
    position: int = 0             # the outbox position when the package was assembled

    def policy_context(self, at: datetime | None = None, catalog: dict | None = None) -> dict:
        """What the gateway checks: the lowest confidence among the facts feeding each minimum.
        A stale fact feeds zero, so a stale package can never meet a minimum."""
        at = at or self.assembled_at
        catalog = catalog or load_catalog()
        out: dict[str, float] = {}
        for f in self.facts:
            feeds = catalog[f.fact].get("feeds")
            if feeds:
                value = f.confidence if f.fresh(at) else 0.0
                out[feeds] = min(out.get(feeds, 1.0), value)
        return {k: round(v, 3) for k, v in out.items()}

    def minimums(self, at: datetime | None = None) -> list[dict]:
        context = self.policy_context(at)
        return [{"name": name, "required": required, "actual": context.get(name),
                 "met": context.get(name) is not None and context[name] >= required}
                for name, required in self.decision["spec"].get("contextMinimums", {}).items()]

    def complete(self, at: datetime | None = None) -> bool:
        return not self.gaps and all(m["met"] for m in self.minimums(at))

    def as_dict(self, at: datetime | None = None) -> dict:
        at = at or self.assembled_at
        return {
            "apiVersion": "harrowquay.platform/v1", "kind": "ContextPackage",
            "metadata": {"caseId": self.case_id, "decision": self.decision["metadata"]["id"],
                         "contractVersion": self.decision["metadata"]["version"],
                         "requirement": self.decision["metadata"]["requirement"],
                         "assembledAt": self.assembled_at.isoformat(), "readAt": at.isoformat()},
            "spec": {"facts": [f.as_dict(at) for f in self.facts],
                     "policyContext": self.policy_context(at),
                     "minimums": self.minimums(at), "gaps": self.gaps,
                     "complete": self.complete(at), "notes": self.notes},
        }


# ------------------------------------------------------------------ reference documents
def tokenize(text: str) -> list[str]:
    return re.findall(r"[a-z0-9]+(?:-[a-z0-9]+)*", text.lower())


def load_documents(directory: Path = REFERENCE) -> list[dict]:
    docs = []
    for path in sorted(directory.glob("*.md")):
        _, front, body = path.read_text(encoding="utf-8").split("---", 2)
        meta = yaml.safe_load(front)
        for i, passage in enumerate(p.strip() for p in body.strip().split("\n\n")):
            docs.append({"document": path.name, "passage": i + 1, "text": " ".join(passage.split()), **meta})
    return docs


def bm25(query: str, passages: list[dict], k1: float = 1.5, b: float = 0.75) -> list[tuple[float, dict]]:
    """Okapi BM25 over passages: small, deterministic and good enough for a short library."""
    docs = [tokenize(p["text"]) for p in passages]
    if not docs:
        return []
    avg = sum(map(len, docs)) / len(docs)
    terms = set(tokenize(query))
    df = {t: sum(t in d for d in docs) for t in terms}
    scored = []
    for p, d in zip(passages, docs):
        score = 0.0
        for t in terms:
            tf = d.count(t)
            if tf:
                idf = math.log(1 + (len(docs) - df[t] + 0.5) / (df[t] + 0.5))
                score += idf * tf * (k1 + 1) / (tf + k1 * (1 - b + b * len(d) / avg))
        if score > 0:
            scored.append((round(score, 3), p))
    return sorted(scored, key=lambda s: (-s[0], s[1]["document"], s[1]["passage"]))


# ------------------------------------------------------------------ the service
class ContextService:
    def __init__(self, estate, lake=None, catalog: dict | None = None, reference: Path = REFERENCE):
        self.estate = estate
        self.lake = lake
        self.catalog = catalog or load_catalog()
        self.reference = reference

    def now(self) -> datetime:
        return self.estate.clock.now()

    # ---------------------------------------------------------- one fact
    def read(self, name: str, subject: dict, question: str = "") -> Fact:
        spec = self.catalog.get(name)
        if spec is None or name.startswith("_"):
            raise ContextError(f"{name} is not in the fact catalog; the context service cannot serve it")
        kind, max_age, now = spec["questionType"], parse_duration(spec["maxAge"]), self.now()
        sku = subject.get("sku")
        conf = spec["confidence"]
        if name == "available-to-promise-by-location":
            atp = self.estate.available_to_promise(sku, subject.get("channel", "web"))
            return Fact(name, kind, subject, {atp["channel"]: atp["availableToPromise"], "location": atp["location"]},
                        spec["authority"], now, max_age, conf["base"])
        if name == "on-hand-and-reserved-by-dc":
            value = {r["location"]: {k: r[k] for k in ("onHand", "reserved", "held", "available")}
                     for r in self.estate.inventory(sku)}
            return Fact(name, kind, subject, value, spec["authority"], now, max_age, conf["base"])
        if name == "supplier-commitment-open-po":
            pos = [p for p in self.estate.purchase_orders(sku) if p["status"] != "received"]
            value = [{"po": p["id"], "supplier": p["supplier"], "destination": p["destination"], "due": p["due"],
                      "ordered": p["quantity"], "confirmed": p["confirmed_quantity"], "status": p["status"]}
                     for p in pos]
            levels = [conf["byStatus"][p["status"]] for p in pos]
            notes = [f"{p['id']} is {p['status']}" for p in pos if p["status"] == "open"]
            return Fact(name, kind, subject, value, spec["authority"], now, max_age,
                        min(levels) if levels else max(conf["byStatus"].values()), notes)
        if name == "demand-since-open":
            return self._history(spec, subject, now)
        if name == "product-economics":
            row = self.estate.conn.execute("SELECT * FROM products WHERE sku = ?", (sku,)).fetchone()
            if row is None:
                raise ContextError(f"{sku} is not in the product master")
            value = {k: row[k] for k in ("name", "category", "unit_cost", "unit_price")}
            return Fact(name, kind, subject, value, spec["authority"], now, max_age, conf["base"])
        if name == "promotion-guidance":
            return self._guidance(spec, subject, question, now, max_age)
        raise ContextError(f"no retrieval is implemented for {name}")

    def _history(self, spec: dict, subject: dict, now: datetime) -> Fact:
        if self.lake is None:
            raise ContextError("history questions need the lakehouse")
        from .lake import query
        from .semantic import load_measures
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        rows = query(self.lake, load_measures(), spec["measures"], where={"sku": subject["sku"]},
                     since=day_start.isoformat(), until=now.isoformat())
        latest = self.lake.execute("SELECT MAX(event_time) FROM fct_order_lines WHERE event_time <= ?",
                                   (now.isoformat(),)).fetchone()[0]
        watermark = datetime.fromisoformat(latest) if latest else day_start
        lag, limit = now - watermark, parse_duration(spec["confidence"]["lagLimit"])
        confidence = spec["confidence"]["base"]
        notes = []
        if lag > limit:
            confidence *= limit / lag
            notes.append(f"history lags the present by {int(lag.total_seconds() // 60)} minutes")
        value = {m: rows[0][m] if rows else 0 for m in spec["measures"]}
        return Fact(spec["name"], "history", subject, value, spec["authority"], watermark,
                    parse_duration(spec["maxAge"]), confidence, notes)

    def _guidance(self, spec, subject, question, now, max_age) -> Fact:
        approved = [p for p in load_documents(self.reference) if p["status"] in spec["confidence"]["byStatus"]]
        hits = bm25(f"{subject.get('sku', '')} {question}", approved)[:3]
        value = [{"document": p["document"], "title": p["title"], "owner": p["owner"],
                  "effective": str(p["effective"]), "score": s, "text": p["text"]} for s, p in hits]
        # A document is true from its effective date until it is replaced; the package records
        # when it was retrieved, and the effective date travels with each passage.
        return Fact(spec["name"], "guidance", subject, value, spec["authority"], now, max_age,
                    spec["confidence"]["byStatus"]["approved"])

    # ---------------------------------------------------------- packages
    def assemble(self, case_id: str, contract: dict, requirement: dict, subject: dict,
                 extra: list[str] = (), question: str = "", memory=None) -> Package:
        names = [c["fact"] for c in requirement["spec"]["context"]] + [n for n in extra]
        facts, gaps = [], []
        for name in names:
            try:
                facts.append(self.read(name, subject, question))
            except ContextError as e:
                gaps.append(str(e))
        notes = memory.recall(case_id=case_id, decision=contract["metadata"]["id"]) if memory else []
        return Package(case_id, contract, self.now(), facts, gaps, notes, self.position())

    def position(self) -> int:
        return self.estate.conn.execute("SELECT COALESCE(MAX(seq), 0) FROM outbox").fetchone()[0]

    def invalidated(self, package: Package) -> dict[str, str]:
        """Facts that a business event has touched since the package was assembled, whatever their
        age: change capture tells the context service when a fact stopped being true."""
        sys.path.insert(0, str(ROOT / "estate"))
        from harrowquay_estate.db import events
        touched: dict[str, str] = {}
        for e in events(self.estate.conn, after=package.position):
            for f in package.facts:
                triggers = self.catalog[f.fact].get("invalidatedBy", [])
                if f.fact not in touched and e["type"] in triggers and e["data"].get("sku") == f.subject.get("sku"):
                    touched[f.fact] = f"{e['type']} at {e['time'][11:16]}"
        return touched

    def revalidate(self, package: Package, question: str = "") -> tuple[Package, list[dict]]:
        """Before a commit: re-read every fact that is past its maximum age, and report which
        changed by more than the catalog's tolerance. A fact with no tolerance is re-read and
        reported, but a change to it is information for the agent rather than a reason to stop."""
        now, facts, changes = self.now(), [], []
        touched = self.invalidated(package)
        for f in package.facts:
            if f.fresh(now) and f.fact not in touched:
                facts.append(f)
                continue
            spec = self.catalog[f.fact]
            new = self.read(f.fact, f.subject, question)
            delta = largest_change(f.value, new.value, spec.get("compareOn"))
            tolerance = spec.get("changeTolerance")
            changes.append({"fact": f.fact, "reason": touched.get(f.fact, "past its maximum age"),
                            "before": f.value, "after": new.value, "largestChange": round(delta, 3),
                            "material": tolerance is not None and delta > tolerance})
            facts.append(new)
        return (Package(package.case_id, package.decision, now, facts, package.gaps, package.notes, self.position()),
                changes)


def numbers(value, path: str = "") -> dict[str, float]:
    if isinstance(value, bool):
        return {}
    if isinstance(value, (int, float)):
        return {path: float(value)}
    if isinstance(value, dict):
        return {k: v for key, item in value.items() for k, v in numbers(item, f"{path}.{key}").items()}
    if isinstance(value, list):
        return {k: v for i, item in enumerate(value) for k, v in numbers(item, f"{path}[{i}]").items()}
    return {}


def largest_change(before, after, compare_on: str | None = None) -> float:
    """The largest relative change in any number (or only in fields named compare_on),
    or 1.0 if the shape changed."""
    a, b = numbers(before), numbers(after)
    if compare_on:
        a = {k: v for k, v in a.items() if k.rsplit(".", 1)[-1] == compare_on}
        b = {k: v for k, v in b.items() if k.rsplit(".", 1)[-1] == compare_on}
    if a.keys() != b.keys():
        return 1.0
    worst = 0.0
    for k in a:
        if a[k] != b[k]:
            worst = max(worst, abs(b[k] - a[k]) / max(abs(a[k]), 1.0))
    if not a and before != after:
        return 1.0
    return worst


# ------------------------------------------------------------------ catalog checks
def check(catalog: dict | None = None) -> tuple[list[str], list[str]]:
    """Returns (errors, coverage lines). Errors fail the build; coverage says what each
    decision can and cannot be served yet."""
    from . import truths
    catalog = catalog or load_catalog()
    events = {e for t in truths.load()["topics"] for e in t["events"]}
    minimums = set()
    for path in sorted((ROOT / "decisions").glob("*/contract.yaml")):
        minimums |= set(yaml.safe_load(path.read_text())["spec"].get("contextMinimums", {}))
    errors, coverage = [], []
    for name, spec in catalog.items():
        if name.startswith("_"):
            continue
        if spec["questionType"] not in catalog["_types"]:
            errors.append(f"{name}: unknown question type {spec['questionType']}")
        if spec.get("feeds") and spec["feeds"] not in minimums:
            errors.append(f"{name}: feeds {spec['feeds']}, which no contract checks")
        for e in spec.get("invalidatedBy", []):
            if e not in events:
                errors.append(f"{name}: invalidated by {e}, which is not in the truth catalog")
        if not spec.get("owner") or not spec.get("description"):
            errors.append(f"{name}: every fact needs an owner and a description")
    for path in sorted((ROOT / "decisions").glob("*/requirement.yaml")):
        requirement = yaml.safe_load(path.read_text())
        needed = requirement["spec"].get("context", [])
        for item in needed:
            spec = catalog.get(item["fact"])
            if spec and spec["authority"] != item["authority"]:
                errors.append(f"{path.parent.name}: {item['fact']} has authority {item['authority']} in the "
                              f"requirement and {spec['authority']} in the catalog")
        missing = [i["fact"] for i in needed if i["fact"] not in catalog]
        served = len(needed) - len(missing)
        line = f"{path.parent.name:<22} {served} of {len(needed)} facts served"
        coverage.append(line + (f"; not yet: {', '.join(missing)}" if missing else ""))
    return errors, coverage


# ------------------------------------------------------------------ the replay command
def replay(assemble_at: str, revalidate_at: str, lake_path: str | None = None) -> dict:
    sys.path.insert(0, str(ROOT / "estate"))
    from harrowquay_estate.db import connect
    from harrowquay_estate.domain import Estate
    from harrowquay_estate.scenario import MondayReplay
    from harrowquay_estate.seed import seed
    from .lake import connect as lake_connect

    conn = connect(":memory:")
    seed(conn)
    estate = Estate(conn)
    lake = lake_connect(lake_path) if lake_path and Path(lake_path).exists() else None
    service = ContextService(estate, lake)
    contract = yaml.safe_load((ROOT / "decisions/promo-rebalance/contract.yaml").read_text())
    requirement = yaml.safe_load((ROOT / "decisions/promo-rebalance/requirement.yaml").read_text())
    monday = MondayReplay(estate)
    monday.at(int(assemble_at[:2]), int(assemble_at[3:]))
    extra = ["product-economics", "promotion-guidance"] + (["demand-since-open"] if lake else [])
    package = service.assemble("PROMO-20260601-HOME-114-REPLAY", contract, requirement, {"sku": "HOME-114"},
                               extra=extra, question="premium freight short-ship promotion delivery promise")
    monday.at(int(revalidate_at[:2]), int(revalidate_at[3:]))
    stale_view = package.as_dict(service.now())
    refreshed, changes = service.revalidate(package, "premium freight short-ship promotion delivery promise")
    return {"assembled": package.as_dict(), "beforeRevalidation": stale_view,
            "revalidated": refreshed.as_dict(), "changes": changes}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.context")
    sub = parser.add_subparsers(dest="command", required=True)
    r = sub.add_parser("replay", help="assemble context on the Monday replay, then revalidate later")
    r.add_argument("--assemble-at", default="08:25")
    r.add_argument("--revalidate-at", default="09:05")
    r.add_argument("--lake", default="build/lake.db")
    r.add_argument("--full", action="store_true", help="print the whole package as YAML")
    sub.add_parser("check", help="check the fact catalog and report coverage")
    args = parser.parse_args(argv)
    if args.command == "check":
        errors, coverage = check()
        for e in errors:
            print(f"FAIL  {e}")
        for line in coverage:
            print(f"      {line}")
        if not errors:
            print("ok    the fact catalog is consistent with the truths, contracts and requirements")
        return 1 if errors else 0
    result = replay(args.assemble_at, args.revalidate_at, args.lake)
    if args.full:
        class Plain(yaml.SafeDumper):
            def ignore_aliases(self, data):
                return True
        print(yaml.dump(result["assembled"], Dumper=Plain, sort_keys=False, width=110))
        return 0
    for label, key in (("assembled", "assembled"), ("before revalidation", "beforeRevalidation"),
                       ("after revalidation", "revalidated")):
        p = result[key]
        print(f"{label} at {p['metadata']['readAt'][11:16]}:")
        for f in p["spec"]["facts"]:
            flag = "" if f["fresh"] else "  STALE"
            print(f"  {f['fact']:<34} {f['truth']:<13} asOf {f['asOf'][11:16]}  "
                  f"conf {f['confidence']:<5} {flag}")
        for m in p["spec"]["minimums"]:
            print(f"  minimum {m['name']} {m['required']}: actual {m['actual']}  {'met' if m['met'] else 'NOT MET'}")
        print(f"  complete: {p['spec']['complete']}")
    for c in result["changes"]:
        verdict = "MATERIAL" if c["material"] else "informational"
        print(f"re-read  {c['fact']} ({c['reason']}): largest change {c['largestChange']:.0%}, {verdict}")
        if c["fact"] != "promotion-guidance":
            print(f"         before {c['before']}")
            print(f"         after  {c['after']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
