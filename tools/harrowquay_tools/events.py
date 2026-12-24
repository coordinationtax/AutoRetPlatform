"""Business events: one envelope, one schema per type, compatibility checked before publish.

    python -m harrowquay_tools.events check            # catalog, truths and the released schemas agree
    python -m harrowquay_tools.events render           # JSON Schemas and the AsyncAPI description
    python -m harrowquay_tools.events release          # record the current versions as released
    python -m harrowquay_tools.events validate FILE    # check CloudEvents (JSON lines) against their schemas

Every event is a CloudEvents 1.0 record. On Kafka it travels in binary mode: the attributes
(ce_id, ce_source, ce_type, ce_subject, ce_time, ce_specversion) are record headers and the
record value is the event's data, which must match the JSON Schema for its type. The schemas
are registered in Apicurio Registry; this module is what decides whether a changed schema may
be registered at all.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[2]
CATALOG = ROOT / "platform/events/catalog.yaml"
LOCK = ROOT / "platform/events/registry.lock.json"
SCHEMA_BASE = "https://schemas.harrowquay.platform/events"
CE_REQUIRED = ["specversion", "id", "source", "type"]


def load(path: Path = CATALOG) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def data_schema(event_type: str, spec: dict) -> dict:
    return {"$schema": "https://json-schema.org/draft/2020-12/schema",
            "$id": f"{SCHEMA_BASE}/{event_type}/v{spec['version']}.json",
            "title": event_type, "description": spec["description"],
            "type": "object", "required": spec["data"]["required"],
            "properties": spec["data"]["properties"]}


def validate_event(event: dict, catalog: dict | None = None) -> list[str]:
    """Problems with one CloudEvent in structured form: its attributes and its data."""
    catalog = catalog or load()
    problems = [f"missing CloudEvents attribute {a}" for a in CE_REQUIRED if a not in event]
    if event.get("specversion") not in (None, "1.0"):
        problems.append(f"specversion {event['specversion']} is not 1.0")
    spec = catalog["events"].get(event.get("type"))
    if spec is None:
        return problems + [f"{event.get('type')} is not in the event catalog"]
    validator = Draft202012Validator(data_schema(event["type"], spec), format_checker=FormatChecker())
    for e in sorted(validator.iter_errors(event.get("data")), key=lambda e: list(e.path)):
        where = ".".join(str(p) for p in e.path) or "data"
        problems.append(f"{event['type']} {where}: {e.message}")
    return problems


# ---------------------------------------------------------------------- compatibility
def _types(prop: dict) -> set:
    t = prop.get("type")
    return set(t) if isinstance(t, list) else {t}


def incompatibilities(old: dict, new: dict) -> list[str]:
    """Changes from an old data schema to a new one that would break a consumer of either."""
    out = []
    for name, prop in old["properties"].items():
        if name not in new["properties"]:
            out.append(f"removes field {name}")
            continue
        now = new["properties"][name]
        if _types(prop) != _types(now):
            out.append(f"changes the type of {name} from {sorted(map(str, _types(prop)))} to {sorted(map(str, _types(now)))}")
        if "enum" in now and not set(prop.get("enum", now["enum"])) <= set(now["enum"]):
            out.append(f"narrows the values {name} accepts")
        if now.get("minimum", float("-inf")) > prop.get("minimum", float("-inf")):
            out.append(f"raises the minimum of {name}")
        if now.get("maximum", float("inf")) < prop.get("maximum", float("inf")):
            out.append(f"lowers the maximum of {name}")
        if now.get("format") != prop.get("format"):
            out.append(f"changes the format of {name}")
    for name in sorted(set(new["required"]) - set(old["required"])):
        out.append(f"makes {name} required")
    return out


def check(catalog: dict | None = None, lock: dict | None = None, truths_path: Path | None = None) -> list[str]:
    catalog = catalog or load()
    lock = lock if lock is not None else (json.loads(LOCK.read_text()) if LOCK.exists() else {"events": {}})
    truths = yaml.safe_load((truths_path or ROOT / "platform/data/truths.yaml").read_text(encoding="utf-8"))
    errors = []
    declared = {e for t in truths["topics"] for e in t["events"]}
    types = set(catalog["events"])
    for t in sorted(declared - types):
        errors.append(f"{t} is published on a topic but has no schema in the event catalog")
    for t in sorted(types - declared):
        errors.append(f"{t} has a schema but no topic in the truth catalog")
    for t, spec in sorted(catalog["events"].items()):
        schema = data_schema(t, spec)
        try:
            Draft202012Validator.check_schema(schema)
        except Exception as e:
            errors.append(f"{t}: not a valid JSON Schema: {e}")
            continue
        missing = [f for f in spec["data"]["required"] if f not in spec["data"]["properties"]]
        if missing:
            errors.append(f"{t}: required fields with no definition: {', '.join(missing)}")
        released = lock["events"].get(t)
        if released is None:
            continue
        if spec["data"] == released["data"]:
            if spec["version"] != released["version"]:
                errors.append(f"{t}: version {spec['version']} but the schema is unchanged from version {released['version']}")
            continue
        broken = incompatibilities(released["data"], spec["data"])
        if broken:
            errors.append(f"{t}: version {spec['version']} {'; '.join(broken)}, which breaks consumers of version "
                          f"{released['version']}. Publish a new event type instead.")
        elif spec["version"] != released["version"] + 1:
            errors.append(f"{t}: the schema changed, so its version must be {released['version'] + 1}")
    return errors


# ---------------------------------------------------------------------- generated files
def render(catalog: dict | None = None) -> dict[str, str]:
    catalog = catalog or load()
    truths = yaml.safe_load((ROOT / "platform/data/truths.yaml").read_text(encoding="utf-8"))
    files = {}
    for t, spec in sorted(catalog["events"].items()):
        files[f"platform/events/schemas/{t}.json"] = json.dumps(data_schema(t, spec), indent=2) + "\n"
    channels, operations, messages = {}, {}, {}
    headers = {"type": "object", "required": ["ce_specversion", "ce_id", "ce_source", "ce_type"],
               "properties": {"ce_specversion": {"const": "1.0"}, "ce_id": {"type": "string"},
                              "ce_source": {"type": "string"}, "ce_type": {"type": "string"},
                              "ce_subject": {"type": "string"}, "ce_time": {"type": "string", "format": "date-time"}}}
    for topic in truths["topics"]:
        key = topic["name"].replace(".", "-")
        channels[key] = {"address": topic["name"],
                         "description": f"{topic['partitions']} partitions, kept {topic['retentionDays']} days.",
                         "messages": {e.replace(".", "-"): {"$ref": f"#/components/messages/{e}"}
                                      for e in topic["events"]}}
        operations[f"publish-{key}"] = {
            "action": "send", "channel": {"$ref": f"#/channels/{key}"},
            "summary": f"The retail estate publishes {topic['name']} events through change capture.",
            "messages": [{"$ref": f"#/channels/{key}/messages/{e.replace('.', '-')}"} for e in topic["events"]]}
        for e in topic["events"]:
            spec = catalog["events"][e]
            h = json.loads(json.dumps(headers))
            h["properties"]["ce_type"] = {"const": e}
            messages[e] = {"name": e, "title": e, "summary": spec["description"],
                           "contentType": "application/json", "headers": h,
                           "payload": {"$ref": f"schemas/{e}.json"},
                           "bindings": {"kafka": {"key": {"type": "string", "description": f"the {spec['subject']}"}}}}
    doc = {"asyncapi": "3.0.0",
           "info": {"title": "Harrowquay retail estate events", "version": catalog["metadata"]["version"],
                    "description": "Business events from the systems of record, as CloudEvents in Kafka binary mode. "
                                   "Generated from platform/events/catalog.yaml and platform/data/truths.yaml."},
           "defaultContentType": "application/json",
           "servers": {"harrowquay-events": {"host": "harrowquay-events-kafka-bootstrap.hq-capability.svc:9092",
                                           "protocol": "kafka"}},
           "channels": channels, "operations": operations, "components": {"messages": messages}}
    files["platform/events/asyncapi.yaml"] = ("# Generated by `make events`. Do not edit.\n"
                                              + yaml.safe_dump(doc, sort_keys=False, width=120))
    return files


def lock_for(catalog: dict) -> dict:
    return {"events": {t: {"version": s["version"], "data": s["data"]} for t, s in sorted(catalog["events"].items())}}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.events")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("check")
    r = sub.add_parser("render")
    r.add_argument("--check", action="store_true")
    sub.add_parser("release")
    v = sub.add_parser("validate")
    v.add_argument("path", type=Path, help="CloudEvents in structured mode, one JSON object per line")
    args = parser.parse_args(argv)
    catalog = load()
    if args.command == "check":
        errors = check(catalog)
        for e in errors:
            print(f"FAIL  {e}")
        if not errors:
            print(f"ok    {len(catalog['events'])} event types, each with a schema, a topic and a compatible version")
        return 1 if errors else 0
    if args.command == "render":
        stale = []
        for rel, text in render(catalog).items():
            path = ROOT / rel
            if args.check:
                if not path.exists() or path.read_text(encoding="utf-8") != text:
                    stale.append(rel)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        if args.check:
            for rel in stale:
                print(f"FAIL  {rel} is out of date; run make events")
            if not stale:
                print("ok    event schemas and the AsyncAPI description are current")
            return 1 if stale else 0
        print(f"wrote {len(catalog['events'])} schemas and platform/events/asyncapi.yaml")
        return 0
    if args.command == "release":
        errors = check(catalog)
        if errors:
            for e in errors:
                print(f"FAIL  {e}")
            return 1
        LOCK.write_text(json.dumps(lock_for(catalog), indent=2) + "\n", encoding="utf-8")
        print(f"released {len(catalog['events'])} event types to {LOCK.relative_to(ROOT)}")
        return 0
    bad = 0
    lines = [l for l in args.path.read_text(encoding="utf-8").splitlines() if l.strip()]
    for n, line in enumerate(lines, 1):
        record = json.loads(line)
        event = record.get("value", record)          # an EventLog record or a bare event
        for p in validate_event(event, catalog):
            bad += 1
            print(f"FAIL  line {n}: {p}")
    if not bad:
        print(f"ok    {len(lines)} events match their schemas")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main())
