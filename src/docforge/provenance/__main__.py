"""Run with python -m docforge.provenance."""

from __future__ import annotations

import argparse
import json

from . import ProvenanceStore


def main() -> None:
    cli = argparse.ArgumentParser(description="Query a local receipt graph")
    cli.add_argument("direction", choices=("trace", "impact"))
    cli.add_argument("ref")
    cli.add_argument("--root", default=".")
    cli.add_argument("--usage", action="append", default=[])
    args = cli.parse_args()
    store = ProvenanceStore.open(args.root, usage=args.usage)
    query = store.trace if args.direction == "trace" else store.impact
    print(json.dumps(query(args.ref).to_dict(), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
