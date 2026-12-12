from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path

import pytest
from docforge.contracts import Binding, digest_bytes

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


def test_inspection_checks_decoded_pointer_keys(tmp_path: Path) -> None:
    private = (tmp_path / "source.dat").as_posix()
    with recorded_run(tmp_path, id="save") as run:
        run.write_json("sample", "sample.json", {private: 7})
    registry = read_registry(tmp_path)
    selector = "/" + private.replace("~", "~0").replace("/", "~1")
    point = DataResolver(tmp_path, registry, candidate_lock(tmp_path, registry)).resolve("data:sample#" + selector)
    assert point.quantity.value == 7
    with pytest.raises(DataError) as caught:
        point.to_inspection()
    assert caught.value.code == "data.inspection_private" and private not in str(caught.value)


def test_inspection_preserves_opaque_upstream_figure_selector(tmp_path: Path) -> None:
    with recorded_run(tmp_path, id="capture") as run:
        run.write_json("point", "point.json", 7)
    registry = read_registry(tmp_path)
    point = DataResolver(tmp_path, registry, candidate_lock(tmp_path, registry)).resolve("data:point")
    upstream = Binding("source", "figure:diagram#row[axis]", digest_bytes(b"scene"))
    point = replace(point, receipt=replace(point.receipt, inputs=(upstream,)))
    assert point.to_inspection()["upstream"] == [upstream.to_dict()]


@pytest.mark.parametrize(("name", "role"), [("observations.txt", "input"), ("analysis.py", "code")])
def test_declared_local_file_change_blocks_current_resolution_and_lock(
    tmp_path: Path, name: str, role: str,
) -> None:
    (tmp_path / "observations.txt").write_bytes(b"2\n")
    (tmp_path / "analysis.py").write_bytes(b"# accepts one reading\n")
    with recorded_run(tmp_path, id="summarize", code=["analysis.py"]) as run:
        run.input("observations.txt")
        run.write_json("summary", "summary.json", {"result": 2})
    with recorded_run(tmp_path, id="restate") as run:
        run.input("data:summary")
        run.write_json("display", "display.json", {"value": 2})
    registry = read_registry(tmp_path)
    lock = candidate_lock(tmp_path, registry)
    files = {path.name: path.read_bytes() for path in tmp_path.iterdir() if path.is_file()}
    reference = f"data:display@{lock.get('display').version}#/value"
    assert DataResolver(tmp_path, registry, lock).resolve(reference).quantity.value == 2

    path = tmp_path / name
    path.write_bytes(b"changed\n")
    report = verify_lock(tmp_path, registry, lock)
    assert report.get("summary").state == report.get("display").state == "stale"
    with pytest.raises(DataError, match=name) as blocked:
        candidate_lock(tmp_path, registry)
    assert blocked.value.code == "data.lock_blocked"
    with pytest.raises(DataError, match=name) as stale:
        DataResolver(tmp_path, registry, lock).resolve(reference)
    assert stale.value.code == "data.stale"
    assert DataResolver(tmp_path, registry, lock, mode="draft").resolve(reference).state == "stale"
    hop = trace(tmp_path, registry, "data:summary").hops[0]
    pin = next(item for item in hop.inputs if item.path == name)
    assert hop.outdated and pin.role == role and pin.current is False
    path.unlink()
    assert verify_lock(tmp_path, registry, lock).get("display").state == "stale"

    archive = tmp_path / "archive"
    archive.mkdir()
    for filename, data in files.items():
        (archive / filename).write_bytes(data)
    verified = DataResolver(archive, read_registry(archive), lock).resolve(reference)
    assert verified.state == "current" and verified.quantity.value == 2


def test_unavailable_imported_inputs_do_not_claim_local_freshness(tmp_path: Path) -> None:
    from docforge.contracts import Actor, Binding, Receipt, digest_bytes, write_receipt
    from docforge.data import DataArtifact, DataRegistry

    payload = b'{"result":2}'
    (tmp_path / "summary.json").write_bytes(payload)
    archived = digest_bytes(b"archived observations")
    receipt = Receipt(
        kind="data.import", subject="data:summary", actor=Actor("tool", "archive"), evidence="imported",
        status="pass", inputs=(Binding("input", "data:archived", archived),),
        outputs=(Binding("output", "data:summary", digest_bytes(payload)),),
        parameters={"unregistered_inputs": {"archive.txt": archived}},
    )
    write_receipt(receipt, tmp_path, "summary.receipt.json")
    registry = DataRegistry((DataArtifact("summary", "summary.json", "json", receipt="summary.receipt.json"),))
    lock = candidate_lock(tmp_path, registry)
    assert verify_lock(tmp_path, registry, lock).ok
    hop = trace(tmp_path, registry, "data:summary").hops[0]
    assert [item.current for item in hop.inputs] == [None, None]
    assert not hop.outdated


def test_versioned_feedback_traces_to_older_unavailable_estimate(tmp_path: Path) -> None:
    with recorded_run(tmp_path, id="initial") as run:
        run.write_json("estimate", "estimate.json", {"value": 2})
    old_version = candidate_lock(tmp_path, read_registry(tmp_path)).get("estimate").version
    with recorded_run(tmp_path, id="feedback") as run:
        run.input("data:estimate")
        run.write_json("feedback", "feedback.json", {"adjustment": 1})
    with recorded_run(tmp_path, id="refine") as run:
        run.input("data:feedback")
        run.write_json("estimate", "estimate.json", {"value": 3})
    registry = read_registry(tmp_path)
    hops = trace(tmp_path, registry, "data:estimate").hops
    assert [(item.artifact, item.state) for item in hops] == [
        ("estimate", "present"), ("feedback", "present"), ("estimate", "unavailable"),
    ]
    assert hops[-1].version == old_version and hops[0].version != old_version
