"""Run a golden path from the command line, from the same template the developer portal uses.

The Backstage template in templates/<path>/template.yaml is the single source: its parameter
schema validates the answers, and its skeleton is rendered with the same `${{ values.x }}`
expressions Backstage's fetch:template action uses. Only the expressions the skeletons need
are supported, so a skeleton cannot quietly depend on something this renderer gets wrong.

    python -m harrowquay_tools.scaffold new-decision --answers answers.yaml
    python -m harrowquay_tools.scaffold new-agent --set name=markdown-agent --set decision=markdown-release ...
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

ROOT = Path(__file__).resolve().parents[2]
TEMPLATES = ROOT / "templates"
EXPRESSION = re.compile(r"\$\{\{\s*(values|parameters)\.([A-Za-z0-9_]+)\s*(?:\|\s*(upper|dump)\s*)?\}\}")
ANY_EXPRESSION = re.compile(r"\$\{\{.*?\}\}")


class GoldenPathError(Exception):
    pass


def load_template(name: str) -> dict:
    path = TEMPLATES / name / "template.yaml"
    if not path.exists():
        raise GoldenPathError(f"no golden path named {name}")
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def parameter_schema(template: dict) -> dict:
    """Backstage splits parameters into form pages; merge them into one JSON Schema."""
    schema = {"type": "object", "properties": {}, "required": [], "additionalProperties": False}
    for page in template["spec"]["parameters"]:
        schema["properties"].update(page.get("properties", {}))
        schema["required"] += page.get("required", [])
    return schema


def with_defaults(template: dict, answers: dict) -> dict:
    merged = dict(answers)
    for name, prop in parameter_schema(template)["properties"].items():
        if name not in merged and "default" in prop:
            merged[name] = prop["default"]
    return merged


def validate_answers(template: dict, answers: dict) -> list[str]:
    schema = parameter_schema(template)
    return [f"{'/'.join(str(p) for p in e.absolute_path) or '(answers)'}: {e.message}"
            for e in Draft202012Validator(schema).iter_errors(answers)]


def render_text(text: str, values: dict) -> str:
    def substitute(match: re.Match) -> str:
        _, key, flt = match.groups()
        if key not in values:
            raise GoldenPathError(f"template uses {key}, which has no answer")
        value = values[key]
        if flt == "upper":
            return str(value).upper()
        if flt == "dump":
            return json.dumps(value, ensure_ascii=False)  # as JSON.stringify does
        return str(value)

    rendered = EXPRESSION.sub(substitute, text)
    leftover = ANY_EXPRESSION.search(rendered)
    if leftover:
        raise GoldenPathError(f"unsupported template expression: {leftover.group(0)}")
    return rendered


def target_path(template: dict, values: dict) -> Path:
    step = next(s for s in template["spec"]["steps"] if s["action"] == "fetch:template")
    return Path(render_text(step["input"]["targetPath"], values))


def extra_checks(name: str, values: dict, root: Path) -> list[str]:
    errors = []
    if name == "new-agent" and not (root / "decisions" / values["decision"] / "contract.yaml").exists():
        errors.append(f"decision {values['decision']} does not exist; run the new-decision golden path first")
    return errors


def run(name: str, answers: dict, root: Path = ROOT) -> list[Path]:
    template = load_template(name)
    values = with_defaults(template, answers)
    errors = validate_answers(template, values) or extra_checks(name, values, root)
    if errors:
        raise GoldenPathError("; ".join(errors))
    target = root / target_path(template, values)
    if target.exists():
        raise GoldenPathError(f"{target.relative_to(root)} already exists")
    written = []
    for source in sorted((TEMPLATES / name / "skeleton").rglob("*")):
        if source.is_file():
            out = target / source.relative_to(TEMPLATES / name / "skeleton")
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_text(render_text(source.read_text(encoding="utf-8"), values), encoding="utf-8")
            written.append(out)
    return written


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a Harrowquay golden path.")
    parser.add_argument("path", help="new-decision or new-agent")
    parser.add_argument("--answers", type=Path, help="a YAML file of answers")
    parser.add_argument("--set", action="append", default=[], help="name=value; numbers are parsed")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    answers = yaml.safe_load(args.answers.read_text()) if args.answers else {}
    for item in args.set:
        key, _, raw = item.partition("=")
        answers[key] = yaml.safe_load(raw)
    try:
        for path in run(args.path, answers, args.root):
            print(f"wrote {path.relative_to(args.root)}")
    except GoldenPathError as e:
        print(f"FAIL  {e}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
