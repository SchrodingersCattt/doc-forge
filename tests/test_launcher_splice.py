from __future__ import annotations

import pytest
from docx import Document

from docforge.markdown import launcher
from docforge.markdown.launcher import replace_report_and_resume


def _texts(doc) -> list[str]:
    return [paragraph.text for paragraph in doc.paragraphs]


def _template():
    doc = Document()
    for text in ("Cover", "Body", "old body text", "Appendix", "kept"):
        doc.add_paragraph(text)
    return doc


def _generated():
    doc = Document()
    doc.add_paragraph("new body text")
    return doc


def test_splice_requires_caller_markers() -> None:
    with pytest.raises(TypeError):
        replace_report_and_resume(_template(), _generated())


@pytest.mark.parametrize(
    ("start", "ends", "error"),
    [
        ("", ("Appendix",), ValueError),
        ("Body", (), ValueError),
        ("Body", ("",), ValueError),
        ("Body", ("", "Appendix"), ValueError),
        ("Body", ("Appendix", "   "), ValueError),
        ("Body", "Appendix", TypeError),
    ],
)
def test_splice_rejects_empty_markers(start, ends, error) -> None:
    with pytest.raises(error):
        replace_report_and_resume(_template(), _generated(), start_marker=start, end_markers=ends)


def test_splice_replaces_between_caller_markers() -> None:
    template = _template()
    replace_report_and_resume(template, _generated(), start_marker="Body", end_markers=("Missing", "Appendix"))
    assert _texts(template) == ["Cover", "new body text", "Appendix", "kept"]


def test_splice_recreates_hyperlink_relationships_in_template() -> None:
    from docx.opc.constants import RELATIONSHIP_TYPE as RT
    from docx.oxml.ns import qn

    from docforge.markdown.launcher import add_body_paragraph, make_empty_doc

    generated = make_empty_doc()
    add_body_paragraph(generated, "See [the archive](https://example.org/data).")
    template = _template()
    replace_report_and_resume(template, generated, start_marker="Body", end_markers=("Appendix",))
    links = list(template._element.body.iter(qn("w:hyperlink")))
    assert len(links) == 1
    relationship = template.part.rels.get(links[0].get(qn("r:id")))
    assert relationship is not None and relationship.reltype == RT.HYPERLINK
    assert relationship.is_external and relationship.target_ref == "https://example.org/data"


def test_form_specific_verifiers_are_not_shipped() -> None:
    for name in ("verify_retained_metadata", "verify_english_abstract_font", "find_abstract_value_cell"):
        assert not hasattr(launcher, name)
