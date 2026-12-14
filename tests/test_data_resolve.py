"""Versions, the data lock and the resolver of ``docforge.data`` (issue 81, acceptance 2)."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from docforge.contracts import absolute_path_locations, digest_bytes
from docforge.data import (
    Conversion,
    DataArtifact,
    DataError,
    DataRegistry,
    DataResolver,
    candidate_lock,
    diff_lock,
    format_quantity,
    import_artifact,
    read_lock,
    read_registry,
    verify_lock,
    write_lock,
    write_registry,
)

SUMMARY = {
    "barrier": {"value": 1.2345, "unit": "eV", "uncertainty": 0.0051},
    "count": 12,
    "rate": 0.5,
    "converged": True,
    "method": "mean",
    "series": [1, 2, 3],
    "settings": {"window": 5},
    "nothing": None,
}
SAMPLES = "sample,temperature,energy,label\na1,300,1.25,x\na1,350,1.5,y\nb2,300,2.5,z\n"


def _write_json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2) + "\n", encoding="utf-8")


def _workspace(tmp_path: Path) -> tuple[Path, DataRegistry]:
    """A workspace with one JSON result (no receipt) and one imported keyed table, locked."""

    ws = tmp_path / "ws"
    _write_json(ws / "results" / "summary.json", SUMMARY)
    (ws / "raw").mkdir(parents=True)
    (ws / "raw" / "samples.csv").write_text(SAMPLES, encoding="utf-8")
    write_registry(ws, DataRegistry(
        (DataArtifact("result.summary", "results/summary.json", "json", units={"/rate": "s^-1"}),),
        (Conversion("eV", "meV", Decimal(1000)),),
    ))
    import_artifact(
        ws, id="raw.samples", path="raw/samples.csv", format="table", key=["sample", "temperature"],
        units={"energy": "eV"}, note="exported from the instrument",
    )
    registry = read_registry(ws)
    write_lock(ws, candidate_lock(ws, registry))
    return ws, registry


def _resolver(ws: Path, *, mode: str = "pinned", lock=None) -> DataResolver:
    registry = read_registry(ws)
    return DataResolver(ws, registry, read_lock(ws) if lock is None else lock, mode=mode)


def _code(call, *args, **kwargs) -> str:
    with pytest.raises(DataError) as caught:
        call(*args, **kwargs)
    assert caught.value.diagnostic.code == caught.value.code
    return caught.value.code


def test_resolved_values_are_classified(tmp_path: Path) -> None:
    ws, _ = _workspace(tmp_path)
    resolver = _resolver(ws)
    barrier = resolver.resolve("data:result.summary#/barrier")
    assert barrier.kind == "quantity" and barrier.state == "current" and barrier.evidence == "unknown"
    assert format_quantity(barrier.quantity, decimals=3) == "(1.234 ± 0.005) eV"
    rate = resolver.resolve("data:result.summary#/rate").quantity
    assert (rate.value, rate.unit) == (Decimal("0.5"), "s^-1")
    assert resolver.resolve("data:result.summary#/count").quantity.unit == ""
    assert resolver.resolve("data:result.summary#/converged").value is True
    assert resolver.resolve("data:result.summary#/method").kind == "text"
    assert resolver.resolve("data:result.summary#/series").kind == "array"
    assert resolver.resolve("data:result.summary#/settings").kind == "record"
    cell = resolver.resolve("data:raw.samples#row[sample=a1,temperature=350]/energy")
    assert cell.kind == "quantity" and cell.quantity.unit == "eV" and cell.quantity.value == Decimal("1.5")
    assert cell.keys == ({"sample": "a1", "temperature": "350"},) and cell.evidence == "imported"
    record = resolver.resolve("data:raw.samples#row[sample=b2,temperature=300]")
    assert record.kind == "record" and record.value["label"] == "z"
    column = resolver.resolve("data:raw.samples#column/label")
    assert column.kind == "column" and column.value == ("x", "y", "z") and len(column.keys) == 3
    assert str(cell.ref) == f"data:raw.samples@{cell.version}#row[sample=a1,temperature=350]/energy"
    assert cell.version == read_lock(ws).get("raw.samples").version


def test_resolve_table_returns_keyed_records(tmp_path: Path) -> None:
    ws, _ = _workspace(tmp_path)
    table = _resolver(ws).resolve_table("data:raw.samples")
    assert table.key == ("sample", "temperature") and table.units == {"energy": "eV"}
    assert table.records[0] == ({"sample": "a1", "temperature": "300"}, {
        "sample": "a1", "temperature": "300", "energy": Decimal("1.25"), "label": "x",
    })
    assert str(table.ref) == f"data:raw.samples@{table.version}"
    assert _code(_resolver(ws).resolve_table, "data:result.summary") == "data.value_kind"
    assert _code(_resolver(ws).resolve_table, "data:raw.samples#column/label") == "data.selector_format"


def test_inspection_is_json_safe_and_names_no_machine_path(tmp_path: Path) -> None:
    ws, _ = _workspace(tmp_path)
    record = _resolver(ws).resolve("data:raw.samples#row[sample=a1,temperature=300]/energy").to_inspection()
    text = json.dumps(record)
    assert absolute_path_locations(record) == () and str(tmp_path) not in text and str(tmp_path).replace("\\", "/") not in text
    assert record["value"] == {"value": "1.25", "unit": "eV", "uncertainty": None}
    assert record["evidence"] == "imported" and record["receipt"]["kind"] == "data.import"
    assert record["receipt"]["parameters"] == {"note": "exported from the instrument"}
    assert record["path"] == "raw/samples.csv" and record["state"] == "current"


@pytest.mark.parametrize(
    ("ref", "code"),
    [
        ("data:raw.samples#row[sample=a1]/energy", "data.selector_ambiguous"),
        ("data:raw.samples#row[sample=zz,temperature=300]", "data.selector_no_match"),
        ("data:raw.samples#row[label=x]", "data.selector_key"),
        ("data:raw.samples#row[sample=a1,temperature=300]/mass", "data.selector_column"),
        ("data:raw.samples#row[3]", "data.selector_syntax"),
        ("data:raw.samples#/0/energy", "data.selector_format"),
        ("data:raw.samples", "data.selector_required"),
        ("data:result.summary#row[sample=a1]/energy", "data.selector_format"),
        ("data:result.summary#/method/length", "data.selector_scalar"),
        ("data:result.summary#/absent", "data.selector_no_match"),
        ("data:result.summary#/nothing", "data.value_empty"),
        ("data:unknown.thing", "data.unknown_artifact"),
        ("figure:result.summary", "data.ref_kind"),
    ],
)
def test_bad_selectors_are_refused(tmp_path: Path, ref: str, code: str) -> None:
    ws, _ = _workspace(tmp_path)
    assert _code(_resolver(ws).resolve, ref) == code


def test_undeclared_conversion_is_refused_and_declared_one_applies(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    barrier = _resolver(ws).resolve("data:result.summary#/barrier").quantity
    assert format_quantity(barrier, unit="meV", decimals=0, conversions=registry.conversions) == "(1234 ± 5) meV"
    assert _code(format_quantity, barrier, unit="kJ/mol", decimals=1, conversions=registry.conversions) == (
        "data.conversion_undeclared"
    )


def test_invalid_unit_in_the_registry_is_refused(tmp_path: Path) -> None:
    ws, _ = _workspace(tmp_path)
    text = (ws / "docforge.data.json").read_text(encoding="utf-8").replace('"s^-1"', '"s^^-1"')
    (ws / "docforge.data.json").write_text(text, encoding="utf-8")
    assert _code(read_registry, ws) == "data.unit_invalid"


def test_conflicting_units_in_value_and_registry_are_refused(tmp_path: Path) -> None:
    ws, _ = _workspace(tmp_path)
    registry = read_registry(ws)
    changed = registry.with_artifact(registry.get("result.summary").with_changes(units={"/barrier": "kJ/mol"}))
    assert _code(DataResolver(ws, changed, None, mode="draft").resolve, "data:result.summary#/barrier") == (
        "data.unit_conflict"
    )


@pytest.mark.parametrize(
    ("relative", "payload", "code"),
    [
        ("results/summary.json", b'{"count": 1,', "data.corrupt"),
        ("results/summary.json", b'{"count": 1, "count": 2}', "data.corrupt"),
        ("raw/samples.csv", b"sample,temperature,energy\na1,300\n", "data.corrupt"),
        ("raw/samples.csv", b"sample,temperature,energy\na1,300,1\na1,300,2\n", "data.corrupt"),
    ],
)
def test_corrupt_payload_is_refused_in_both_modes(tmp_path: Path, relative: str, payload: bytes, code: str) -> None:
    ws, registry = _workspace(tmp_path)
    (ws / relative).write_bytes(payload)
    artifact = registry.find_path(relative)
    report = verify_lock(ws, registry, read_lock(ws))
    assert report.get(artifact.id).state == "corrupt" and not report.ok
    # A table whose receipt still names the old bytes is corrupt either way;
    # the payload is reported first.
    assert report.get(artifact.id).code == code
    for mode in ("pinned", "draft"):
        ref = "data:result.summary#/count" if artifact.format == "json" else "data:raw.samples#column/energy"
        assert _code(_resolver(ws, mode=mode).resolve, ref) == code
    assert _code(candidate_lock, ws, registry) == "data.lock_blocked"


def test_receipt_that_does_not_verify_is_corrupt(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    receipt_path = ws / "raw" / "samples.csv.receipt.json"
    record = json.loads(receipt_path.read_text(encoding="utf-8"))
    record["evidence"] = "recorded"  # upgraded by hand, digest left as it was
    receipt_path.write_text(json.dumps(record), encoding="utf-8")
    assert verify_lock(ws, registry, read_lock(ws)).get("raw.samples").code == "data.receipt_invalid"
    for mode in ("pinned", "draft"):
        assert _code(_resolver(ws, mode=mode).resolve, "data:raw.samples#column/label") == "data.receipt_invalid"


def test_receipt_for_other_bytes_is_a_mismatch(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    (ws / "raw" / "samples.csv").write_text(SAMPLES.replace("2.5", "2.6"), encoding="utf-8")
    status = verify_lock(ws, registry, read_lock(ws)).get("raw.samples")
    assert (status.state, status.code) == ("corrupt", "data.receipt_mismatch")
    assert _code(_resolver(ws, mode="draft").resolve, "data:raw.samples#column/label") == "data.receipt_mismatch"


def test_stale_artifact_fails_pinned_and_resolves_in_draft(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    lock_bytes = (ws / "docforge.data.lock.json").read_bytes()
    changed = dict(SUMMARY, count=13)
    _write_json(ws / "results" / "summary.json", changed)
    status = verify_lock(ws, registry, read_lock(ws)).get("result.summary")
    assert (status.state, status.changed) == ("stale", ("payload",))
    assert _code(_resolver(ws).resolve, "data:result.summary#/count") == "data.stale"
    datum = _resolver(ws, mode="draft").resolve("data:result.summary#/count")
    assert datum.state == "stale" and datum.dom_state == "stale" and datum.quantity.value == 13
    assert datum.version != datum.locked_version == read_lock(ws).get("result.summary").version
    assert (ws / "docforge.data.lock.json").read_bytes() == lock_bytes  # nothing advanced the lock


def test_changed_declaration_makes_a_new_version(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    changed = registry.with_artifact(registry.get("result.summary").with_changes(units={"/rate": "Hz"}))
    status = verify_lock(ws, changed, read_lock(ws)).get("result.summary")
    assert (status.state, status.changed) == ("stale", ("units",))


def test_unlocked_artifact(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    _write_json(ws / "results" / "extra.json", {"value": 1})
    registry = registry.with_artifact(DataArtifact("result.extra", "results/extra.json", "json"))
    write_registry(ws, registry)
    assert verify_lock(ws, registry, read_lock(ws)).get("result.extra").state == "unlocked"
    assert _code(_resolver(ws).resolve, "data:result.extra#/value") == "data.unlocked"
    datum = _resolver(ws, mode="draft").resolve("data:result.extra#/value")
    assert (datum.state, datum.dom_state, datum.locked_version) == ("unlocked", "unknown", None)
    assert diff_lock(read_lock(ws), candidate_lock(ws, registry)).added == ("result.extra",)


def test_wrong_version_in_a_ref_is_refused_in_both_modes(tmp_path: Path) -> None:
    ws, _ = _workspace(tmp_path)
    locked = read_lock(ws).get("result.summary").version
    other = digest_bytes(b"some other version")
    for mode in ("pinned", "draft"):
        assert _resolver(ws, mode=mode).resolve(f"data:result.summary@{locked}#/count").version == locked
        assert _code(_resolver(ws, mode=mode).resolve, f"data:result.summary@{other}#/count") == "data.version_mismatch"
    _write_json(ws / "results" / "summary.json", dict(SUMMARY, count=13))
    # Draft resolves stale bytes, but never as the locked version, nor as a version other than the lock.
    assert _code(_resolver(ws, mode="draft").resolve, f"data:result.summary@{locked}#/count") == "data.version_mismatch"
    current = _resolver(ws, mode="draft").resolve("data:result.summary#/count").version
    assert _code(_resolver(ws, mode="draft").resolve, f"data:result.summary@{current}#/count") == "data.version_mismatch"


def test_identically_rounded_new_value_is_a_new_version_and_stale(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    before = _resolver(ws).resolve("data:result.summary#/barrier")
    recomputed = dict(SUMMARY, barrier={"value": 1.2346, "unit": "eV", "uncertainty": 0.0051})
    _write_json(ws / "results" / "summary.json", recomputed)
    after = _resolver(ws, mode="draft").resolve("data:result.summary#/barrier")
    assert format_quantity(before.quantity, decimals=2) == format_quantity(after.quantity, decimals=2) == "(1.23 ± 0.01) eV"
    assert after.version != before.version and after.state == "stale"
    assert verify_lock(ws, registry, read_lock(ws)).get("result.summary").state == "stale"
    diff = diff_lock(read_lock(ws), candidate_lock(ws, registry))
    assert [(item.id, item.fields) for item in diff.changed] == [("result.summary", ("payload",))]
    assert _code(_resolver(ws).resolve, "data:result.summary#/barrier") == "data.stale"


def test_missing_file_stays_missing(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    lock_bytes = (ws / "docforge.data.lock.json").read_bytes()
    (ws / "results" / "summary.json").unlink()
    assert verify_lock(ws, registry, read_lock(ws)).get("result.summary").state == "missing"
    for mode in ("pinned", "draft"):
        assert _code(_resolver(ws, mode=mode).resolve, "data:result.summary#/count") == "data.missing"
    assert _code(candidate_lock, ws, registry) == "data.lock_blocked"
    assert not (ws / "results" / "summary.json").exists()
    assert (ws / "docforge.data.lock.json").read_bytes() == lock_bytes


def test_historical_replay_resolves_the_old_version_unchanged(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    old_lock = read_lock(ws)
    old_bytes = (ws / "results" / "summary.json").read_bytes()
    old = _resolver(ws).resolve("data:result.summary#/barrier")
    _write_json(ws / "results" / "summary.json", dict(SUMMARY, barrier={"value": 2.0, "unit": "eV"}))
    write_lock(ws, candidate_lock(ws, registry))
    new_lock = read_lock(ws)
    assert new_lock.get("result.summary").version != old_lock.get("result.summary").version
    # The old bytes come back (for example by checking out the old revision).
    (ws / "results" / "summary.json").write_bytes(old_bytes)
    replay = DataResolver(ws, registry, old_lock).resolve(f"data:result.summary@{old.version}#/barrier")
    assert (replay.version, replay.quantity, replay.state) == (old.version, old.quantity, "current")
    assert _code(DataResolver(ws, registry, new_lock).resolve, "data:result.summary#/barrier") == "data.stale"
    assert read_lock(ws) == new_lock  # resolution did not move either lock


def test_hand_edited_lock_is_refused(tmp_path: Path) -> None:
    ws, _ = _workspace(tmp_path)
    path = ws / "docforge.data.lock.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    record["artifacts"]["result.summary"]["payload"] = digest_bytes(b"other bytes")
    path.write_text(json.dumps(record), encoding="utf-8")
    assert _code(read_lock, ws) == "data.lock_invalid"
    record["artifacts"]["result.summary"]["path"] = "../outside.json"
    path.write_text(json.dumps(record), encoding="utf-8")
    assert _code(read_lock, ws) == "data.lock_invalid"


def test_changed_conversions_are_stale_for_pinned_formatting(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    assert _resolver(ws).conversions == registry.conversions
    changed = DataRegistry(registry.artifacts, (Conversion("eV", "meV", Decimal(999)),))
    assert _code(lambda: DataResolver(ws, changed, read_lock(ws)).conversions) == "data.stale"
    assert DataResolver(ws, changed, read_lock(ws), mode="draft").conversions == changed.conversions


def test_removed_artifact_and_conversions_are_reported(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    smaller = DataRegistry(tuple(item for item in registry.artifacts if item.id != "result.summary"), ())
    report = verify_lock(ws, smaller, read_lock(ws))
    assert report.get("result.summary").state == "removed" and not report.conversions_current and not report.ok
    diff = diff_lock(read_lock(ws), candidate_lock(ws, smaller))
    assert diff.removed == ("result.summary",) and diff.conversions_changed


@pytest.mark.parametrize("path", ["../outside.json", "/etc/data.json", "C:/data/x.json", "a/../../x.json"])
def test_registry_paths_cannot_escape(tmp_path: Path, path: str) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "docforge.data.json").write_text(json.dumps({
        "schema": "docforge.data.v1", "artifacts": [{"id": "x", "path": path, "format": "json"}],
    }), encoding="utf-8")
    assert _code(read_registry, ws) == "data.registry_invalid"
    assert _code(read_lock, ws, "../lock.json") == "data.path"
    assert _code(read_registry, ws, "../docforge.data.json") == "data.path"


def test_verify_and_resolve_write_nothing(tmp_path: Path) -> None:
    ws, registry = _workspace(tmp_path)
    before = {path: path.read_bytes() for path in ws.rglob("*") if path.is_file()}
    verify_lock(ws, registry, read_lock(ws))
    resolver = _resolver(ws, mode="draft")
    resolver.resolve("data:result.summary#/barrier")
    resolver.resolve_table("data:raw.samples")
    assert {path: path.read_bytes() for path in ws.rglob("*") if path.is_file()} == before
