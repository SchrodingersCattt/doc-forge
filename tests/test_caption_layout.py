"""Opt-in caption layout policy.

Measurement tests draw synthetic PDFs with PyMuPDF. The last tests render
with LibreOffice.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from docx import Document
from docx.enum.text import WD_BREAK
from docx.oxml import OxmlElement, parse_xml
from docx.oxml.ns import nsdecls, qn
from docx.shared import Inches, Pt

from docforge.cli import main
from docforge.docxmd.verify import _soffice
from docforge.gates import CaptionPolicy, apply_caption_layout, caption_gate, measure_captions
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
        top = caption_y if number == 1 else 90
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


def _rows_docx(tmp_path: Path, count: int, *, size: float | None = None) -> Path:
    document = Document()
    document.add_paragraph("Table 1. Synthetic values.", style="Caption")
    table = document.add_table(rows=count + 1, cols=2)
    for index, row in enumerate(table.rows):
        row.cells[0].text = "Header" if index == 0 else f"item{index:03d}"
        row.cells[1].text = "value"
    table.rows[0]._tr.get_or_add_trPr().append(OxmlElement("w:tblHeader"))
    document.save(tmp_path / "rows.docx")
    return tmp_path / "rows.docx"


@pytest.mark.parametrize(("last", "codes"), [(1, ["caption.one_row_continuation"]), (3, [])])
def test_multipage_tables_pass_unless_one_row_continues(tmp_path: Path, last: int, codes: list[str]) -> None:
    docx = _rows_docx(tmp_path, 6)
    rows = [f"item{index:03d}" for index in range(1, 7)]
    pages = [["Table 1. Synthetic values.", "Header", *rows[:-last]], ["Header", *rows[-last:]]]
    report = measure_captions(docx, _pdf(tmp_path, pages, image_page=0), POLICY)
    assert _codes(report) == codes, report["findings"]


def test_near_empty_continuation_page_is_opt_in(tmp_path: Path) -> None:
    docx = _docx(tmp_path, "Figure 1. Short.")
    pdf = _pdf(tmp_path, [["Figure 1. Short."], ["One stray line."]])
    assert measure_captions(docx, pdf, POLICY)["status"] == "passed"
    strict = CaptionPolicy(near_empty_page_fraction=0.1)
    assert _codes(measure_captions(docx, pdf, strict)) == ["caption.near_empty_page"]
    document = Document(docx)
    document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    document.add_paragraph("One stray line.")
    document.save(docx)
    assert measure_captions(docx, pdf, strict)["status"] == "passed"


def test_alt_text_is_not_counted_and_field_labels_are(tmp_path: Path) -> None:
    docx = _docx(tmp_path, "Figure ")
    document = Document(docx)
    for extent in document.element.body.iter(qn("wp:docPr")):
        extent.set("descr", "A long alternative description that is never printed")
    paragraph = document.paragraphs[-1]
    paragraph._p.append(parse_xml(
        f'<w:fldSimple {nsdecls("w")} w:instr="SEQ Figure"><w:r><w:t>1</w:t></w:r></w:fldSimple>'
    ))
    paragraph.add_run(". Generated label.")
    document.save(docx)
    report = measure_captions(docx, _pdf(tmp_path, [["Figure 1. Generated label."]]), POLICY)
    assert report["status"] == "passed", report["findings"]
    assert report["captions"][0]["lines"] == 1


def test_list_numbered_caption_is_unverified(tmp_path: Path) -> None:
    docx = _docx(tmp_path, "Generated by a list.")
    document = Document(docx)
    document.paragraphs[-1]._p.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 1
    document.save(docx)
    report = measure_captions(docx, _pdf(tmp_path, [["1. Generated by a list."]]), POLICY)
    assert report["status"] == "unverified"


def test_fix_applies_controls_without_touching_text_or_fonts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("docforge.workspace.pdf_engine.resolve_pdf_renderer", _no_renderer)
    source = _rows_docx(tmp_path, 6)
    before = source.read_bytes()
    report = apply_caption_layout(source, tmp_path / "fixed.docx", POLICY)
    assert report["status"] == "unverified" and report["actions"]
    assert source.read_bytes() == before
    old, new = Document(source), Document(tmp_path / "fixed.docx")
    assert [p.text for p in old.paragraphs] == [p.text for p in new.paragraphs]
    assert new.paragraphs[0].paragraph_format.keep_with_next is True
    assert new.paragraphs[0].paragraph_format.keep_together is True
    rows = new.tables[0].rows
    assert rows[0]._tr.find(f"{qn('w:trPr')}/{qn('w:cantSplit')}") is not None
    assert rows[5].cells[0].paragraphs[0].paragraph_format.keep_with_next is True
    assert rows[3].cells[0].paragraphs[0].paragraph_format.keep_with_next is None
    assert not list(new.element.body.iter(qn("w:sz")))
    with pytest.raises(ValueError):
        apply_caption_layout(source, source, POLICY)


@pytest.mark.parametrize("with_policy", [False, True])
def test_only_the_opt_in_stage_changes_or_blocks_a_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, with_policy: bool,
) -> None:
    monkeypatch.setattr("docforge.workspace.pdf_engine.resolve_pdf_renderer", _no_renderer)
    source = _docx(tmp_path, "Figure 1. Short.")

    def copy(context):
        from docforge.pipeline import ArtifactRef

        context.output_path("raw.docx").write_bytes(context.source_path("paper.docx").read_bytes())
        return {"artifacts": [ArtifactRef("raw", "raw", "raw.docx")]}

    registry = Registry()
    registry.register_stage("copy", copy)
    registry.register_stage(captions_module.STAGE_KIND, captions_module.run_caption_layout)
    stages = [{"id": "copy", "kind": "copy", "produces": ["raw"]}]
    if with_policy:
        stages.append({
            "id": "layout", "kind": "caption-layout", "depends_on": ["copy"], "consumes": ["raw"], "produces": ["paper"],
            "parameters": {"output": "paper.docx", "artifact_id": "paper", "caption_policy": {}},
        })
    spec = {"schema": "docforge.pipeline.v1", "stages": stages}
    result = PipelineRunner(registry).run(spec, tmp_path, output_dir=tmp_path / "dist")
    assert result.success is not with_policy, result.diagnostics
    if with_policy:
        assert not (tmp_path / "dist").exists()
        assert "caption.renderer_unavailable" in [item.code for item in result.diagnostics]
    else:
        assert (tmp_path / "dist" / "raw.docx").read_bytes() == source.read_bytes()
        assert not [item for item in result.diagnostics if item.code.startswith("caption.")]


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


LIBREOFFICE = pytest.mark.skipif(_soffice() is None, reason="LibreOffice (soffice) is unavailable")


def _render(docx: Path, policy: CaptionPolicy = POLICY) -> dict:
    return caption_gate(docx, policy, engine="libreoffice")


def _tall_docx(tmp_path: Path, height: float) -> Path:
    document = Document()
    section = document.sections[0]
    section.page_height, section.page_width = Inches(11), Inches(8.5)
    document.add_paragraph("Text before the figure. " * 12)
    document.add_picture(str(_png(tmp_path / "f.png")), width=Inches(4), height=Inches(height))
    document.add_paragraph("Figure 1. " + "A synthetic sentence for this tall figure. " * 5, style="Caption")
    document.save(tmp_path / "tall.docx")
    return tmp_path / "tall.docx"


@LIBREOFFICE
def test_libreoffice_fixes_a_figure_that_nearly_fills_the_page(tmp_path: Path) -> None:
    source = _tall_docx(tmp_path, 8.8)
    assert "caption.figure_detached" in _codes(_render(source))
    blocked = apply_caption_layout(source, tmp_path / "blocked.docx", POLICY, engine="libreoffice")
    assert blocked["status"] == "failed" and "caption.cannot_fit" in _codes(blocked), blocked
    policy = CaptionPolicy(figure_max_lines=5, min_figure_scale=0.7)
    fixed = apply_caption_layout(source, tmp_path / "fixed.docx", policy, engine="libreoffice")
    assert fixed["status"] == "passed", fixed
    assert fixed["captions"][0]["figure_adjacent"] is True
    assert Document(tmp_path / "fixed.docx").inline_shapes[0].height < Inches(8.8)


@LIBREOFFICE
def test_libreoffice_keeps_figure_with_caption_without_resizing(tmp_path: Path) -> None:
    source = _tall_docx(tmp_path, 7.9)
    fixed = apply_caption_layout(source, tmp_path / "fixed.docx", POLICY, engine="libreoffice")
    assert fixed["status"] == "passed", fixed
    assert Document(tmp_path / "fixed.docx").inline_shapes[0].height == Inches(7.9)


@LIBREOFFICE
def test_libreoffice_follows_custom_font_and_width(tmp_path: Path) -> None:
    text = "Figure 1. " + "A synthetic sentence for the width check. " * 4
    docx = _docx(tmp_path, text)
    base = _render(docx)["captions"][0]["lines"]
    document = Document(docx)
    document.styles["Caption"].font.size = Pt(16)
    document.save(docx)
    larger = _render(docx)["captions"][0]["lines"]
    document.sections[0].left_margin = document.sections[0].right_margin = Inches(2.5)
    document.save(docx)
    narrower = _render(docx)["captions"][0]["lines"]
    assert base < larger < narrower


@LIBREOFFICE
def test_libreoffice_maps_math_citation_and_link(tmp_path: Path) -> None:
    docx = _docx(tmp_path, "Figure 1. Energy ")
    document = Document(docx)
    paragraph = document.paragraphs[-1]
    paragraph._p.append(parse_xml(f'<m:oMath {nsdecls("m")}><m:r><m:t>E</m:t></m:r></m:oMath>'))
    paragraph.add_run(" from earlier work")
    paragraph.add_run("12").font.superscript = True
    paragraph.add_run(" and the ")
    paragraph._p.append(parse_xml(
        f'<w:hyperlink {nsdecls("w")} w:anchor="top"><w:r><w:t>linked record</w:t></w:r></w:hyperlink>'
    ))
    paragraph.add_run(".")
    document.save(docx)
    report = _render(docx)
    assert report["status"] == "passed", report
    assert report["captions"][0]["lines"] == 1


@LIBREOFFICE
def test_libreoffice_accepts_an_intentional_multipage_table(tmp_path: Path) -> None:
    report = _render(_rows_docx(tmp_path, 90))
    assert report["status"] == "passed", report
    assert report["page_count"] > 1 and report["captions"][0]["one_row_continuation"] is False


@LIBREOFFICE
def test_libreoffice_one_row_continuation_is_found_and_fixed(tmp_path: Path) -> None:
    for count in range(30, 70):
        report = _render(_rows_docx(tmp_path, count))
        # The first overflow can be the empty paragraph after the table alone,
        # so search for the row count that sends exactly one row over.
        if "caption.one_row_continuation" in _codes(report):
            break
    assert "caption.one_row_continuation" in _codes(report), report
    fixed = apply_caption_layout(
        tmp_path / "rows.docx", tmp_path / "fixed.docx", POLICY, engine="libreoffice",
    )
    assert fixed["status"] == "passed", fixed
