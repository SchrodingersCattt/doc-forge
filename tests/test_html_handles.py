"""Inspection handles, the embedded metadata and the states a handle may show."""

from __future__ import annotations

import json

import pytest
from lxml import html as lxml_html

from docforge.contracts import HTML_SCHEMA, digest_bytes
from docforge.html import check_html_contract, render_document, render_resource_page
from docforge.semantic import BlockNode, InlineNode, SemanticDocument, text_node

VERSION = digest_bytes(b"synthetic payload")
PINNED = f"data:result.metric@{VERSION}#/value"
OCCURRENCE = "occurrence:main/results/p1/d1"


def parse(text: str):
    return lxml_html.document_fromstring(text.encode("utf-8"), parser=lxml_html.HTMLParser(encoding="utf-8"))


def metadata_of(root) -> dict:
    (node,) = root.xpath("//script[@id='df-metadata']")
    assert node.get("type") == "application/json"
    return json.loads(node.text)


def bound(text: str, ref: str, *, occurrence: str = "", state: str = "") -> InlineNode:
    attrs = [("df-ref", ref)]
    if occurrence:
        attrs.append(("df-occurrence", occurrence))
    if state:
        attrs.append(("df-state", state))
    return InlineNode("span", text=text, attrs=tuple(attrs))


def doc(*inlines: InlineNode, blocks: tuple[BlockNode, ...] = ()) -> SemanticDocument:
    return SemanticDocument(blocks=(BlockNode("p1", "paragraph", inlines=(text_node("Value "), *inlines)), *blocks))


def handle(root, ref: str):
    nodes = root.xpath("//*[@data-df-ref=$ref]", ref=ref)
    assert len(nodes) == 1, (ref, len(nodes))
    return nodes[0]


def codes(result) -> list[str]:
    return [item.code for item in result.diagnostics]


def test_handle_and_metadata_round_trip() -> None:
    inspection = {
        "snapshot": VERSION,
        "resources": {PINNED: {"value": 12.6, "unit": "kJ/mol", "uncertainty": 0.2, "state": "current", "upstream": ["data:raw"]}},
        "occurrences": {OCCURRENCE: {"display": "12.6"}},
        "relations": {"relation:r1": {"type": "support", "source": "claim:a", "target": "claim:b"}},
        "build": {"profile": "main.html"},
    }
    result = render_document(doc(bound("12.6", PINNED, occurrence=OCCURRENCE, state="current")), document_id="main", inspection=inspection)
    assert result.ok
    root = parse(result.html)
    node = handle(root, PINNED)
    assert node.tag == "span" and node.get("class") == "df-data"
    assert node.get("data-df-occurrence") == OCCURRENCE and node.get("data-df-state") == "current"
    assert node.get("tabindex") == "0" and node.get("role") == "button"
    assert "state: current" in node.get("aria-label") and node.text_content() == "12.6"
    embedded = metadata_of(root)
    assert embedded["schema"] == HTML_SCHEMA and embedded["document"] == "main" and embedded["snapshot"] == VERSION
    for key in ("resources", "occurrences", "relations", "build"):
        assert embedded[key] == inspection[key]
    assert embedded == json.loads(json.dumps(result.metadata))
    assert [item.to_dict() for item in result.handles] == [
        {"ref": PINNED, "class": "df-data", "state": "current", "occurrence": OCCURRENCE},
    ]
    assert root.get_element_by_id("df-summary").text_content().startswith("Inspection handles in this page: 1 current")
    assert check_html_contract(result.html).ok


def test_handle_without_metadata_is_unknown_with_a_warning() -> None:
    # The tree claims "current", but nothing in the page backs it.
    result = render_document(doc(bound("7", "data:other", state="current")), document_id="main")
    node = handle(parse(result.html), "data:other")
    assert node.get("data-df-state") == "unknown"
    assert "state: unknown" in node.get("aria-label")
    warning = next(item for item in result.diagnostics if item.code == "html.handle_without_metadata")
    assert warning.severity == "warning" and warning.details["ref"] == "data:other"
    assert result.state_counts()["unknown"] == 1 and result.state_counts()["current"] == 0


def test_whole_resource_entry_describes_a_selector_and_other_versions_do_not() -> None:
    other = f"data:result.metric@{digest_bytes(b'older')}"
    inspection = {"resources": {
        f"data:result.metric@{VERSION}": {"state": "current"},
        other: {"state": "current"},
        "data:unpinned": {"state": "current"},
    }}
    result = render_document(
        doc(bound("a", PINNED), bound("b", "data:unpinned@" + VERSION), bound("c", "data:unpinned")),
        document_id="main", inspection=inspection,
    )
    root = parse(result.html)
    assert handle(root, PINNED).get("data-df-state") == "current"
    # An entry for the unpinned reference does not describe a pinned one.
    assert handle(root, "data:unpinned@" + VERSION).get("data-df-state") == "unknown"
    assert handle(root, "data:unpinned").get("data-df-state") == "current"


def test_conflicting_states_show_the_state_that_is_not_current() -> None:
    inspection = {"resources": {PINNED: {"state": "stale"}}, "occurrences": {OCCURRENCE: {"state": "current"}}}
    result = render_document(doc(bound("12.6", PINNED, occurrence=OCCURRENCE, state="current")), document_id="main", inspection=inspection)
    assert handle(parse(result.html), PINNED).get("data-df-state") == "stale"
    assert "html.state_conflict" in codes(result)
    unstated = render_document(doc(bound("12.6", PINNED)), document_id="main", inspection={"resources": {PINNED: {"value": 1}}})
    assert handle(parse(unstated.html), PINNED).get("data-df-state") == "unknown"
    assert "html.state_unstated" in codes(unstated)


@pytest.mark.parametrize(
    ("node", "code"),
    [
        (bound("x", "table:nope"), "html.invalid_handle"),
        (bound("x", "data:x y"), "html.invalid_handle"),
        (bound("x", "data:x", occurrence="occurrence:other/p1"), "html.invalid_occurrence"),
        (bound("x", "data:x", occurrence="not an occurrence"), "html.invalid_occurrence"),
        (bound("x", "data:x", state="verified"), "html.invalid_state"),
    ],
)
def test_malformed_handle_attributes_are_errors_and_not_written(node: InlineNode, code: str) -> None:
    result = render_document(doc(node), document_id="main")
    assert not result.ok and code in [item.code for item in result.errors]
    root = parse(result.html)
    for name in ("data-df-ref", "data-df-occurrence"):
        for element in root.xpath(f"//*[@{name}]"):
            assert "nope" not in element.get(name) and "other/" not in element.get(name) and " " not in element.get(name)
    assert all(element.get("data-df-state") in {"current", "stale", "unknown", "unavailable"} for element in root.xpath("//*[@data-df-state]"))
    assert check_html_contract(result.html).ok  # what was written still meets the contract


def test_duplicate_occurrence_is_an_error() -> None:
    result = render_document(doc(bound("a", "data:x", occurrence=OCCURRENCE), bound("b", "data:x", occurrence=OCCURRENCE)), document_id="main")
    assert "html.duplicate_occurrence" in [item.code for item in result.errors]
    assert len(parse(result.html).xpath("//*[@data-df-occurrence]")) == 1


def test_block_handles_for_figures_claims_and_cells() -> None:
    cell = BlockNode("c1", "table_cell", inlines=(text_node("1.5"),), attrs=(("df-ref", "data:t#/rows/0/v"),))
    blocks = (
        BlockNode("t1", "table", children=(BlockNode("r1", "table_row", children=(cell,)),)),
        BlockNode("p2", "paragraph", inlines=(text_node("A claim."),), attrs=(("df-ref", "claim:main.c1"),)),
        BlockNode("f1", "figure", attrs=(("df-ref", "figure:curve"),), children=(BlockNode("cap", "caption", inlines=(text_node("Curve"),)),)),
    )
    root = parse(render_document(doc(blocks=blocks), document_id="main").html)
    span = handle(root, "data:t#/rows/0/v")
    assert span.tag == "span" and span.getparent().tag == "td" and span.get("role") == "button"
    claim = handle(root, "claim:main.c1")
    assert claim.tag == "p" and claim.get("class") == "df-claim" and claim.get("id") == "df-b-p2"
    figure = handle(root, "figure:curve")
    assert figure.tag == "figure" and figure.get("class") == "df-figure"


def test_metadata_cannot_break_out_of_its_script_element() -> None:
    hostile = "</script><script>alert(1)</script><!-- \u2028\u2029 & <b>"
    inspection = {"resources": {PINNED: {"note": hostile, "state": "stale"}}, "build": {"</script>": hostile}}
    result = render_document(doc(bound(hostile, PINNED)), document_id="main", title=hostile, inspection=inspection)
    root = parse(result.html)
    assert len(root.xpath("//script")) == 2 and not root.xpath("//b")
    raw = root.xpath("//script[@id='df-metadata']")[0].text
    assert "<" not in raw and ">" not in raw and "&" not in raw and "\u2028" not in raw and "\u2029" not in raw
    embedded = metadata_of(root)
    assert embedded["resources"][PINNED]["note"] == hostile and embedded["build"]["</script>"] == hostile
    assert root.xpath("//title")[0].text == hostile
    assert handle(root, PINNED).text_content() == hostile
    assert result.html.lower().count("<script") == 2


@pytest.mark.parametrize(
    ("inspection", "message"),
    [
        ({"resources": {"data:x": {"path": "C:\\data\\x.csv"}}}, "absolute path"),
        ({"resources": {"data:x": {"path": "/srv/data/x.csv"}}}, "absolute path"),
        ({"resources": {"data:x": {"note": "copied from C:\\Users\\someone\\x.csv"}}}, "absolute path"),
        ({"resources": {"data:x": {"note": "see /home/someone/x.csv"}}}, "absolute path"),
        ({"build": {"log": "file:///tmp/x"}}, "absolute path"),
        ({"build": {"\\\\server\\share": 1}}, "absolute path"),
        ({"resources": {"data:x": {"state": "verified"}}}, "state"),
        ({"schema": "x"}, "reserved"),
        ({"document": "other"}, "reserved"),
        ({"resources": {"Figure 3": {}}}, "key is not valid"),
        ({"relations": {"claim:a": {}}}, "relation"),
        ({"occurrences": {"data:x": {}}}, "key is not valid"),
        ({"resources": {"data:x": "not a mapping"}}, "mapping"),
        ({"snapshot": "abc"}, "snapshot"),
        ({"resources": {"data:x": {"value": float("nan")}}}, ""),
    ],
)
def test_bad_metadata_is_refused(inspection: dict, message: str) -> None:
    with pytest.raises((ValueError, TypeError), match=message or None):
        render_document(doc(), document_id="main", inspection=inspection)


def test_resource_page_wraps_one_fragment_with_the_same_shell() -> None:
    svg = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 10 10">'
        '<g id="pa" class="df-panel" data-df-ref="figure:curve/a"><circle class="df-mark" data-df-ref="data:points#/rows/1" cx="1" cy="1" r="1"/></g>'
        "</svg>"
    )
    inspection = {"resources": {"figure:curve": {"state": "current"}, "data:points": {"state": "stale", "record": {"x": 1, "y": 2}}}}
    result = render_resource_page(svg, ref="figure:curve", inspection=inspection, title="Curve")
    assert result.ok
    root = parse(result.html)
    figure = root.get_element_by_id("df-resource")
    assert figure.tag == "figure" and figure.get("data-df-ref") == "figure:curve" and figure.get("data-df-state") == "current"
    panel = handle(root, "figure:curve/a")
    assert panel.get("class") == "df-panel" and panel.get("id") == "df-resource:pa" and panel.get("data-df-state") == "unknown"
    mark = handle(root, "data:points#/rows/1")
    assert mark.get("class") == "df-mark" and mark.get("data-df-state") == "stale" and mark.get("tabindex") == "0"
    assert metadata_of(root)["resource"] == "figure:curve"
    assert root.get_element_by_id("df-inspector") is not None
    assert check_html_contract(result.html).ok
    with pytest.raises(ValueError):
        render_resource_page(svg, ref="not a ref")
