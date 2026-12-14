"""Producer helpers, receipts, lineage and impact of ``docforge.data``."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from docforge.contracts import Actor, Binding, Receipt, absolute_path_locations, digest_bytes, write_receipt
from docforge.data import (
    DataArtifact,
    DataError,
    DataRegistry,
    DataResolver,
    Lineage,
    UsageRecord,
    UsageSet,
    candidate_lock,
    impact,
    import_artifact,
    read_lock,
    read_registry,
    read_usage,
    recorded_run,
    trace,
    verify_lock,
    write_lock,
    write_registry,
    write_usage,
)

RAW = "sample,energy\na1,1.20\nb2,1.30\n"


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(DataError) as caught:
        call(*args, **kwargs)
    return caught.value.code


def _snapshot(ws: Path) -> dict[str, bytes]:
    return {path.relative_to(ws).as_posix(): path.read_bytes() for path in ws.rglob("*") if path.is_file()}


def _analyse(ws: Path, *, scale: str = "1", note: str = "first run") -> None:
    """A two-step analysis: raw table -> per-sample table -> summary JSON."""

    with recorded_run(ws, id="normalize", parameters={"scale": scale, "note": note}, code=["analysis/steps.py"]) as run:
        run.input("data:raw.samples")
        run.input("calibration/offsets.txt", role="calibration")
        rows = [{"sample": "a1", "energy": Decimal("1.20") * Decimal(scale)}, {"sample": "b2", "energy": Decimal("1.30") * Decimal(scale)}]
        run.write_table("table.normalized", "derived/normalized.csv", rows, key=["sample"], units={"energy": "eV"})
    with recorded_run(ws, id="summarize") as run:
        run.input("derived/normalized.csv")
        mean = (Decimal("1.20") + Decimal("1.30")) * Decimal(scale) / 2
        run.write_json("result.summary", "derived/summary.json", {"mean": {"value": float(mean), "unit": "eV"}}, role="analysis")


@pytest.fixture()
def ws(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "raw").mkdir(parents=True)
    (root / "raw" / "samples.csv").write_text(RAW, encoding="utf-8")
    (root / "calibration").mkdir()
    (root / "calibration" / "offsets.txt").write_text("0.0\n", encoding="utf-8")
    (root / "analysis").mkdir()
    (root / "analysis" / "steps.py").write_text("# analysis code\n", encoding="utf-8")
    import_artifact(root, id="raw.samples", path="raw/samples.csv", format="table", key=["sample"])
    _analyse(root)
    write_lock(root, candidate_lock(root, read_registry(root)))
    return root


def test_recorded_run_writes_outputs_receipts_and_registry(ws: Path) -> None:
    registry = read_registry(ws)
    assert registry.get("table.normalized").receipt == "derived/normalized.csv.receipt.json"
    datum = DataResolver(ws, registry, read_lock(ws)).resolve("data:result.summary#/mean")
    assert datum.evidence == "recorded" and datum.quantity.value == Decimal("1.25")
    receipt = datum.receipt
    assert receipt.kind == "data.transform" and receipt.status == "pass" and receipt.actor.id == "docforge.data.recorded_run"
    assert receipt.inputs[0].ref.startswith("data:table.normalized@sha256:")
    assert receipt.outputs == (Binding("output", "data:result.summary", datum.payload_digest),)
    normalized = DataResolver(ws, registry, read_lock(ws)).resolve("data:table.normalized#row[sample=a1]/energy")
    parameters = normalized.receipt.parameters
    assert parameters["arguments"] == {"scale": "1", "note": "first run"}
    assert list(parameters["code"]) == ["analysis/steps.py"]
    assert parameters["unregistered_inputs"] == {
        "calibration/offsets.txt": digest_bytes((ws / "calibration" / "offsets.txt").read_bytes()),
    }
    assert "python" in parameters and absolute_path_locations(parameters) == ()
    assert verify_lock(ws, registry, read_lock(ws)).ok


def test_failed_recorded_run_leaves_registry_and_lock_untouched(ws: Path) -> None:
    before = _snapshot(ws)
    with pytest.raises(RuntimeError, match="analysis failed"):
        with recorded_run(ws, id="broken") as run:
            run.input("data:raw.samples")
            run.write_json("result.broken", "derived/broken.json", {"value": 1})
            run.write_json("result.summary", "derived/other.json", {"value": 2})
            raise RuntimeError("analysis failed")
    assert _snapshot(ws) == before
    assert not list(ws.rglob(".*partial*"))


def test_run_refusals_write_nothing(ws: Path) -> None:
    before = _snapshot(ws)
    with pytest.raises(DataError) as caught:
        with recorded_run(ws, id="escape") as run:
            run.write_json("result.escape", "../outside.json", {"value": 1})
    assert caught.value.code == "data.path"
    with pytest.raises(DataError) as caught:
        with recorded_run(ws, id="escape") as run:
            run.input("../outside.txt")
    assert caught.value.code == "data.path"
    with pytest.raises(DataError) as caught:
        with recorded_run(ws, id="clobber") as run:
            run.write_json("result.clobber", "analysis/steps.py", {"value": 1})
    assert caught.value.code == "data.path"  # an unregistered file is not overwritten
    with pytest.raises(DataError) as caught:
        with recorded_run(ws, id="text") as run:
            run.write_table("table.text", "derived/text.csv", [{"k": "a", "v": "1.5"}], key=["k"])
    assert caught.value.code == "data.payload_invalid"  # text that would read back as a number
    with pytest.raises(DataError) as caught:
        with recorded_run(ws, id="nan") as run:
            run.write_json("result.nan", "derived/nan.json", {"value": float("nan")})
    assert caught.value.code == "data.payload_invalid"
    assert _snapshot(ws) == before
    assert not (ws.parent / "outside.json").exists()


def test_input_changed_during_the_run_fails_it(ws: Path) -> None:
    before = _snapshot(ws)
    with pytest.raises(DataError) as caught:
        with recorded_run(ws, id="race") as run:
            run.input("calibration/offsets.txt")
            (ws / "calibration" / "offsets.txt").write_text("0.1\n", encoding="utf-8")
            run.write_json("result.race", "derived/race.json", {"value": 1})
    assert caught.value.code == "data.input_changed"
    after = _snapshot(ws)
    assert after.pop("calibration/offsets.txt") != before.pop("calibration/offsets.txt")
    assert after == before


def test_import_never_writes_a_recorded_receipt(ws: Path) -> None:
    registry = read_registry(ws)
    receipt = DataResolver(ws, registry, read_lock(ws)).resolve("data:raw.samples#row[sample=a1]/energy").receipt
    assert (receipt.evidence, receipt.status, receipt.kind) == ("imported", "not_applicable", "data.import")
    assert receipt.limitations
    (ws / "raw" / "other.json").write_text('{"value": 1}', encoding="utf-8")
    import_artifact(ws, id="raw.other", path="raw/other.json", format="json", actor=Actor("human", "reviewer-1"))
    other = DataResolver(ws, read_registry(ws), None, mode="draft").resolve("data:raw.other#/value")
    assert other.receipt.actor == Actor("human", "reviewer-1") and other.evidence == "imported"
    assert _code(import_artifact, ws, id="raw.escape", path="../outside.json", format="json") == "data.path"
    with pytest.raises(FileNotFoundError):
        import_artifact(ws, id="raw.absent", path="raw/absent.json", format="json")
    (ws / "raw" / "broken.json").write_text("{", encoding="utf-8")
    assert _code(import_artifact, ws, id="raw.broken", path="raw/broken.json", format="json") == "data.corrupt"


def test_trace_walks_to_the_roots_with_explicit_unknowns(ws: Path) -> None:
    registry = read_registry(ws)
    (ws / "raw" / "legacy.json").write_text('{"value": 3}', encoding="utf-8")
    registry = registry.with_artifact(DataArtifact("raw.legacy", "raw/legacy.json", "json"))
    write_registry(ws, registry)
    result = trace(ws, registry, "data:result.summary#/mean")
    assert [hop.artifact for hop in result.hops] == ["result.summary", "table.normalized", "raw.samples"]
    summary, normalized, raw = result.hops
    assert summary.evidence == "recorded" and summary.inputs[0].artifact == "table.normalized"
    assert [(item.artifact, item.path, item.current) for item in normalized.inputs] == [
        ("raw.samples", "", True),
        ("", "calibration/offsets.txt", True),
        ("", "analysis/steps.py", True),
    ]
    assert raw.evidence == "imported" and raw.inputs == ()
    legacy = trace(ws, registry, "data:raw.legacy").hops[0]
    assert legacy.evidence == "unknown" and legacy.note == "no receipt: provenance unknown"
    assert absolute_path_locations(result.to_dict()) == ()


def test_receipt_input_that_is_not_registered_is_reported(ws: Path) -> None:
    (ws / "derived" / "orphan.json").write_text('{"value": 1}', encoding="utf-8")
    payload = digest_bytes((ws / "derived" / "orphan.json").read_bytes())
    receipt = Receipt(
        kind="data.transform", subject="data:result.orphan", actor=Actor("tool", "external.tool"),
        evidence="recorded", status="pass", inputs=(Binding("input", "data:gone.away", digest_bytes(b"x")),),
        outputs=(Binding("output", "data:result.orphan", payload),),
    )
    write_receipt(receipt, ws, "derived/orphan.json.receipt.json")
    registry = read_registry(ws).with_artifact(
        DataArtifact("result.orphan", "derived/orphan.json", "json", receipt="derived/orphan.json.receipt.json"),
    )
    hop = trace(ws, registry, "data:result.orphan").hops[0]
    assert [(item.artifact, item.ref, item.current) for item in hop.inputs] == [("", "data:gone.away", None)]


def test_recomputed_input_marks_downstream_outdated(ws: Path) -> None:
    registry = read_registry(ws)
    old_version = read_lock(ws).get("result.summary").version
    usage = UsageSet((
        UsageRecord("occurrence:main/abstract/value-1", (f"data:result.summary@{old_version}#/mean",)),
        UsageRecord("figure:response/panel_a", ("data:table.normalized#row[sample=a1]/energy",)),
        UsageRecord("figure:response/panel_b", ("data:table.normalized#row[sample=b2]/energy",)),
        UsageRecord("occurrence:si/table-1", ("data:raw.samples",)),
    ))
    write_usage(ws, usage, "usage/main.json")
    assert read_usage(ws, "usage/main.json") == usage
    clean = impact(ws, registry, "data:raw.samples", [usage])
    assert [(item.id, item.depth, item.outdated) for item in clean.derived] == [
        ("table.normalized", 1, False), ("result.summary", 2, False),
    ]
    assert {item.consumer for item in clean.consumers} == {
        "occurrence:main/abstract/value-1", "figure:response/panel_a", "figure:response/panel_b", "occurrence:si/table-1",
    }
    assert not any(item.outdated for item in clean.consumers)

    narrowed = impact(ws, registry, "data:table.normalized#row[sample=a1]", [usage])
    assert {item.consumer for item in narrowed.consumers} == {"figure:response/panel_a", "occurrence:main/abstract/value-1"}

    # Recompute the normalized table with a new byte-level value that still rounds the same.
    (ws / "raw" / "samples.csv").write_text(RAW.replace("1.20", "1.2000001"), encoding="utf-8")
    import_artifact(ws, id="raw.samples", path="raw/samples.csv", format="table", key=["sample"])
    stale = impact(ws, read_registry(ws), "data:raw.samples", [usage])
    assert [(item.id, item.outdated) for item in stale.derived] == [("table.normalized", True), ("result.summary", True)]
    assert trace(ws, read_registry(ws), "data:table.normalized").hops[0].outdated
    _analyse(ws, note="second run")
    rerun = impact(ws, read_registry(ws), "data:raw.samples", [usage])
    assert not any(item.outdated for item in rerun.derived)
    outdated = {item.consumer for item in rerun.consumers if item.outdated}
    assert outdated == {"occurrence:main/abstract/value-1"}  # it pinned the old version of the summary
    assert not verify_lock(ws, read_registry(ws), read_lock(ws)).ok


def test_lineage_cycle_is_an_error_naming_the_ids(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    artifacts = []
    for name, other in (("a.one", "a.two"), ("a.two", "a.one")):
        path = f"{name}.json"
        (ws / path).write_text('{"value": 1}', encoding="utf-8")
        receipt = Receipt(
            kind="data.transform", subject=f"data:{name}", actor=Actor("tool", "external.tool"), evidence="recorded",
            status="pass", inputs=(Binding("input", f"data:{other}", digest_bytes(b'{"value": 1}')),),
            outputs=(Binding("output", f"data:{name}", digest_bytes(b'{"value": 1}')),),
        )
        write_receipt(receipt, ws, f"{path}.receipt.json")
        artifacts.append(DataArtifact(name, path, "json", receipt=f"{path}.receipt.json"))
    with pytest.raises(DataError) as caught:
        Lineage(ws, DataRegistry(tuple(artifacts)))
    assert caught.value.code == "data.lineage_cycle"
    assert "data:a.one" in str(caught.value) and "data:a.two" in str(caught.value)


@pytest.mark.parametrize(
    "record",
    [
        {"consumer": "figure:x", "uses": []},
        {"consumer": "figure:x", "uses": ["figure:y"]},
        {"consumer": "Figure 3", "uses": ["data:x"]},
        {"consumer": "figure:x", "uses": ["data:x", "data:x"]},
        {"consumer": "figure:x", "uses": ["data:x"], "extra": 1},
    ],
)
def test_bad_usage_records_are_refused(record: dict) -> None:
    with pytest.raises(DataError) as caught:
        UsageSet.from_dict({"schema": "docforge.usage.v1", "records": [record]})
    assert caught.value.code == "data.usage_invalid"


def test_usage_file_round_trip_and_schema(tmp_path: Path) -> None:
    usage = UsageSet((UsageRecord("occurrence:main/results/value-2", ("data:x@" + digest_bytes(b"v") + "#/value",)),))
    write_usage(tmp_path, usage, "usage.json")
    assert json.loads((tmp_path / "usage.json").read_text(encoding="utf-8"))["schema"] == "docforge.usage.v1"
    with pytest.raises(DataError):
        UsageSet.from_dict({"schema": "docforge.usage.v0", "records": []})
