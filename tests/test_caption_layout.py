"""Opt-in caption layout policy.

Measurement tests draw synthetic PDFs with PyMuPDF. The last tests render
with LibreOffice.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from docx import Document
from docx.shared import Pt

from docforge.cli import main
from docforge.docxmd.verify import _soffice
from docforge.gates import CaptionPolicy, caption_gate, measure_captions
from docforge.gates import captions as captions_module
from docforge.pipeline import PipelineRunner, Registry

fitz = pytest.importorskip("fitz")

FIGURE = [
    "Figure 1. Overview of the synthetic setup with", "panel (a) showing the input and panel (b)",
    "showing the response of the system under", "three conditions that were repeated twice",
    "and averaged before plotting the mean value",
]
POLICY = CaptionPolicy(figure_max_lines=5, table_max_lines=5)


def _png(path: Path) -> Path:
    pixmap = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 20, 10), False)
    pixmap.clear_with(90)
    pixmap.save(path)
    return path


def _docx(tmp_path: Path, caption: str, *, style: str | None = "Caption") -> Path:
    document = Document()
    document.add_picture(str(_png(tmp_path / "f.png")), width=Pt(200), height=Pt(100))
    document.add_paragraph(caption, style=style)
    document.save(tmp_path / "paper.docx")
    return tmp_path / "paper.docx"


def _pdf(tmp_path: Path, pages: list[list[str]], *, image_page: int = 1, caption_y: float = 190) -> Path:
    document = fitz.open()
    image = _png(tmp_path / "f.png")
    for number, lines in enumerate(pages, 1):
        page = document.new_page(width=595, height=842)
        if number == image_page:
            page.insert_image(fitz.Rect(72, 72, 272, 172), filename=str(image))
        top = caption_y if number == 1 else 72
        for index, text in enumerate(lines):
            page.insert_text((72, top + 14 * index), text, fontsize=10)
        page.insert_text((290, 810), str(number), fontsize=9)
    document.save(tmp_path / "paper.pdf")
    return tmp_path / "paper.pdf"


def _codes(report: dict) -> list[str]:
    return [item["code"] for item in report["findings"]]


def test_five_lines_pass_and_six_fail(tmp_path: Path) -> None:
    docx = _docx(tmp_path, " ".join(FIGURE))
    report = measure_captions(docx, _pdf(tmp_path, [FIGURE]), POLICY)
    assert report["status"] == "passed", report["findings"]
    assert report["captions"][0]["lines"] == 5
    assert report["captions"][0]["figure_adjacent"] is True

    six = [*FIGURE, "as stated in the methods section."]
    docx = _docx(tmp_path, " ".join(six))
    report = measure_captions(docx, _pdf(tmp_path, [six]), POLICY)
    assert report["status"] == "failed"
    assert _codes(report) == ["caption.line_budget"]


def test_page_split_fails_unless_allowed(tmp_path: Path) -> None:
    docx = _docx(tmp_path, " ".join(FIGURE))
    pdf = _pdf(tmp_path, [FIGURE[:2], FIGURE[2:]])
    report = measure_captions(docx, pdf, POLICY)
    assert report["captions"][0]["pages"] == [1, 2]
    assert _codes(report) == ["caption.page_split"]
    assert measure_captions(docx, pdf, CaptionPolicy(allow_caption_page_split=True))["status"] == "passed"


def test_caption_away_from_figure_fails(tmp_path: Path) -> None:
    docx = _docx(tmp_path, " ".join(FIGURE))
    report = measure_captions(docx, _pdf(tmp_path, [[], FIGURE]), POLICY)
    assert _codes(report) == ["caption.figure_detached"]
    report = measure_captions(docx, _pdf(tmp_path, [FIGURE], caption_y=500), POLICY)
    assert _codes(report) == ["caption.figure_detached"]


def test_missing_and_ambiguous_mapping_are_unverified(tmp_path: Path) -> None:
    docx = _docx(tmp_path, " ".join(FIGURE))
    report = measure_captions(docx, _pdf(tmp_path, [FIGURE[:3]]), POLICY)
    assert report["status"] == "unverified" and report["captions"][0]["lines"] is None
    report = measure_captions(docx, _pdf(tmp_path, [FIGURE, FIGURE]), POLICY)
    assert report["status"] == "unverified" and report["captions"][0]["mapping"] == "ambiguous"


def test_unstyled_labelled_caption_is_found_and_body_text_is_not(tmp_path: Path) -> None:
    docx = _docx(tmp_path, " ".join(FIGURE), style=None)
    assert measure_captions(docx, _pdf(tmp_path, [FIGURE]), POLICY)["captions"][0]["label"] == "Figure 1"
    docx = _docx(tmp_path, "An ordinary sentence.", style=None)
    report = measure_captions(docx, _pdf(tmp_path, [["An ordinary sentence."]]), POLICY)
    assert report["captions"] == [] and _codes(report) == ["caption.unidentified"]


def _table_docx(tmp_path: Path) -> Path:
    document = Document()
    document.add_paragraph("Table 1. Synthetic values.", style="Caption")
    table = document.add_table(rows=3, cols=2)
    for row, cells in zip(table.rows, (("Name", "Value"), ("alpha", "1"), ("beta", "2"))):
        row.cells[0].text, row.cells[1].text = cells
    document.save(tmp_path / "table.docx")
    return tmp_path / "table.docx"


def test_table_caption_must_keep_initial_rows(tmp_path: Path) -> None:
    docx = _table_docx(tmp_path)
    together = [["Table 1. Synthetic values.", "Name", "alpha", "beta"]]
    assert measure_captions(docx, _pdf(tmp_path, together, image_page=0), POLICY)["status"] == "passed"
    orphan = [["Table 1. Synthetic values.", "Name"], ["Name", "alpha", "beta"]]
    assert _codes(measure_captions(docx, _pdf(tmp_path, orphan, image_page=0), POLICY)) == ["caption.table_detached"]


def test_policy_rejects_shrinking_and_unknown_keys() -> None:
    for value in ({"allow_font_shrink": True}, {"max_lines": 5}, {"figure_max_lines": 0}):
        with pytest.raises(ValueError):
            CaptionPolicy.from_mapping(value)


def _no_renderer(requested: str):
    raise ValueError("no renderer is installed")


@pytest.mark.parametrize(("required", "published"), [(True, False), (False, True)])
def test_unverified_strict_gate_cannot_publish(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, required: bool, published: bool,
) -> None:
    monkeypatch.setattr("docforge.workspace.pdf_engine.resolve_pdf_renderer", _no_renderer)
    _docx(tmp_path, " ".join(FIGURE))

    def copy(context):
        context.output_path("paper.docx").write_bytes(context.source_path("paper.docx").read_bytes())
        return {"artifacts": [captions_artifact]}

    from docforge.pipeline import ArtifactRef

    captions_artifact = ArtifactRef("paper", "docx", "paper.docx")
    registry = Registry()
    registry.register_stage("copy", copy)
    registry.register_gate(captions_module.VALIDATOR_KIND, captions_module.validate_caption_policy)
    spec = {
        "schema": "docforge.pipeline.v1",
        "stages": [{"id": "copy", "kind": "copy", "produces": ["paper"]}],
        "gates": [{
            "id": "captions", "kind": "caption-policy", "required": required,
            "parameters": {"artifact": "paper", "caption_policy": {"figure_max_lines": 5}},
        }],
    }
    result = PipelineRunner(registry).run(spec, tmp_path, output_dir=tmp_path / "dist")
    assert result.success is published
    assert (tmp_path / "dist").exists() is published
    assert "caption.renderer_unavailable" in [item.code for item in result.diagnostics]


def test_cli_exits_one_when_unverified(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("docforge.workspace.pdf_engine.resolve_pdf_renderer", _no_renderer)
    docx = _docx(tmp_path, "Figure 1. Short.")
    policy = tmp_path / "policy.json"
    policy.write_text(json.dumps({"caption_policy": {"figure_max_lines": 5}}), encoding="utf-8")
    report = tmp_path / "report.json"
    assert main(["gate", "captions", str(docx), "--policy", str(policy), "--report", str(report)]) == 1
    assert json.loads(report.read_text(encoding="utf-8"))["status"] == "unverified"


@pytest.mark.skipif(_soffice() is None, reason="LibreOffice (soffice) is unavailable")
@pytest.mark.parametrize("columns", [1, 2])
def test_libreoffice_measures_short_and_long_captions(tmp_path: Path, columns: int) -> None:
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn

    def build(caption: str) -> Path:
        docx = _docx(tmp_path, caption)
        document = Document(docx)
        if columns == 2:
            properties = document.sections[0]._sectPr
            cols = properties.find(qn("w:cols"))
            if cols is None:
                cols = OxmlElement("w:cols")
                properties.append(cols)
            cols.set(qn("w:num"), "2")
        document.save(docx)
        return docx

    short = caption_gate(build("Figure 1. A short synthetic caption."), POLICY, engine="libreoffice")
    assert short["status"] == "passed", short
    assert short["captions"][0]["lines"] == 1
    assert short["renderer"]["engine"] == "libreoffice" and short["renderer"]["version"]

    text = "Figure 1. " + "This synthetic sentence keeps the caption going for many lines. " * 14
    long = caption_gate(build(text), POLICY, engine="libreoffice")
    assert long["captions"][0]["mapping"] == "exact-text", long
    assert long["captions"][0]["lines"] > 5
    assert "caption.line_budget" in _codes(long)
