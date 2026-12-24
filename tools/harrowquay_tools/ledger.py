"""The decision ledger: an append-only, hash-chained record of what the gateway decided and why.

    python -m harrowquay_tools.ledger verify build/ledger.jsonl
    python -m harrowquay_tools.ledger show build/ledger.jsonl [--case CASE]

Each line of the ledger file is one record:

    {"seq": 7, "prev": "<hash of record 6>", "body": "<the entry, as a JSON string>", "hash": "<sha256>"}

where hash = sha256(prev + "\\n" + body). The body is kept as the exact string that was hashed,
so any implementation in any language can verify the chain without agreeing on how to
serialize JSON. The production ledger service (services/ledger, in Go) writes and verifies
the same format; the tests check that each verifies the other's files.

Changing, removing or reordering any record breaks every hash after it. A ledger proves that
its records have not been altered since they were written; it cannot prove that nothing was
left out, which is why the gateway writes the record before it answers the caller.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import threading
from pathlib import Path

GENESIS = "0" * 64


class LedgerError(Exception):
    pass


def record_hash(prev: str, body: str) -> str:
    return hashlib.sha256(f"{prev}\n{body}".encode("utf-8")).hexdigest()


def canonical(entry: dict) -> str:
    return json.dumps(entry, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


class Ledger:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.touch(exist_ok=True)
        self._lock = threading.Lock()
        self._records = read_records(self.path)
        problems = verify_records(self._records)
        if problems:
            raise LedgerError(f"{self.path} does not verify: {problems[0]}")

    def append(self, entry: dict) -> dict:
        with self._lock:
            prev = self._records[-1]["hash"] if self._records else GENESIS
            body = canonical(entry)
            record = {"seq": len(self._records) + 1, "prev": prev, "body": body, "hash": record_hash(prev, body)}
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(record, separators=(",", ":")) + "\n")
                f.flush()
            self._records.append(record)
            return record

    def entries(self, case_id: str | None = None) -> list[dict]:
        out = [dict(json.loads(r["body"]), seq=r["seq"]) for r in self._records]
        return [e for e in out if case_id is None or e.get("caseId") == case_id]

    def head(self) -> str:
        return self._records[-1]["hash"] if self._records else GENESIS


def read_records(path: Path) -> list[dict]:
    records = []
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError as e:
                raise LedgerError(f"line {n} is not JSON: {e}") from e
    return records


def verify_records(records: list[dict]) -> list[str]:
    problems, prev = [], GENESIS
    for n, r in enumerate(records, 1):
        if r.get("seq") != n:
            problems.append(f"record {n}: sequence is {r.get('seq')}, expected {n}")
        if r.get("prev") != prev:
            problems.append(f"record {n}: does not follow record {n - 1}")
        if record_hash(r.get("prev", ""), r.get("body", "")) != r.get("hash"):
            problems.append(f"record {n}: hash does not match its contents")
        prev = r.get("hash", "")
        if problems:
            break
    return problems


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_tools.ledger")
    sub = parser.add_subparsers(dest="command", required=True)
    v = sub.add_parser("verify")
    v.add_argument("path", type=Path)
    s = sub.add_parser("show")
    s.add_argument("path", type=Path)
    s.add_argument("--case")
    args = parser.parse_args(argv)
    records = read_records(args.path)
    if args.command == "verify":
        problems = verify_records(records)
        if problems:
            print(f"FAIL  {problems[0]}")
            return 1
        print(f"ok    {len(records)} records, head {records[-1]['hash'][:12] if records else GENESIS[:12]}")
        return 0
    for r in records:
        e = json.loads(r["body"])
        if args.case and e.get("caseId") != args.case:
            continue
        print(describe(r["seq"], e))
    return 0


def describe(seq: int, e: dict) -> str:
    when = e["at"][11:16]
    if e["kind"] != "call":
        return f"{seq:>3}  {when}  {e['kind']:<10} {e['decision']} by {e['by']}: {e['reason']}"
    who = e["caller"].rsplit("/", 1)[-1]
    line = f"{seq:>3}  {when}  {e['outcome']:<10} {e['capability']:<24} {e['class']:<7} {who}"
    if e.get("reasons"):
        line += f"  ({'; '.join(e['reasons'])})"
    return line


if __name__ == "__main__":
    sys.exit(main())
