"""Business capabilities: the catalog, its checks, and the layer that carries out each class of call.

    python -m harrowquay_tools.capabilities check
    python -m harrowquay_tools.capabilities map

A capability is a business verb on a business noun (transfer-inventory, create-purchase-order),
defined in capabilities/<name>.yaml with what each class of call does to the business:

    read        observes; changes nothing
    recommend   records a proposal for a person; changes nothing in the business
    prepare     makes a reversible, expiring change (a hold, a quote, a draft) and returns the
                exact parameters a commit must carry
    commit      the business change itself: only after a matching, unexpired preparation, only
                once per idempotency key, and either compensable step by step or declared
                irreversible with a reason

The CapabilityLayer below carries out calls against the lab estate. Chapter 11 puts the
capability gateway and its policy check in front of it; nothing reaches it any other way.
"""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
import sys
import uuid
from datetime import datetime
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from .durations import parse_duration

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "capabilities"
SCHEMA = ROOT / "schemas/capability.schema.json"
CLASSES = ("read", "recommend", "prepare", "commit")


# ------------------------------------------------------------------ the catalog
def load(directory: Path = CATALOG) -> tuple[dict[str, dict], dict]:
    caps = {p.stem: yaml.safe_load(p.read_text()) for p in sorted(directory.glob("*.yaml")) if p.stem != "map"}
    return caps, yaml.safe_load((directory / "map.yaml").read_text())


def check(caps: dict | None = None, cmap: dict | None = None, root: Path = ROOT) -> list[str]:
    from . import truths
    if caps is None or cmap is None:
        caps, cmap = load()
    schema = json.loads(SCHEMA.read_text())
    validator = Draft202012Validator(schema)
    catalog = truths.load()
    systems = {t["system"] for t in catalog["tables"]}
    events = {e for t in catalog["topics"] for e in t["events"]}
    errors: list[str] = []
    for stem, cap in caps.items():
        for e in validator.iter_errors(cap):
            errors.append(f"{stem}: {'/'.join(map(str, e.absolute_path)) or '(root)'}: {e.message}")
        if errors and errors[-1].startswith(f"{stem}:"):
            continue
        meta, spec = cap["metadata"], cap["spec"]
        name = meta["name"]
        if name != stem:
            errors.append(f"{stem}: file name and capability name {name} differ")
        verb, noun = name.split("-", 1)
        if verb not in cmap["verbs"]:
            errors.append(f"{name}: {verb} is not an approved verb")
        if noun not in cmap["nouns"]:
            errors.append(f"{name}: {noun} is not a noun in the capability map")
        if meta["status"] == "active" and meta["system"] not in systems:
            errors.append(f"{name}: system {meta['system']} is not in the truth catalog")
        if meta["status"] == "active":
            summary = spec.get("summary")
            if not summary:
                errors.append(f"{name}: an active capability needs a summary people can read")
            else:
                unknown = set(re.findall(r"\{(\w+)\}", summary)) - set(spec["parameters"].get("properties", {}))
                if unknown:
                    errors.append(f"{name}: summary names unknown parameters: {', '.join(sorted(unknown))}")
        classes = spec["classes"]
        if "read" in classes and classes["read"]["effects"] != "none":
            errors.append(f"{name}: a read must have no effects")
        if "commit" in classes and "prepare" not in classes:
            errors.append(f"{name}: a commit needs a prepare")
        for cls in ("prepare", "commit"):
            for e in classes.get(cls, {}).get("events", []):
                if e not in events:
                    errors.append(f"{name}: {cls} emits {e}, which is not in the truth catalog")
        if "commit" in classes:
            steps = classes["commit"]["steps"]
            uncompensated = [i for i, s in enumerate(steps) if s["compensate"] == "none"]
            if uncompensated and not classes["commit"].get("irreversible"):
                errors.append(f"{name}: a step has no compensation, so the commit must be declared irreversible")
            if any(i != len(steps) - 1 for i in uncompensated):
                errors.append(f"{name}: only the last step may lack a compensation")
            if not classes["commit"].get("irreversible") and "compensation" not in classes["commit"]:
                errors.append(f"{name}: a reversible commit must declare its compensation, so a workflow can undo it")
        props = spec["parameters"]["properties"]
        for p in spec.get("limitable", []):
            if props.get(p, {}).get("type") not in ("integer", "number"):
                errors.append(f"{name}: limitable parameter {p} must be a number")
    errors += _check_contracts(caps, root)
    errors += _check_map(caps, cmap, root)
    return errors


def _check_contracts(caps: dict, root: Path) -> list[str]:
    errors = []
    for path in sorted((root / "decisions").glob("*/contract.yaml")):
        contract = yaml.safe_load(path.read_text())
        where = contract["metadata"]["id"]
        for tool in contract["spec"]["tools"]:
            cap = caps.get(tool["capability"])
            if cap is None:
                errors.append(f"{where}: {tool['capability']} is not in the capability catalog")
                continue
            if cap["metadata"]["status"] != "active":
                errors.append(f"{where}: {tool['capability']} is planned, not active")
            classes = cap["spec"]["classes"]
            for cls in tool["classes"]:
                if cls not in classes:
                    errors.append(f"{where}: {tool['capability']} has no {cls} class")
            limitable = set(cap["spec"].get("limitable", []))
            for param in tool.get("limits", {}):
                if param not in limitable:
                    errors.append(f"{where}: {tool['capability']} cannot be limited on {param}")
            if "commit" in tool["classes"] and classes.get("commit", {}).get("irreversible"):
                missing = limitable - set(tool.get("limits", {}))
                if missing:
                    errors.append(f"{where}: {tool['capability']} commits irreversibly, so it must be limited on "
                                  f"{', '.join(sorted(missing))}")
    for path in sorted((root / "decisions").glob("*/requirement.yaml")):
        requirement = yaml.safe_load(path.read_text())
        for item in requirement["spec"].get("capabilities", []):
            if item["capability"] not in caps:
                errors.append(f"{path.parent.name}: requirement names {item['capability']}, "
                              f"which is not in the capability catalog")
    return errors


def _check_map(caps: dict, cmap: dict, root: Path) -> list[str]:
    errors, used = [], set()
    for decision in cmap["decisions"]:
        for c in decision["capabilities"]:
            used.add(c)
            if c not in caps:
                errors.append(f"map: {decision['name']} needs {c}, which is not in the catalog")
        if decision.get("contract"):
            contract = yaml.safe_load((root / decision["contract"]).read_text())
            tools = {t["capability"] for t in contract["spec"]["tools"]}
            if tools != set(decision["capabilities"]):
                errors.append(f"map: {decision['name']} lists {sorted(decision['capabilities'])}, "
                              f"its contract uses {sorted(tools)}")
    for c in sorted(set(caps) - used):
        errors.append(f"map: {c} is used by no decision")
    return errors


# ------------------------------------------------------------------ the layer that carries out calls
class CapabilityError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


STORE = """
CREATE TABLE IF NOT EXISTS preparations (
  id TEXT PRIMARY KEY, capability TEXT NOT NULL, case_id TEXT NOT NULL, parameters TEXT NOT NULL,
  detail TEXT NOT NULL, created_at TEXT NOT NULL, expires_at TEXT NOT NULL, status TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS commits (
  idempotency_key TEXT PRIMARY KEY, capability TEXT NOT NULL, case_id TEXT NOT NULL,
  request_hash TEXT NOT NULL, result TEXT NOT NULL, created_at TEXT NOT NULL);
"""


def request_hash(capability: str, params: dict, preparation: str) -> str:
    return hashlib.sha256(json.dumps([capability, params, preparation], sort_keys=True).encode()).hexdigest()


class CapabilityLayer:
    def __init__(self, estate, store: str | Path = ":memory:", caps: dict | None = None):
        self.estate = estate
        self.caps = caps or load()[0]
        self.db = sqlite3.connect(store)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(STORE)

    def now(self) -> datetime:
        return self.estate.clock.now()

    # ---------------------------------------------------------- the single entry point
    def call(self, capability: str, cls: str, params: dict, case_id: str,
             preparation: str | None = None, idempotency_key: str | None = None) -> dict:
        cap = self.caps.get(capability)
        if cap is None or cap["metadata"]["status"] != "active":
            raise CapabilityError("unknown-capability", f"{capability} is not an active capability")
        if cls not in cap["spec"]["classes"]:
            raise CapabilityError("unknown-class", f"{capability} has no {cls} class")
        errors = [e.message for e in Draft202012Validator(cap["spec"]["parameters"]).iter_errors(params)]
        if errors:
            raise CapabilityError("invalid-parameters", "; ".join(errors))
        if cls == "read":
            return HANDLERS[capability]["read"](self.estate, params)
        if cls == "prepare":
            return self._prepare(cap, params, case_id)
        if cls == "commit":
            return self._commit(cap, params, case_id, preparation, idempotency_key)
        raise CapabilityError("unknown-class", f"{cls} is not implemented for {capability}")

    def _prepare(self, cap: dict, params: dict, case_id: str) -> dict:
        name = cap["metadata"]["name"]
        detail, commit_params = HANDLERS[name]["prepare"](self.estate, params, case_id)
        prep_id = f"PREP-{uuid.uuid4().hex[:10].upper()}"
        now = self.now()
        expires = now + parse_duration(cap["spec"]["classes"]["prepare"]["expires"])
        self.db.execute("INSERT INTO preparations VALUES (?, ?, ?, ?, ?, ?, ?, 'prepared')",
                        (prep_id, name, case_id, json.dumps(commit_params, sort_keys=True),
                         json.dumps(detail, sort_keys=True), now.isoformat(), expires.isoformat()))
        self.db.commit()
        return {"preparation": prep_id, "expiresAt": expires.isoformat(), "commitParameters": commit_params,
                "detail": detail}

    def _commit(self, cap: dict, params: dict, case_id: str, preparation: str | None, key: str | None) -> dict:
        name = cap["metadata"]["name"]
        if not key:
            raise CapabilityError("idempotency-required", "a commit must carry an idempotency key")
        digest = request_hash(name, params, preparation or "")
        seen = self.db.execute("SELECT * FROM commits WHERE idempotency_key = ?", (key,)).fetchone()
        if seen:
            if seen["request_hash"] != digest:
                raise CapabilityError("idempotency-conflict", f"key {key} was used for a different request")
            return dict(json.loads(seen["result"]), replayed=True)
        prep = self.db.execute("SELECT * FROM preparations WHERE id = ?", (preparation,)).fetchone() if preparation else None
        if prep is None or prep["capability"] != name or prep["case_id"] != case_id:
            raise CapabilityError("not-prepared", f"a commit of {name} needs a preparation for this case")
        if prep["status"] != "prepared":
            raise CapabilityError("preparation-used", f"{preparation} is {prep['status']}")
        if self.now() >= datetime.fromisoformat(prep["expires_at"]):
            self._release(prep, "expired before commit")
            raise CapabilityError("preparation-expired", f"{preparation} expired at {prep['expires_at']}")
        if json.loads(prep["parameters"]) != params:
            raise CapabilityError("parameters-differ", "the commit's parameters differ from what was prepared")
        detail = json.loads(prep["detail"])
        try:
            result = HANDLERS[name]["commit"](self.estate, params, detail, case_id)
        except CapabilityError:
            # The commit's own steps were compensated; what the preparation held goes back too, or it
            # would stay held with nothing left to commit or expire it (found in Chapter 14).
            try:
                self._release(prep, "commit failed", "failed")
            except Exception:                       # nothing left to release, e.g. released by hand
                self._set_status(prep["id"], "failed")
            raise
        self._set_status(prep["id"], "committed")
        self.db.execute("INSERT INTO commits VALUES (?, ?, ?, ?, ?, ?)",
                        (key, name, case_id, digest, json.dumps(result, sort_keys=True), self.now().isoformat()))
        self.db.commit()
        return dict(result, replayed=False)

    # ---------------------------------------------------------- expiry
    def sweep(self) -> list[str]:
        """Release every preparation past its expiry. Run on a schedule; the lab calls it directly."""
        released = []
        for prep in self.db.execute("SELECT * FROM preparations WHERE status = 'prepared' AND expires_at <= ?",
                                    (self.now().isoformat(),)).fetchall():
            self._release(prep, "expired")
            released.append(prep["id"])
        return released

    def abandon(self, preparation: str, why: str) -> None:
        """Release a preparation that will not be committed, such as one the gateway refused."""
        prep = self.db.execute("SELECT * FROM preparations WHERE id = ?", (preparation,)).fetchone()
        if prep is None or prep["status"] != "prepared":
            raise CapabilityError("not-prepared", f"{preparation} is not an open preparation")
        self._release(prep, why, "abandoned")

    def _release(self, prep: sqlite3.Row, why: str, status: str = "expired") -> None:
        release = HANDLERS[prep["capability"]].get("release")
        if release:
            release(self.estate, json.loads(prep["detail"]), why)
        self._set_status(prep["id"], status)

    def _set_status(self, prep_id: str, status: str) -> None:
        self.db.execute("UPDATE preparations SET status = ? WHERE id = ?", (status, prep_id))
        self.db.commit()


# ------------------------------------------------------------------ handlers, one set per capability
def _domain(fn):
    """Translate the estate's DomainError into a CapabilityError with the same code."""
    def wrapped(*args, **kwargs):
        sys.path.insert(0, str(ROOT / "estate"))
        from harrowquay_estate.domain import DomainError
        try:
            return fn(*args, **kwargs)
        except DomainError as e:
            raise CapabilityError(e.code, e.message) from e
    return wrapped


@_domain
def _atp(estate, p):
    return estate.available_to_promise(p["sku"], p["channel"])


@_domain
def _on_hand(estate, p):
    return {"sku": p["sku"], "locations": estate.inventory(p["sku"])}


@_domain
def _terms(estate, p):
    row = estate.conn.execute("SELECT * FROM supplier_items WHERE supplier = ? AND sku = ?",
                              (p["supplier"], p["sku"])).fetchone()
    if row is None:
        raise CapabilityError("no-terms", f"{p['supplier']} does not supply {p['sku']}")
    return {"supplier": p["supplier"], "sku": p["sku"], "unitCostUSD": row["unit_cost"], "leadDays": row["lead_days"]}


@_domain
def _transfer_prepare(estate, p, case_id):
    quote = estate.quote(p["from"], p["to"], p["units"], p["service"])
    estate.hold(p["sku"], p["from"], p["units"], f"prepared for {case_id}")
    commit = dict(p, freightCostUSD=quote["costUSD"])
    return {"hold": {"sku": p["sku"], "location": p["from"], "units": p["units"]}, "quote": quote}, commit


def _freight(estate, p):
    """Every service on the lane, quoted for these units (Chapter 18). Quotes book nothing."""
    services = [r["service"] for r in estate.conn.execute(
        "SELECT service FROM lanes WHERE origin = ? AND destination = ? ORDER BY service", (p["origin"], p["destination"]))]
    if not services:
        raise CapabilityError("no-lane", f"no freight service from {p['origin']} to {p['destination']}")
    options = []
    for service in services:
        q = estate.quote(p["origin"], p["destination"], p["units"], service)
        options.append({"service": service, "costUSD": q["costUSD"], "eta": q["eta"],
                        **({"carrierRemarks": q["carrierRemarks"]} if "carrierRemarks" in q else {})})
    return {"origin": p["origin"], "destination": p["destination"], "units": p["units"],
            "options": sorted(options, key=lambda o: o["eta"])}


@_domain
def _transfer_commit(estate, p, detail, case_id):
    booking = estate.book(p["from"], p["to"], p["units"], p["service"])           # step 1: compensable
    try:
        transfer = estate.create_transfer(p["sku"], p["from"], p["to"], p["units"], booking["booking"],
                                          from_hold=True)                          # step 2: the last step
    except Exception as e:
        estate.cancel_booking(booking["booking"], f"transfer failed: {e}")         # compensate step 1
        raise CapabilityError("compensated", f"transfer failed and the booking was cancelled: {e}") from e
    return {"booking": booking["booking"], "transfer": transfer["transfer"], "freightCostUSD": booking["costUSD"],
            "eta": booking["eta"]}


@_domain
def _transfer_release(estate, detail, why):
    h = detail["hold"]
    estate.release_hold(h["sku"], h["location"], h["units"], why)


@_domain
def _promise_prepare(estate, p, case_id):
    current = estate.delivery_promise(p["sku"], p["channel"])
    return {"previousExtendDays": current["extendDays"], "proposedExtendDays": p["extendDays"]}, dict(p)


@_domain
def _promise_commit(estate, p, detail, case_id):
    published = estate.publish_delivery_promise(p["sku"], p["channel"], p["extendDays"])
    return dict(published, previousExtendDays=detail["previousExtendDays"])


@_domain
def _po_prepare(estate, p, case_id):
    terms = _terms(estate, {"supplier": p["supplier"], "sku": p["sku"]})
    value = round(p["quantity"] * terms["unitCostUSD"], 2)
    value = int(value) if value == int(value) else value
    due = (estate.clock.now() + parse_duration(f"P{terms['leadDays']}D")).date().isoformat()
    return {"terms": terms, "due": due}, dict(p, orderValueUSD=value)


@_domain
def _po_commit(estate, p, detail, case_id):
    po = estate.create_purchase_order(p["supplier"], p["sku"], p["quantity"], p["destination"], detail["due"])
    return dict(po, orderValueUSD=p["orderValueUSD"], due=detail["due"])


HANDLERS = {
    "get-available-to-promise": {"read": _atp},
    "get-on-hand-by-dc": {"read": _on_hand},
    "get-supplier-terms": {"read": _terms},
    "get-freight-options": {"read": _freight},
    "transfer-inventory": {"prepare": _transfer_prepare, "commit": _transfer_commit, "release": _transfer_release},
    "publish-delivery-promise": {"prepare": _promise_prepare, "commit": _promise_commit},
    "create-purchase-order": {"prepare": _po_prepare, "commit": _po_commit},
}


def render_map(caps: dict, cmap: dict) -> str:
    lines = []
    for d in cmap["decisions"]:
        built = " (contract)" if d.get("contract") else ""
        lines.append(f"{d['name']}{built}")
        for c in d["capabilities"]:
            cap = caps[c]
            classes = ", ".join(cls for cls in CLASSES if cls in cap["spec"]["classes"])
            irreversible = "  irreversible" if cap["spec"]["classes"].get("commit", {}).get("irreversible") else ""
            lines.append(f"  {c:<28} {cap['metadata']['status']:<8} {cap['metadata']['system']:<12} {classes}{irreversible}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    argv = argv if argv is not None else sys.argv[1:]
    command = argv[0] if argv else "check"
    caps, cmap = load()
    errors = check(caps, cmap)
    for e in errors:
        print(f"FAIL  {e}")
    if command == "map":
        print(render_map(caps, cmap))
    if not errors:
        active = sum(c["metadata"]["status"] == "active" for c in caps.values())
        missing = sorted(set(caps) - set(HANDLERS))
        print(f"ok    {len(caps)} capabilities ({active} active, {len(caps) - active} planned) "
              f"for {len(cmap['decisions'])} decisions")
        active_missing = [m for m in missing if caps[m]["metadata"]["status"] == "active"]
        if active_missing:
            print(f"FAIL  active capabilities without an implementation: {', '.join(active_missing)}")
            return 1
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
