"""The shipped heatmap provider: every cell maps to the record it was drawn from."""

from __future__ import annotations

import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
from lxml import html
from PIL import Image

from docforge.cli import main
from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.contracts import CapabilityReport, digest_bytes
from docforge.data import DataRegistry, candidate_lock, write_lock, write_registry
from docforge.figures import (
    FigureProvider, FigureSpec, PanelSpec, ProviderMark, ProviderRender, TABLE_HEATMAP, inspect_figure, render_figure,
    resolve_figure,
)

CSV = "method,setting,score\nA,low,1\nA,high,3.50\nB,low,2\n"


def _spec(**settings) -> FigureSpec:
    return FigureSpec("grid", 100, 60, (PanelSpec(
        "cells", "scene", title="Scores", provider="table-heatmap", inputs={"table": "scores.csv"},
        settings=settings or {"row": "method", "column": "setting", "value": "score"}),))


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "scores.csv").write_text(CSV, encoding="utf-8")
    return tmp_path


def test_marks_cover_the_pixels_of_the_records_they_name(root: Path) -> None:
    figure = resolve_figure(_spec(), workspace=root)
    panel = figure.panels[0]
    assert [dict(mark.fields) for mark in panel.marks] == [
        {"method": "A", "setting": "low", "score": "1"}, {"method": "A", "setting": "high", "score": "3.50"},
        {"method": "B", "setting": "low", "score": "2"}]
    with Image.open(BytesIO(panel.raster)) as image:
        pixels = image.convert("RGB")
        shades = []
        for mark in panel.marks:
            x, y, _, _ = mark.box
            shades.append(pixels.getpixel((round(x * pixels.width) + 3, round(y * pixels.height) + 3)))
    # The scale is monotonic: 1 < 2 < 3.5 get darker, so each box holds its own record's color.
    assert sum(shades[0]) > sum(shades[2]) > sum(shades[1])
    view = inspect_figure(figure)
    ref = str(figure.mark_ref("cells", panel.marks[1]))
    assert ref.endswith("#row[method=A,setting=high]")
    assert view.inspection["resources"][ref]["record"]["score"] == "3.50"
    page = html.fromstring(render_figure(figure, format="html").payload)
    assert len(page.xpath("//*[@data-df-ref=$ref]", ref=ref)) == 2
    states = {item.name: item.status for item in render_figure(figure, format="html").capabilities.capabilities}
    assert states["figure.mark-selection"] == "supported" and states["figure.vector"] == "degraded"


def test_version_follows_data_settings_and_provider(root: Path) -> None:
    first = resolve_figure(_spec(), workspace=root).version
    assert resolve_figure(_spec(), workspace=root).version == first
    other = replace(TABLE_HEATMAP, version=digest_bytes(b"another build"))
    assert resolve_figure(_spec(), workspace=root, providers={"table-heatmap": other}).version != first
    (root / "scores.csv").write_text(CSV.replace("3.50", "3.51"), encoding="utf-8")
    assert resolve_figure(_spec(), workspace=root).version != first


@pytest.mark.parametrize(("content", "settings", "message"), [
    (CSV + "A,low,9\n", {}, "duplicate key"), (CSV + "C,low,n/a\n", {}, "must be numeric"), (CSV + "C,low,\n", {}, "must be numeric"),
    (CSV + "C,low,/home/someone/x\n", {}, "must be numeric"), (CSV + "/home/someone/x,low,2\n", {}, "machine path"),
    ("method,setting,score\n", {}, "no records"), (CSV, {"row": "method", "column": "setting", "value": "absent"}, "no column"),
    (CSV, {"row": "method", "column": "method", "value": "score"}, "different columns"), (CSV, {"row": "method"}, "needs the settings"),
])
def test_ambiguous_or_unusable_tables_are_refused(root: Path, content: str, settings: dict, message: str) -> None:
    (root / "scores.csv").write_text(content, encoding="utf-8")
    with pytest.raises(ValueError, match=message):
        resolve_figure(_spec(**settings), workspace=root)


def test_provider_marks_are_validated(root: Path) -> None:
    with pytest.raises(ValueError, match="inside the capture"):
        ProviderMark({"a": "1"}, {"a": "1"}, (0.5, 0, 0.6, 1))
    with pytest.raises(ValueError, match="inside the capture"):
        ProviderMark({"a": "1"}, {"a": "1"}, (float("nan"), 0, 1, 1))
    capture = TABLE_HEATMAP.render
    mark = ProviderMark({"a": "1"}, {"a": "1"}, (0, 0, 1, 1))
    twice = FigureProvider("table-heatmap", TABLE_HEATMAP.version,
                           lambda context: ProviderRender(capture(context).payload, CapabilityReport("x"), (mark, mark)))
    with pytest.raises(ValueError, match="same record"):
        resolve_figure(_spec(), workspace=root, providers={"table-heatmap": twice})


def test_command_and_compiled_document_use_the_provider_and_withhold_ungranted_records(root: Path, capsys) -> None:
    write_registry(root, DataRegistry())
    write_lock(root, candidate_lock(root, DataRegistry()))
    (root / "figures").mkdir()
    (root / "figures/grid.json").write_text(json.dumps({"schema": "docforge.figure.v1", **_spec().to_dict()}), encoding="utf-8")
    assert main(["figure", "export", "grid", "--workspace", str(root), "-o", str(root / "grid.svg")]) == 0
    (root / "main.md").write_text("# Main\n\n![Scores](docforge-figures/grid.png)\n", encoding="utf-8")
    target: dict = {"figures": {"grid": "figures/grid.json"}}
    for grants in ([], ["figure:grid/cells"]):
        target["public_evidence"] = grants
        (root / "docforge.pipeline.json").write_text(json.dumps({
            "schema": "docforge.pipeline.v1",
            "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
            "policy": {"scientific": {"targets": {"main": target}}},
        }), encoding="utf-8")
        result = compile_targets(root, load_spec(root), BuildRequest())
        assert result.success, result.pipeline.report
        page = html.fromstring((root / "dist/main.html").read_bytes())
        assert len(page.xpath('//*[contains(@data-df-ref,"/marks@")]')) == (6 if grants else 0)
        assert ("3.50" in (root / "dist/main.html").read_text(encoding="utf-8")) is bool(grants)
