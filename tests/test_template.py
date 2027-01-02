from __future__ import annotations

import json
import zipfile
from io import BytesIO
from pathlib import Path

import pytest
from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.shared import Pt, RGBColor
from lxml import etree
from PIL import Image
from docforge.cli import build_parser, main

from docforge.markdown import (
    _format_bibliography_record,
    assemble_markdown_template,
    discover_template_styles,
    parse_metadata,
    verify_template_output,
    write_assembly_sidecars,
)
from docforge.markdown.template import (
    _figure_groups,
    _format_citation_labels,
    _template_uses_superscript_citations,
    _word_compatible_image_bytes,
)
from docforge.markdown.blocks import Block
from docforge.output import validate_output_path


def test_output_path_allows_generic_final_names(tmp_path: Path) -> None:
    validate_output_path(tmp_path / "paper_final.docx")
    validate_output_path(tmp_path / "main-manuscript.docx")
    with pytest.raises(ValueError, match="forbidden token 'final'"):
        validate_output_path(tmp_path / "paper_final.docx", forbid_tokens=("final",))


def test_template_writer_uses_canonical_escape_codec(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Literal a\\>b remains visible.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    assert "a>b" in "\n".join(paragraph.text for paragraph in Document(output).paragraphs)


def test_template_writer_materializes_canonical_inline_atoms(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(r"A<tab/>B<br/>C and a\_b", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    paragraph = next(item for item in Document(output).paragraphs if "A" in item.text and "a_b" in item.text)
    assert paragraph.text == "A\tB\nC and a_b"
    assert "<w:tab" in paragraph._p.xml
    assert "<w:br" in paragraph._p.xml


def test_template_writer_emits_resolvable_external_hyperlinks(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "# TITLE\n\nA title\n\n# DATA AND SOFTWARE AVAILABILITY\n\n"
        "Code at [the repository](https://example.org/code).\n",
        encoding="utf-8",
    )
    source = tmp_path / "source.md"
    source.write_text("Body cites [a dataset](https://example.org/data).\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)

    document = Document(output)
    links = list(document._element.iter(qn("w:hyperlink")))
    targets = []
    for link in links:
        relationship = document.part.rels.get(link.get(qn("r:id")))
        assert relationship is not None and relationship.reltype == RT.HYPERLINK
        assert relationship.is_external
        targets.append(relationship.target_ref)
    assert sorted(targets) == ["https://example.org/code", "https://example.org/data"]


def test_figure_groups_consume_emphasized_caption_and_ignore_filename_alt():
    image = Block("image", text="figure.png", path="figure.png")
    caption = Block("paragraph", "**Figure 1.** Caption")
    groups = _figure_groups((image, caption))
    assert groups[0][2] == caption.text

    empty = Block("image", text="", path="figure.png")
    assert _figure_groups((empty,))[0][2] == ""


def _template(path: Path) -> None:
    document = Document()
    for name in (
        "BB_Author_Name",
        "FA_Corresponding_Author_Footnote",
        "BD_Abstract_Title",
        "BD_Abstract",
        "TA_Main_Text",
        "TF_References_Section",
        "EndNote Bibliography",
    ):
        document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("[TITLE] [placeholder text]").style = document.styles["BB_Author_Name"]
    document.add_paragraph("[ABSTRACT] [placeholder text]").style = document.styles["BD_Abstract"]
    document.add_section(WD_SECTION_START.CONTINUOUS)
    document.add_paragraph("[SECTION] [placeholder text]")
    document.save(path)


def _one_section_template(path: Path) -> None:
    document = Document()
    document.add_paragraph("[TITLE] [placeholder text]")
    document.save(path)


def test_table_cells_use_table_prototypes_without_losing_emphasis(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    document = Document(template)
    body_style = document.styles["TA_Main_Text"]
    lead = document.add_paragraph("Special lead-in", style=body_style)
    lead.runs[0].italic = True
    document.add_paragraph("Ordinary body text.", style=body_style)
    sample = document.add_table(rows=2, cols=2)
    sample.cell(0, 0).text = "Sample heading"
    sample.cell(1, 0).text = "Ordinary sample"
    document.save(template)
    source = tmp_path / "source.md"
    source.write_text(
        "| **Heading** | **Value** |\n| --- | --- |\n"
        "| Plain text | *emphasis* and $x_2$ |\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, title="A title")
    table = Document(output).tables[0]
    assert not table.cell(1, 0).paragraphs[0].runs[0].italic
    value = table.cell(1, 1).paragraphs[0]
    assert any(run.text == "emphasis" and run.italic for run in value.runs)
    assert any(run.text == "x" and run.italic for run in value.runs)
    assert any(run.text == "2" and run.font.subscript for run in value.runs)
    assert any(run.text == "Heading" and run.bold for run in table.cell(0, 0).paragraphs[0].runs)


def test_table_template_respects_explicit_column_alignment_and_notes(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    document = Document(template)
    document.styles["TA_Main_Text"].paragraph_format.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    document.save(template)
    source = tmp_path / "source.md"
    source.write_text(
        "Table 5. A source-numbered caption.\n\n"
        "| Left<sup>a</sup> | Center | Right | Inherit |\n"
        "| :--- | :---: | ---: | --- |\n"
        "| one | two | three | four |\n\n"
        "Table note: <sup>a</sup>Note text.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template([source], template_path=template, output=output, title="A title")
    document = Document(output)
    table = document.tables[0]
    for row in table.rows:
        assert [cell.paragraphs[0].alignment for cell in row.cells] == [
            WD_ALIGN_PARAGRAPH.LEFT, WD_ALIGN_PARAGRAPH.CENTER, WD_ALIGN_PARAGRAPH.RIGHT, None,
        ]
        assert row.cells[3].paragraphs[0].style.paragraph_format.alignment == WD_ALIGN_PARAGRAPH.JUSTIFY
    note = next(p for p in document.paragraphs if p.text == "aNote text.")
    assert note.runs[0].text == "a" and note.runs[0].font.superscript is True
    header = table.cell(0, 0).paragraphs[0]
    assert header.text == "Lefta"
    assert header.runs[-1].text == "a" and header.runs[-1].font.superscript is True
    assert any(p.text == "Table 5. A source-numbered caption." for p in document.paragraphs)
    assert result.tables == ({
        "number": 5,
        "label": "Table 5",
        "caption": "A source-numbered caption.",
        "role": "table_caption",
        "numbering": "authored",
        "span": "column",
    },)


def test_template_avoids_authored_and_auto_number_collisions(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    source = tmp_path / "source.md"
    source.write_text(
        "Table: First.\n\n| A |\n|---|\n| a |\n\n"
        "Table S1. Authored.\n\n| A |\n|---|\n| b |\n\n"
        "Table: Next.\n\n| A |\n|---|\n| c |\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    with pytest.warns(UserWarning, match="table.number_collision"):
        result = assemble_markdown_template(
            [source], template_path=template, output=output, title="A title", numbering_prefix="S",
        )
    assert [table["label"] for table in result.tables] == ["Table S2", "Table S1", "Table S3"]
    assert [table["numbering"] for table in result.tables] == ["generated", "authored", "generated"]
    assert [table["role"] for table in result.tables] == ["table_caption"] * 3
    text = "\n".join(p.text for p in Document(output).paragraphs)
    assert "Table S2. First." in text
    assert "Table S1. Authored." in text
    assert "Table S3. Next." in text
    assert "Table S1. Table S1." not in text


def test_table_caption_and_foot_can_inherit_zero_indentation_from_template(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    document = Document(template)
    body = document.styles["TA_Main_Text"]
    body.paragraph_format.first_line_indent = Pt(24)
    for name in ("TableCaption", "TableFoot"):
        style = document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
        style.base_style = body
        style.paragraph_format.first_line_indent = Pt(0)
    document.add_paragraph("Table 1. Caption prototype.", style="TableCaption")
    document.add_paragraph("Note prototype.", style="TableFoot")
    document.save(template)
    source = tmp_path / "source.md"
    source.write_text(
        "Table 1. Example.\n\n| A |\n| :--- |\n| one |\n\n"
        "Table note: <sup>a</sup>Note text.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, title="A title")
    document = Document(output)
    for text, expected_style in (("Table 1. Example.", "TableCaption"), ("aNote text.", "TableFoot")):
        paragraph = next(p for p in document.paragraphs if p.text == text)
        assert paragraph.style.style_id == expected_style
        assert paragraph.style.paragraph_format.first_line_indent == Pt(0)
        assert paragraph.paragraph_format.first_line_indent in (None, Pt(0))


def test_named_body_style_wins_over_unrelated_italic_fragment(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    document = Document(template)
    body = document.add_paragraph("[BODY TEXT] [placeholder text]", style="TA_Main_Text")
    body.runs[0].italic = False
    fragment = document.add_paragraph("[BODY TEXT] [placeholder tex")
    fragment.runs[0].italic = True
    document.save(template)
    source = tmp_path / "source.md"
    source.write_text("Ordinary words and *authored emphasis*.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, title="A title")
    paragraph = next(p for p in Document(output).paragraphs if "Ordinary words" in p.text)
    assert any("Ordinary words" in run.text and not run.italic for run in paragraph.runs)
    assert any(run.text == "authored emphasis" and run.italic for run in paragraph.runs)


def _figure_template(path: Path, image: Path) -> None:
    document = Document()
    for name in ("BB_Author_Name", "BD_Abstract", "TA_Main_Text", "Caption", "EndNote Bibliography"):
        if name not in [style.name for style in document.styles]:
            document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("[TITLE]").style = document.styles["BB_Author_Name"]
    document.add_paragraph("[ABSTRACT]").style = document.styles["BD_Abstract"]
    document.add_section(WD_SECTION_START.CONTINUOUS)
    document.add_paragraph("Body").style = document.styles["TA_Main_Text"]
    document.add_section(WD_SECTION_START.CONTINUOUS)
    document.add_paragraph().add_run().add_picture(str(image), width=1000000)
    document.add_paragraph("[FIGURE CAPTION] [placeholder text]").style = document.styles["Caption"]
    document.save(path)


@pytest.mark.parametrize("prefix", ["", "S"])
def test_scheme_figure_and_chart_have_independent_caption_numbers(tmp_path: Path, prefix: str) -> None:
    image = tmp_path / "image.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    _one_section_template(template)
    source = tmp_path / "source.md"
    source.write_text(
        "![image.png](image.png)\n\nScheme 1. First scheme.\n\n"
        "![image.png](image.png)\n\nFigure 1. First figure.\n\n"
        "![image.png](image.png)\n\nChart 1. First chart.\n\n"
        "![image.png](image.png)\n\nScheme 2. Second scheme.\n\n"
        "![image.png](image.png)\n\nFigure 2. Second figure.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, title="Example", numbering_prefix=prefix,
    )
    expected = [f"Scheme {prefix}1", f"Figure {prefix}1", f"Chart {prefix}1",
                f"Scheme {prefix}2", f"Figure {prefix}2"]
    assert [figure["label"] for figure in result.figures] == expected
    assert [figure["number"] for figure in result.figures] == [1, 1, 1, 2, 2]
    paragraphs = [p.text for p in Document(output).paragraphs]
    for label in expected:
        assert sum(text.startswith(label + ".") for text in paragraphs) == 1


def test_deferred_figures_continue_their_own_caption_series(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    _one_section_template(template)
    source = tmp_path / "source.md"
    source.write_text(
        "![image.png](image.png)\n\nScheme 1. A scheme.\n\n"
        "![image.png](image.png)\n\nFigure 1. First figure.\n\n"
        "# Table of Contents\n\n"
        "![image.png](image.png)\n\nFigure 2. Second figure.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, title="Example", end_matter_placement="end",
    )
    assert [figure["label"] for figure in result.figures] == ["Scheme 1", "Figure 1", "Figure 2"]
    assert [figure["number"] for figure in result.figures] == [1, 1, 2]


def test_captionless_images_still_consume_only_the_figure_series(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    _one_section_template(template)
    source = tmp_path / "source.md"
    source.write_text(
        "![image.png](image.png)\n\nScheme 1. A scheme.\n\n"
        "![image.png](image.png)\n\n"
        "![image.png](image.png)\n\nFigure 1. A figure.\n\n"
        "![image.png](image.png)\n\nSupplementary Fig. 1. A supplementary figure.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template([source], template_path=template, output=output, title="Example")
    assert [figure["label"] for figure in result.figures] == [
        "Scheme 1", "", "Figure 2", "Supplementary Fig. 1",
    ]
    assert [figure["number"] for figure in result.figures] == [1, 1, 2, 1]


@pytest.mark.parametrize("prefix", ["", "S"])
def test_dual_caption_sequence_is_shared_across_caption_kinds(tmp_path: Path, prefix: str) -> None:
    image = tmp_path / "image.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    _one_section_template(template)
    source = tmp_path / "source.md"
    source.write_text(
        "![image.png](image.png)\n\nScheme 1 | R. First scheme.\n\n"
        "![image.png](image.png)\n\nFigure 1. Plain figure.\n\n"
        "![image.png](image.png)\n\nFigure S8 | R9. Model comparison.\n\n"
        "![image.png](image.png)\n\nScheme 7. Plain scheme.\n\n"
        "![image.png](image.png)\n\nChart 2 | R. Dual chart.\n\n"
        "![image.png](image.png)\n\nFigure 5. Last figure.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, title="Example", numbering_prefix=prefix,
    )

    # Dual captions draw from one R sequence across kinds; their kind series
    # still advance, so later plain captions keep counting past them.
    expected = [
        "Scheme 1 | R1", f"Figure {prefix}1", "Figure S8 | R2",
        f"Scheme {prefix}2", "Chart 2 | R3", f"Figure {prefix}3",
    ]
    assert [figure["label"] for figure in result.figures] == expected
    assert [figure["number"] for figure in result.figures] == [1, 1, 2, 2, 3, 3]
    bodies = ["First scheme.", "Plain figure.", "Model comparison.", "Plain scheme.", "Dual chart.", "Last figure."]
    captions = [
        p for p in Document(output).paragraphs
        if p.text.startswith(("Figure ", "Scheme ", "Chart "))
    ]
    assert [p.text for p in captions] == [f"{label}. {body}" for label, body in zip(expected, bodies, strict=True)]
    for paragraph, label in zip(captions, expected, strict=True):
        assert paragraph.runs[0].text == f"{label}."
        assert paragraph.runs[0].bold


def test_deferred_dual_captions_continue_the_shared_sequence(tmp_path: Path) -> None:
    image = tmp_path / "image.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    _one_section_template(template)
    source = tmp_path / "source.md"
    source.write_text(
        "![image.png](image.png)\n\nFigure S1 | R. Body figure.\n\n"
        "# Table of Contents\n\n"
        "![image.png](image.png)\n\nScheme S2 | R. Deferred scheme.\n\n"
        "![image.png](image.png)\n\nScheme 4. Deferred plain scheme.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, title="Example", end_matter_placement="end",
    )
    assert [figure["label"] for figure in result.figures] == [
        "Figure S1 | R1", "Scheme S2 | R2", "Scheme 2",
    ]
    assert [figure["number"] for figure in result.figures] == [1, 2, 2]


def test_drawing_ids_stay_unique_when_caption_numbers_repeat(tmp_path: Path) -> None:
    image = tmp_path / "figure.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    _figure_template(template, image)
    document = Document(template)
    # A header logo and the sample figure already use ids in the 1000s.
    document.sections[0].header.paragraphs[0].add_run().add_picture(str(image), width=500000)
    header_ids = list(document.sections[0].header._element.iter(qn("wp:docPr")))
    assert len(header_ids) == 1
    header_ids[0].set("id", "1002")
    body_ids = list(document.element.body.iter(qn("wp:docPr")))
    assert len(body_ids) == 1
    body_ids[0].set("id", "1001")
    document.save(template)
    source = tmp_path / "source.md"
    source.write_text(
        "![figure.png](figure.png)\n\nScheme 1. First scheme.\n\n"
        "![figure.png](figure.png)\n\nFigure 1. First figure.\n\n"
        "![figure.png](figure.png)\n\nChart 1. First chart.\n\n"
        "# Table of Contents\n\n"
        "![figure.png](figure.png)\n\nFigure 2. Deferred figure.\n\n"
        "![figure.png](figure.png)\n\nScheme 2 | R. Deferred dual scheme.\n\n"
        "![figure.png](figure.png)\n\nSupplementary Fig. 1. Deferred supplement.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, title="Example", end_matter_placement="end",
    )

    wp ="{http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing}docPr"
    ids: dict[str, list[str]] = {}
    with zipfile.ZipFile(output) as package:
        for name in package.namelist():
            if name == "word/document.xml" or (
                name.startswith(("word/header", "word/footer")) and name.endswith(".xml")
            ):
                root = etree.fromstring(package.read(name))
                ids[name] = [node.get("id") for node in root.iter(wp)]
    document_ids = ids["word/document.xml"]
    assert len(document_ids) == 6
    assert sorted(i for name, values in ids.items() if name != "word/document.xml" for i in values) == ["1002"]
    every_id = [value for values in ids.values() for value in values]
    assert len(every_id) == len(set(every_id)), ids
    assert all(int(value) > 0 for value in every_id)

    # Caption numbers repeat across sequences; ``index`` is the unique key.
    assert [figure["label"] for figure in result.figures] == [
        "Scheme 1", "Figure 1", "Chart 1", "Figure 2", "Scheme 2 | R1", "Supplementary Fig. 1",
    ]
    assert [figure["number"] for figure in result.figures] == [1, 1, 1, 2, 1, 1]
    assert [figure["index"] for figure in result.figures] == [1, 2, 3, 4, 5, 6]
    assert [figure["kind"] for figure in result.figures] == [
        "Scheme", "Figure", "Chart", "Figure", "Scheme", "Supplementary Fig.",
    ]
    # Body figures clone the template drawing; deferred ones do not.
    assert [figure["template_region"] is not None for figure in result.figures] == [True] * 3 + [False] * 3


def test_semantic_caption_style_ignores_numbering_style_with_candidate_id(tmp_path: Path) -> None:
    image = tmp_path / "figure.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    _figure_template(template, image)
    document = Document(template)
    document.styles.add_style("a4", WD_STYLE_TYPE.LIST)
    document.save(template)

    styles = discover_template_styles(Document(template))
    assert Document(template).styles[styles["caption"]].type == WD_STYLE_TYPE.PARAGRAPH
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nExample title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Example body.\n\n![Figure 1](figure.png)\n\nFigure 1. Example.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    assert output.is_file()
    profile = tmp_path / "styles.json"
    profile.write_text(json.dumps({"caption": "a4"}), encoding="utf-8")
    with pytest.raises(ValueError, match="Style profile names an unavailable style"):
        assemble_markdown_template(
            [source], template_path=template, output=tmp_path / "bad.docx",
            metadata_path=metadata, style_profile=str(profile),
        )


def test_custom_semantic_styles_are_not_collapsed_to_normal(tmp_path: Path) -> None:
    document = Document()
    created: dict[str, str] = {}
    for name, size in (
        ("Title1", 16),
        ("Authors", 11),
        ("Adress", 9),
        ("Abstract", 10),
        ("P1", 10),
        ("H1", 11),
        ("FigureCaption", 8),
        ("References", 7),
    ):
        style = document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
        style.font.size = Pt(size)
        created[name] = style.style_id
    document.add_paragraph("Title").style = document.styles["Title1"]
    document.add_paragraph("Authors").style = document.styles["Authors"]
    document.add_paragraph("Address").style = document.styles["Adress"]
    document.add_paragraph("Abstract: sample").style = document.styles["Abstract"]
    document.add_paragraph("Main text paragraph.").style = document.styles["P1"]
    document.add_paragraph("Heading").style = document.styles["H1"]
    document.add_paragraph("Figure 1. Caption.").style = document.styles["FigureCaption"]
    document.add_paragraph("[1] Reference.").style = document.styles["References"]
    styles = discover_template_styles(document)
    assert styles["title"] == created["Title1"]
    assert styles["authors"] == created["Authors"]
    assert styles["affiliations"] == created["Adress"]
    assert styles["abstract"] == created["Abstract"]
    assert styles["body"] == created["P1"]
    assert styles["heading_1"] != "Normal"
    assert styles["caption"] == created["FigureCaption"]
    assert styles["reference"] == created["References"]

    template = tmp_path / "custom.docx"
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "# TITLE\n\nA title\n# AUTHOR\n\nA. Author\n# AFFILIATION:\n\nA Lab\n",
        encoding="utf-8",
    )
    source = tmp_path / "source.md"
    source.write_text("# Introduction\n\nBody text stays in the template measure.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    rendered = Document(output)
    body = next(p for p in rendered.paragraphs if p.text.startswith("Body text"))
    assert body.style.style_id == created["P1"]
    alignment = body._p.find(".//" + qn("w:jc"))
    assert alignment is None or alignment.get(qn("w:val")) != "center"
    assert not body._p.findall(".//" + qn("w:sz"))
    title = next(p for p in rendered.paragraphs if p.text == "A title")
    assert title.style.style_id == created["Title1"]
    for run in title.runs:
        if not run.text or run._r.rPr is None or run._r.rPr.sz is None:
            continue
        assert run._r.rPr.sz.get(qn("w:val")) != "36"


def test_metadata_and_style_discovery(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "# TITLE\n\nA title\n# AUTHOR\n\nA. Author\n# AFFILIATION:\n\nA Lab\n# EMAILS\n\n*one@example.com\n**two@example.com\n",
        encoding="utf-8",
    )
    parsed = parse_metadata(metadata)
    assert parsed.title == "A title"
    assert parsed.authors == "A. Author"
    assert parsed.affiliations == "A Lab"
    assert parsed.contacts == ("*one@example.com", "**two@example.com")
    template = tmp_path / "template.docx"
    _template(template)
    styles = discover_template_styles(Document(template))
    assert styles["title"] == "BB_Author_Name"
    assert styles["body"] == "TA_Main_Text"
    assert styles["reference"] == "EndNoteBibliography"


def test_style_discovery_rejects_missing_semantic_role() -> None:
    document = Document()
    for name in (
        "BBAuthorName",
        "FA_Corresponding_Author_Footnote",
        "BD_Abstract",
        "EndNote Bibliography",
    ):
        document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    with pytest.raises(ValueError, match="TA_MainText|TA_Main_Text|TAMainText"):
        discover_template_styles(document)


def test_numbered_bold_heading_fallback_is_reachable_without_heading_styles(tmp_path: Path) -> None:
    document = Document()
    for name in ("TA_Main_Text", "BD_Abstract", "Caption", "References"):
        if name not in document.styles:
            document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    # Remove python-docx's built-in Heading styles to model a template whose
    # headings are represented only by numbered bold Normal paragraphs.
    for style in list(document.styles._element):
        if style.get(qn("w:styleId"), "").lower().startswith("heading"):
            document.styles._element.remove(style)
    document.add_paragraph("Index\t1")
    for text, level in (("1 Introduction", 0), ("1.1 Methods", 1)):
        paragraph = document.add_paragraph(text)
        paragraph.runs[0].bold = True
        numbering = paragraph._p.get_or_add_pPr().get_or_add_numPr()
        numbering.get_or_add_ilvl().val = level
        numbering.get_or_add_numId().val = 7
    document.add_paragraph("Body prototype", style="TA_Main_Text")
    document.add_paragraph("Caption prototype", style="Caption")
    document.add_paragraph("References prototype", style="References")
    template = tmp_path / "numbered.docx"
    document.save(template)

    styles = discover_template_styles(Document(template), strict=True)
    assert styles["heading_1"] == "Normal"
    assert styles["heading_2"] == "Normal"

    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("## New section\n\nGenerated body.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source],
        template_path=template,
        output=output,
        metadata_path=metadata,
        include_title=False,
    )
    heading = next(paragraph for paragraph in Document(output).paragraphs if paragraph.text == "New section")
    assert heading.runs[0].bold is True
    assert heading._p.find(".//" + qn("w:numPr")) is None


def _style_complete_template(
    path: Path, *, normal_body_sample: bool = False, centered_body_sample: bool = False
) -> None:
    document = Document()
    for name in (
        "BBAuthorName",
        "FA_Corresponding_Author_Footnote",
        "BD_Abstract",
        "TA_Main_Text",
        "EndNote Bibliography",
        "Metadata Title",
    ):
        document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("Template title").style = document.styles["BBAuthorName"]
    body = document.add_paragraph("Body prototype", style="Normal" if normal_body_sample else "TA_Main_Text")
    if centered_body_sample:
        body.alignment = WD_ALIGN_PARAGRAPH.CENTER
    document.add_paragraph("Heading prototype", style="Heading 1")
    document.save(path)


def test_metadata_follows_requested_style_instead_of_prototype(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _style_complete_template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Generated body.\n", encoding="utf-8")
    profile = tmp_path / "styles.json"
    profile.write_text(json.dumps({"title": "Metadata Title"}), encoding="utf-8")
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source],
        template_path=template,
        output=output,
        metadata_path=metadata,
        style_profile=str(profile),
    )
    rendered = Document(output)
    title = next(paragraph for paragraph in rendered.paragraphs if paragraph.text == "A title")
    assert title.style.style_id == result.style_map["title"] == "MetadataTitle"


def test_metadata_prototypes_can_preserve_direct_formatting(tmp_path: Path) -> None:
    document = Document()
    for name in ("P1", "FigureCaption", "References", "Authors", "Address"):
        if name not in document.styles:
            document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    for text, size, bold, italic in (
        ("Supporting Information", 12, False, True),
        ("Placeholder title", 16, True, False),
        ("Placeholder author", 12, False, False),
        ("Placeholder affiliation", 12, False, True),
        ("sample@example.org", 12, False, False),
    ):
        paragraph = document.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        if text == "Placeholder title":
            # A short neutral fragment must not replace the dominant title style.
            paragraph.add_run("x").font.size = Pt(8)
        run = paragraph.add_run(text)
        run.font.name = "Arial"
        run.font.size = Pt(size)
        run.bold, run.italic = bold, italic
        run.font.color.rgb = RGBColor(0, 0, 0)
    document.add_paragraph("Methods", style="Heading 1")
    document.add_paragraph("A body sample.", style="P1")
    document.add_paragraph("Figure 1. A caption.", style="FigureCaption")
    document.add_paragraph("References", style="Heading 1")
    document.add_paragraph("A citation.", style="References")
    template = tmp_path / "template.docx"
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "# TITLE\n\nAn article title\n\n# AUTHOR\n\nA. Author\n\n"
        "# AFFILIATION\n\nExample institute\n\n# EMAILS\n\none@example.org\n\ntwo@example.org\n",
        encoding="utf-8",
    )
    source = tmp_path / "source.md"
    source.write_text("# Methods\n\nOrdinary body text.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata,
        preserve_metadata_prototypes=True,
    )
    rendered = Document(output)
    text = [p for p in rendered.paragraphs if p.text]
    cover = text[:6]
    assert [p.text for p in cover] == [
        "Supporting Information", "An article title", "A. Author",
        "Example institute", "one@example.org", "two@example.org",
    ]
    assert all(p.style.style_id == "Normal" for p in cover)
    assert all(p.alignment == WD_ALIGN_PARAGRAPH.CENTER for p in cover)
    assert [p.runs[0].font.size.pt for p in cover] == [12, 16, 12, 12, 12, 12]
    assert [p.runs[0].italic for p in cover] == [True, False, False, True, False, False]
    assert cover[1].runs[0].bold is True
    assert all(p.runs[0].font.color.rgb == RGBColor(0, 0, 0) for p in cover)
    body = next(p for p in text if p.text == "Ordinary body text.")
    assert body.alignment != WD_ALIGN_PARAGRAPH.CENTER
    assert result.preserve_metadata_prototypes is True

    cli_output = tmp_path / "cli.docx"
    assert main([
        "md2docx", str(source), "-o", str(cli_output), "--template", str(template),
        "--metadata", str(metadata), "--preserve-metadata-prototypes", "--font", "Georgia",
    ]) == 0
    title = next(p for p in Document(cli_output).paragraphs if p.text == "An article title")
    assert title.alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert title.runs[0].font.name == "Georgia"  # Explicit font overrides the sample.
    assert title.runs[0].font.size.pt == 16
    manifest_path = cli_output.parent / "_manifests" / f"{cli_output.stem}.manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest["rendering"]["preserve_metadata_prototypes"] is True


def test_body_follows_role_style_instead_of_sample_paragraph(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _style_complete_template(template, normal_body_sample=True)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Generated body.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata
    )
    body = next(paragraph for paragraph in Document(output).paragraphs if paragraph.text == "Generated body.")
    assert body.style.style_id == result.style_map["body"] == "TA_Main_Text"


def test_body_prototype_ignores_bold_label_run(tmp_path: Path) -> None:
    document = Document()
    for name in (
        "BBAuthorName", "FA_Corresponding_Author_Footnote", "BD_Abstract",
        "TA_Main_Text", "Heading 1", "Heading 2", "Heading 3",
        "Caption", "TFReferencesSection", "EndNote Bibliography",
    ):
        if name not in [style.name for style in document.styles]:
            document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("Title", style="BBAuthorName")
    body = document.add_paragraph(style="TA_Main_Text")
    body.add_run("LABEL: ").bold = True
    body.add_run("ordinary body prototype")
    template = tmp_path / "template.docx"
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Intro\n\nGenerated body text.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    generated = next(paragraph for paragraph in Document(output).paragraphs if paragraph.text == "Generated body text.")
    assert all(run.bold is not True for run in generated.runs if run.text)


def test_generated_body_ignores_sample_alignment(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _style_complete_template(template, centered_body_sample=True)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Generated body.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata
    )
    body = next(paragraph for paragraph in Document(output).paragraphs if paragraph.text == "Generated body.")
    assert body.alignment != WD_ALIGN_PARAGRAPH.CENTER


def test_metadata_keeps_blank_lines_as_paragraph_breaks(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "# ACKNOWLEDGMENTS\n\nFunded.\n\nAI tools were used.\n",
        encoding="utf-8",
    )
    assert parse_metadata(metadata).acknowledgement == "Funded.\n\nAI tools were used."
    metadata.write_text("# SUPPORTING INFORMATION\n\nSee the SI.\n", encoding="utf-8")
    assert parse_metadata(metadata).supporting_information == "See the SI."


def test_metadata_parses_author_contributions(tmp_path: Path) -> None:
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n# AUTHOR CONTRIBUTIONS\n\nA. Author contributed.\n", encoding="utf-8")
    assert parse_metadata(metadata).author_contributions == "A. Author contributed."


def test_correspondence_stars_render_literally(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "# TITLE\n\nA title\n# AUTHOR\n\nA. One*, B. Two*\n# EMAILS\n\n*one@example.com\n*two@example.com\n",
        encoding="utf-8",
    )
    source = tmp_path / "source.md"
    source.write_text("Body.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    document = Document(output)
    text = "\n".join(p.text for p in document.paragraphs)
    assert "A. One*, B. Two*" in text
    assert "*one@example.com" in text and "*two@example.com" in text
    author = next(p for p in document.paragraphs if "A. One" in p.text)
    assert all(run.font.italic is not True for run in author.runs)
    # Title and authors share BB_Author_Name. The title's direct size must not
    # be copied onto the author line.
    for run in author.runs:
        size = run._r.find(qn("w:rPr"))
        size = size.find(qn("w:sz")) if size is not None else None
        assert size is None or size.get(qn("w:val")) != "36"


def test_template_assembly_keeps_inline_code_in_consolas(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "Use `loss.type` in prose.\n\n| Key | Value |\n|---|---|\n| `loss.type` | `ener` |\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata,
        font_family="Times New Roman", east_asia_font="Times New Roman",
    )
    document = Document(output)
    body = next(paragraph for paragraph in document.paragraphs if "loss.type" in paragraph.text)
    assert next(run for run in body.runs if run.text == "loss.type").font.name == "Consolas"
    for cell in document.tables[0].rows[1].cells:
        assert next(run for run in cell.paragraphs[0].runs if run.text).font.name == "Consolas"


def test_structured_bibliography_record_matches_formatter_contract() -> None:
    formatted = _format_bibliography_record(
        {
            "authors": ["Author, One", "Author, Two"],
            "title": "A title",
            "year": 2025,
            "journal": "Journal",
            "volume": "12",
            "issue": "3",
            "locator": "101-110",
            "doi": "https://doi.org/10.1000/example",
        },
        "example",
    )
    assert formatted == "Author, One, and Author, Two. A title. *Journal*, **2025**, *12* (3), 101-110."


def test_structured_bibliography_record_uses_doi_without_publication_locator() -> None:
    formatted = _format_bibliography_record(
        {
            "authors": ["Author, One"],
            "title": "An online-first title",
            "year": 2025,
            "journal": "Journal",
            "doi": "https://doi.org/10.1000/example",
        },
        "example",
    )
    assert formatted.endswith("DOI: 10.1000/example")

def test_template_assembly_replaces_placeholders_and_numbers_citations(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    abstract = tmp_path / "abstract.md"
    abstract.write_text("# Abstract\n\nAbstract cites \\citep{ref_b}.\n", encoding="utf-8")
    body = tmp_path / "body.md"
    body.write_text("# Introduction\n\nBody cites \\cite{ref_a}.\n", encoding="utf-8")
    bibliography = tmp_path / "refs.json"
    bibliography.write_text(
        json.dumps({"ref_a": "Author A. *Journal*, **2020**.", "ref_b": "Author B. *Journal*, **2021**."}),
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"

    result = assemble_markdown_template(
        [abstract, body],
        template_path=template,
        output=output,
        metadata_path=metadata,
        bibliography_path=bibliography,
    )
    document = Document(output)
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert result.used_citations == ("ref_b", "ref_a")
    assert "Abstract cites [1]." in text
    assert "Body cites [2]." in text
    assert "1.\tAuthor B." in text
    assert "2.\tAuthor A." in text
    assert "placeholder" not in text.lower()
    assert len(document.sections) == 2
    verify_template_output(
        output,
        expected_sections=2,
        expected_geometry=result.section_geometry,
    )
    manifest, checksum = write_assembly_sidecars(
        result,
        inputs=[abstract, body],
        template_path=template,
        metadata_path=metadata,
        bibliography_path=bibliography,
        command=["docforge", "md2docx"],
    )
    assert manifest.exists()
    assert checksum.exists()
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    assert payload["rendering"]["figure_span"] == "column"


def test_citation_labels_collapse_numeric_and_si_ranges() -> None:
    assert _format_citation_labels([8, 2, 6, 5, 7]) == "2,5–8"
    assert _format_citation_labels([22, "S3", 19, 21, "S1", 20, "S2"]) == "19–22,S1–S3"
    assert _format_citation_labels([5, 5, 6]) == "5–6"


def test_unknown_citation_fails_before_writing(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Intro\n\n\\citep{missing}\n", encoding="utf-8")
    bibliography = tmp_path / "refs.json"
    bibliography.write_text("{}", encoding="utf-8")
    output = tmp_path / "output.docx"
    with pytest.raises(ValueError, match="Unknown citation key"):
        assemble_markdown_template(
            [source],
            template_path=template,
            output=output,
            metadata_path=metadata,
            bibliography_path=bibliography,
        )
    assert not output.exists()


def test_level_one_heading_preserves_markdown_case(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Introduction to RNA-seq\n\nBody.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata
    )
    assert "Introduction to RNA-seq" in [p.text for p in Document(output).paragraphs]


def test_dotx_template_content_type_is_accepted(tmp_path: Path) -> None:
    template_docx = tmp_path / "template.docx"
    _one_section_template(template_docx)
    template = tmp_path / "template.dotx"
    with __import__("zipfile").ZipFile(template_docx) as source, __import__("zipfile").ZipFile(template, "w") as target:
        for info in source.infolist():
            payload = source.read(info.filename)
            if info.filename == "[Content_Types].xml":
                payload = payload.replace(
                    b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
                    b"application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml",
                )
            target.writestr(info, payload)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Introduction\n\nBody.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    assert "Body." in "\n".join(paragraph.text for paragraph in Document(output).paragraphs)


def test_one_pass_template_body_style_ignores_title_placeholder_shape(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    document = Document()
    document.add_paragraph("[TITLE]")
    body = document.add_paragraph("body prototype")
    body.alignment = WD_ALIGN_PARAGRAPH.LEFT
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Body text.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    generated = next(paragraph for paragraph in Document(output).paragraphs if paragraph.text == "Body text.")
    assert generated.alignment == WD_ALIGN_PARAGRAPH.LEFT


def test_one_section_template_uses_terminal_section_properties(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _one_section_template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Introduction\n\nBody.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata
    )
    assert result.template_sections_before == 1
    assert result.template_sections_after == 1
    assert "placeholder" not in "\n".join(p.text for p in Document(output).paragraphs).lower()


def test_style_profile_authority_beats_historical_size_and_color(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    document = Document()
    normal = document.styles["Normal"]
    normal.font.name = "Georgia"
    normal.font.size = Pt(16)
    normal.font.color.rgb = RGBColor(0xC0, 0x00, 0x00)
    document.add_paragraph("Body sample")
    document.save(template)
    source = tmp_path / "body.md"
    source.write_text("Hello body.\n", encoding="utf-8")
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    legacy = tmp_path / "legacy.docx"
    assemble_markdown_template([source], template_path=template, output=legacy, metadata_path=metadata)
    legacy_runs = [row for row in _direct_runs(legacy) if "Hello body" in row["paragraph"]]
    assert legacy_runs
    assert all(row["sz"] is None for row in legacy_runs)
    assert all(row["color"] is None for row in legacy_runs)

    authority = tmp_path / "authority.docx"
    assemble_markdown_template(
        [source], template_path=template, output=authority, metadata_path=metadata,
        style_authority={
            "schema": "docforge.style.v1",
            "roles": {"body": {"word_style": "Normal"}},
            "policy": {"missing_style": "error", "direct_formatting": "preserve"},
        },
    )
    authority_runs = [row for row in _direct_runs(authority) if "Hello body" in row["paragraph"]]
    assert authority_runs
    assert all(row["sz"] != "22" for row in authority_runs)
    assert all((row["color"] or "").upper() != "000000" for row in authority_runs)
    from docforge.style import resolved_paragraph_styles

    resolved = next(item for item in resolved_paragraph_styles(authority) if "Hello body" in str(item["text"]))
    assert resolved["size_pt"] == 16
    assert resolved["latin"] == "Georgia"
    assert _style_color(authority, "Normal") == "C00000"

    overlay = tmp_path / "overlay.docx"
    assemble_markdown_template(
        [source], template_path=template, output=overlay, metadata_path=metadata,
        style_authority={
            "schema": "docforge.style.v1",
            "roles": {"body": {"word_style": "Normal", "font": {"size_pt": 14, "color": "0000FF"}}},
            "policy": {"missing_style": "error", "direct_formatting": "clear_conflicting"},
        },
    )
    overlay_run = next(item for item in resolved_paragraph_styles(overlay) if "Hello body" in str(item["text"]))
    assert overlay_run["size_pt"] == 14
    assert _style_color(overlay, "Normal") == "0000FF"
    assert all(row["sz"] != "22" for row in _direct_runs(overlay) if "Hello body" in row["paragraph"])


def _direct_runs(path: Path) -> list[dict[str, str | None]]:
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    root = __import__("lxml").etree.fromstring(__import__("zipfile").ZipFile(path).read("word/document.xml"))
    rows = []
    for paragraph in root.findall(f".//{{{namespace}}}p"):
        text = "".join(node.text or "" for node in paragraph.findall(f".//{{{namespace}}}t"))
        for run in paragraph.findall(f"{{{namespace}}}r"):
            properties = run.find(f"{{{namespace}}}rPr")
            size = properties.find(f"{{{namespace}}}sz") if properties is not None else None
            color = properties.find(f"{{{namespace}}}color") if properties is not None else None
            rows.append({
                "paragraph": text,
                "sz": size.get(f"{{{namespace}}}val") if size is not None else None,
                "color": color.get(f"{{{namespace}}}val") if color is not None else None,
            })
    return rows


def _style_color(path: Path, style_id: str) -> str | None:
    namespace = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    root = __import__("lxml").etree.fromstring(__import__("zipfile").ZipFile(path).read("word/styles.xml"))
    for style in root.findall(f"{{{namespace}}}style"):
        if style.get(f"{{{namespace}}}styleId") != style_id:
            continue
        color = style.find(f"{{{namespace}}}rPr/{{{namespace}}}color")
        if color is None:
            return None
        return (color.get(f"{{{namespace}}}val") or "").upper()
    return None


def _front_and_body_same_style_template(path: Path) -> None:
    document = Document()
    title = document.add_paragraph("Supporting Information")
    title.alignment = 1
    title.runs[0].italic = True
    document.add_paragraph("A long body prototype with ordinary left-aligned formatting.")
    document.add_paragraph("Section", style="Heading 1")
    document.add_paragraph("A second long body prototype with ordinary left-aligned formatting.")
    document.save(path)


def _mixed_figure_template(path: Path, image: Path) -> None:
    document = Document()
    document.add_paragraph("[TITLE]")
    document.add_paragraph("Body")
    for index in (1, 2):
        document.add_paragraph().add_run().add_picture(str(image), width=1000000)
        document.add_paragraph(f"Figure {index}. Placeholder caption.")
    document.save(path)


def test_body_prototype_skips_front_matter_when_style_is_shared(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _front_and_body_same_style_template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Intro\n\nGenerated body text.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata
    )
    body = next(p for p in Document(output).paragraphs if "Generated body" in p.text)
    assert body.alignment != 1
    assert all(run.font.italic is not True for run in body.runs)


def test_template_uses_all_mixed_region_figure_slots(tmp_path: Path) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(source_image)
    template = tmp_path / "template.docx"
    _mixed_figure_template(template, source_image)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "Body.\n\n![Figure 1](source.png)\n\nFigure 1. One.\n\n"
        "![Figure 2](source.png)\n\nFigure 2. Two.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata
    )
    assert len(result.figures) == 2
    assert all(figure["span"] == "column" for figure in result.figures)
    assert len(Document(output).inline_shapes) == 2


def test_template_assembly_keeps_inline_figure_and_caption_pair(tmp_path: Path) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, source_image)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "# Introduction\n\nBody.\n\n![Figure 1|span=page](source.png)\n\nFigure 1. Example inline figure.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    document = Document(output)
    assert result.figures and result.figures[0]["caption"].startswith("Figure 1.")
    assert result.figures[0]["span"] == "page"
    assert result.figures[0]["columns"] == 1
    assert result.figures[0]["orientation"] == "portrait"
    assert len(document.inline_shapes) == 1
    assert any(p.text.startswith("Figure 1.") for p in document.paragraphs)
    # A portrait page-span figure already fits a one-column body section;
    # keeping that section avoids redundant continuous breaks.
    verify_template_output(output, expected_sections=2)


def test_template_dual_figure_labels_keep_source_numbers_and_follow_document_order(tmp_path: Path) -> None:
    image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    _figure_template(template, image)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "# Introduction\n\n"
        "![Model comparison](source.png)\n\n"
        "Figure S8 | R9. Model comparison.\n\n"
        "![Overview](source.png)\n\n"
        "Figure 4 | R. Overview.\n\n"
        "![Control](source.png)\n\n"
        "Figure 99. Control.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata,
    )

    assert [item["label"] for item in result.figures] == [
        "Figure S8 | R1", "Figure 4 | R2", "Figure 3",
    ]
    captions = [p for p in Document(output).paragraphs if p.text.startswith("Figure ")]
    assert [p.text for p in captions] == [
        "Figure S8 | R1. Model comparison.",
        "Figure 4 | R2. Overview.",
        "Figure 3. Control.",
    ]
    for paragraph, figure in zip(captions, result.figures, strict=True):
        assert paragraph.runs[0].text == f"{figure['label']}."
        assert paragraph.runs[0].bold


def test_replacement_figure_drops_template_crop_and_fills_section_width(tmp_path: Path) -> None:
    template_image = tmp_path / "template.png"
    source_image = tmp_path / "source.png"
    Image.new("RGB", (200, 80), "white").save(template_image)
    Image.new("RGB", (400, 300), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, template_image)
    document = Document(template)
    drawing = document.inline_shapes[0]._inline
    source_rect = OxmlElement("a:srcRect")
    source_rect.set("t", "10000")
    source_rect.set("b", "5000")
    blip_fill = drawing.find(".//" + qn("pic:blipFill"))
    blip_fill.insert(1, source_rect)
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "![Figure 1](source.png)\n\nFigure 1. Replacement.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata
    )
    rendered = Document(output)
    shape = rendered.inline_shapes[0]
    section = rendered.sections[-1]
    expected_width = section.page_width - section.left_margin - section.right_margin
    assert shape.width == expected_width
    assert abs((shape.width / shape.height) - (4 / 3)) < 1e-6
    source_rects = shape._inline.findall(".//" + qn("a:srcRect"))
    assert all(not node.attrib for node in source_rects)


def test_word_compatible_image_bytes_composites_transparency_on_white(tmp_path: Path) -> None:
    source = tmp_path / "alpha.png"
    Image.new("RGBA", (4, 4), (0, 0, 0, 0)).save(source)
    payload = _word_compatible_image_bytes(source)
    with Image.open(BytesIO(payload)) as image:
        assert image.mode == "RGB"
        assert image.getpixel((0, 0)) == (255, 255, 255)


def test_word_compatible_image_bytes_normalizes_large_rgba_png(tmp_path: Path) -> None:
    source = tmp_path / "large-rgba.png"
    Image.new("RGBA", (5000, 3000), (255, 255, 255, 255)).save(source)
    payload = _word_compatible_image_bytes(source)
    with Image.open(BytesIO(payload)) as image:
        assert image.format == "PNG"
        assert image.mode == "RGB"
        assert image.size == (4096, 2458)


def test_word_compatible_image_bytes_flattens_transparency_and_pdf(tmp_path: Path) -> None:
    transparent = tmp_path / "transparent.png"
    image = Image.new("RGBA", (8, 6), (255, 0, 0, 0))
    image.putpixel((0, 0), (255, 0, 0, 255))
    image.save(transparent)
    with Image.open(BytesIO(_word_compatible_image_bytes(transparent))) as flattened:
        assert flattened.mode == "RGB"
        assert flattened.getpixel((1, 1)) == (255, 255, 255)
        assert flattened.getpixel((0, 0)) == (255, 0, 0)
    try:
        import pymupdf as fitz
    except ImportError:
        return
    pdf = tmp_path / "figure.pdf"
    document = fitz.open()
    page = document.new_page(width=72, height=36)
    page.draw_rect(fitz.Rect(0, 0, 72, 36), color=(0, 0, 1), fill=(0, 0, 1))
    document.save(pdf)
    document.close()
    with Image.open(BytesIO(_word_compatible_image_bytes(pdf))) as rasterized:
        assert rasterized.mode == "RGB"
        assert rasterized.width > rasterized.height


def test_figure_span_cli_default_and_override() -> None:
    parser = build_parser()
    default = parser.parse_args(["md2docx", "source.md", "-o", "out.docx"])
    override = parser.parse_args(
        ["md2docx", "source.md", "-o", "out.docx", "--figure-span", "page"]
    )
    assert default.figure_span == "column"
    assert override.figure_span == "page"

    typography = parser.parse_args(
        [
            "md2docx", "source.md", "-o", "out.docx",
            "--body-font-size", "9.5",
            "--abstract-font-size", "9.5",
            "--caption-font-size", "9.5",
            "--reference-font-size", "9.5",
        ]
    )
    assert typography.body_font_size == 9.5
    assert typography.abstract_font_size == 9.5
    assert typography.caption_font_size == 9.5
    assert typography.reference_font_size == 9.5


def test_portrait_page_span_uses_continuous_two_one_two_sections(tmp_path: Path) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (160, 80), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, source_image)
    document = Document(template)
    body_columns = document.sections[1]._sectPr.find(qn("w:cols"))
    if body_columns is None:
        body_columns = OxmlElement("w:cols")
        document.sections[1]._sectPr.append(body_columns)
    body_columns.set(qn("w:num"), "2")
    body_columns.set(qn("w:space"), "475")
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "Body before.\n\n![Figure 1|span=page](source.png)\n\n"
        "Figure 1. Wide portrait figure.\n\nBody after.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata,
        line_numbers="on", figure_span="column",
    )
    rendered = Document(output)
    columns = []
    section_types = []
    for section in rendered.sections:
        cols = section._sectPr.find(qn("w:cols"))
        columns.append(int(cols.get(qn("w:num"), "1")) if cols is not None else 1)
        section_type = section._sectPr.find(qn("w:type"))
        section_types.append(section_type.get(qn("w:val")) if section_type is not None else None)
        assert section._sectPr.find(qn("w:lnNumType")) is not None
    assert columns[-3:] == [2, 1, 2]
    assert all(value in {None, "continuous"} for value in section_types)
    assert '<w:br w:type="page"' not in rendered._element.xml
    assert result.figure_span == "column"
    assert result.figures[0]["span"] == "page"
    assert result.figures[0]["columns"] == 1


def test_portrait_page_span_in_one_column_keeps_existing_section(tmp_path: Path) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (160, 80), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, source_image)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "Body before.\n\n![Figure 1|span=page](source.png)\n\n"
        "Figure 1. Full-width figure.\n\nBody after.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata,
        line_numbers="on", figure_span="column",
    )
    rendered = Document(output)
    assert len(rendered.sections) == 2
    assert result.section_sources == (0, 1)
    assert result.figures[0]["span"] == "page"
    assert result.figures[0]["columns"] == 1


@pytest.mark.parametrize(
    ("body_columns", "body_orientation", "figure_orientation", "expected_sections"),
    (
        (1, "portrait", "portrait", 2),
        (2, "portrait", "portrait", 4),
        (1, "landscape", "landscape", 2),
        (2, "landscape", "landscape", 4),
        (1, "portrait", "landscape", 4),
        (2, "portrait", "landscape", 4),
    ),
)
def test_page_span_handles_columns_and_orientation(
    tmp_path: Path,
    body_columns: int,
    body_orientation: str,
    figure_orientation: str,
    expected_sections: int,
) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (160, 80), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, source_image)
    document = Document(template)
    section = document.sections[1]
    page = section._sectPr.find(qn("w:pgSz"))
    width = int(page.get(qn("w:w")))
    height = int(page.get(qn("w:h")))
    if body_orientation == "landscape" and width < height:
        width, height = height, width
    elif body_orientation == "portrait" and width > height:
        width, height = height, width
    page.set(qn("w:w"), str(width))
    page.set(qn("w:h"), str(height))
    if body_orientation == "landscape":
        page.set(qn("w:orient"), "landscape")
    else:
        page.attrib.pop(qn("w:orient"), None)
    columns = section._sectPr.find(qn("w:cols"))
    if body_columns == 2:
        if columns is None:
            columns = OxmlElement("w:cols")
            section._sectPr.append(columns)
        columns.set(qn("w:num"), "2")
        columns.set(qn("w:space"), "475")
    elif columns is not None:
        columns.attrib.pop(qn("w:num"), None)
        columns.attrib.pop(qn("w:space"), None)
    document.save(template)

    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "Body before.\n\n"
        f"![Figure 1|span=page|orientation={figure_orientation}](source.png)\n\n"
        "Figure 1. Full-page figure.\n\nBody after.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata,
        line_numbers="on", figure_span="column",
    )
    rendered = Document(output)
    assert len(rendered.sections) == expected_sections
    assert result.figures[0]["columns"] == 1
    assert result.figures[0]["orientation"] == figure_orientation
    figure_sections = [
        section for section in rendered.sections
        if (
            (int(section._sectPr.find(qn("w:pgSz")).get(qn("w:w")))
             > int(section._sectPr.find(qn("w:pgSz")).get(qn("w:h"))))
            == (figure_orientation == "landscape")
            and int(
                section._sectPr.find(qn("w:cols")).get(qn("w:num"), "1")
                if section._sectPr.find(qn("w:cols")) is not None
                else "1"
            ) == 1
        )
    ]
    assert figure_sections


def test_invalid_and_conflicting_image_span_markers_fail(tmp_path: Path) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, source_image)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    for marker, message in (
        ("span=wide", "span marker"),
        ("span=page|columns=single", "cannot be combined"),
    ):
        source = tmp_path / f"{marker.replace('|', '-')}.md"
        source.write_text(f"![Figure 1|{marker}](source.png)\n", encoding="utf-8")
        with pytest.raises(ValueError, match=message):
            assemble_markdown_template(
                [source], template_path=template, output=tmp_path / "out.docx",
                metadata_path=metadata,
            )


def test_terminal_headings_share_h1_style_without_list_numbering(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    document = Document(template)
    heading = document.add_paragraph("Numbered prototype", style="Heading 1")
    numbering = OxmlElement("w:numPr")
    numbering.append(OxmlElement("w:ilvl"))
    numbering.append(OxmlElement("w:numId"))
    heading._p.get_or_add_pPr().append(numbering)
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "# TITLE\n\nA title\n# ACKNOWLEDGMENTS\n\nThanks.\n"
        "# AUTHOR CONTRIBUTIONS\n\nA. Author contributed.\n"
        "# CODE AVAILABILITY\n\nCode is available.\n"
        "# DATA AND SOFTWARE AVAILABILITY\n\nData and software are available.\n",
        encoding="utf-8",
    )
    source = tmp_path / "source.md"
    source.write_text("Body \\citep{ref}.\n", encoding="utf-8")
    bibliography = tmp_path / "refs.json"
    bibliography.write_text('{"ref": "Author. Journal. 2026."}', encoding="utf-8")
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata,
        bibliography_path=bibliography, line_numbers="on",
    )
    rendered = Document(output)
    terminal_texts = {
        "ACKNOWLEDGMENTS", "AUTHOR CONTRIBUTIONS", "CODE AVAILABILITY",
        "DATA AND SOFTWARE AVAILABILITY", "REFERENCES"
    }
    headings = [p for p in rendered.paragraphs if p.text in terminal_texts]
    assert {p.text for p in headings} == terminal_texts
    assert {p.style.style_id for p in headings} == {result.style_map["heading_1"]}
    assert all(p._p.find(".//" + qn("w:numPr")) is None for p in headings)
    assert all(p._p.find(".//" + qn("w:outlineLvl")) is not None for p in headings)
    assert all(section._sectPr.find(qn("w:lnNumType")) is not None for section in rendered.sections)


def test_table_fits_explicit_one_column_section(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    document = Document(template)
    columns = document.sections[1]._sectPr.find(qn("w:cols"))
    if columns is None:
        columns = OxmlElement("w:cols")
        document.sections[1]._sectPr.append(columns)
    columns.set(qn("w:num"), "2")
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Intro\n\n| One | Two |\n|---|---|\n| Alpha | Beta |\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata, columns="one")
    result = Document(output)
    table = result.tables[0]._tbl
    width = sum(int(node.get(qn("w:w"))) for node in table.find(qn("w:tblGrid")))
    section = result.sections[1]
    expected = int((section.page_width - section.left_margin - section.right_margin) / 635)
    assert width == expected


def test_template_inherits_superscript_citations_without_private_markers(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    document = Document(template)
    document.add_paragraph().add_run("1–3").font.superscript = True
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Intro\n\nFirst \\citep{ref1,ref2,ref3}.\n\nSecond \\cite{ref2}.\n\nThird \\citep{ref3}.\n", encoding="utf-8")
    bibliography = tmp_path / "references.json"
    bibliography.write_text(
        '{"ref1": "Author 1. Journal. 2024.", "ref2": "Author 2. Journal. 2025.", '
        '"ref3": "Author 3. Journal. 2026."}',
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata, bibliography_path=bibliography)
    document = Document(output)
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert "\ue000" not in text and "\ue001" not in text
    assert result.verification["citation_count"] == 3
    assert sum(run.font.superscript is True for paragraph in document.paragraphs for run in paragraph.runs) == 3
    first = next(p for p in document.paragraphs if p.text.startswith("First"))
    assert first.text == "First1–3."
    assert first.runs[0].text == "First"
    assert first.runs[1].text == "1–3" and first.runs[1].font.superscript is True
    assert all(
        (section._sectPr.find(qn("w:type")) is None
         or section._sectPr.find(qn("w:type")).get(qn("w:val")) == "continuous")
        for section in document.sections
    )


def test_template_does_not_infer_citations_from_formula_superscripts() -> None:
    document = Document()
    paragraph = document.add_paragraph()
    paragraph.add_run("H")
    paragraph.add_run("2").font.superscript = True
    paragraph.add_run("O")
    assert not _template_uses_superscript_citations(document)


def test_si_reuses_main_citation_numbers_and_prefixes_si_only_references(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    bibliography = tmp_path / "references.json"
    bibliography.write_text(
        '{"shared": "Shared. Journal. 2020.", "si_only": "SI only. Journal. 2021."}',
        encoding="utf-8",
    )
    main_source = tmp_path / "main.md"
    main_source.write_text("# Introduction\n\nMain \\citep{shared}.\n", encoding="utf-8")
    main_output = tmp_path / "main.docx"
    main_result = assemble_markdown_template(
        [main_source], template_path=template, output=main_output,
        metadata_path=metadata, bibliography_path=bibliography,
    )
    main_manifest, _ = write_assembly_sidecars(
        main_result, inputs=[main_source], template_path=template,
        metadata_path=metadata, bibliography_path=bibliography,
        command=["docforge", "md2docx"],
    )
    si_source = tmp_path / "si.md"
    si_source.write_text("# Supporting Information\n\nSI \\mainref{shared}\\citep{si_only}.\n", encoding="utf-8")
    si_output = tmp_path / "si.docx"
    si_result = assemble_markdown_template(
        [si_source], template_path=template, output=si_output,
        metadata_path=metadata, bibliography_path=bibliography,
        citation_base_path=main_manifest,
    )
    text = "\n".join(paragraph.text for paragraph in Document(si_output).paragraphs)
    assert si_result.citation_map == {"shared": 1, "si_only": "S1"}
    assert si_result.bibliography_scope == "new-only"
    assert si_result.reference_keys == ("si_only",)
    assert "\ue000" not in text and "[1,S1]" in text
    assert "S1.\tSI only." in text
    assert "1.\tShared." not in text


def _si_with_citation_base(tmp_path: Path, si_text: str, **options):
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    bibliography = tmp_path / "references.json"
    bibliography.write_text(
        '{"shared": "Shared. Journal. 2020.", "si_only": "SI only. Journal. 2021."}',
        encoding="utf-8",
    )
    main_source = tmp_path / "main.md"
    main_source.write_text("# Introduction\n\nMain \\cite{shared}.\n", encoding="utf-8")
    main_result = assemble_markdown_template(
        [main_source], template_path=template, output=tmp_path / "main.docx",
        metadata_path=metadata, bibliography_path=bibliography,
    )
    main_manifest, _ = write_assembly_sidecars(
        main_result, inputs=[main_source], template_path=template,
        metadata_path=metadata, bibliography_path=bibliography,
        command=["docforge", "md2docx"],
    )
    si_source = tmp_path / "si.md"
    si_source.write_text("# Supporting Information\n\n" + si_text + "\n", encoding="utf-8")
    si_output = tmp_path / "si.docx"
    result = assemble_markdown_template(
        [si_source], template_path=template, output=si_output,
        metadata_path=metadata, bibliography_path=bibliography,
        citation_base_path=main_manifest, citation_format="bracketed", **options,
    )
    return result, "\n".join(paragraph.text for paragraph in Document(si_output).paragraphs)


def test_citation_base_reuses_shared_keys_for_all_commands(tmp_path: Path) -> None:
    result, text = _si_with_citation_base(
        tmp_path, r"SI main \mainref{shared}, reused \cite{shared}, new \citep{si_only}."
    )
    assert "SI main [1], reused [1], new [S1]." in text
    assert result.citation_map == {"shared": 1, "si_only": "S1"}
    assert result.reference_keys == ("si_only",)
    assert "S1.\tSI only." in text


def test_shared_only_supplement_omits_bibliography_by_default(tmp_path: Path) -> None:
    result, text = _si_with_citation_base(tmp_path, r"Reused \citep{shared}.")
    assert "Reused [1]." in text
    assert result.reference_keys == ()
    assert "REFERENCES" not in text
    assert "Shared. Journal" not in text


def test_sparse_main_numbers_do_not_offset_si_labels() -> None:
    from docforge.markdown.template import _citation_plan
    _, mapping, _ = _citation_plan(
        [("new", False), ("shared", False), ("next", False)],
        {"shared": "Existing", "new": "First", "next": "Second"},
        {"shared": 15, "last": 30},
    )
    assert mapping == {"shared": 15, "new": "S1", "next": "S2"}


def test_citation_base_mainref_only_keeps_inherited_number(tmp_path: Path) -> None:
    result, text = _si_with_citation_base(tmp_path, "SI \\mainref{shared} and \\cite{si_only}.")
    assert "SI [1] and [S1]." in text
    assert result.citation_map == {"shared": 1, "si_only": "S1"}
    assert result.used_citations == ("shared", "si_only")
    assert result.reference_keys == ("si_only",)
    assert "Shared. Journal" not in text


def test_local_cite_of_base_key_is_listed_with_scope_all(tmp_path: Path) -> None:
    result, text = _si_with_citation_base(
        tmp_path, "SI \\mainref{shared} and \\cite{si_only}.", bibliography_scope="all",
    )
    assert result.reference_keys == ("shared", "si_only")
    assert "1.\tShared." in text
    assert "S1.\tSI only." in text


@pytest.mark.parametrize("command", ["\\citet{shared}", "\\citep[p.~5]{shared}", "\\citeauthor{shared}"])
def test_template_refuses_unsupported_citation_commands(tmp_path: Path, command: str) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    bibliography = tmp_path / "references.json"
    bibliography.write_text('{"shared": "Shared. Journal. 2020."}', encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(f"# Introduction\n\nText {command} and `\\citet{{code}}`.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    with pytest.raises(ValueError, match="Unsupported citation command"):
        assemble_markdown_template(
            [source], template_path=template, output=output,
            metadata_path=metadata, bibliography_path=bibliography,
        )
    assert not output.exists()


def test_template_allows_unsupported_citation_text_in_code_spans(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Introduction\n\nWrite `\\citet{key}` for author-year.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    assert "\\citet{key}" in "\n".join(paragraph.text for paragraph in Document(output).paragraphs)


def test_new_only_bibliography_requires_citation_base(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    bibliography = tmp_path / "references.json"
    bibliography.write_text('{"only": "Only. Journal. 2020."}', encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Introduction\n\nText \\citep{only}.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="requires citation_base_path"):
        assemble_markdown_template(
            [source], template_path=template, output=tmp_path / "output.docx",
            metadata_path=metadata, bibliography_path=bibliography,
            bibliography_scope="new-only",
        )


@pytest.mark.parametrize("columns", ["one", "two"])
def test_template_assembly_preserves_inline_runs_and_numbers_display_equation(tmp_path: Path, columns: str) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "# Introduction\n\nInline $t_{\\mathrm{chem}}$ uses runs.\n\n"
        "$$\nE = mc^2\n$$\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata, columns=columns)
    document = Document(output)
    inline = next(p for p in document.paragraphs if "Inline" in p.text)
    equation = next(table for table in document.tables if table.cell(0, 2).text == "(1)")
    assert "oMath" not in inline._p.xml
    assert any(run.text == "chem" and run.font.subscript for run in inline.runs)
    assert "oMathPara" in equation.cell(0, 1)._tc.xml
    assert equation.cell(0, 1).paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.CENTER
    assert equation.cell(0, 2).paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.RIGHT
    grid_widths = [int(column.get(qn("w:w"))) for column in equation._tbl.tblGrid]
    section = document.sections[1]
    section_columns = section._sectPr.find(qn("w:cols"))
    count = int(section_columns.get(qn("w:num"), "1"))
    gap = int(section_columns.get(qn("w:space"), "0")) if count > 1 else 0
    available = section.page_width.twips - section.left_margin.twips - section.right_margin.twips
    assert sum(grid_widths) == (available - gap * (count - 1)) // count
    assert abs(grid_widths[0] - grid_widths[2]) <= 1
    assert equation._tbl.tblPr.find(qn("w:tblBorders") + "/" + qn("w:right")).get(qn("w:val")) == "nil"


def test_native_toc_and_heading_number_reset(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "si.md"
    source.write_text(
        "# Methods\n\n## One\n\nBody.\n\n## Two\n\nBody.\n\n"
        "# Supplementary Tables\n\n## Table Section\n\n### Detail\n\nBody.\n\n"
        "# Supplementary Figures\n\n## Figure Section\n\nBody.\n",
        encoding="utf-8",
    )
    output = tmp_path / "si.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata,
        native_toc=True, restart_heading_numbering=True, body_first_line_chars=2,
        page_break_before_h1=True,
    )
    document = Document(output)
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert "CONTENTS" in text
    contents = next(p for p in document.paragraphs if p.text == "CONTENTS")
    assert contents.style.name == "TOC Heading"
    assert all(value in text for value in ("Methods", "Supplementary Tables", "Supplementary Figures"))
    headings = [p for p in document.paragraphs if p._p.find(".//" + qn("w:outlineLvl")) is not None]
    numbered = [p.text for p in headings if p.text[:1].isdigit()]
    assert numbered == ["1. One", "2. Two", "1. Table Section", "1. Figure Section"]
    assert "Detail" in [p.text for p in headings]
    detail = next(p for p in headings if p.text == "Detail")
    assert not detail.text[:1].isdigit()
    for paragraph in headings:
        indentation = paragraph._p.find(".//" + qn("w:ind"))
        assert indentation is not None
        assert indentation.get(qn("w:left")) == "0"
        assert indentation.get(qn("w:firstLine")) == "0"
    xml = document._element.xml
    assert 'TOC \\o "1-3" \\h \\z \\u' in xml
    assert result.native_toc is True
    assert result.restart_heading_numbering is True
    body = next(p for p in document.paragraphs if p.text == "Body.")
    body_indent = body._p.find(".//" + qn("w:ind"))
    assert body_indent is not None
    assert body_indent.get(qn("w:firstLineChars")) == "200"
    assert result.body_first_line_chars == 2
    for paragraph in headings:
        if paragraph.text in {"Methods", "Supplementary Tables", "Supplementary Figures"}:
            assert paragraph._p.find(".//" + qn("w:pageBreakBefore")) is not None
    assert result.page_break_before_h1 is True


def test_post_equation_continuations_are_flush_left(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "ordinary lowercase prose remains indented.\n\n"
        "where prose without an equation remains indented.\n\n"
        "$$\na=b\n$$\n\n"
        "where $a$ is defined.\n\n"
        "$$\nc=d\n$$\n\n"
        "with the linear output defined next.\n\n"
        "$$\ne=f\n$$\n\n"
        "regular prose after an equation remains indented.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source],
        template_path=template,
        output=output,
        metadata_path=metadata,
        body_first_line_chars=2,
    )
    document = Document(output)
    expected = {
        "ordinary lowercase prose remains indented.": "200",
        "where prose without an equation remains indented.": "200",
        "where a is defined.": "0",
        "with the linear output defined next.": "0",
        "regular prose after an equation remains indented.": "200",
    }
    for text, first_line_chars in expected.items():
        paragraph = next(p for p in document.paragraphs if p.text == text)
        indentation = paragraph._p.find(".//" + qn("w:ind"))
        assert indentation is not None
        assert indentation.get(qn("w:firstLineChars")) == first_line_chars


def test_template_body_and_caption_typography(tmp_path: Path) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, source_image)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "# Figures\n\nBody text.\n\nTable: Example values.\n\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "![Figure 1](source.png)\n\nFigure 1. Caption body.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata,
        numbering_prefix="S",
    )
    document = Document(output)
    body = next(p for p in document.paragraphs if p.text == "Body text.")
    assert not body._p.findall(".//" + qn("w:sz"))
    for prefix in ("Table S1.", "Figure S1."):
        caption = next(p for p in document.paragraphs if p.text.startswith(prefix))
        assert not caption._p.findall(".//" + qn("w:sz"))
        assert caption.runs[0].bold is True
        assert all(run.bold is not True and run.italic is not True for run in caption.runs[1:] if run.text.strip())
    assert result.figures[0]["orientation"] == "portrait"


def test_opt_in_caption_samples_override_unused_builtin_caption_style(tmp_path: Path) -> None:
    image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    doc = Document()
    doc.add_paragraph("A neutral and deliberately long body sample for selecting body typography.")
    doc.add_paragraph().add_run().add_picture(str(image), width=1000000)
    doc.styles["Caption"].font.color.rgb = RGBColor(0x00, 0x44, 0xBB)
    # The meaningful examples intentionally use ordinary body style with
    # independent direct formatting; the built-in Caption style is unused.
    for label, points in (("Figure S1.", 10), ("Table S1.", 10.5)):
        sample = doc.add_paragraph(style="Normal")
        sample.alignment = WD_ALIGN_PARAGRAPH.LEFT
        sample.paragraph_format.first_line_indent = Pt(0)
        first = sample.add_run(label)
        first.bold = True
        body = sample.add_run(" A representative caption sample.")
        body.font.size = Pt(points)
        body.font.color.rgb = RGBColor(0, 0, 0)
    doc.save(template)
    source = tmp_path / "source.md"
    source.write_text(
        "# Results\n\nBody.\n\nTable: New values.\n\n| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "![Figure 1](source.png)\n\nFigure 1. A $v^{2}$ response.\n",
        encoding="utf-8",
    )
    old_output = tmp_path / "default.docx"
    new_output = tmp_path / "samples.docx"
    assemble_markdown_template([source], template_path=template, output=old_output, title="Title")
    result = assemble_markdown_template(
        [source], template_path=template, output=new_output, title="Title",
        preserve_caption_prototypes=True,
    )
    old = Document(old_output)
    new = Document(new_output)
    for prefix, points in (("Figure 1.", 10), ("Table 1.", 10.5)):
        before = next(p for p in old.paragraphs if p.text.startswith(prefix))
        after = next(p for p in new.paragraphs if p.text.startswith(prefix))
        assert before.style.name == "Caption"
        assert after.style.name == "Normal"
        assert after.alignment == WD_ALIGN_PARAGRAPH.LEFT
        assert after.paragraph_format.first_line_indent == Pt(0)
        assert after.runs[0].bold is True
        ordinary = next(r for r in after.runs if "response" in r.text or "New values" in r.text)
        assert ordinary.font.color.rgb == RGBColor(0, 0, 0)
        assert ordinary.font.size == Pt(points)
    math_caption = next(p for p in new.paragraphs if p.text.startswith("Figure 1."))
    assert next(r for r in math_caption.runs if r.text == "2").font.superscript is True
    assert result.preserve_caption_prototypes is True
    manifest, _ = write_assembly_sidecars(
        result, inputs=[source], template_path=template, metadata_path=None,
        bibliography_path=None, command=["docforge", "md2docx"],
    )
    assert json.loads(manifest.read_text(encoding="utf-8"))["rendering"]["preserve_caption_prototypes"] is True

    override_output = tmp_path / "explicit-size.docx"
    assemble_markdown_template(
        [source], template_path=template, output=override_output, title="Title",
        preserve_caption_prototypes=True, caption_font_size=9,
    )
    for paragraph in Document(override_output).paragraphs:
        if paragraph.text.startswith(("Figure 1.", "Table 1.")):
            assert all(run.font.size == Pt(9) for run in paragraph.runs if run.text)

    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    cli_output = tmp_path / "cli.docx"
    assert main([
        "md2docx", str(source), "-o", str(cli_output), "--template", str(template),
        "--metadata", str(metadata), "--preserve-caption-prototypes", "--caption-font-size", "10",
    ]) == 0
    cli_caption = next(p for p in Document(cli_output).paragraphs if p.text.startswith("Figure 1."))
    assert cli_caption.style.name == "Normal"
    assert all(run.font.size == Pt(10) for run in cli_caption.runs if run.text)
    manifest_path = cli_output.parent / "_manifests" / f"{cli_output.stem}.manifest.json"
    cli_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert cli_manifest["rendering"]["preserve_caption_prototypes"] is True


def test_caption_sample_option_respects_explicit_style_profile_and_missing_samples(tmp_path: Path) -> None:
    image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(image)
    template = tmp_path / "template.docx"
    doc = Document()
    doc.add_paragraph("A neutral body sample.")
    doc.add_paragraph().add_run().add_picture(str(image), width=1000000)
    doc.add_paragraph("Figure 1. An example caption.", style="Normal")
    doc.save(template)
    source = tmp_path / "source.md"
    source.write_text("![Figure 1](source.png)\n\nFigure 1. New caption.\n", encoding="utf-8")
    profile = tmp_path / "style.json"
    profile.write_text(json.dumps({"caption": "Caption"}), encoding="utf-8")
    output = tmp_path / "explicit.docx"
    assemble_markdown_template(
        [source], template_path=template, output=output, title="Title",
        style_profile=str(profile), preserve_caption_prototypes=True,
    )
    caption = next(p for p in Document(output).paragraphs if p.text.startswith("Figure 1."))
    assert caption.style.name == "Caption"

    # No recognizable caption example means that the existing style mapping
    # remains unchanged, even when the opt-in is requested.
    no_sample = tmp_path / "no-sample.docx"
    doc = Document()
    doc.add_paragraph("A neutral body sample.")
    doc.add_paragraph().add_run().add_picture(str(image), width=1000000)
    doc.add_paragraph("[FIGURE CAPTION]", style="Caption")
    doc.save(no_sample)
    fallback = tmp_path / "fallback.docx"
    assemble_markdown_template(
        [source], template_path=no_sample, output=fallback, title="Title",
        preserve_caption_prototypes=True,
    )
    assert next(p for p in Document(fallback).paragraphs if p.text.startswith("Figure 1.")).style.name == "Caption"


def test_template_typography_size_overrides(tmp_path: Path) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, source_image)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    abstract = tmp_path / "abstract.md"
    abstract.write_text("# Abstract\n\nAbstract text.\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "# Introduction\n\nBody text cites \\citep{ref}.\n\n"
        "![Figure 1](source.png)\n\nFigure 1. Caption body.\n",
        encoding="utf-8",
    )
    bibliography = tmp_path / "refs.json"
    bibliography.write_text('{"ref": "Author. Journal. 2026."}', encoding="utf-8")
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [abstract, source], template_path=template, output=output,
        metadata_path=metadata, bibliography_path=bibliography,
        body_font_size=9.5, abstract_font_size=9.5,
        caption_font_size=9.5, reference_font_size=9.5,
    )
    document = Document(output)
    for prefix in ("ABSTRACT:", "Body text", "Figure 1.", "1.\tAuthor"):
        paragraph = next(p for p in document.paragraphs if p.text.startswith(prefix))
        assert all(
            run._r.rPr.sz.get(qn("w:val")) == "19"
            for run in paragraph.runs if run.text
        )
    assert result.body_font_size == 9.5
    assert result.abstract_font_size == 9.5
    assert result.caption_font_size == 9.5
    assert result.reference_font_size == 9.5


def test_caption_preserves_inline_math_italics_and_superscripts(tmp_path: Path) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, source_image)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "![Figure 1](source.png)\n\nFigure 1. The $f^{+}$ response.\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata
    )
    caption = next(p for p in Document(output).paragraphs if p.text.startswith("Figure 1."))
    f_run = next(run for run in caption.runs if run.text == "f")
    sign_run = next(run for run in caption.runs if run.text == "+")
    assert f_run.italic is True
    assert sign_run.font.superscript is True


def test_no_title_strips_level_one_and_generated_reference_heading(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "# Introduction\n\nBody \\citep{ref}.\n\n## Detail\n\nMore.\n",
        encoding="utf-8",
    )
    bibliography = tmp_path / "references.json"
    bibliography.write_text('{"ref": "Author. Journal. 2026."}', encoding="utf-8")
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source],
        template_path=template,
        output=output,
        metadata_path=metadata,
        bibliography_path=bibliography,
        strip_level_one_headings=True,
    )
    text = "\n".join(paragraph.text for paragraph in Document(output).paragraphs)
    assert result.strip_level_one_headings is True
    assert "A title" in text
    assert "Body [1]." in text
    assert "Detail" in text
    assert "Introduction" not in text
    assert "REFERENCES" in text
    assert "1.\tAuthor." in text


def test_si_only_reference_scope_omits_shared_entries_and_metadata_back_matter(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text(
        "# TITLE\n\nA title\n# ACKNOWLEDGMENTS\n\nThanks.\n# AUTHOR CONTRIBUTIONS\n\nContributed.\n",
        encoding="utf-8",
    )
    bibliography = tmp_path / "references.json"
    bibliography.write_text('{"shared": "Shared. Journal. 2020.", "si_only": "SI only. Journal. 2021."}', encoding="utf-8")
    main_source = tmp_path / "main.md"
    main_source.write_text("# Intro\n\nMain \\citep{shared}.\n", encoding="utf-8")
    main_output = tmp_path / "main.docx"
    main_result = assemble_markdown_template(
        [main_source], template_path=template, output=main_output,
        metadata_path=metadata, bibliography_path=bibliography,
    )
    main_manifest, _ = write_assembly_sidecars(
        main_result, inputs=[main_source], template_path=template,
        metadata_path=metadata, bibliography_path=bibliography,
        command=["docforge", "md2docx"],
    )
    si_source = tmp_path / "si.md"
    si_source.write_text("# SI\n\nSI \\mainref{shared}\\citep{si_only}.\n", encoding="utf-8")
    si_output = tmp_path / "si.docx"
    si_result = assemble_markdown_template(
        [si_source], template_path=template, output=si_output,
        metadata_path=metadata, bibliography_path=bibliography,
        citation_base_path=main_manifest, bibliography_scope="new-only",
        include_metadata_back_matter=False,
    )
    text = "\n".join(p.text for p in Document(si_output).paragraphs)
    assert si_result.reference_keys == ("si_only",)
    assert "[1,S1]" in text
    assert "S1.\tSI only." in text
    assert "Shared. Journal" not in text
    assert "ACKNOWLEDGMENTS" not in text
    assert "AUTHOR CONTRIBUTIONS" not in text
    assert "REFERENCES" in text


def test_unfilled_optional_metadata_is_omitted(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n\n# Acknowledgement\n\nTODO\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Introduction\n\nBody.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source], template_path=template, output=output, metadata_path=metadata
    )
    text = "\n".join(paragraph.text for paragraph in Document(output).paragraphs)
    assert "TODO" not in text
    assert "ACKNOWLEDGMENT" not in text

def test_template_rendering_args_override_font_style_and_line_numbers(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _template(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    style = tmp_path / "styles.json"
    style.write_text('{"body": "TA_Main_Text"}', encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("# Introduction\n\nBody.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    result = assemble_markdown_template(
        [source],
        template_path=template,
        output=output,
        metadata_path=metadata,
        font_family="Arial",
        east_asia_font="SimSun",
        style_profile=str(style),
        line_numbers="on",
        strip_level_one_headings=True,
        heading_before=6,
    )
    document = Document(output)
    assert result.style_profile == str(style)
    assert result.font_family == "Arial"
    assert result.east_asia_font == "SimSun"
    assert result.line_numbers == "on"
    assert result.include_title is True
    assert result.strip_level_one_headings is True
    assert result.heading_before == 6
    assert all(section._sectPr.find(qn("w:lnNumType")) is not None for section in document.sections)
    text = "\n".join(p.text for p in document.paragraphs)
    assert "A title" in text
    assert "Introduction" not in text
    text_runs = [run for paragraph in document.paragraphs for run in paragraph.runs if run.text]
    assert text_runs
    for run in text_runs:
        fonts = run._r.rPr.rFonts
        assert fonts.get(qn("w:ascii")) == "Arial"
        assert fonts.get(qn("w:hAnsi")) == "Arial"
        assert fonts.get(qn("w:eastAsia")) == "SimSun"


def test_si_numbering_prefixes_figures_tables_and_equations(tmp_path: Path) -> None:
    source_image = tmp_path / "source.png"
    Image.new("RGB", (80, 40), "white").save(source_image)
    template = tmp_path / "template.docx"
    _figure_template(template, source_image)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "si.md"
    source.write_text(
        "# Supporting Information\n\n"
        "![Figure 9](source.png)\n\n"
        "Figure 9. Example figure.\n\n"
        "Table: Example values.\n\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n\n"
        "$$\nE = mc^2\n$$\n",
        encoding="utf-8",
    )
    output = tmp_path / "si.docx"
    result = assemble_markdown_template(
        [source],
        template_path=template,
        output=output,
        metadata_path=metadata,
        numbering_prefix="S",
    )
    document = Document(output)
    text = "\n".join(paragraph.text for paragraph in document.paragraphs)
    assert "Figure S1." in text
    assert "Table S1." in text
    assert any(table.cell(0, 2).text == "(S1)" for table in document.tables if len(table.columns) == 3)
    assert result.figures[0]["label"] == "Figure S1"
    assert result.tables[0]["label"] == "Table S1"
    assert result.numbering_prefix == "S"


def test_main_numbering_prefix_remains_numeric_by_default(tmp_path: Path) -> None:
    source = tmp_path / "source.md"
    source.write_text("$$\na = b\n$$\n", encoding="utf-8")
    from docforge.markdown import parse_markdown, render_blocks_to_doc
    document = render_blocks_to_doc(parse_markdown(source))
    assert document.tables[0].cell(0, 2).text == "(1)"
    assert "(S1)" not in document._element.xml


def test_custom_body_alignment_controls_generated_blocks(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    document = Document()
    for name in (
        "BBAuthorName",
        "FA_Corresponding_Author_Footnote",
        "TA_Main_Text",
        "EndNote Bibliography",
    ):
        document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.styles["TA_Main_Text"].paragraph_format.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    document.add_paragraph("Template title", style="BBAuthorName")
    body_prototype = document.add_paragraph("Body prototype", style="TA_Main_Text")
    body_prototype.alignment = WD_ALIGN_PARAGRAPH.LEFT
    document.add_paragraph("Heading prototype", style="Heading 1")
    document.save(template)

    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text(
        "Body text.\n\n> Quoted text.\n\n- Bullet text\n\n1. Ordered text\n\n"
        "| A | B |\n|---|---|\n| 1 | 2 |\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)

    rendered = Document(output)
    paragraphs = [
        paragraph
        for paragraph in rendered.paragraphs
        if paragraph.text in {"Body text.", "Quoted text.", "• Bullet text", "1. Ordered text"}
    ]
    assert len(paragraphs) == 4
    for paragraph in paragraphs:
        assert paragraph._p.find(".//" + qn("w:jc")) is None
        assert paragraph.style.style_id == "TA_Main_Text"
        assert paragraph.style.paragraph_format.alignment == WD_ALIGN_PARAGRAPH.JUSTIFY
    table_paragraph = rendered.tables[0].cell(1, 0).paragraphs[0]
    assert table_paragraph._p.find(".//" + qn("w:jc")) is None
    assert table_paragraph.style.style_id == "TA_Main_Text"
    assert table_paragraph.style.paragraph_format.alignment == WD_ALIGN_PARAGRAPH.JUSTIFY


def test_assembly_rejects_missing_used_semantic_role(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    document = Document()
    for name in (
        "BBAuthorName",
        "FA_Corresponding_Author_Footnote",
        "EndNote Bibliography",
    ):
        document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("Template title", style="BBAuthorName")
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Body text.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="body"):
        assemble_markdown_template(
            [source], template_path=template, output=tmp_path / "output.docx", metadata_path=metadata
        )


def test_excluding_title_does_not_require_a_title_style(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    document = Document()
    for name in ("FA_Corresponding_Author_Footnote", "TA_Main_Text", "EndNote Bibliography"):
        document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("Body prototype", style="TA_Main_Text")
    document.add_paragraph("Heading prototype", style="Heading 1")
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nSource title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Body text.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template(
        [source],
        template_path=template,
        output=output,
        metadata_path=metadata,
        include_title=False,
    )
    assert "Source title" not in "\n".join(paragraph.text for paragraph in Document(output).paragraphs)


def test_literal_reference_uses_reference_semantic_style(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    document = Document()
    for name in (
        "BBAuthorName",
        "FA_Corresponding_Author_Footnote",
        "TA_Main_Text",
        "References",
    ):
        document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("Template title", style="BBAuthorName")
    document.add_paragraph("Body prototype", style="TA_Main_Text")
    document.add_paragraph("Reference prototype", style="References")
    document.add_paragraph("Heading prototype", style="Heading 1")
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\n\nA title\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("[1] Citation text.\n", encoding="utf-8")
    output = tmp_path / "output.docx"
    assemble_markdown_template([source], template_path=template, output=output, metadata_path=metadata)
    reference = next(paragraph for paragraph in Document(output).paragraphs if paragraph.text == "[1] Citation text.")
    assert reference.style.style_id == "References"


def test_excluding_title_still_requires_source_title_metadata(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    document = Document()
    for name in ("TA_Main_Text",):
        document.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
    document.add_paragraph("Body prototype", style="TA_Main_Text")
    document.save(template)
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# AUTHOR\n\nAn Author\n", encoding="utf-8")
    source = tmp_path / "source.md"
    source.write_text("Body text.\n", encoding="utf-8")
    with pytest.raises(ValueError, match="requires --title or a TITLE"):
        assemble_markdown_template(
            [source],
            template_path=template,
            output=tmp_path / "output.docx",
            metadata_path=metadata,
            include_title=False,
        )


def test_h2_suppresses_inherited_list_without_editing_template():
    from docx import Document
    from docforge.markdown.template import _suppress_heading_list, _number_heading

    doc = Document()
    base = doc.styles["Heading 1"]
    base.element.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 7
    style = doc.styles["Heading 2"]
    style.base_style = base
    para = doc.add_paragraph("Methods", style)
    _suppress_heading_list(para._p, style)
    assert para._p.pPr.numPr.numId.val == 0
    assert base.element.pPr.numPr.numId.val == 7
    assert para.text == "Methods"
    _number_heading(para._p, 2)
    assert para.text == "2. Methods"

@pytest.mark.parametrize(("fields", "missing"), [
    ("", "authors, affiliations, contacts"),
    ("# AUTHOR\nTBD\n# AFFILIATION\nInstitute\n# EMAILS\na@example.org", "authors"),
    ("# AUTHOR\nA. Example\n# EMAILS\na@example.org", "affiliations"),
    ("# AUTHOR\nA. Example\n# AFFILIATION\nInstitute\n# EMAILS\nTODO", "contacts"),
])
def test_required_author_info_preserves_previous_output(tmp_path: Path, fields: str, missing: str) -> None:
    template = tmp_path / "template.docx"
    _style_complete_template(template)
    source = tmp_path / "body.md"
    source.write_text("Study body.", encoding="utf-8")
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\nA study\n" + fields, encoding="utf-8")
    output = tmp_path / "out.docx"
    output.write_bytes(b"previous")
    with pytest.raises(ValueError, match=f"Missing required author information: {missing}$"):
        assemble_markdown_template([source], template_path=template, output=output,
                                   metadata_path=metadata, require_author_info=True, force=True)
    assert output.read_bytes() == b"previous"


def test_cli_required_author_info(tmp_path: Path) -> None:
    template = tmp_path / "template.docx"
    _style_complete_template(template)
    source = tmp_path / "body.md"
    source.write_text("Study body.", encoding="utf-8")
    metadata = tmp_path / "metadata.md"
    metadata.write_text("# TITLE\nA study\n# AUTHOR\nA. Example\n# AFFILIATION\nInstitute\n"
                        "# EMAILS\na@example.org", encoding="utf-8")
    output = tmp_path / "signed.docx"
    assert main(["md2docx", str(source), "-o", str(output), "--template", str(template),
                 "--metadata", str(metadata), "--require-author-info"]) == 0
    assert [p.text for p in Document(output).paragraphs[:4]] == [
        "A study", "A. Example", "Institute", "a@example.org",
    ]
    manifest = tmp_path / "_manifests/signed.manifest.json"
    assert json.loads(manifest.read_text(encoding="utf-8"))["metadata_fields"]["require_author_info"]
