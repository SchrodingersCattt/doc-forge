"""Concurrent publication, registered input pins and rollback of producer outputs."""

from __future__ import annotations

import multiprocessing
from pathlib import Path
from unittest.mock import patch

import pytest

from docforge import publish
from docforge.contracts import digest_bytes
from docforge.data import (
    DataArtifact, DataError, DataRegistry, candidate_lock, import_artifact, read_registry,
    recorded_run, verify_lock, write_registry,
)
from docforge.data import emit


def _produce(workspace: Path, name: str, value: int = 1) -> None:
    with recorded_run(workspace, id=name) as run:
        run.write_json(name, f"{name}.json", {"value": value})


def _hold_publication(workspace, entered, release) -> None:
    original = emit.publish_files

    def wait_before_replace(*args, **kwargs):
        entered.set()
        if not release.wait(30):
            raise RuntimeError("timed out waiting for competing writer")
        return original(*args, **kwargs)

    with patch.object(emit, "publish_files", wait_before_replace):
        _produce(workspace, "first")


def test_overlapping_analysis_and_import_preserve_all_registrations(tmp_path: Path) -> None:
    (tmp_path / "observed.json").write_text("7", encoding="utf-8")
    with recorded_run(tmp_path, id="outer") as run:
        run.write_json("outer", "outer.json", {"value": 3})
        _produce(tmp_path, "inner")
        import_artifact(tmp_path, id="observed", path="observed.json", format="json")
    registry = read_registry(tmp_path)
    assert registry.ids == ("inner", "observed", "outer")
    assert verify_lock(tmp_path, registry, candidate_lock(tmp_path, registry)).ok


def test_independent_process_cannot_enter_another_writers_publication(tmp_path: Path) -> None:
    ctx = multiprocessing.get_context("spawn")
    entered, release = ctx.Event(), ctx.Event()
    writer = ctx.Process(target=_hold_publication, args=(tmp_path, entered, release))
    (tmp_path / "imported.json").write_text("4", encoding="utf-8")
    writer.start()
    try:
        assert entered.wait(30)
        with pytest.raises(DataError) as recorded:
            _produce(tmp_path, "second")
        with pytest.raises(DataError) as imported:
            import_artifact(tmp_path, id="imported", path="imported.json", format="json")
        with pytest.raises(DataError) as registry_write:
            write_registry(tmp_path, DataRegistry())
        assert {err.value.code for err in (recorded, imported, registry_write)} == {"data.registry_busy"}
        assert not (tmp_path / "second.json").exists()
        assert not (tmp_path / "imported.json.receipt.json").exists()
    finally:
        release.set()
        writer.join(30)
    assert writer.exitcode == 0
    _produce(tmp_path, "second")
    import_artifact(tmp_path, id="imported", path="imported.json", format="json")
    assert read_registry(tmp_path).ids == ("first", "imported", "second")


def test_registry_install_failure_rolls_back_payloads_receipts_and_registry(tmp_path: Path, monkeypatch) -> None:
    _produce(tmp_path, "existing")
    registry = read_registry(tmp_path)
    accepted = candidate_lock(tmp_path, registry)
    before = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    original_replace = publish.os.replace

    def fail_registry_install(source, target):
        if Path(target).name == "docforge.data.json" and ".partial." in Path(source).name:
            raise OSError("simulated registry install failure")
        return original_replace(source, target)

    monkeypatch.setattr(publish.os, "replace", fail_registry_install)
    with pytest.raises(RuntimeError, match="restored"):
        with recorded_run(tmp_path, id="second") as run:
            run.write_json("existing", "existing.json", {"value": 2})
            run.write_json("added", "added.json", {"value": 3})
    assert {path.name: path.read_bytes() for path in tmp_path.iterdir()} == before
    assert verify_lock(tmp_path, read_registry(tmp_path), accepted).ok


def test_registered_input_explicit_version_and_declared_format(tmp_path: Path) -> None:
    _produce(tmp_path, "raw")
    with pytest.raises(DataError) as wrong:
        with recorded_run(tmp_path, id="step") as run:
            run.input(f"data:raw@{digest_bytes(b'other version')}")
    assert wrong.value.code == "data.version_mismatch"
    (tmp_path / "broken.json").write_text("{", encoding="utf-8")
    write_registry(tmp_path, read_registry(tmp_path).with_artifact(DataArtifact("broken", "broken.json", "json")))
    with pytest.raises(DataError) as corrupt:
        with recorded_run(tmp_path, id="step") as run:
            run.input("broken.json")
    assert corrupt.value.code == "data.corrupt"


@pytest.mark.parametrize("change", ["receipt", "units", "corrupt", "removed"])
def test_complete_registered_input_is_rechecked_at_publication(tmp_path: Path, change: str) -> None:
    (tmp_path / "raw.json").write_text("7", encoding="utf-8")
    import_artifact(tmp_path, id="raw", path="raw.json", format="json", note="original")
    initial = read_registry(tmp_path)
    version = candidate_lock(tmp_path, initial).get("raw").version
    with pytest.raises(DataError) as caught:
        with recorded_run(tmp_path, id="step") as run:
            run.input(f"data:raw@{version}")
            run.write_json("result", "result.json", {"value": 7})
            if change == "receipt":
                import_artifact(tmp_path, id="raw", path="raw.json", format="json", note="remeasured")
            elif change == "units":
                write_registry(tmp_path, initial.with_artifact(initial.get("raw").with_changes(units={"": "m"})))
            elif change == "corrupt":
                (tmp_path / "raw.json").write_text("{", encoding="utf-8")
            else:
                write_registry(tmp_path, DataRegistry())
    assert caught.value.code == "data.input_changed"
    assert not (tmp_path / "result.json").exists()
    assert not (tmp_path / "result.json.receipt.json").exists()
