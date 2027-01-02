"""Unchanged figures must not be reported as replaced images."""

from __future__ import annotations

import zipfile
from io import BytesIO
from pathlib import Path

from docx import Document
from lxml import etree
from matplotlib.figure import Figure

from docforge.docxdiff import create_tracked_docx
from docforge.docxdiff.redline import W

A = "http://schemas.openxmlformats.org/drawingml/2006/main"
R = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
WP = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"


def _png(tmp: Path, name: str, second: bool = False) -> bytes:
    figure = Figure(figsize=(2 if second else 1, 1))
    if second:
        figure.add_subplot(111).plot([0, 1], [0, 1])
    path = tmp / name
    figure.savefig(path, format="png")
    return path.read_bytes()


def _write(path: Path, image: bytes, text: str) -> None:
    doc = Document()
    doc.add_paragraph(text)
    doc.add_paragraph().add_run().add_picture(BytesIO(image))
    doc.save(path)


def _drawing_marks(path: Path) -> list[str]:
    with zipfile.ZipFile(path) as archive:
        document = etree.fromstring(archive.read("word/document.xml"))
        rels = etree.fromstring(archive.read("word/_rels/document.xml.rels"))
        targets = {node.get("Id"): node.get("Target") for node in rels}
        marks = []
        for inline in document.iter(f"{{{WP}}}inline"):
            blip = inline.find(f".//{{{A}}}blip")
            assert blip.get(f"{{{R}}}embed") in targets
            seen = []
            node = inline
            while node is not None:
                local = etree.QName(node).localname
                if local in ("ins", "del"):
                    seen.append(local)
                node = node.getparent()
            marks.append("".join(seen))
        return marks


def test_identical_figure_is_carried_without_a_revision(tmp_path: Path) -> None:
    payload = _png(tmp_path, "one.png")
    base = tmp_path / "base.docx"
    current = tmp_path / "current.docx"
    tracked = tmp_path / "tracked.docx"
    _write(base, payload, "Alpha beta gamma.")
    _write(current, payload, "Alpha beta delta gamma.")

    create_tracked_docx(base, current, tracked, workers=1)

    assert _drawing_marks(tracked) == [""]


def test_changed_figure_is_still_marked(tmp_path: Path) -> None:
    old = _png(tmp_path, "old.png")
    new = _png(tmp_path, "new.png", second=True)
    base = tmp_path / "base.docx"
    current = tmp_path / "current.docx"
    tracked = tmp_path / "tracked.docx"
    _write(base, old, "Alpha beta gamma.")
    _write(current, new, "Alpha beta gamma.")

    create_tracked_docx(base, current, tracked, workers=1)

    marks = _drawing_marks(tracked)
    assert marks in (["ins"], ["del", "ins"], ["ins", "del"]), marks


def test_identical_figure_retains_comment_positions_and_styles(tmp_path: Path) -> None:
    from docx.enum.style import WD_STYLE_TYPE
    from docx.oxml.ns import qn

    base, current, tracked = (tmp_path / name for name in ("base.docx", "now.docx", "out.docx"))
    _write(current, _png(tmp_path, "image.png"), "See figure.")
    doc = Document(current)
    picture = doc.paragraphs[-1].runs[0]
    note = doc.add_comment(picture, "Check marker.", author="Reviewer")
    parent = doc.styles.add_style("Review parent", WD_STYLE_TYPE.PARAGRAPH)
    style = doc.styles.add_style("Review text", WD_STYLE_TYPE.PARAGRAPH)
    style.base_style = parent
    note.paragraphs[0].style = style
    ref = doc.styles.add_style("Review reference", WD_STYLE_TYPE.CHARACTER)
    doc.paragraphs[-1].runs[-1].style = ref
    point = doc.add_comment(picture, "Check caption.", author="Editor")
    # A comment on a removed paragraph can be parked just before the image.
    p = doc.paragraphs[-1]._p
    for child in list(p):
        if child.get(qn("w:id")) == str(point.comment_id) or any(
            n.get(qn("w:id")) == str(point.comment_id) for n in child.iter(qn("w:commentReference"))
        ):
            picture._r.addprevious(child)
    doc.save(base)
    create_tracked_docx(base, current, tracked, workers=1)
    assert _drawing_marks(tracked) == [""]
    result = Document(tracked)
    assert result.styles["Review text"].base_style.name == "Review parent"
    assert result.styles["Review reference"].type == WD_STYLE_TYPE.CHARACTER
    assert [(c.author, c.text) for c in result.comments] == [
        ("Reviewer", "Check marker."), ("Editor", "Check caption.")
    ]
    def positions(paragraph):
        return [(n.tag, n.get(qn("w:id"))) for n in paragraph.iter()
                if n.tag == qn("w:drawing") or "comment" in n.tag]
    assert positions(result.paragraphs[-1]._p) == positions(p)


def test_replaced_picture_keeps_comment_range_after_acceptance(tmp_path: Path) -> None:
    from docforge.docxdiff.redline import _accepted_revision_view, NS

    base, current, tracked = (tmp_path / name for name in ("base.docx", "now.docx", "out.docx"))
    _write(base, _png(tmp_path, "a.png"), "See figure.")
    _write(current, _png(tmp_path, "b.png", second=True), "See figure.")
    doc = Document(base)
    for label in ("Check marker.", "Check caption."):
        doc.add_comment(doc.paragraphs[-1].runs[0], label, author="Reviewer")
    doc.save(base)
    create_tracked_docx(base, current, tracked, workers=1)
    with zipfile.ZipFile(tracked) as archive:
        document = etree.fromstring(archive.read("word/document.xml"))
    for root in (document, _accepted_revision_view(document)):
        paragraph = root.find(".//w:drawing", NS).xpath("ancestor::w:p[1]", namespaces=NS)[0]
        assert len(root.findall(".//w:commentReference", NS)) == 2
        assert len(paragraph.findall("./w:r/w:commentReference", NS)) == 2
        sequence = [etree.QName(node).localname for node in paragraph.iter()
                    if node.tag.endswith(("}drawing", "}commentRangeStart", "}commentRangeEnd"))]
        assert sequence == ["commentRangeStart"] * 2 + ["drawing"] + ["commentRangeEnd"] * 2
