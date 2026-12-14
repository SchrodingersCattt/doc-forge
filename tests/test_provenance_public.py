"""Standalone receipt graph and interactive payload smoke tests."""

from __future__ import annotations

import json
import subprocess
import sys

import pytest

from docforge.provenance import ProvenanceStore, UsageRecord, recorded_run
from docforge.figures.interactive import validate_panel


def test_independent_query_and_cli(tmp_path):
    with recorded_run(tmp_path, id="collect") as run:
        run.write_json("raw", "raw.json", {"v": 4})
    with recorded_run(tmp_path, id="reduce") as run:
        run.input("data:raw")
        run.write_json("result", "result.json", {"v": 2})
    store = ProvenanceStore.open(
        tmp_path, usage=[UsageRecord("occurrence:a/local", ("data:result",))]
    )
    trace = store.trace("data:result").to_dict()
    assert len([n for n in trace["nodes"].values() if n["kind"] == "activity"]) == 2
    assert any(e["source"] == "data:raw" for e in trace["edges"])
    assert store.impact("data:raw").nodes["occurrence:a/local"]["kind"] == "occurrence"
    output = subprocess.check_output(
        [
            sys.executable,
            "-m",
            "docforge.provenance",
            "trace",
            "data:result",
            "--root",
            str(tmp_path),
        ]
    )
    assert json.loads(output) == trace


def test_payload_requires_mark_identity():
    point = {"x": 1, "y": 2}
    panel = dict(
        id="a",
        title="Counts",
        kind="bar",
        resource="data:raw",
        series=[dict(points=[point])],
    )
    with pytest.raises(ValueError):
        validate_panel(panel)
    point["selector"] = ["row[id=a]", "row[id=b]"]
    validate_panel(panel)
    with pytest.raises(ValueError):
        validate_panel(dict(panel, kind="script"))
