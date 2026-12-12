"""Shared scientific TeX graphics through the actual HTML and Word builds."""

from __future__ import annotations

import json
from base64 import b64decode
from pathlib import Path
from zipfile import ZipFile

import pytest
from docx import Document
from lxml import html
from PIL import Image

from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.contracts import digest_bytes
from docforge.data import DataRegistry, candidate_lock, read_registry, recorded_run, write_lock, write_registry
from docforge.workspace import preview


def _declare(root: Path, source: str, *, figures: dict[str, str] | None = None) -> None:
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "latex", "main": source}, "outputs": ["docx", "html"]}],
        "policy": {"scientific": {"targets": {
            "main": {"figures": figures or {}, "public_evidence": ["data:points"]},
        }}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")


def _tex_source(path: Path, *graphic_names: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    graphics = "\n".join(r"\includegraphics[width=0.6\linewidth]{" + name + "}" for name in graphic_names)
    path.write_text(
        r"\documentclass{article}" "\n"
        r"\begin{document}" "\n"
        r"\section*{Results}" "\n\n"
        r"\begin{figure}" "\n"
        r"\centering" "\n"
        f"{graphics}\n"
        r"\caption{Observed points.}" "\n"
        r"\end{figure}" "\n"
        r"\end{document}" "\n",
        encoding="utf-8",
    )


def _png(path: Path, color: str) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (47, 29), color).save(path)
    return path.read_bytes()


@pytest.mark.parametrize(("source", "graphic", "resolved", "shadowed"), [
    ("main.tex", "ordinary.png", "ordinary.png", None),
    ("papers/main.tex", "../assets/ordinary.png", "assets/ordinary.png", None),
    ("papers/main.tex", "panels/ordinary.png", "papers/figures/panels/ordinary.png", "papers/panels/ordinary.png"),
])
def test_authored_tex_graphic_shares_exact_asset_in_word_html_and_preview(
    tmp_path: Path, source: str, graphic: str, resolved: str, shadowed: str | None,
) -> None:
    _tex_source(tmp_path / source, graphic)
    payload = _png(tmp_path / resolved, "red")
    if shadowed:
        _png(tmp_path / shadowed, "blue")
    registry = DataRegistry()
    write_registry(tmp_path, registry)
    write_lock(tmp_path, candidate_lock(tmp_path, registry))
    _declare(tmp_path, source)
    spec = load_spec(tmp_path)

    release = compile_targets(tmp_path, spec, BuildRequest(strict=True))
    draft = preview(tmp_path, spec, ("main",))
    for result in (release, draft):
        assert result.success, result.pipeline.report
        projection = result.plan.scientific.targets["main"]
        figure, = [block for block in projection.document.walk() if block.kind == "figure"]
        assert figure.attr("path") == resolved
        assert [(asset.path, asset.payload) for asset in projection.assets] == [(resolved, payload)]
        assert any(pin.path == resolved and pin.digest == digest_bytes(payload) for pin in result.plan.scientific.files)
        page = html.fromstring((result.manifest.parent / "main.html").read_bytes())
        image, = page.xpath("//figure/img/@src")
        assert image.startswith("data:image/png;base64,")
        assert b64decode(image.split(",", 1)[1]) == payload
        assert page.xpath("//figure/figcaption/text()") == ["Observed points."]

    docx = release.manifest.parent / "main.docx"
    assert len(Document(docx).inline_shapes) == 1
    with ZipFile(docx) as archive:
        assert [archive.read(name) for name in archive.namelist() if name.startswith("word/media/")] == [payload]


def test_multi_graphic_tex_float_blocks_release_and_reports_preview(tmp_path: Path) -> None:
    source = tmp_path / "main.tex"
    with recorded_run(tmp_path, id="observe") as run:
        run.write_table("points", "points.csv", [{"id": "a", "x": 1, "y": 2}, {"id": "b", "x": 2, "y": 3}], key=["id"])
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    panel = {"dataset": "data:points", "x": "x", "y": "y"}
    figures = {}
    for figure_id, panels in {
        "combined": [{"id": "dots", "kind": "scatter", **panel}, {"id": "curve", "kind": "line", **panel}],
        "second": [{"id": "curve", "kind": "line", **panel}],
    }.items():
        figure = {
            "schema": "docforge.figure.v1", "id": figure_id, "width_mm": 90, "height_mm": 55,
            "dpi": 150, "columns": len(panels), "panels": panels,
        }
        figures[figure_id] = f"{figure_id}.json"
        (tmp_path / figures[figure_id]).write_text(json.dumps(figure), encoding="utf-8")
    _declare(tmp_path, source.name, figures=figures)
    _tex_source(source, "docforge-figures/combined.png")
    spec = load_spec(tmp_path)

    release = compile_targets(tmp_path, spec, BuildRequest(strict=True))
    assert release.success, release.pipeline.report
    assert len(Document(release.manifest.parent / "main.docx").inline_shapes) == 1
    page = html.fromstring((release.manifest.parent / "main.html").read_bytes())
    assert len(page.xpath("//figure[starts-with(@data-df-ref, 'figure:combined@')]")) == 1
    for panel_name in ("dots", "curve"):
        assert len(page.xpath("//*[starts-with(@data-df-ref, $prefix)]", prefix=f"figure:combined/{panel_name}@")) == 1
    manifest = release.manifest.read_bytes()

    _tex_source(source, "docforge-figures/combined.png", "docforge-figures/second.png")
    for strict in (True, False):
        refused = compile_targets(tmp_path, spec, BuildRequest(strict=strict))
        assert not refused.success
        problem, = [item for item in refused.pipeline.diagnostics if item.code == "latex.figure_multiple_graphics"]
        assert problem.severity == "error"
        assert problem.details["graphics"] == 2 and problem.details["target"] == "main"
        assert "mixed-panel saved figure" in problem.message
        assert release.manifest.read_bytes() == manifest

    draft = preview(tmp_path, spec, ("main",))
    assert draft.success, draft.pipeline.report
    warning, = [item for item in draft.pipeline.diagnostics if item.code == "latex.figure_multiple_graphics"]
    assert warning.severity == "warning"
    page = html.fromstring((draft.manifest.parent / "main.html").read_bytes())
    assert len(page.xpath("//figure[starts-with(@data-df-ref, 'figure:combined@')]")) == 1
    assert not page.xpath("//figure[starts-with(@data-df-ref, 'figure:second@')]")
    assert page.xpath("//figure/figcaption/text()") == ["Observed points."]
