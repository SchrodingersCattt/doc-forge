from __future__ import annotations

import json
from pathlib import Path

import pytest

from docforge.data import (
    DataError, DataResolver, candidate_lock, impact, read_registry, recorded_run, trace, verify_lock,
)


def test_reimported_identical_bytes_invalidate_descendants(tmp_path: Path) -> None:
    def sample(version: int) -> None:
        with recorded_run(tmp_path, id="acquire", parameters={"revision": version}) as run:
            run.write_json("raw", "raw.json", {"n": 2})

    sample(1)
    for source, output in [("raw", "derived"), ("derived", "summary")]:
        with recorded_run(tmp_path, id="measure") as run:
            run.input("data:" + source)
            run.write_json(output, output + ".json", {"result": 4})
    registry = read_registry(tmp_path)
    lock = candidate_lock(tmp_path, registry)
    before = {path: path.read_bytes() for path in tmp_path.glob("*.json")}
    sample(2)
    assert verify_lock(tmp_path, registry, lock).get("summary").state == "stale"
    with pytest.raises(DataError, match="data:raw"):
        candidate_lock(tmp_path, registry)
    with pytest.raises(DataError, match="data:raw"):
        DataResolver(tmp_path, registry, lock).resolve("data:summary#/result")
    assert DataResolver(tmp_path, registry, lock, mode="draft").resolve("data:summary#/result").state == "stale"
    assert all(item.outdated for item in impact(tmp_path, registry, "data:raw").derived)
    hops = trace(tmp_path, registry, "data:derived").hops
    assert hops[0].outdated and hops[1].state == "unavailable"
    assert hops[1].version == lock.get("raw").version
    with pytest.raises(DataError, match="unavailable"):
        trace(tmp_path, registry, "data:raw@" + lock.get("raw").version)
    for path, content in before.items():
        path.write_bytes(content)
    assert verify_lock(tmp_path, registry, lock).ok


def test_caller_cannot_change_a_later_resolution(tmp_path: Path) -> None:
    with recorded_run(tmp_path, id="save") as run:
        run.write_json("sample", "sample.json", {"rows": [{"n": 1}]})
    registry = read_registry(tmp_path)
    resolver = DataResolver(tmp_path, registry, candidate_lock(tmp_path, registry))
    record = resolver.resolve("data:sample#/rows")
    record.value[0]["n"] = 2
    record.receipt.parameters["run"] = "changed"
    fresh = resolver.resolve("data:sample#/rows/0/n")
    assert fresh.quantity.value == 1
    assert fresh.receipt.parameters["run"] == "save"
    assert fresh.to_inspection()["selector"] == "#/rows/0/n"


def test_inspection_refuses_private_nested_values_without_disclosing_them(tmp_path: Path) -> None:
    private = str(tmp_path / "private.txt")
    with recorded_run(tmp_path, id="save") as run:
        run.write_json("sample", "sample.json", {"record": [{"origin": private}]})
    registry = read_registry(tmp_path)
    result = DataResolver(tmp_path, registry, candidate_lock(tmp_path, registry)).resolve("data:sample#/record")
    with pytest.raises(DataError) as caught:
        result.to_inspection()
    assert caught.value.code == "data.inspection_private"
    assert private not in str(caught.value)
    assert json.loads((tmp_path / "sample.json").read_bytes())["record"][0]["origin"] == private
