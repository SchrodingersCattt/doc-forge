"""Document projection: structure, ids, source map, losses and determinism, checked on the parsed page."""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

import pytest
from lxml import html as lxml_html

from docforge import api
from docforge.html import (
    block_dom_id,
    check_html_contract,
    label_dom_id,
    render_document,
    render_source,
)
from docforge.semantic import BlockNode, InlineNode, Provenance, SemanticDocument, text_node

FIXTURES = Path(__file__).parent / "fixtures" / "html"


def parse(text: str):
    return lxml_html.document_fromstring(text.encode("utf-8"), parser=lxml_html.HTMLParser(encoding="utf-8"))


def elements(root):
    return [node for node in root.iter() if isinstance(node.tag, str)]


def codes(result) -> list[str]:
    return [item.code for item in result.diagnostics]


@pytest.mark.parametrize("name", ["small.md", "small.tex"])
def test_source_projection_structure_and_ids(name: str) -> None:
    loaded = api.read(FIXTURES / name)
    result = render_document(loaded.document, document_id="main")
    assert result.ok, [item.message for item in result.errors]
    root = parse(result.html)

    article = root.get_element_by_id("df-document")
    assert article.tag == "article" and article.get("data-df-document") == "main"
    ids = Counter(node.get("id") for node in elements(root) if node.get("id"))
    assert all(count == 1 for count in ids.values())
    # Every block in the tree (items, rows, cells and captions included) has
    # exactly one element with its DOM id, carrying the source map.
    for block in loaded.document.walk():
        node = root.get_element_by_id(block_dom_id(block.id))
        assert node.get("data-df-source") == name, (block.id, node.get("data-df-source"))
    # A real outline: each heading opens a section labelled by it.
    for section in root.iter("section"):
        heading = root.get_element_by_id(section.get("aria-labelledby"))
        assert heading.tag in {"h1", "h2", "h3", "h4", "h5", "h6"} and heading.getparent() is section
    assert root.xpath("//ul/li") and root.xpath("//table//td")
    math = root.xpath("//*[contains(concat(' ', @class, ' '), ' df-math ')]")
    assert math and all(node.get("role") == "math" and node.get("aria-label") for node in math)
    # Nothing is loaded from anywhere: no external script, stylesheet, frame or image URL.
    assert not root.xpath("//script[@src] | //link | //iframe | //object | //embed | //base")
    assert all(not (node.get("src") or "").startswith(("http", "//", "/")) for node in elements(root))
    assert check_html_contract(result.html).status in {"pass", "warn"}


def test_markdown_specific_projection() -> None:
    result = render_source(FIXTURES / "small.md", document_id="main")
    root = parse(result.html)
    assert root.xpath("//ol/li") and root.xpath("//blockquote/p")
    assert root.xpath("//pre/code[@class='language-python']")[0].text == 'print("<b>not markup</b>")'
    assert root.xpath("//table/caption")[0].text_content() == "Measured values."
    assert root.xpath("//a[@href='https://example.org/a?b=1&c=2']/@rel") == ["noopener noreferrer"]
    # Raw HTML in the source is text, never markup.
    assert not root.xpath("//*[@onclick] | //*[@onerror] | //img")
    assert len(root.xpath("//script")) == 2  # the metadata element and the inspector only
    text = root.get_element_by_id("df-document").text_content()
    assert '<div onclick="alert(1)">raw html block</div>' in text
    assert "<script>alert(1)</script>" in text
    # The javascript: link keeps its text and loses its target.
    unsafe = root.xpath("//span[@class='df-unsafe-link']")
    assert [node.text_content() for node in unsafe] == ["bad link"]
    assert "html.unsafe_url" in codes(result)


def test_tex_specific_projection() -> None:
    result = render_source(FIXTURES / "small.tex")
    assert result.document_id == "small"
    root = parse(result.html)
    assert root.xpath("//header/h1")[0].text == "A synthetic study"
    # The label becomes an anchor and the reference links to it.
    anchor = label_dom_id("sec:method")
    assert root.get_element_by_id(anchor).get("class") == "df-label"
    assert root.xpath("//a[@class='df-crossref']/@href") == ["#" + anchor]
    # The theorem environment is not dropped: its text is in a marked container with a loss diagnostic.
    marked = root.xpath("//div[@class='df-unrepresented']")
    assert marked and "An environment without an HTML form." in marked[0].text_content()
    assert marked[0].get("data-df-kind") == "opaque"
    assert "html.unrepresented_block" in codes(result)
    assert "latex.unsupported_environment" in codes(result)  # reader diagnostics are kept


def test_capability_report_is_returned() -> None:
    result = render_source(FIXTURES / "small.tex")
    statuses = {item.name: item.status for item in result.capabilities.capabilities}
    assert statuses["pagination"] == "unsupported"
    assert statuses["math.typesetting"] == "degraded"
    assert statuses["crossref.numbering"] == "unsupported"
    assert "capability.degraded" in codes(result) and "capability.unsupported" in codes(result)
    assert json.dumps(result.to_dict())  # JSON-safe report


def test_same_input_gives_identical_bytes() -> None:
    first = render_source(FIXTURES / "small.md", document_id="main")
    second = render_source(FIXTURES / "small.md", document_id="main")
    assert first.html.encode("utf-8") == second.html.encode("utf-8")
    assert first.digest == second.digest


def test_block_id_encoding_is_one_to_one_and_safe() -> None:
    ids = ["a.b", "a.2e.b", "a:b", "a b", "a/b", "A_b-1", "é"]
    encoded = [block_dom_id(value) for value in ids]
    assert len(set(encoded)) == len(ids)
    assert all(value.startswith("df-b-") and " " not in value for value in encoded)
    assert block_dom_id("A_b-1") == "df-b-A_b-1"
    assert block_dom_id("p:1") == "df-b-p.3a.1"


def test_provenance_is_reduced_to_file_name_and_anchor() -> None:
    document = SemanticDocument(blocks=(
        BlockNode("p1", "paragraph", inlines=(text_node("x"),), provenance=Provenance(source="C:\\private\\dir\\main.md", anchor="sec-1")),
        BlockNode("p2", "paragraph", inlines=(text_node("y"),), provenance=Provenance(source="/home/someone/main.md", anchor="/etc/passwd")),
    ))
    result = render_document(document, document_id="main")
    root = parse(result.html)
    assert root.get_element_by_id("df-b-p1").get("data-df-source") == "main.md#sec-1"
    assert root.get_element_by_id("df-b-p2").get("data-df-source") == "main.md"
    assert "private" not in result.html and "someone" not in result.html and "/etc/passwd" not in result.html
    assert codes(result).count("html.source_reduced") == 3


def test_header_cells_and_unknown_kinds() -> None:
    cell = lambda ident, text, **attrs: BlockNode(ident, "table_cell", inlines=(text_node(text),), attrs=tuple(attrs.items()))  # noqa: E731
    document = SemanticDocument(blocks=(
        BlockNode("t1", "table", children=(
            BlockNode("r1", "table_row", attrs=(("header", "true"),), children=(cell("c1", "Sample"), cell("c2", "Value"))),
            BlockNode("r2", "table_row", children=(cell("c3", "a", header="true"), cell("c4", "1.5"))),
        )),
        BlockNode("x1", "opaque", attrs=(("html", "<b onclick='x()'>kept as text</b>"),)),
        BlockNode("p1", "paragraph", inlines=(InlineNode("opaque", text="<img src=x onerror=alert(1)>"),)),
    ))
    result = render_document(document, document_id="main")
    root = parse(result.html)
    assert root.xpath("//thead/tr/th/@scope") == ["col", "col"]
    assert root.xpath("//tbody/tr/th/@scope") == ["row"]
    widget = root.get_element_by_id("df-b-x1")
    assert widget.get("class") == "df-unrepresented" and widget.text_content() == "<b onclick='x()'>kept as text</b>"
    assert not root.xpath("//b | //img | //*[@onclick] | //*[@onerror]")
    assert root.xpath("//span[@data-df-kind='opaque']")[0].text == "<img src=x onerror=alert(1)>"
    assert {"html.unrepresented_block", "html.unrepresented_inline"} <= set(codes(result))


def test_caller_mistakes_raise() -> None:
    document = SemanticDocument(blocks=(BlockNode("p1", "paragraph", inlines=(text_node("x"),)),))
    with pytest.raises(ValueError, match="document id"):
        render_document(document, document_id="Not An Id")
    with pytest.raises(ValueError, match="theme CSS cannot be inlined"):
        render_document(document, document_id="main", theme="body{}</style><script>alert(1)</script>")
