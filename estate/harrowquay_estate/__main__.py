"""Command line for the lab estate.

    python -m harrowquay_estate seed     --db estate.db
    python -m harrowquay_estate scenario --db estate.db monday-promotion [--events events.jsonl]
    python -m harrowquay_estate serve    --db estate.db [--host 0.0.0.0] [--port 8080]
"""

from __future__ import annotations

import argparse
import json
import sys
from wsgiref.simple_server import make_server

from .api import make_app
from .db import connect, events
from .domain import Estate
from .scenario import run
from .seed import seed


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="harrowquay_estate")
    parser.add_argument("command", choices=["seed", "scenario", "serve"])
    parser.add_argument("name", nargs="?")
    parser.add_argument("--db", default="estate.db")
    parser.add_argument("--events")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--seed", type=int, default=42)
    args = parser.parse_args(argv)
    conn = connect(args.db)

    if args.command == "seed":
        counts = seed(conn, args.seed)
        print("seeded " + ", ".join(f"{n} {t}" for t, n in counts.items()))
    elif args.command == "scenario":
        print(json.dumps(run(Estate(conn), args.name or "monday-promotion"), indent=2))
        if args.events:
            with open(args.events, "w", encoding="utf-8") as f:
                for event in events(conn):
                    f.write(json.dumps(event) + "\n")
    else:
        print(f"estate serving on http://{args.host}:{args.port}")
        make_server(args.host, args.port, make_app(Estate(conn))).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
