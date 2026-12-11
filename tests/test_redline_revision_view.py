"""Tracked packages must open with the markup area and comments displayed.

Word paints review comments in the right margin only while the markup area is
shown. The redline writer must set that view explicitly instead of deferring to
the reader's last view state or to a baseline saved with the inline view.
"""

from __future__ import annotations

import zipfile
from pathlib import Path

from docx import Document
from lxml import etree

from docforge.docxdiff import create_tracked_docx
from docforge.docxdiff.redline import W
from docforge.markdown.launcher import accept_docx_revisions, verify_clean_review_state

NS = {"w": W}
SETTINGS = "word/settings.xml"


def _settings_element(path: Path, local_name: str):
    with zipfile.ZipFile(path) as archive:
        settings = etree.fromstring(archive.read(SETTINGS))
    return settings.find(f"./w:{local_name}", NS)


def _write_doc(path: Path, paragraphs: list[str], revision_view: str | None = None) -> None:
    doc = Document()
    for text in paragraphs:
        doc.add_paragraph(text)
    doc.save(path)
    if revision_view is None:
        return
    with zipfile.ZipFile(path) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    settings = etree.fromstring(files[SETTINGS])
    proof_state = settings.find("./w:proofState", NS)
    view = etree.fromstring(revision_view.encode())
    settings.insert(settings.index(proof_state) + 1, view)
    files[SETTINGS] = etree.tostring(
        settings, xml_declaration=True, encoding="UTF-8", standalone=True
    )
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)


def test_tracked_package_shows_the_markup_area(tmp_path: Path) -> None:
    base = tmp_path / "base.docx"
    current = tmp_path / "current.docx"
    tracked = tmp_path / "tracked.docx"
    _write_doc(base, ["Alpha beta gamma."])
    _write_doc(current, ["Alpha beta delta gamma."])

    create_tracked_docx(base, current, tracked, workers=1)

    view = _settings_element(tracked, "revisionView")
    assert view is not None, "tracked package must declare the review view"
    assert view.get(f"{{{W}}}markup") == "true"
    assert view.get(f"{{{W}}}comments") == "true"
    assert view.get(f"{{{W}}}insDel") == "true"
    assert view.get(f"{{{W}}}formatting") == "false"
    assert view.get(f"{{{W}}}inkAnnotations") == "false"

    with zipfile.ZipFile(tracked) as archive:
        settings = etree.fromstring(archive.read(SETTINGS))
    names = [etree.QName(child).localname for child in settings]
    assert names.index("revisionView") < names.index("trackRevisions")


def test_redline_overrides_an_inline_review_view(tmp_path: Path) -> None:
    base = tmp_path / "base.docx"
    current = tmp_path / "current.docx"
    tracked = tmp_path / "tracked.docx"
    inline = (
        f'<w:revisionView xmlns:w="{W}" w:markup="false" w:comments="false" '
        'w:insDel="false" w:formatting="false" w:inkAnnotations="false"/>'
    )
    _write_doc(base, ["Alpha beta gamma."])
    _write_doc(current, ["Alpha beta delta gamma."], revision_view=inline)

    create_tracked_docx(base, current, tracked, workers=1)

    view = _settings_element(tracked, "revisionView")
    assert view is not None
    assert view.get(f"{{{W}}}markup") == "true"
    assert view.get(f"{{{W}}}comments") == "true"


def test_clean_package_drops_the_review_view(tmp_path: Path) -> None:
    base = tmp_path / "base.docx"
    current = tmp_path / "current.docx"
    tracked = tmp_path / "tracked.docx"
    _write_doc(base, ["Alpha beta gamma."])
    _write_doc(current, ["Alpha beta delta gamma."])
    create_tracked_docx(base, current, tracked, workers=1)

    accept_docx_revisions(tracked)

    assert _settings_element(tracked, "revisionView") is None
    assert _settings_element(tracked, "trackRevisions") is None
    verify_clean_review_state(tracked)
