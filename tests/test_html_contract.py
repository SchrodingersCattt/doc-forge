"""The docforge.html.v1 contract check and the staged, verified write."""

from __future__ import annotations

import dataclasses
import hashlib

import pytest
from lxml import html as lxml_html

from docforge.contracts import digest_bytes
from docforge.html import check_html_contract, checksum_path, render_document, write_html
from docforge.publish import VerificationError
from docforge.semantic import BlockNode, InlineNode, SemanticDocument, text_node

PINNED = f"data:result.metric@{digest_bytes(b'synthetic')}#/value"
OCCURRENCE = "occurrence:main/p1/d1"


def page(*, image: bool = False):
    document = SemanticDocument(blocks=(
        BlockNode("p1", "paragraph", inlines=(
            text_node("Value "),
            InlineNode("span", text="12.6", attrs=(("df-ref", PINNED), ("df-occurrence", OCCURRENCE))),
            text_node(" and "),
            InlineNode("span", text="7", attrs=(("df-ref", "data:other"),)),
        )),
        BlockNode("f1", "figure", attrs=(("path", "fig/plot.png"),) if image else ()),
    ))
    result = render_document(document, document_id="main", inspection={"resources": {PINNED: {"state": "current"}}})
    assert result.ok
    return result


def report_codes(text: str) -> list[str]:
    report = check_html_contract(text)
    assert report.status == "fail" and not report.ok
    return [item.code for item in report.diagnostics if item.severity == "error"]


def test_rendered_page_passes_and_reports_metrics() -> None:
    report = check_html_contract(page().html)
    assert report.status == "pass", [item.message for item in report.diagnostics]
    assert report.metrics["handles"] == 2
    assert report.metrics["states"] == {"current": 1, "stale": 0, "unknown": 1, "unavailable": 0}


@pytest.mark.parametrize(("old", "new", "code"), [
    ('<script type="application/json" id="df-metadata">', '<script type="application/json" id="df-metadata-x">', "html.contract.metadata"),
    ('<script type="application/json" id="df-metadata">', '<script type="text/plain" id="df-metadata">', "html.contract.metadata"),
    ('<script type="application/json" id="df-metadata">{', '<script type="application/json" id="df-metadata">{{', "html.contract.metadata"),
    ('"schema":"docforge.html.v1"', '"schema":"docforge.html.v0"', "html.contract.metadata"),
    ("<main>", '<main><p id="df-metadata">x</p>', "html.contract.metadata"),
    ('"resources":{', '"note":"C:\\\\Users\\\\someone\\\\x.csv","resources":{', "html.contract.absolute_path"),
    (f'data-df-ref="{PINNED}"', 'data-df-ref="table:nope"', "html.contract.handle"),
    ('class="df-data" data-df-ref="data:other"', 'class="df-figure" data-df-ref="data:other"', "html.contract.handle"),
    ('class="df-data" data-df-ref="data:other"', 'class="df-data df-mark" data-df-ref="data:other"', "html.contract.handle"),
    (f'data-df-occurrence="{OCCURRENCE}"', 'data-df-occurrence="occurrence:other/p1"', "html.contract.handle"),
    ('data-df-ref="data:other"', 'data-df-ref="data:other" data-df-occurrence="occurrence:main/p1/d1"', "html.contract.handle"),
    ('data-df-ref="data:other" data-df-state="unknown"', 'data-df-ref="data:other" data-df-state="verified"', "html.contract.handle"),
    ('data-df-ref="data:other" data-df-state="unknown"', 'data-df-ref="data:other"', "html.contract.handle"),
    ("<main>", '<main><span class="df-claim" data-df-state="current">x</span>', "html.contract.handle"),
    ('data-df-ref="data:other" data-df-state="unknown"', 'data-df-ref="data:other" data-df-state="current"', "html.contract.unverified_state"),
    ('id="df-b-f1"', 'id="df-b-p1"', "html.contract.duplicate_id"),
    ('<article id="df-document" data-df-document="main"', '<article id="df-document" data-df-document="other"', "html.contract.root"),
    ('<article id="df-document"', '<article id="df-article"', "html.contract.root"),
    ("<main>", '<main><script src="x.js"></script>', "html.contract.active_content"),
    ("<main>", '<main><script type="module"></script>', "html.contract.active_content"),
    ("<main>", '<main><p onclick="alert(1)">x</p>', "html.contract.active_content"),
    ("<main>", '<main><p style="color:red">x</p>', "html.contract.active_content"),
    ("<main>", '<main><iframe></iframe>', "html.contract.active_content"),
    ("<main>", '<main><svg><foreignObject></foreignObject></svg>', "html.contract.active_content"),
    ("<head>", '<head><meta http-equiv="refresh" content="0;url=https://example.org">', "html.contract.active_content"),
    ("<main>", '<main><a href="javascript:alert(1)">x</a>', "html.contract.url"),
    ('src="fig/plot.png"', 'src="https://example.org/plot.png"', "html.contract.url"),
    ('src="fig/plot.png"', 'src="//example.org/plot.png"', "html.contract.url"),
    ('src="fig/plot.png"', 'src="../plot.png"', "html.contract.url"),
    ('src="fig/plot.png"', 'src="data:image/svg+xml;base64,PHN2Zz4="', "html.contract.url"),
    ('src="fig/plot.png"', 'src="C:/Users/someone/plot.png"', "html.contract.absolute_path"),
    ('src="fig/plot.png"', 'src="file:///home/someone/plot.png"', "html.contract.absolute_path"),
    ('id="df-b-f1"', 'id="df-b-f1" data-df-source="/home/someone/main.md"', "html.contract.absolute_path"),
    ("default-src 'none'", "default-src 'self'", "html.contract.csp"),
    ("script-src 'sha256-", "script-src 'unsafe-inline' 'sha256-", "html.contract.csp"),
    ("img-src 'self' data:", "img-src https://example.org", "html.contract.csp"),
    ('(function () {', '(function () { alert(1);', "html.contract.csp"),
    (".df-sr-only{", "body{background:red}.df-sr-only{", "html.contract.csp"),
    (".df-sr-only{", "@import url(https://example.org/x.css);.df-sr-only{", "html.contract.url"),
    ("<main>", "<main><script>alert(1)</script>", "html.contract.csp"),
    ("<!DOCTYPE html>", "", "html.contract.doctype"),
])
def test_each_violated_invariant_is_rejected(old: str, new: str, code: str) -> None:
    text = page(image=True).html
    assert text.count(old) >= 1, old
    tampered = text.replace(old, new, 1)
    assert code in report_codes(tampered)


def test_missing_csp_and_bad_encoding() -> None:
    text = page().html
    start = text.index('<meta http-equiv="Content-Security-Policy"')
    end = text.index(">", start) + 1
    assert "html.contract.csp" in report_codes(text[:start] + text[end:])
    report = check_html_contract(b"<!DOCTYPE html>\n<html>\xff</html>")
    assert [item.code for item in report.diagnostics] == ["html.contract.encoding"]


def test_check_reads_paths_and_text(tmp_path) -> None:
    path = tmp_path / "page.html"
    path.write_bytes(page().html.encode("utf-8"))
    assert check_html_contract(path).ok and check_html_contract(str(path)).ok
    assert check_html_contract(path.read_bytes()).ok
    with pytest.raises(FileNotFoundError):
        check_html_contract(tmp_path / "missing.html")


# --- write ----------------------------------------------------------------------

def test_write_publishes_page_and_checksum(tmp_path) -> None:
    result = page()
    output = tmp_path / "out" / "page.html"
    written = write_html(result, output)
    payload = output.read_bytes()
    assert payload == result.html.encode("utf-8") and written.digest == result.digest
    checksum = checksum_path(output)
    assert checksum == tmp_path / "out" / "page.sha256"
    assert checksum.read_text(encoding="utf-8") == f"{hashlib.sha256(payload).hexdigest()}  page.html\n"
    assert written.report.ok and written.to_dict()["output"] == "page.html"
    assert sorted(item.name for item in output.parent.iterdir()) == ["page.html", "page.sha256"]
    with pytest.raises(FileExistsError):
        write_html(result, output)
    write_html(result, output, force=True)
    with pytest.raises(ValueError, match=r"\.html"):
        write_html(result, tmp_path / "page.txt")


def test_failed_verification_leaves_existing_output_untouched(tmp_path) -> None:
    good = page()
    output = tmp_path / "page.html"
    write_html(good, output)
    before = {item.name: item.read_bytes() for item in tmp_path.iterdir()}
    tampered = dataclasses.replace(good, html=good.html.replace("<main>", '<main><script src="x.js"></script>', 1))
    with pytest.raises(VerificationError) as caught:
        write_html(tampered, output, force=True)
    assert "html.contract.active_content" in [item.code for item in caught.value.diagnostics]
    assert {item.name: item.read_bytes() for item in tmp_path.iterdir()} == before  # no partial or staged files either


def test_render_errors_refuse_the_write(tmp_path) -> None:
    document = SemanticDocument(blocks=(BlockNode("p1", "paragraph", inlines=(InlineNode("span", text="x", attrs=(("df-ref", "table:nope"),)),)),))
    result = render_document(document, document_id="main")
    assert not result.ok
    with pytest.raises(VerificationError) as caught:
        write_html(result, tmp_path / "page.html")
    assert [item.code for item in caught.value.diagnostics] == ["html.invalid_handle"]
    assert list(tmp_path.iterdir()) == []


def test_parsed_written_page_is_the_rendered_page(tmp_path) -> None:
    output = tmp_path / "page.html"
    write_html(page(), output)
    root = lxml_html.parse(str(output)).getroot()
    assert root.get_element_by_id("df-document").get("data-df-document") == "main"
