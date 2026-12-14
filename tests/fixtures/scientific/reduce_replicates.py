"""Materialize the public benchmark's keyed aggregate and per-run evidence."""

from __future__ import annotations

import csv
import sys
from decimal import Decimal
from pathlib import Path

from docforge.data import recorded_run


def analyze(root: Path) -> Decimal:
    """One explicit analysis operation that imports no plotting or document backend."""

    with (root / "replicates.csv").open(encoding="utf-8", newline="") as handle:
        cases = list(csv.DictReader(handle))
    used = [case for case in cases if case["state"] == "included"]
    mean = sum((Decimal(case["response"]) for case in used), Decimal()) / len(used)
    records = [{"sample": case["sample"], "x": index, "value": Decimal(case["response"])} for index, case in enumerate(used, 1)]
    with recorded_run(root, id="reduce-replicates", code=["reduce_replicates.py"]) as run:
        run.input("data:replicates")
        run.write_table("results", "results.csv", [{"sample": "mean", "x": 0, "value": mean}, *records],
                        key=("sample",), units={"value": "s"})
        run.write_table("successful", "successful.csv", records, key=("sample",))
        run.write_json("summary", "summary.json", {
            "estimate": {"value": float(mean), "unit": "s", "uncertainty": 0.006},
            "private": "synthetic-unshared-reading",
        })
    return mean


if __name__ == "__main__":
    analyze(Path(sys.argv[1]))
