"""Validate architecture requirement records.

Two layers of checks run on every record:
1. Structure, against schemas/architecture-requirement.schema.json.
2. Authority rules from the five levels of autonomy, which a schema cannot express.

Usage:
    python -m harrowquay_tools.validate decisions/*/requirement.yaml
Exit status is 0 when every record passes and 1 otherwise.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

SCHEMA_PATH = Path(__file__).resolve().parents[2] / "schemas" / "architecture-requirement.schema.json"


def load_schema(path: Path = SCHEMA_PATH) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def authority_errors(record: dict) -> list[str]:
    """Check that capability classes match the autonomy level.

    Level 1  agent advises, human decides      read, recommend only
    Level 2  human directs, agent executes     commit allowed only on a person's instruction
    Level 3  agent prepares, human approves    no commit class; named approvers required
    Level 4  agent acts within limits          commit allowed; limits required
    Level 5  agent adapts within goals         commit allowed; limits required
    """
    authority = record.get("spec", {}).get("authority", {})
    level = authority.get("autonomyLevel")
    classes = set(authority.get("capabilityClasses", []))
    approvers = authority.get("commitRequires", [])
    limits = authority.get("limits")
    errors: list[str] = []

    if level == 1 and classes - {"read", "recommend"}:
        errors.append("Level 1 allows only read and recommend capabilities")
    if level == 2 and "commit" in classes and not approvers:
        errors.append("Level 2 commits must name the roles that direct them in commitRequires")
    if level == 3:
        if "commit" in classes:
            errors.append("Level 3 may prepare but not commit; a person's approval unlocks the commit")
        if not approvers:
            errors.append("Level 3 must name the approving roles in commitRequires")
    if level in (4, 5) and not limits:
        errors.append(f"Level {level} must state the limits it acts within")
    if level in (4, 5) and "commit" not in classes:
        errors.append(f"Level {level} needs the commit capability class, or a lower level")
    return errors


def validate_record(record: dict, schema: dict) -> list[str]:
    validator = Draft202012Validator(schema)
    errors = [
        f"{'/'.join(str(p) for p in error.absolute_path) or '(root)'}: {error.message}"
        for error in sorted(validator.iter_errors(record), key=lambda e: list(e.absolute_path))
    ]
    if not errors:
        errors.extend(authority_errors(record))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate Harrowquay architecture requirement records.")
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args(argv)

    schema = load_schema()
    failed = 0
    for path in args.paths:
        record = yaml.safe_load(path.read_text(encoding="utf-8"))
        errors = validate_record(record, schema)
        if errors:
            failed += 1
            print(f"FAIL  {path}")
            for message in errors:
                print(f"      - {message}")
        else:
            print(f"ok    {path}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
