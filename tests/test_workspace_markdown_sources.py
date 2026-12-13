"""Ordered Markdown inputs for one scientific target."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from PIL import Image

from docforge.cli import main
from docforge.compile import BuildRequest, PlanningError, compile_targets, load_spec, plan_build
from docforge.contracts import digest_bytes
from docforge.data import DataRegistry, candidate_lock, recorded_run, write_lock, write_registry


def _lock(root: Path) -> None:
    registry = DataRegistry()
    write_registry(root, registry)
    write_lock(root, candidate_lock(root, registry))


def _spec(root: Path, documents: list[dict], scientific: dict | None = None) -> None:
    payload = {
        "schema": "docforge.pipeline.v1",
        "documents": documents,
        "policy": {"scientific": scientific or {}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(payload), encoding="utf-8")


def _png(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (6, 4), color).save(path)


def test_ordered_fragments_keep_directory_images_and_source_lines(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _png(root / "left" / "plot.png", (255, 0, 0))
    _png(root / "right" / "plot.png", (0, 0, 255))
    with recorded_run(root, id="measure") as run:
        run.write_json("metric", "metric.json", {"value": 1.5, "unit": "m"})
    write_lock(root, candidate_lock(root, DataRegistry()))
    # recorded_run already wrote the registry; reload the lock from that registry.
    from docforge.data import read_registry

    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "left" / "a.md").write_text("# One\n\n![Left plot](plot.png)\n", encoding="utf-8")
    (root / "right" / "b.md").write_text(
        "# Two\n\nThe reading is {{df reading data:metric#/value decimals=1}}.\n\n![Right plot](plot.png)\n",
        encoding="utf-8",
    )
    _spec(root, [{
        "id": "main",
        "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]},
        "outputs": ["html"],
    }], {"targets": {"main": {"public_evidence": ["data:metric#/value"]}}})
    result = compile_targets(root, load_spec(root), BuildRequest(strict=True))
    assert result.success, result.pipeline.report
    page = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
    from lxml import html

    document = html.fromstring(page)
    images = document.xpath("//img/@src")
    assert len(images) == 2
    colors = []
    for src in images:
        payload = src.split(",", 1)[1]
        import base64
        from io import BytesIO
        colors.append(Image.open(BytesIO(base64.b64decode(payload))).getpixel((0, 0))[:3])
    assert colors == [(255, 0, 0), (0, 0, 255)]
    metadata = json.loads(document.get_element_by_id("df-metadata").text)
    occurrence = metadata["occurrences"]["occurrence:main/reading"]
    assert occurrence["source"] == "right/b.md"
    assert occurrence["line"] == 3
    assert occurrence["source_file_revision"] == digest_bytes((root / "right" / "b.md").read_bytes())
    identity = result.plan.scientific.targets["main"].source_identity
    assert [item[0] for item in identity] == ["left/a.md", "right/b.md"]


def test_reordering_or_resplitting_changes_input_identity(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _lock(root)
    (root / "left").mkdir()
    (root / "right").mkdir()
    (root / "left" / "a.md").write_text("Same.\n\n", encoding="utf-8")
    (root / "right" / "b.md").write_text("Same.\n\n", encoding="utf-8")
    documents = [{
        "id": "main", "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]}, "outputs": ["html"],
    }]
    _spec(root, documents)
    forward = plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)
    documents[0]["source"]["inputs"] = ["right/b.md", "left/a.md"]
    _spec(root, documents)
    backward = plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)
    assert forward.snapshot.digest != backward.snapshot.digest
    assert forward.scientific.targets["main"].revision != backward.scientific.targets["main"].revision

    single = tmp_path / "single"
    single.mkdir()
    _lock(single)
    joined = "Same.\n\n\n\nSame.\n\n"
    (single / "body.md").write_text(joined, encoding="utf-8")
    _spec(single, [{"id": "main", "source": {"format": "markdown", "inputs": ["body.md"]}, "outputs": ["html"]}])
    whole = plan_build(load_spec(single), BuildRequest(formats=("html",)), workspace=single)
    assert whole.scientific.targets["main"].source_identity == ()
    assert whole.scientific.targets["main"].revision != forward.scientific.targets["main"].revision


def test_missing_escape_and_duplicate_anchors_are_errors(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _lock(root)
    (root / "left").mkdir()
    (root / "right").mkdir()
    (root / "left" / "a.md").write_text("\\label{sec:dup}\n", encoding="utf-8")
    (root / "right" / "b.md").write_text("\\label{sec:dup}\n", encoding="utf-8")
    _spec(root, [{
        "id": "main", "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]}, "outputs": ["html"],
    }])
    with pytest.raises(ValueError, match="anchor 'sec:dup'"):
        plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)

    _spec(root, [{
        "id": "main", "source": {"format": "markdown", "inputs": ["missing.md"]}, "outputs": ["html"],
    }])
    with pytest.raises(PlanningError, match="does not exist"):
        plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)

    _spec(root, [{
        "id": "main", "source": {"format": "markdown", "inputs": ["../outside.md"]}, "outputs": ["html"],
    }])
    with pytest.raises(PlanningError, match="workspace"):
        plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)


def test_python_and_cli_plans_match_for_ordered_markdown(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _lock(root)
    (root / "left").mkdir()
    (root / "right").mkdir()
    (root / "left" / "a.md").write_text("# One\n", encoding="utf-8")
    (root / "right" / "b.md").write_text("# Two\n", encoding="utf-8")
    _spec(root, [{
        "id": "main", "source": {"format": "markdown", "inputs": ["left/a.md", "right/b.md"]}, "outputs": ["html"],
    }])
    python = plan_build(load_spec(root), BuildRequest(formats=("html",)), workspace=root)
    assert main(["compile", "--workspace", str(root), "--plan"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["snapshot"]["digest"] == python.snapshot.digest
