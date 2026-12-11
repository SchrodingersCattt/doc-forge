from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_COLOR_INDEX
from docx.shared import Pt, RGBColor
from lxml import etree

from docx.oxml.ns import qn
from docforge.docxdiff.redline import create_tracked_docx
from docforge.docxmd import ExportOptions, build_docx, compare_docx, export_docx, roundtrip
from docforge.docxmd.inline import display, is_caption, key, parse, write
from docforge.docxmd.ooxml import W, build, diff, flatten, merge, parse_tokens, format_tokens
from docforge.docxmd.reader import _sample_text
from docforge.docxmd.verify import _Model


INLINE_SAMPLES = [
    "plain text with spaces",
    "**bold** and *italic* and ***both***",
    "H<sub>2</sub>O and x<sup>2</sup> and <u>under</u> and ~~gone~~ and ==marked==",
    "[blue words]{color=1F4E79 sz=20} next",
    "{++inserted++}{author=\"A. B.\" date=2026-01-01T00:00:00Z} and {--deleted--}{author=gmy date=2026-01-01T00:00:00Z}",
    "tab<tab/>break<br/>end",
    "cite here.\\citep{smith2020,lee2021}",
    "escaped \\* star and \\{brace\\} and a \\| pipe",
    "[link text](https://example.org/a)",
]


@pytest.mark.parametrize("text", INLINE_SAMPLES)
def test_inline_round_trip(text):
    items = parse(text)
    assert parse(write(items)) == items


def test_inline_display_decodes_visible_runs_and_pandoc_escapes():
    runs = display(r"**Figure 1.** H<sub>2</sub>O and x<sup>2</sup> \*literal\*")
    assert [(run.text, run.bold, run.italic, run.subscript, run.superscript) for run in runs] == [
        ("Figure 1.", True, False, False, False),
        (" H", False, False, False, False),
        ("2", False, False, True, False),
        ("O and x", False, False, False, False),
        ("2", False, False, False, True),
        (" *literal*", False, False, False, False),
    ]


def test_inline_display_preserves_lossless_atom_boundaries():
    runs = display("a<tab/>b<br/>\\citep{smith2020}![figure](media/figure.png)")
    assert [run.text for run in runs] == ["a", "\t", "b", "\n", "\\citep{smith2020}", "figure"]
    assert [run.atom.kind for run in runs if run.atom is not None] == ["tab", "br", "cite", "image"]


def test_markdown_writer_uses_canonical_codec_for_inline_atoms():
    from docforge.markdown.launcher import add_body_paragraph, make_empty_doc

    document = make_empty_doc()
    paragraph = add_body_paragraph(
        document,
        'left<tab/>right<br/>next<nbhyphen/><sym font="Arial" char="F06E"/>',
    )
    xml = etree.tostring(paragraph._p, encoding="unicode")
    assert "<w:tab" in xml
    assert "<w:br" in xml
    assert "<w:noBreakHyphen" in xml
    assert "<w:sym" in xml and 'w:char="F06E"' in xml


def test_markdown_writer_emits_external_hyperlink_runs():
    from docforge.markdown.launcher import add_body_paragraph, make_empty_doc

    document = make_empty_doc()
    paragraph = add_body_paragraph(
        document,
        "See [the archive](https://example.org/data) and [https://example.org/raw](https://example.org/raw).",
    )
    links = paragraph._p.findall(qn("w:hyperlink"))
    assert [("".join(t.text or "" for t in link.iter(qn("w:t"))),) for link in links] == [
        ("the archive",),
        ("https://example.org/raw",),
    ]
    targets = []
    for link in links:
        relationship = document.part.rels.get(link.get(qn("r:id")))
        assert relationship is not None and relationship.is_external
        targets.append(relationship.target_ref)
    assert targets == ["https://example.org/data", "https://example.org/raw"]
    assert paragraph.text == "See the archive and https://example.org/raw."


def test_markdown_writer_keeps_one_hyperlink_for_adjacent_runs():
    from docforge.markdown.launcher import add_body_paragraph, make_empty_doc

    document = make_empty_doc()
    paragraph = add_body_paragraph(document, "[**Bold** and plain](https://example.org/merged)")
    links = paragraph._p.findall(qn("w:hyperlink"))
    assert len(links) == 1
    assert [run.text for run in links[0].findall(qn("w:r"))] == ["Bold", " and plain"]


def test_inline_key_and_caption_ignore_emphasis_and_formatting():
    assert key("1. **Figure 1.**  A\u00a0result – confirmed") == "Figure 1. A result - confirmed"
    assert is_caption("**Figure 1.** Caption")
    assert is_caption("*Supplementary Fig. S2:* Details")
    assert not is_caption("figure.png")


def test_style_sampling_keeps_non_ascii_whitespace_classes_distinct():
    assert _sample_text(" ") == " "
    assert _sample_text("\u00a0") == "\u00a0"
    # U+3000 must not be mistaken for the CJK glyph sample; it is represented
    # by the dedicated non-ASCII whitespace sample instead.
    assert _sample_text("\u3000") == "\u2003"


def test_semantic_projection_normalizes_property_and_field_transport_order():
    model = object.__new__(_Model)
    model.cache = {}
    model.comment_order = {}
    model.rels = {}
    model.styles = SimpleNamespace(visible=lambda *_args: ())

    left = etree.fromstring(
        f'<w:p xmlns:w="{W}" xmlns:xml="http://www.w3.org/XML/1998/namespace">'
        '<w:pPr><w:sectPr><w:footerReference w:type="default" w:id="r2"/>'
        '<w:headerReference w:type="default" w:id="r1"/></w:sectPr></w:pPr>'
        '<w:r><w:instrText xml:space="preserve"> PAGE  \\* MERGEFORMAT </w:instrText>'
        '<w:fldData>QUJD\nREVG</w:fldData></w:r></w:p>'
    )
    right = etree.fromstring(
        f'<w:p xmlns:w="{W}" xmlns:xml="http://www.w3.org/XML/1998/namespace">'
        '<w:pPr><w:sectPr><w:headerReference w:id="r1" w:type="default"/>'
        '<w:footerReference w:id="r2" w:type="default"/></w:sectPr></w:pPr>'
        '<w:r><w:instrText>PAGE \\* MERGEFORMAT</w:instrText>'
        '<w:fldData>QUJD REVG</w:fldData></w:r></w:p>'
    )
    assert model.paragraph(left) == model.paragraph(right)


def test_caption_and_filename_detection_accepts_letter_labels_and_paths():
    from docforge.docxmd.inline import is_filename_alt

    assert is_caption("Figure A. Overview")
    assert is_caption("Scheme I. Overview")
    assert is_filename_alt("figures/abc123.png")
    assert is_filename_alt("/tmp/image.png")


def test_tokens_round_trip_and_diff():
    xml = (
        f'<w:pPr xmlns:w="{W}"><w:pStyle w:val="Body"/><w:spacing w:after="240" w:line="360"/>'
        '<w:ind w:firstLine="480"/><w:jc w:val="both"/><w:rPr><w:b/><w:lang w:eastAsia="zh-CN"/></w:rPr></w:pPr>'
    )
    element = etree.fromstring(xml)
    tokens = flatten(element)
    assert flatten(build(element.tag, tokens)) == tokens
    assert parse_tokens(format_tokens(tokens)) == tokens
    target = [token for token in tokens if token[0] != "jc@val"] + [("keepNext", None)]
    assert dict(merge(tokens, diff(tokens, target))) == dict(target)


def _png() -> bytes:
    from PIL import Image

    buffer = io.BytesIO()
    Image.new("RGB", (40, 30), (200, 30, 30)).save(buffer, format="PNG")
    return buffer.getvalue()


def _sample_docx(path: Path) -> None:
    doc = Document()
    section = doc.sections[0]
    section.left_margin = Pt(60)
    title = doc.add_paragraph(style="Title")
    title.add_run("A Reversible Manuscript")
    doc.add_paragraph("Ada Lovelace, Alan Turing")
    heading = doc.add_heading("Introduction", level=1)
    for bookmark_id, name in ((1, "_RefIntro"), (2, "OLE_LINK1")):
        start = etree.SubElement(heading._p, f"{{{W}}}bookmarkStart")
        start.set(f"{{{W}}}id", str(bookmark_id))
        start.set(f"{{{W}}}name", name)
        heading._p.insert(1, start)
        end = etree.SubElement(heading._p, f"{{{W}}}bookmarkEnd")
        end.set(f"{{{W}}}id", str(bookmark_id))
    body = doc.add_paragraph()
    body.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    body.paragraph_format.first_line_indent = Pt(24)
    body.add_run("Water is H")
    body.add_run("2").font.subscript = True
    body.add_run("O, energy scales as x")
    body.add_run("2").font.superscript = True
    body.add_run(". Some ")
    body.add_run("bold").bold = True
    body.add_run(", ")
    body.add_run("italic").italic = True
    body.add_run(", ")
    body.add_run("underlined").underline = True
    body.add_run(", ")
    body.add_run("struck").font.strike = True
    body.add_run(", ")
    marked = body.add_run("highlighted")
    marked.font.highlight_color = WD_COLOR_INDEX.YELLOW
    body.add_run(" and ")
    red = body.add_run("red")
    red.font.color.rgb = RGBColor(0xC0, 0, 0)
    body.add_run(" text, as reported.")
    body.add_run("1,2").font.superscript = True
    center = doc.add_paragraph("A centered line in another font.")
    center.alignment = WD_ALIGN_PARAGRAPH.CENTER
    center.runs[0].font.name = "Arial"
    doc.add_heading("Results", level=2)
    doc.add_picture(io.BytesIO(_png()))
    doc.add_paragraph("Figure 1. A red square.")
    table = doc.add_table(rows=2, cols=2)
    table.style = "Table Grid"
    for row, values in enumerate((("Property", "Value"), ("Density", "1.9"))):
        for col, value in enumerate(values):
            table.cell(row, col).text = value
    doc.add_heading("References", level=1)
    doc.add_paragraph("[1]\tSmith, J. A study. J. Chem. 2020, 1, 1.")
    doc.add_paragraph("[2]\tLee, K. Another study. J. Chem. 2021, 2, 2.")
    doc.save(path)


def test_docx_round_trip_and_minimal_redline(tmp_path):
    source = tmp_path / "source.docx"
    _sample_docx(source)
    split = [{"file": "00.front.md", "start": None}, {"file": "01.body.md", "start": "^Introduction$"}]
    report = roundtrip(source, tmp_path / "md", "main", split=split, bibliography="refs.json")
    assert report["issues"] == []
    assert report["ok"], report

    bundle = tmp_path / "md"
    body = (bundle / "01.body.md").read_text(encoding="utf-8")
    assert "H<sub>2</sub>O" in body
    assert "**bold**" in body and "*italic*" in body and "<u>underlined</u>" in body
    assert "~~struck~~" in body and "==highlighted==" in body
    assert "\\citep{smith2020,lee2021}" in body
    assert "![](media/main/" in body
    assert "::: table" in body and "::: references" in body
    assert "<bookmark-start name=\"_RefIntro\"/>" in body and "OLE_LINK" not in body
    refs = json.loads((bundle / "refs.json").read_text(encoding="utf-8"))
    assert list(key for key in refs if not key.startswith("_")) == ["smith2020", "lee2021"]
    manifest = json.loads((bundle / "bundle.json").read_text(encoding="utf-8"))
    assert manifest["documents"][0]["metadata"]["title"] == "A Reversible Manuscript"

    (bundle / "01.body.md").write_text(body.replace("Some **bold**", "Some **strong**"), encoding="utf-8")
    edited = tmp_path / "edited.docx"
    build_docx(bundle, "main", edited)
    issues = compare_docx(source, edited)
    assert len(issues) == 1 and "bold" in issues[0]
    summary = create_tracked_docx(source, edited, tmp_path / "tracked.docx", author="tester", workers=1)
    assert summary["changed"] == 1 and summary["inserted"] == summary["deleted"] == 0
    with zipfile.ZipFile(tmp_path / "tracked.docx") as package:
        document = package.read("word/document.xml").decode("utf-8")
    assert document.count("<w:ins ") == 1 and document.count("<w:del ") == 1
    assert "strong" in document


def test_export_is_stable(tmp_path):
    source = tmp_path / "source.docx"
    _sample_docx(source)
    bundle = tmp_path / "md"
    export_docx(source, bundle, ExportOptions("main"))
    first = (bundle / "main.md").read_text(encoding="utf-8")
    rebuilt = tmp_path / "rebuilt.docx"
    build_docx(bundle, "main", rebuilt)
    again = tmp_path / "again"
    export_docx(rebuilt, again, ExportOptions("main"))
    assert (again / "main.md").read_text(encoding="utf-8") == first


def test_comment_ids_follow_markdown(tmp_path):
    source = tmp_path / "source.docx"
    _sample_docx(source)
    bundle = tmp_path / "md"
    export_docx(source, bundle, ExportOptions("main"))
    text = (bundle / "main.md").read_text(encoding="utf-8")
    text = text.replace("Some **bold**", 'Some <comment-start id="c7"/>**bold**<comment-end id="c7"/> '
                        '<comment-start id="note"/>text<comment-end id="note"/>', 1)
    text += ('\n::: comment {: id=c7 author=a date=2026-01-01T00:00:00Z}\nKept\n:::\n'
             '\n::: comment {: id=note author=b date=2026-01-01T00:00:00Z}\nNew\n:::\n')
    (bundle / "main.md").write_text(text, encoding="utf-8")
    built = tmp_path / "built.docx"
    build_docx(bundle, "main", built)
    with zipfile.ZipFile(built) as package:
        comments = etree.fromstring(package.read("word/comments.xml"))
        document = etree.fromstring(package.read("word/document.xml"))
    ids = [node.get(f"{{{W}}}id") for node in comments.iter(f"{{{W}}}comment")]
    assert ids == ["7", "8"]
    refs = {node.get(f"{{{W}}}id") for node in document.iter(f"{{{W}}}commentReference")}
    assert refs == {"7", "8"}


def test_non_numeric_comment_skips_numbers_already_used(tmp_path):
    source = tmp_path / "source.docx"
    _sample_docx(source)
    bundle = tmp_path / "md"
    export_docx(source, bundle, ExportOptions("main"))
    text = (bundle / "main.md").read_text(encoding="utf-8")
    text = text.replace(
        "Some **bold**",
        '<comment-start id="note"/>note<comment-end id="note"/> '
        '<comment-start id="c0"/>**bold**<comment-end id="c0"/>',
        1,
    )
    text += (
        '\n::: comment {: id=c0 author=a date=2026-01-01T00:00:00Z}\nZero\n:::\n'
        '\n::: comment {: id=note author=b date=2026-01-01T00:00:00Z}\nNote\n:::\n'
    )
    (bundle / "main.md").write_text(text, encoding="utf-8")
    built = tmp_path / "built.docx"
    build_docx(bundle, "main", built)
    with zipfile.ZipFile(built) as package:
        comments = etree.fromstring(package.read("word/comments.xml"))
    bodies = {
        node.get(f"{{{W}}}id"): "".join(node.itertext())
        for node in comments.findall(f"{{{W}}}comment")
    }
    assert set(bodies) == {"0", "1"}
    assert "Zero" in bodies["0"]
    assert "Note" in bodies["1"]


def test_redline_follows_moved_comment(tmp_path):
    source = tmp_path / "source.docx"
    _sample_docx(source)
    bundle = tmp_path / "md"
    export_docx(source, bundle, ExportOptions("main"))
    original = (bundle / "main.md").read_text(encoding="utf-8")
    note = '\n::: comment {: id=c3 author=a date=2026-01-01T00:00:00Z}\nCheck\n:::\n'
    anchored = '<comment-start id="c3"/>**bold**<comment-end id="c3"/>'
    (bundle / "main.md").write_text(original.replace("**bold**", anchored, 1) + note, encoding="utf-8")
    base = tmp_path / "base.docx"
    build_docx(bundle, "main", base)
    moved = original.replace("Some **bold**", "Some **strong**", 1)
    moved = moved.replace("in another font.", 'in <comment-start id="c3"/>a new font<comment-end id="c3"/>.', 1)
    (bundle / "main.md").write_text(moved + note, encoding="utf-8")
    current = tmp_path / "current.docx"
    build_docx(bundle, "main", current)
    create_tracked_docx(base, current, tmp_path / "tracked.docx", author="tester", workers=1)
    with zipfile.ZipFile(tmp_path / "tracked.docx") as package:
        document = etree.fromstring(package.read("word/document.xml"))
    for name in ("commentRangeStart", "commentRangeEnd", "commentReference"):
        (node,) = document.iter(f"{{{W}}}{name}")
        paragraph = next(node.iterancestors(f"{{{W}}}p"))
        assert "a new font" in "".join(paragraph.itertext())
