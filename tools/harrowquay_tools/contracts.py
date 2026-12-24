"""Validate Harrowquay contract documents against the schema named by their kind.

Usage:
    python -m harrowquay_tools.contracts examples/contracts/*.yaml
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[2]
SCHEMAS = ROOT / "schemas"


def schema_for(kind: str) -> dict:
    # StructuredIntent -> structured-intent.schema.json
    name = re.sub(r"(?<!^)(?=[A-Z])", "-", kind).lower()
    path = SCHEMAS / f"{name}.schema.json"
    if not path.exists():
        raise ValueError(f"no schema for kind {kind!r} (looked for {path.name})")
    return json.loads(path.read_text(encoding="utf-8"))


def validate_document(document: dict) -> list[str]:
    validator = Draft202012Validator(schema_for(document.get("kind", "")), format_checker=FormatChecker())
    return [
        f"{'/'.join(str(p) for p in e.absolute_path) or '(root)'}: {e.message}"
        for e in validator.iter_errors(document)
    ]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate Harrowquay contract documents.")
    parser.add_argument("paths", nargs="+", type=Path)
    args = parser.parse_args(argv)
    failed = 0
    for path in args.paths:
        document = yaml.safe_load(path.read_text(encoding="utf-8"))
        errors = validate_document(document)
        print(("FAIL  " if errors else "ok    ") + f"{path}  ({document.get('kind')})")
        for message in errors:
            print(f"      - {message}")
        failed += bool(errors)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
