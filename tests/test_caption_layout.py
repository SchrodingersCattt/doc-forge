"""Opt-in caption layout policy.

Measurement tests draw synthetic PDFs with PyMuPDF. The last tests render
with LibreOffice.
"""

from __future__ import annotations

import json
import os
import time
from copy import deepcopy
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
    table = document.add_table(rows=3, cols=1)
    for row, value in zip(table.rows, ("Name", "alpha", "beta")):
        row.cells[0].text = value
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


def _rows_docx(tmp_path: Path, count: int, *, cols: int = 1) -> Path:
    document = Document()
    document.add_paragraph("Table 1. Synthetic values.", style="Caption")
    table = document.add_table(rows=count + 1, cols=cols)
    for index, row in enumerate(table.rows):
        row.cells[0].text = "Header" if index == 0 else f"item{index:03d}"
        for cell in row.cells[1:]:
            cell.text = "value"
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


def _fake_gate(monkeypatch: pytest.MonkeyPatch, *codes: str) -> None:
    """Make each render report *codes* for figure caption 1, then nothing."""

    remaining = list(codes)

    def gate(docx: Path, policy: CaptionPolicy, *, engine: str = "auto") -> dict:
        code = remaining.pop(0) if remaining else None
        count = len(captions_module._read_docx(docx)[0])
        record = {"fragments": [{"bbox": [0, 0, 100, 14]}]}
        return {
            "status": "failed" if code else "passed", "captions": [record] * count,
            "findings": [{"status": "failed", "code": code, "message": code, "details": {"caption": 1}}] if code else [],
        }

    monkeypatch.setattr(captions_module, "caption_gate", gate)


def _sized_docx(tmp_path: Path, heights: list[float], caption: str = "Figure 1. Panels.") -> Path:
    document = Document()
    for height in heights:
        document.add_picture(str(_png(tmp_path / "f.png")), width=Inches(3), height=Inches(height))
    document.add_paragraph(caption, style="Caption")
    document.save(tmp_path / "sized.docx")
    return tmp_path / "sized.docx"


SCALING = CaptionPolicy(min_figure_scale=0.3)


def _heights(path: Path) -> list[int]:
    return [int(e.get("cy")) for e in Document(path).element.body.iter(qn("wp:extent"))]


@pytest.mark.parametrize("codes", [(), ("caption.line_budget",)])
def test_a_layout_that_does_not_fail_is_never_resized(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, codes: tuple,
) -> None:
    source = _sized_docx(tmp_path, [10])
    _fake_gate(monkeypatch, *codes)
    report = apply_caption_layout(source, tmp_path / "out.docx", SCALING)
    assert _heights(tmp_path / "out.docx") == _heights(source)
    assert "caption.cannot_fit" not in _codes(report)


def test_every_panel_is_scaled_and_a_cover_logo_in_a_content_control_is_not(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _sized_docx(tmp_path, [6, 6])
    document = Document(source)
    logo = deepcopy(document.paragraphs[0]._p)
    wrapper = parse_xml(f'<w:sdt {nsdecls("w")}><w:sdtContent/></w:sdt>')
    wrapper[0].append(logo)
    document.element.body.insert(0, wrapper)
    document.save(source)
    _fake_gate(monkeypatch, "caption.figure_detached")
    apply_caption_layout(source, tmp_path / "out.docx", SCALING)
    old, new = _heights(source), _heights(tmp_path / "out.docx")
    assert new[0] == old[0] and new[1] < old[1] and new[2] < old[2]
    pictures = list(Document(tmp_path / "out.docx").element.body.iter(qn("a:ext")))
    assert [int(e.get("cy")) for e in pictures if e.get("cy")] == new


def test_one_emu_difference_and_vml_fallback_are_scaled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _sized_docx(tmp_path, [10])
    document = Document(source)
    inner = next(e for e in document.element.body.iter(qn("a:ext")) if e.get("cy"))
    inner.set("cy", str(int(inner.get("cy")) + 1))
    run = document.paragraphs[0].runs[0]._r
    drawing = run.find(qn("w:drawing"))
    mc = "http://schemas.openxmlformats.org/markup-compatibility/2006"
    wrapper = parse_xml(
        f'<mc:AlternateContent xmlns:mc="{mc}" xmlns:v="urn:schemas-microsoft-com:vml" {nsdecls("w")}>'
        '<mc:Choice Requires="wps"/><mc:Fallback><w:pict><v:shape style="width:216pt;height:720pt"/></w:pict>'
        "</mc:Fallback></mc:AlternateContent>"
    )
    wrapper[0].append(drawing)
    run.append(wrapper)
    document.save(source)
    _fake_gate(monkeypatch, "caption.figure_detached")
    apply_caption_layout(source, tmp_path / "out.docx", SCALING)
    body = Document(tmp_path / "out.docx").element.body
    assert next(int(e.get("cy")) for e in body.iter(qn("a:ext")) if e.get("cy")) < Inches(10)
    assert "height:720pt" not in next(body.iter("{urn:schemas-microsoft-com:vml}shape")).get("style")


def test_hard_linked_output_is_refused(tmp_path: Path) -> None:
    source = _sized_docx(tmp_path, [1])
    os.link(source, tmp_path / "link.docx")
    with pytest.raises(ValueError):
        apply_caption_layout(source, tmp_path / "link.docx", POLICY)


def test_controls_handle_content_control_cells_and_revision_marks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _table_docx(tmp_path)
    document = Document(source)
    rows = document.tables[0].rows
    cell = rows[0]._tr.find(qn("w:tc"))
    wrapper = parse_xml(f'<w:sdt {nsdecls("w")}><w:sdtContent/></w:sdt>')
    cell.addprevious(wrapper)
    wrapper[0].append(cell)
    rows[1]._tr.get_or_add_trPr().append(parse_xml(f'<w:ins {nsdecls("w")} w:id="1" w:author="a"/>'))
    document.save(source)
    _fake_gate(monkeypatch)
    apply_caption_layout(source, tmp_path / "out.docx", POLICY)
    rows = Document(tmp_path / "out.docx").element.body.findall(f"{qn('w:tbl')}/{qn('w:tr')}")
    assert rows[0].find(f"{qn('w:trPr')}/{qn('w:cantSplit')}") is not None
    assert [child.tag for child in rows[1].find(qn("w:trPr"))] == [qn("w:cantSplit"), qn("w:ins")]


def test_continuation_check_needs_exact_cells_of_the_own_table(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, [
        ("cap", "Table 1. Values."), ("table", [["45.5"], ["45"]]), ("p", "Text."), ("table", [["45.5"], ["45"]]),
    ])
    pages = [[("text", 90, 700, "Table 1. Values."), ("text", 90, 714, "45.5")],
             [("text", 90, 90, "45.0"), *[("text", 90, 110 + 14 * n, f"Other text {n}.") for n in range(6)],
              ("text", 90, 300, "45")]]
    assert _codes(_check(docx, _placed(tmp_path, pages), "unverified")) == ["caption.table_mapping"]


@pytest.mark.parametrize("kind", ["end of paragraph", "style", "before table", "before wide table"])
def test_intentional_page_breaks_are_not_near_empty(tmp_path: Path, kind: str) -> None:
    document = Document()
    first = document.add_paragraph("Opening.")
    if kind == "style":
        document.styles["Heading 1"].paragraph_format.page_break_before = True
        document.add_paragraph("New page.", style="Heading 1")
    else:
        first.add_run().add_break(WD_BREAK.PAGE)
        if kind == "before table":
            document.add_table(rows=1, cols=1).rows[0].cells[0].text = "New page."
        elif kind == "before wide table":
            cells = document.add_table(rows=1, cols=2).rows[0].cells
            cells[0].text, cells[1].text = "New", "page."
        else:
            document.add_paragraph("New page.")
    document.save(tmp_path / "break.docx")
    pages = [[("text", 90, 100, "Opening.")], [("text", 90, 100, "New page.")]]
    report = measure_captions(
        tmp_path / "break.docx", _placed(tmp_path, pages), CaptionPolicy(near_empty_page_fraction=0.1),
    )
    assert "caption.near_empty_page" not in _codes(report), report["findings"]


def test_running_header_art_does_not_hide_a_near_empty_page(tmp_path: Path) -> None:
    document = Document()
    document.add_paragraph("Opening.")
    document.sections[0].top_margin = Inches(0.5)
    header = document.sections[0].header.paragraphs[0]
    header.add_run().add_picture(str(_png(tmp_path / "f.png")), width=Pt(200), height=Pt(100))
    document.save(tmp_path / "logo.docx")
    pages = [[("img", 90, 40), ("text", 90, 400, "Opening.")], [("img", 90, 40), ("text", 90, 300, "Stray.")]]
    report = measure_captions(
        tmp_path / "logo.docx", _placed(tmp_path, pages), CaptionPolicy(near_empty_page_fraction=0.1),
    )
    assert _codes(report) == ["caption.near_empty_page"]


def test_stacked_math_is_unverified_rather_than_miscounted(tmp_path: Path) -> None:
    docx = _docx(tmp_path, "Figure 1. Ratio ")
    document = Document(docx)
    document.paragraphs[-1]._p.append(parse_xml(
        f'<m:oMath {nsdecls("m")}><m:f><m:num><m:r><m:t>a</m:t></m:r></m:num>'
        "<m:den><m:r><m:t>b</m:t></m:r></m:den></m:f></m:oMath>"
    ))
    document.save(docx)
    report = measure_captions(docx, _pdf(tmp_path, [["Figure 1. Ratio", "a", "b"]]), POLICY)
    assert report["status"] == "unverified" and report["captions"][0]["lines"] is None


def test_stage_records_the_digest_of_the_output(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from docforge.pipeline import ArtifactRef
    from docforge.pipeline.models import sha256_file

    _fake_gate(monkeypatch)
    _docx(tmp_path, "Figure 1. Short.")
    gate = captions_module.caption_gate

    def full(*args, **kwargs):
        return {**gate(*args, **kwargs), "renderer": None, "policy": {}, "page_count": 1}

    monkeypatch.setattr(captions_module, "caption_gate", full)

    def copy(context):
        context.output_path("raw.docx").write_bytes(context.source_path("paper.docx").read_bytes())
        return {"artifacts": [ArtifactRef("raw", "raw", "raw.docx")]}

    registry = Registry()
    registry.register_stage("copy", copy)
    registry.register_stage("caption-layout", captions_module.run_caption_layout)
    result = PipelineRunner(registry).run({"schema": "docforge.pipeline.v1", "stages": [
        {"id": "copy", "kind": "copy", "produces": ["raw"]},
        {"id": "layout", "kind": "caption-layout", "depends_on": ["copy"], "consumes": ["raw"], "produces": ["paper"],
         "parameters": {"output": "paper.docx", "artifact_id": "paper", "caption_policy": {}}},
    ]}, tmp_path, output_dir=tmp_path / "dist")
    assert result.success, result.diagnostics
    measured = next(item for item in result.diagnostics if item.code == "caption.measured")
    assert measured.details["artifact_sha256"] == sha256_file(tmp_path / "dist" / "paper.docx")


def test_identical_headers_below_captioned_tables_use_the_own_table(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, [
        ("table", [["Sample", "Area"], ["s1", "10"]]), ("cap", "Table 1. First."), ("p", "Text."),
        ("table", [["Sample", "Area"], ["s2", "20"]]), ("cap", "Table 2. Second."),
    ])
    pages = [[*_cells(90, "Sample", "Area"), *_cells(110, "s1", "10"), ("text", 90, 130, "Table 1. First."),
              ("text", 90, 150, "Text.")],
             [*_cells(90, "Sample", "Area"), *_cells(110, "s2", "20"), ("text", 90, 130, "Table 2. Second.")]]
    report = _check(docx, _placed(tmp_path, pages))
    assert [item["table_rows_attached"] for item in report["captions"]] == [True, True]


def test_repeated_body_images_are_content_not_running_art(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, ["img", "img"])
    pages = [[("img", 90, 80)], [("img", 90, 80)], [("img", 90, 80)]]
    report = measure_captions(docx, _placed(tmp_path, pages), CaptionPolicy(near_empty_page_fraction=0.1))
    assert "caption.near_empty_page" not in _codes(report), report["findings"]


def test_auto_numbered_heading_after_a_break_is_intentional(tmp_path: Path) -> None:
    document = Document()
    document.add_paragraph("Opening.").add_run().add_break(WD_BREAK.PAGE)
    document.add_paragraph("Methods section")
    document.save(tmp_path / "numbered.docx")
    pages = [[("text", 90, 100, "Opening.")], [("text", 90, 100, "2. Methods section")]]
    report = measure_captions(
        tmp_path / "numbered.docx", _placed(tmp_path, pages), CaptionPolicy(near_empty_page_fraction=0.1),
    )
    assert "caption.near_empty_page" not in _codes(report), report["findings"]


def test_bilingual_table_captions_use_the_table_budget_and_stay_with_the_table(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, [
        ("cap", "表1 Values measured."), ("cap", "Table 1. Values measured."), ("table", [["alpha"], ["beta"]]),
    ])
    together = [[("text", 90, 100, "表1 Values measured."), ("text", 90, 116, "Table 1. Values measured."),
                 ("text", 90, 132, "alpha"), ("text", 90, 148, "beta")]]
    policy = CaptionPolicy(figure_max_lines=5, table_max_lines=2, keep_with_figure=False)

    def run(pages: list) -> dict:
        document = fitz.open()
        for items in pages:
            page = document.new_page(width=612, height=792)
            for _, x, y, text in items:
                page.insert_text((x, y), text, fontsize=10, fontname="china-s")
        document.save(tmp_path / "bilingual.pdf")
        return measure_captions(docx, tmp_path / "bilingual.pdf", policy)

    report = run(together)
    assert report["status"] == "passed", report["findings"]
    assert [item["kind"] for item in report["captions"]] == ["table", "table"]
    split = [together[0][:1], together[0][1:]]
    assert _codes(run(split)) == ["caption.table_detached"]
    strict = CaptionPolicy(table_max_lines=1)
    wrapped = [[("text", 90, 86, "表1 Values"), ("text", 90, 100, "measured."), *together[0][1:]]]
    policy = strict
    assert _codes(run(wrapped)) == ["caption.line_budget"]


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
    report = _render(_rows_docx(tmp_path, 90, cols=2))
    assert report["status"] == "passed", report
    assert report["page_count"] > 1 and report["captions"][0]["one_row_continuation"] is False


@LIBREOFFICE
def test_libreoffice_one_row_continuation_is_found_and_fixed(tmp_path: Path) -> None:
    for count in range(30, 70):
        report = _render(_rows_docx(tmp_path, count, cols=2))
        # The first overflow can be the empty paragraph after the table alone,
        # so search for the row count that sends exactly one row over.
        if "caption.one_row_continuation" in _codes(report):
            break
    assert "caption.one_row_continuation" in _codes(report), report
    fixed = apply_caption_layout(
        tmp_path / "rows.docx", tmp_path / "fixed.docx", POLICY, engine="libreoffice",
    )
    assert fixed["status"] == "passed", fixed


def _flow_docx(tmp_path: Path, items: list, name: str = "flow.docx") -> Path:
    """Build a DOCX from "img", ("cap", text), ("p", text) and ("table", rows) items."""

    document = Document()
    for item in items:
        if item == "img":
            document.add_picture(str(_png(tmp_path / "f.png")), width=Pt(200), height=Pt(100))
        elif item[0] == "table":
            table = document.add_table(rows=len(item[1]), cols=len(item[1][0]))
            for row, cells in zip(table.rows, item[1]):
                for cell, value in zip(row.cells, cells):
                    cell.text = value
        else:
            document.add_paragraph(item[1], style="Caption" if item[0] == "cap" else None)
    document.save(tmp_path / name)
    return tmp_path / name


def _placed(tmp_path: Path, pages: list[list], name: str = "placed.pdf") -> Path:
    """Draw a PDF from ("text", x, y, string) and ("img", x, y) items per page."""

    document = fitz.open()
    image = str(_png(tmp_path / "f.png"))
    for items in pages:
        page = document.new_page(width=612, height=792)
        for item in items:
            if item[0] == "img":
                page.insert_image(fitz.Rect(item[1], item[2], item[1] + 200, item[2] + 100), filename=image)
            else:
                page.insert_text((item[1], item[2]), item[3], fontsize=10)
    document.save(tmp_path / name)
    return tmp_path / name


def _check(docx: Path, pdf: Path, status: str = "passed") -> dict:
    report = measure_captions(docx, pdf, POLICY)
    assert report["status"] == status, report["findings"]
    return report


def test_short_left_aligned_caption_under_centred_or_side_by_side_figures(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, ["img", ("cap", "Figure 1. Short.")])
    _check(docx, _placed(tmp_path, [[("img", 300, 100), ("text", 90, 215, "Figure 1. Short.")]]))
    docx = _flow_docx(tmp_path, ["img", "img", ("cap", "Figure 1. Short.")])
    _check(docx, _placed(tmp_path, [[("img", 90, 100), ("img", 310, 100), ("text", 90, 215, "Figure 1. Short.")]]))


def test_same_size_images_map_in_reading_order_on_one_column(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, ["img", ("cap", "Figure 1. One."), "img", ("cap", "Figure 2. Two.")])
    pages = [[("img", 320, 90), ("text", 90, 205, "Figure 1. One."),
              ("img", 90, 300), ("text", 90, 415, "Figure 2. Two.")]]
    _check(docx, _placed(tmp_path, pages))


def test_wide_gaps_inside_one_line_are_one_line(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, ["img", ("cap", "Figure 1. Justified words here")])
    pages = [[("img", 90, 100), ("text", 90, 215, "Figure 1."), ("text", 200, 215, "Justified"),
              ("text", 320, 215, "words here")]]
    assert _check(docx, _placed(tmp_path, pages))["captions"][0]["lines"] == 1


def test_second_caption_paragraph_continues_the_first(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, [
        "img", ("cap", "Figure 1. One."), ("cap", "Translated one."), "img", ("cap", "Figure 2. Two."),
    ])
    pages = [[("img", 90, 90), ("text", 90, 205, "Figure 1. One."), ("text", 90, 220, "Translated one."),
              ("img", 90, 300), ("text", 90, 415, "Figure 2. Two.")]]
    _check(docx, _placed(tmp_path, pages))


def test_captions_above_figures_pair_with_the_following_figure(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, [("cap", "Figure 1. One."), "img", ("cap", "Figure 2. Two."), "img"])
    good = [[("text", 90, 100, "Figure 1. One."), ("img", 90, 110)],
            [("text", 90, 100, "Figure 2. Two."), ("img", 90, 110)]]
    _check(docx, _placed(tmp_path, good))
    bad = [[("text", 90, 100, "Figure 1. One."), ("img", 90, 110), ("text", 90, 230, "Figure 2. Two.")],
           [("img", 90, 110)]]
    assert _codes(_check(docx, _placed(tmp_path, bad), "failed")) == ["caption.figure_detached"]


def test_every_panel_must_share_the_caption_page(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, ["img", ("p", "(a)"), "img", ("cap", "Figure 1. Panels.")])
    pages = [[("img", 90, 600)], [("img", 90, 90), ("text", 90, 205, "Figure 1. Panels.")]]
    assert _codes(_check(docx, _placed(tmp_path, pages), "failed")) == ["caption.figure_detached"]


def _cells(y: int, *values: str) -> list:
    return [("text", 90 + 200 * index, y, value) for index, value in enumerate(values)]


def test_wrapped_cell_does_not_match_a_later_table(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, [
        ("cap", "Table 1. First."), ("table", [["Long wrapped name", "1"]]), ("p", "Text."),
        ("cap", "Table 2. Second."), ("table", [["Long", "2"]]),
    ])
    pages = [[("text", 90, 700, "Table 1. First.")],
             [("text", 90, 90, "Long wrapped"), ("text", 90, 104, "name"), ("text", 290, 90, "1"),
              ("text", 90, 200, "Text."), ("text", 90, 220, "Table 2. Second."), *_cells(240, "Long", "2")]]
    report = _check(docx, _placed(tmp_path, pages), "failed")
    assert [item["table_rows_attached"] for item in report["captions"]] == [False, True]


def test_caption_below_a_table_pairs_with_that_table(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, [
        ("table", [["alpha", "1"]]), ("cap", "Table 1. Below."), ("p", "Text."),
        ("table", [["beta", "2"]]), ("cap", "Table 2. Also below."),
    ])
    pages = [[*_cells(90, "alpha", "1"), ("text", 90, 110, "Table 1. Below."), ("text", 90, 130, "Text.")],
             [*_cells(90, "beta", "2"), ("text", 90, 110, "Table 2. Also below.")]]
    _check(docx, _placed(tmp_path, pages))


def test_header_split_from_first_data_row_fails(tmp_path: Path) -> None:
    docx = _flow_docx(tmp_path, [("cap", "Table 1. Split."), ("table", [["Area", "Unit"], ["A", "m"]])])
    pages = [[("text", 90, 690, "Table 1. Split."), *_cells(710, "Area", "Unit")],
             [*_cells(90, "Area", "Unit"), *_cells(110, "A", "m")]]
    assert "caption.table_detached" in _codes(_check(docx, _placed(tmp_path, pages), "failed"))


@pytest.mark.parametrize("hidden", ["layout table", "content control", "图2 示意", "Fig 3"])
def test_unchecked_captions_are_reported(tmp_path: Path, hidden: str) -> None:
    items = ["img", ("cap", "Figure 1. One."), ("p", "Text.")]
    if hidden == "layout table":
        items.append(("table", [["Figure 2. Inside a cell."]]))
    elif hidden != "content control":
        items.append(("p", hidden))
    docx = _flow_docx(tmp_path, items)
    if hidden == "content control":
        document = Document(docx)
        document.element.body.insert(0, parse_xml(
            f'<w:sdt {nsdecls("w")}><w:sdtContent><w:p><w:r><w:t>Figure 2. Boxed.</w:t></w:r></w:p>'
            "</w:sdtContent></w:sdt>"
        ))
        document.save(docx)
    pages = [[("img", 90, 100), ("text", 90, 215, "Figure 1. One.")]]
    assert _codes(_check(docx, _placed(tmp_path, pages), "unverified")) == ["caption.unchecked"]


@pytest.mark.parametrize("name", ["missing.docx", "not-a.docx"])
def test_cli_input_errors_exit_two(tmp_path: Path, name: str) -> None:
    (tmp_path / "not-a.docx").write_text("plain text", encoding="utf-8")
    policy = tmp_path / "policy.json"
    policy.write_text("{}", encoding="utf-8")
    assert main(["gate", "captions", str(tmp_path / name), "--policy", str(policy)]) == 2


def test_many_captions_are_measured_quickly(tmp_path: Path) -> None:
    items, pages = [], []
    for number in range(1, 301):
        items += ["img", ("cap", f"Figure {number}. Item.")]
        if number % 5 == 1:
            pages.append([])
        top = 80 + 130 * ((number - 1) % 5)
        pages[-1] += [("img", 90, top), ("text", 90, top + 112, f"Figure {number}. Item.")]
    docx, pdf = _flow_docx(tmp_path, items), _placed(tmp_path, pages)
    start = time.monotonic()
    _check(docx, pdf)
    assert time.monotonic() - start < 20


@LIBREOFFICE
def test_libreoffice_pairs_captions_below_tables_with_identical_headers(tmp_path: Path) -> None:
    document = Document()
    for number in (1, 2):
        table = document.add_table(rows=3, cols=2)
        for row, cells in zip(table.rows, (("Sample", "Area"), (f"s{number}a", "10"), (f"s{number}b", "20"))):
            row.cells[0].text, row.cells[1].text = cells
        document.add_paragraph(f"Table {number}. Values of set {number}.", style="Caption")
        if number == 1:
            document.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    document.save(tmp_path / "below.docx")
    report = _render(tmp_path / "below.docx")
    assert report["status"] == "passed", report
    assert [item["pages"] for item in report["captions"]] == [[1], [2]]
