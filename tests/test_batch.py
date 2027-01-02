"""Batch runs: isolated failures, bounded parallelism and preserved outputs."""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from docforge import batch as batch_module
from docforge.batch import BatchJob, load_batch, run_batch
from docforge.cli import main


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "figures").mkdir()
    for name in ("one", "two", "three"):
        (tmp_path / f"{name}.csv").write_text("a,b,v\nx,y,1\nx,z,2\n", encoding="utf-8")
        (tmp_path / f"figures/{name}.json").write_text(json.dumps({
            "schema": "docforge.figure.v1", "id": name, "width_mm": 60, "height_mm": 40, "panels": [
                {"id": "cells", "kind": "scene", "provider": "table-heatmap", "inputs": {"table": f"{name}.csv"},
                 "settings": {"row": "a", "column": "b", "value": "v"}}]}), encoding="utf-8")
    for name in ("main", "notes"):
        (tmp_path / f"{name}.md").write_text(f"# {name}\n\nText.\n", encoding="utf-8")
    (tmp_path / "docforge.pipeline.json").write_text(json.dumps({
        "schema": "docforge.pipeline.v1", "documents": [
            {"id": name, "source": {"format": "markdown", "inputs": [f"{name}.md"]}, "outputs": ["docx"]}
            for name in ("main", "notes")]}), encoding="utf-8")
    return tmp_path


def _jobs(root: Path, *jobs: dict) -> tuple[BatchJob, ...]:
    (root / "batch.json").write_text(json.dumps({"schema": "docforge.batch.v1", "jobs": list(jobs)}), encoding="utf-8")
    return load_batch(root, "batch.json")


def _figure(name: str, **changes) -> dict:
    return {"id": name, "kind": "figure", "figure": name, "output": f"out/{name}.svg", **changes}


def test_failures_are_isolated_and_previous_outputs_survive(root: Path, capsys) -> None:
    compiles = [{"id": f"build-{name}", "kind": "compile", "targets": [name], "output": f"dist/{name}"} for name in ("main", "notes")]
    _jobs(root, _figure("one"), compiles[0], _figure("two"), compiles[1], _figure("three"))
    command = ["batch", "batch.json", "--workspace", str(root), "-j", "3"]
    assert main(command) == 0
    first = json.loads(capsys.readouterr().out)
    assert [job["id"] for job in first["jobs"]] == ["one", "build-main", "two", "build-notes", "three"]
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file() and path.parts[-2] in {"out", "main"}}
    assert len(before) >= 11

    (root / "two.csv").write_text("a,b,v\nx,y,broken\n", encoding="utf-8")
    (root / "main.md").unlink()
    (root / "one.csv").write_text("a,b,v\nx,y,7\n", encoding="utf-8")
    assert main(command) == 1
    second = json.loads(capsys.readouterr().out)
    assert {job["id"]: job["status"] for job in second["jobs"]} == {
        "one": "pass", "build-main": "fail", "two": "fail", "build-notes": "pass", "three": "pass"}
    assert (second["passed"], second["failed"]) == (3, 2)
    assert "must be numeric" in second["jobs"][2]["error"]
    assert str(root) not in json.dumps(second)
    changed = {path.name for path, payload in before.items() if path.read_bytes() != payload}
    assert "one.svg" in changed and not any(name.startswith("two.") for name in changed)
    assert all(path.read_bytes() == payload for path, payload in before.items() if path.parts[-2] == "main")


def test_parallelism_is_bounded(root: Path, monkeypatch) -> None:
    lock, active, peak = threading.Lock(), 0, 0

    def work(*_args):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.03)
        with lock:
            active -= 1
        return {}

    monkeypatch.setattr(batch_module, "_figure", work)
    jobs = tuple(BatchJob(f"j{index}", "figure", f"out/{index}.svg", figure="one", format="svg") for index in range(8))
    assert run_batch(root, jobs, workers=2).success and peak == 2
    for workers in (0, 17, True):
        with pytest.raises(ValueError, match="workers"):
            run_batch(root, jobs, workers=workers)


def test_parallel_and_serial_exports_are_identical(root: Path) -> None:
    jobs = _jobs(root, *(_figure(name) for name in ("one", "two", "three")))
    serial = run_batch(root, jobs, workers=1)
    assert [job.detail for job in run_batch(root, jobs, workers=3).jobs] == [job.detail for job in serial.jobs]


@pytest.mark.parametrize(("jobs", "message"), [
    ([_figure("one"), _figure("one", output="out/b.svg")], "ids must be unique"),
    ([_figure("one"), _figure("two", output="OUT/one.svg")], "same output"),
    ([_figure("one"), _figure("two", output="out/one.svg.receipt.json", format="svg")], "same output"),
    ([_figure("one", output="dist/one.svg"), {"id": "c", "kind": "compile", "output": "dist"}], "inside the output"),
    ([_figure("one", output="../one.svg")], "output"), ([_figure("one", output="/tmp/one.svg")], "output"),
    ([_figure("one", output="one.gif")], "html, png, svg or pdf"), ([_figure("one", extra=1)], "unknown fields"),
    ([{"id": "x", "kind": "shell", "output": "x"}], "needs kind"), ([], "1 to"),
])
def test_an_invalid_batch_runs_nothing(root: Path, jobs: list, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        _jobs(root, *jobs)
    assert not (root / "out").exists() and not (root / "dist").exists()


def test_files_that_are_not_earlier_exports_are_never_replaced(root: Path) -> None:
    jobs = _jobs(root, _figure("one"))
    assert run_batch(root, jobs).success and run_batch(root, jobs).success
    for name in ("out/one.svg", "source.svg"):
        (root / name).write_text("<svg>edited by hand</svg>", encoding="utf-8")
        result = run_batch(root, _jobs(root, _figure("one", output=name)))
        assert not result.success and "left as it is" in result.jobs[0].detail["error"]
        assert (root / name).read_text(encoding="utf-8") == "<svg>edited by hand</svg>"
