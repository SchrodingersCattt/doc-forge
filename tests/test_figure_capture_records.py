"""A saved scene keeps the records and interactive view its provider declared."""

from __future__ import annotations

from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image

from docforge.contracts import Capability, CapabilityReport
from docforge.figures import FigureProvider, FigureSpec, PanelSpec, ProviderMark, ProviderRender, resolve_figure, save_captures


def _provider() -> FigureProvider:
    def render(context):
        stream = BytesIO()
        Image.new("RGB", context.size_px, "white").save(stream, "PNG")
        return ProviderRender(
            stream.getvalue(), CapabilityReport("synthetic", (Capability("scene.capture", "supported", "test image"),)),
            marks=(ProviderMark({"site": "one"}, {"value": "1"}, (0.1, 0.1, 0.2, 0.2)),),
            interactive={"id": context.panel_id, "title": "Values", "kind": "line", "resource": "data:points",
                         "series": [{"name": "one", "points": [{"x": 0, "y": 1, "selector": "/0"}]}]},
        )

    return FigureProvider("synthetic", "sha256:" + "1" * 64, render)


def test_saved_scene_has_the_same_version_marks_and_interactive_view(tmp_path: Path) -> None:
    (tmp_path / "scene.json").write_text("{}", encoding="utf-8")
    spec = FigureSpec("view", 80, 50, (PanelSpec("scene", "scene", provider="synthetic", inputs={"state": "scene.json"}),))
    live = resolve_figure(spec, workspace=tmp_path, providers={"synthetic": _provider()})
    image, = save_captures(live, tmp_path)
    saved = resolve_figure(spec, workspace=tmp_path)
    assert saved.ref == live.ref
    assert saved.panels[0].marks == live.panels[0].marks
    assert saved.panels[0].interactive == live.panels[0].interactive
    receipt = image.with_name(image.name + ".receipt.json")
    receipt.write_text(receipt.read_text(encoding="utf-8").replace('"value": "1"', '"value": "9"').replace('"value":"1"', '"value":"9"'), encoding="utf-8")
    with pytest.raises(ValueError):
        resolve_figure(spec, workspace=tmp_path)
