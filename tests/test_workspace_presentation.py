"""The presentation target of the shared compile service."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from lxml import etree

from docforge.compile import BuildRequest, PlanningError, compile_targets, load_spec
from docforge.data import candidate_lock, read_registry, recorded_run, write_lock


def _project(root: Path, text: str, **backend) -> Path:
    with recorded_run(root, id="observe") as run:
        run.write_table("points", "points.csv", [{"case": "a", "x": 1.25}], key=["case"])
    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "talk.md").write_text(text, encoding="utf-8")
    policy: dict = {"scientific": {"targets": {"talk": {"public_evidence": ["data:points#row[case=a]/x"]}}}}
    if backend:
        policy["compile"] = {"backends": {"scientific-pptx": backend}}
    (root / "docforge.pipeline.json").write_text(json.dumps({
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "talk", "source": {"format": "markdown", "inputs": ["talk.md"]}, "outputs": ["pptx", "html"]}],
        "policy": policy}), encoding="utf-8")
    return root


def _build(root: Path, **request):
    return compile_targets(root, load_spec(root), BuildRequest(formats=("pptx",), **request))


def _slides(path: Path) -> list[list[str]]:
    with zipfile.ZipFile(path) as archive:
        names = sorted(name for name in archive.namelist() if name.startswith("ppt/slides/slide"))
        return [[node.text for node in etree.fromstring(archive.read(name)).iter("{*}t")] for name in names]


def _stage(root: Path) -> dict:
    manifest = json.loads((root / "dist/manifest.json").read_text(encoding="utf-8"))
    return manifest["stages"]["compile.talk.pptx"]["provenance"]["compile"]


def test_plain_slides_carry_bound_values_and_pass_strict(tmp_path: Path) -> None:
    root = _project(tmp_path, "# Result\n\nEnergy {{df energy data:points#row[case=a]/x}} units.\n\n- first\n- second\n\n## Next\n\nDone.\n")
    result = _build(root, strict=True)
    assert result.success, result.pipeline.report
    assert _slides(root / "dist/talk.pptx") == [["Result", "Energy 1.25 units.", "first", "second"], ["Next", "Done."]]
    stage = _stage(root)
    assert stage["backend_provenance"] == {"slides": 2, "losses": {}}
    assert stage["scientific"]["usage"][0]["consumer"].startswith("occurrence:talk/")
    first = (root / "dist/talk.pptx").read_bytes()
    assert _build(root, strict=True).success and (root / "dist/talk.pptx").read_bytes() == first


def test_every_loss_is_named_and_blocks_a_strict_build(tmp_path: Path) -> None:
    root = _project(tmp_path, "Opening.\n\n# Result\n\nA **bold** [site](https://example.org) $x^2$.\n\n1. one\n\n"
                              "| k | v |\n|---|---|\n| a | {{df cell data:points#row[case=a]/x}} |\n\n### Detail\n\nMore.\n")
    result = _build(root)
    assert result.success, result.pipeline.report
    assert _slides(root / "dist/talk.pptx") == [
        ["talk", "Opening."], ["Result", "A bold site x^2.", "one", "k | v", "a | 1.25", "Detail", "More."]]
    stage = _stage(root)
    assert set(stage["backend_provenance"]["losses"]) == {
        "slide.title", "text.formatting", "link.target", "math.typesetting", "list.ordering", "table.layout", "heading.level"}
    states = {item["name"]: item["status"] for item in stage["capabilities"]["capabilities"]}
    assert states["link.target"] == "unsupported" and states["table.layout"] == "degraded"
    published = (root / "dist/talk.pptx").read_bytes()
    assert not _build(root, strict=True).success
    assert (root / "dist/talk.pptx").read_bytes() == published


def test_options_are_checked_and_an_empty_document_fails(tmp_path: Path) -> None:
    root = _project(tmp_path, "# One\n\n## Two\n\nText.\n", split_level=1, title="Talk")
    assert _build(root).success
    assert _slides(root / "dist/talk.pptx") == [["One", "Two", "Text."]]
    _project(tmp_path, "# One\n", split_level=9)
    with pytest.raises(PlanningError, match="split_level"):
        _build(root)
