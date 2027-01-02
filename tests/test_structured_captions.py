from __future__ import annotations

import json

import pytest
from docx import Document
from PIL import Image

from docforge.captions import SCHEMA, load_captions, resolve_captions
from docforge.cli import main
from docforge.markdown import parse_markdown

TABLE = "| a | b |\n|---|---|\n| 1 | 2 |\n"


def _figure(**extra):
    return {"id": "fig-a", "kind": "figure", "lead": "Response of *system* $x^2$.",
            "panels": [{"label": "a", "text": "Raw<sup>2</sup> \\citep{key1}."},
                       {"label": "b", "text": "See [site](https://example.org)."}], **extra}


def _write(tmp_path, source, captions):
    Image.new("RGB", (20, 20), "white").save(tmp_path / "p.png")
    md = tmp_path / "main.md"
    md.write_text(source, encoding="utf-8")
    sidecar = tmp_path / "captions.json"
    sidecar.write_text(json.dumps({"schema": SCHEMA, "captions": captions}), encoding="utf-8")
    return md, sidecar


SOURCE = (
    "See {{ref:fig-a.b}} and {{ref:tab}}; literal `{{ref:nope}}`.\n\n"
    "![first](p.png)\n\nFigure 7. Legacy caption.\n\n"
    "![Alt description](p.png)\n\n{{caption:fig-a}}\n\n"
    "Table 1. Authored.\n\n" + TABLE + "\n{{caption:tab}}\n\n" + TABLE
)
TAB = {"id": "tab", "kind": "table", "lead": "Values."}


def test_resolves_numbers_refs_rich_text_and_manifest(tmp_path):
    md, sidecar = _write(tmp_path, SOURCE, [_figure(), TAB])
    assert main(["captions", str(md), "--captions", str(sidecar), "--numbering-prefix", "S"]) == 0
    text = (tmp_path / "main.resolved.md").read_text(encoding="utf-8")
    assert "See Figure S2b and Table S1; literal `{{ref:nope}}`." in text
    assert ("Figure S2. Response of *system* $x^2$. (a) Raw<sup>2</sup> \\citep{key1}. "
            "(b) See [site](https://example.org).") in text
    assert "![Alt description](p.png)" in text and "Table: Values." in text
    record = json.loads((tmp_path / "main.captions-manifest.json").read_text(encoding="utf-8"))
    assert record["captions_file"]["sha256"].startswith("sha256:")
    assert record["captions"][0]["panel_check"] == "unverified"
    assert [b.kind for b in parse_markdown(tmp_path / "main.resolved.md")].count("table_caption") == 2
    out = tmp_path / "out.docx"
    assert main(["md2docx", str(tmp_path / "main.resolved.md"), "-o", str(out), "--numbering-prefix", "S"]) == 0
    visible = "\n".join(p.text for p in Document(str(out)).paragraphs)
    assert "Figure S2. Response" in visible and "Table S1. Values." in visible
    assert "Alt description" not in visible
    with pytest.raises(FileExistsError):
        resolve_captions([md], sidecar)


def test_panel_labels_are_checked_against_figure_manifest(tmp_path):
    md, sidecar = _write(tmp_path, "![x](p.png)\n\n{{caption:fig-a}}\n", [_figure()])
    spec = tmp_path / "fig.json"
    panels = [{"id": name, "kind": "asset", "path": "p.png"} for name in ("a", "b")]
    payload = {"schema": "docforge.figure.v1", "id": "fig-a", "width_mm": 80, "height_mm": 40, "panels": panels}
    spec.write_text(json.dumps(payload), encoding="utf-8")
    assert resolve_captions([md], sidecar, figures=[spec])["captions"][0]["panel_check"] == "verified"
    spec.write_text(json.dumps({**payload, "panels": panels[:1]}), encoding="utf-8")
    with pytest.raises(ValueError, match="Panel mismatch"):
        resolve_captions([md], sidecar, figures=[spec], force=True)


@pytest.mark.parametrize("source, message", [
    ("![x](p.png)\n\n{{caption:missing}}\n", "unresolved caption id"),
    ("![x](p.png)\n\n{{caption:fig-a}}\n\nFigure 1. Other.\n", "competing caption"),
    ("Text.\n\n{{caption:fig-a}}\n", "must follow its image"),
    ("![x](p.png)\n\n{{caption:fig-a}}\n\n![x](p.png)\n\n{{caption:fig-a}}\n", "already placed"),
    ("![x](p.png)\n\n{{caption:fig-a}}\n\n{{ref:fig-a.z}}\n", "Unresolved panel"),
    ("{{ref:other}}\n", "Unresolved caption reference"),
    ("Table: Other.\n\n{{caption:tab}}\n\n" + TABLE, "competing caption"),
])
def test_rejects_ambiguous_or_unresolved_input(tmp_path, source, message):
    md, sidecar = _write(tmp_path, source, [_figure(), TAB])
    with pytest.raises(ValueError, match=message):
        resolve_captions([md], sidecar)
    assert not (tmp_path / "main.resolved.md").exists()


def test_rejects_duplicate_panels_and_unresolved_build(tmp_path):
    duplicate = _figure(panels=[{"label": "a", "text": "x"}, {"label": "a", "text": "y"}])
    md, sidecar = _write(tmp_path, "![x](p.png)\n\n{{caption:fig-a}}\n", [duplicate])
    with pytest.raises(ValueError, match="duplicate panel"):
        load_captions(sidecar)
    with pytest.raises(ValueError, match="docforge captions"):
        parse_markdown(md)
