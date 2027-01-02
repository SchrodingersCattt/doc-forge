"""A reviewed DOCX becomes a proposal only against its exact recorded baseline."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from docx import Document
from docx.oxml import OxmlElement
from docx.oxml.ns import qn

from docforge.changes import ChangeError, ChangeStore, ReviewImportError, import_word_review, record_baseline
from docforge.cli import main
from docforge.contracts import digest_file

TEXTS = ("The sample was cold today.", "A second plain sentence.", "The mean is 4.2 units.")
TEX = "\\begin{document}\nThe sample was cold today.\n\nA second plain sentence.\n\nThe mean is \\docforgevalue{data:mean} units.\n\\end{document}\n"
MD = "---\ntitle: T\n---\n\nThe sample was cold today.\n\nA second plain sentence.\n\nThe mean is {{df mean-text data:mean#/value decimals=1}} units.\n"


@pytest.fixture(params=["paper.tex", "paper.md"])
def case(request, tmp_path: Path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / request.param).write_bytes((TEX if request.param.endswith("tex") else MD).encode())
    sent = tmp_path / "sent.docx"
    doc = Document()
    for text in TEXTS:
        doc.add_paragraph(text)
    doc.save(sent)
    record_baseline(ws, sent, request.param, actor="lead")
    return ws, request.param, sent


def _review(sent: Path, change) -> Path:
    doc = Document(sent)
    change(doc)
    path = sent.with_name("reviewed.docx")
    doc.save(path)
    return path


def _tracked(doc) -> None:
    """Replace 'cold' by 'warm' with real w:del / w:ins revisions."""

    paragraph = doc.paragraphs[0]
    paragraph.runs[0].text = "The sample was "
    for tag, leaf, text in (("w:del", "w:delText", "cold"), ("w:ins", "w:t", "warm")):
        revision, run, node = OxmlElement(tag), OxmlElement("w:r"), OxmlElement(leaf)
        revision.set(qn("w:id"), "9" if tag == "w:del" else "10")
        revision.set(qn("w:author"), "Reviewer")
        node.text = text
        run.append(node)
        revision.append(run)
        paragraph._p.append(revision)
    paragraph.add_run(" today.")


@pytest.mark.parametrize("tracked", [True, False])
def test_exact_baseline_review_becomes_a_proposal(case, tracked):
    ws, name, sent = case

    def plain(doc):
        doc.paragraphs[0].runs[0].text = "The sample was warm today."

    before = (ws / name).read_bytes()
    change = import_word_review(ws, _review(sent, _tracked if tracked else plain), baseline=digest_file(sent), author="Reviewer")
    assert (ws / name).read_bytes() == before and change.status == "proposed"
    assert change.origin["baseline_digest"] == digest_file(sent) and change.origin["changed_paragraphs"] == 1
    ChangeStore(ws).accept(change.id, actor="lead")
    assert (ws / name).read_bytes() == before.replace(b"cold", b"warm")


def _code(ws, reviewed, baseline) -> str:
    with pytest.raises(ChangeError) as caught:
        import_word_review(ws, reviewed, baseline=baseline, author="r")
    assert ChangeStore(ws).list() == ()
    return caught.value.code


def _warm(doc) -> None:
    doc.paragraphs[0].runs[0].text = "The sample was warm today."


def test_other_baseline_is_refused(case, tmp_path):
    ws, _name, sent = case
    reviewed = _review(sent, _warm)
    assert _code(ws, reviewed, "sha256:" + "0" * 64) == "review.baseline_unknown"
    assert _code(ws, reviewed, digest_file(reviewed)) == "review.baseline_unknown"
    assert _code(ws, reviewed, "latest") == "review.baseline_unknown"


def test_review_of_another_document_is_refused(case, tmp_path):
    ws, _name, sent = case
    other = tmp_path / "other.docx"
    doc = Document()
    doc.add_paragraph("Entirely different.")
    doc.save(other)
    assert _code(ws, other, digest_file(sent)) == "review.unsupported"


def test_source_changed_since_baseline_is_detached(case):
    ws, name, sent = case
    reviewed = _review(sent, _warm)
    (ws / name).write_bytes((ws / name).read_bytes() + b"\n")
    assert _code(ws, reviewed, digest_file(sent)) == "review.detached"
    (ws / name).unlink()
    assert _code(ws, reviewed, digest_file(sent)) == "review.detached"


def test_edit_to_a_bound_value_is_refused(case):
    ws, _name, sent = case

    def change(doc):
        doc.paragraphs[2].runs[0].text = "The mean is 9.9 units."

    assert _code(ws, _review(sent, change), digest_file(sent)) == "review.unsupported"


@pytest.mark.parametrize("change", [
    lambda doc: doc.add_paragraph("Inserted."),
    lambda doc: doc.paragraphs[1]._p.getparent().remove(doc.paragraphs[1]._p),
    lambda doc: setattr(doc.paragraphs[0].runs[0], "bold", True),
    lambda doc: setattr(doc.paragraphs[0].runs[0], "text", "The sample was 5% cold today."),
])
def test_unsupported_revisions_are_refused(case, change):
    ws, _name, sent = case
    assert _code(ws, _review(sent, change), digest_file(sent)) == "review.unsupported"


def test_no_text_change_and_comment_only_reviews_are_refused(case):
    ws, _name, sent = case
    assert _code(ws, sent, digest_file(sent)) == "review.no_changes"
    reviewed = _review(sent, lambda doc: doc.add_comment(doc.paragraphs[0].runs, "Check", author="R"))
    assert _code(ws, reviewed, digest_file(sent)) == "review.no_changes"


def test_review_of_a_docforge_built_docx_reports_comments_it_does_not_import(tmp_path):
    import docforge

    (tmp_path / "p.md").write_bytes(b"# Title\n\nThe sample was cold today.\n\nAnother *nice* sentence.\n")
    sent = tmp_path / "sent.docx"
    docforge.convert(tmp_path / "p.md", sent)
    record_baseline(tmp_path, sent, "p.md", actor="lead")

    def change(doc):
        paragraph = next(item for item in doc.paragraphs if "cold" in item.text)
        paragraph.runs[0].text = "The sample was warm today."
        doc.add_comment(paragraph.runs, "Check", author="R")

    imported = import_word_review(tmp_path, _review(sent, change), baseline=digest_file(sent), author="R")
    assert imported.edits[0].text == "# Title\n\nThe sample was warm today.\n\nAnother *nice* sentence.\n"
    assert imported.origin["comments_not_imported"] == 1


def test_altered_stored_baseline_and_unreadable_review_are_refused(case, tmp_path):
    ws, _name, sent = case
    reviewed = _review(sent, _warm)
    junk = tmp_path / "junk.docx"
    junk.write_bytes(b"not a zip")
    assert _code(ws, junk, digest_file(sent)) == "review.invalid"
    (stored,) = (ws / ".docforge/changes/baselines").glob("*.docx")
    stored.write_bytes(reviewed.read_bytes())
    assert _code(ws, reviewed, digest_file(sent)) == "review.baseline_altered"


def test_baseline_cannot_be_rebound_to_another_version(case):
    ws, name, sent = case
    (ws / name).write_bytes((ws / name).read_bytes() + b"\n")
    with pytest.raises(ReviewImportError) as caught:
        record_baseline(ws, sent, name, actor="lead")
    assert caught.value.code == "review.baseline_conflict"


@pytest.mark.parametrize("source, replacement", [
    ("```\nThe sample was cold today.\n```\n", "The sample was warm today."),
    ("~~~\n\nThe sample was cold today.\n\n~~~\n", "The sample was warm today."),
    ("<!--\n\nThe sample was cold today.\n\n-->\n", "The sample was warm today."),
    ("First line.\nThe sample was cold today.\n", "The sample was warm today."),
    ("The sample was cold today.\n", "The sample was *warm* today."),
    ("The sample was cold today.\n", "1. The sample was warm today."),
])
def test_markdown_lines_that_are_not_plain_paragraphs_are_refused(tmp_path, source, replacement):
    (tmp_path / "p.md").write_text(source, encoding="utf-8")
    sent = tmp_path / "sent.docx"
    doc = Document()
    doc.add_paragraph(TEXTS[0])
    doc.save(sent)
    record_baseline(tmp_path, sent, "p.md", actor="lead")
    reviewed = _review(sent, lambda item: setattr(item.paragraphs[0].runs[0], "text", replacement))
    assert _code(tmp_path, reviewed, digest_file(sent)) == "review.unsupported"


def test_cli_baseline_and_import(case, capsys):
    ws, name, sent = case
    reviewed = _review(sent, _warm)
    base = ["changes", "--workspace", str(ws)]
    assert main([*base, "baseline", str(sent), name, "--actor", "lead"]) == 0
    capsys.readouterr()
    assert main([*base, "import-docx", str(reviewed), "--baseline", str(sent), "--author", "r"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "proposed"
    assert main([*base, "import-docx", str(reviewed), "--baseline", str(reviewed), "--author", "r"]) == 1
    assert "review.baseline_unknown" in capsys.readouterr().err


def test_documented_example_runs(tmp_path, monkeypatch):
    text = (Path(__file__).parents[1] / "docs/changes.md").read_text(encoding="utf-8")
    code = text.split("```python\n", 1)[1].split("```", 1)[0]
    monkeypatch.chdir(tmp_path)
    exec(compile(code, "docs/changes.md", "exec"), {"__name__": "example"})
    assert (tmp_path / "paper.md").read_text(encoding="utf-8") == "The sample was warm.\n"
