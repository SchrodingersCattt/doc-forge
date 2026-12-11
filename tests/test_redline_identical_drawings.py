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
