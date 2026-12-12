"""Hostile input for every sanitization rule, and the Content Security Policy hashes."""

from __future__ import annotations

import base64
from pathlib import Path

import base64
import hashlib
import re

import pytest
from lxml import html as lxml_html

from docforge.html import (
    check_html_contract,
    check_image_path,
    check_link,
    render_document,
    sanitize_fragment,
    script_json,
)
from docforge.html.assets import INSPECTOR_JS
from docforge.semantic import BlockNode, InlineNode, SemanticDocument, text_node

PNG_BYTES = (Path(__file__).parent / "fixtures" / "html" / "dot.png").read_bytes()
PNG = "data:image/png;base64," + base64.b64encode(PNG_BYTES).decode("ascii")


def parse(text: str):
    return lxml_html.document_fromstring(text.encode("utf-8"), parser=lxml_html.HTMLParser(encoding="utf-8"))


def all_attributes(root):
    return [(node.tag, name, value) for node in root.iter() if isinstance(node.tag, str) for name, value in node.attrib.items()]


# --- links ------------------------------------------------------------------

@pytest.mark.parametrize("url", [
    "https://example.org/a?b=1&c=2", "http://example.org", "mailto:someone@example.org", "#sec-1",
    "other.html", "sub/page.html#x", "../sibling.html",
])
def test_allowed_links(url: str) -> None:
    assert check_link(url).url == url


@pytest.mark.parametrize("url", [
    "javascript:alert(1)", "JaVaScRiPt:alert(1)", " java\tscript:alert(1)", "java\nscript:alert(1)",
    "\x01javascript:alert(1)", "vbscript:msgbox(1)", "data:text/html;base64,PHNjcmlwdD4=", "file:///etc/passwd",
    "//evil.example/x", "/etc/passwd", "\\\\server\\share", "C:\\Users\\x", "http:evil.example", "ftp://example.org",
    "java\x00script:alert(1)", "",
])
def test_refused_links(url: str) -> None:
    decision = check_link(url)
    assert decision.url is None and decision.reason


def test_refused_link_in_a_document_keeps_text_and_drops_target() -> None:
    hrefs = ["javascript:alert(1)", " java\tscript:alert(1)", "data:text/html,<script>alert(1)</script>", "file:///etc/passwd"]
    inlines = tuple(InlineNode("link", text=f"l{index}", attrs=(("href", href),)) for index, href in enumerate(hrefs))
    result = render_document(SemanticDocument(blocks=(BlockNode("p1", "paragraph", inlines=inlines),)), document_id="main")
    root = parse(result.html)
    assert not root.xpath("//article//a")
    assert [node.text_content() for node in root.xpath("//span[@class='df-unsafe-link']")] == ["l0", "l1", "l2", "l3"]
    assert [item.code for item in result.diagnostics].count("html.unsafe_url") == 4
    for _tag, _name, value in all_attributes(root):
        assert "javascript" not in value.lower() and "file:" not in value.lower()


# --- image paths --------------------------------------------------------------

def test_image_paths() -> None:
    assert check_image_path("fig/plot one.png").url == "fig/plot%20one.png"
    assert check_image_path("fig\\plot.png").url == "fig/plot.png"
    for bad in ("/etc/x.png", "C:\\Users\\x.png", "../x.png", "fig/../../x.png", "http://example.org/x.png", "data:image/png;base64,AA==", "file:///x.png", "\\\\server\\x.png"):
        assert check_image_path(bad).url is None, bad


def test_image_path_in_a_figure() -> None:
    blocks = (
        BlockNode("f1", "figure", attrs=(("path", "../../private/x.png"),)),
        BlockNode("f2", "figure", attrs=(("path", "C:\\Users\\someone\\x.png"),)),
        BlockNode("f3", "figure", attrs=(("path", "fig/ok.png"), ("alt", "An \"alt\" <text>"))),
    )
    result = render_document(SemanticDocument(blocks=blocks), document_id="main")
    root = parse(result.html)
    assert [(node.get("src"), node.get("alt")) for node in root.iter("img")] == [("fig/ok.png", 'An "alt" <text>')]
    assert [item.code for item in result.diagnostics].count("html.image_path_rejected") == 2
    assert "private" not in result.html and "someone" not in result.html


# --- fragments ----------------------------------------------------------------

HOSTILE_SVG = """<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 10 10" onload="alert(1)">
<script>alert(1)</script>
<style>@import url(http://evil.example/x.css); circle{fill:red}</style>
<foreignObject><div xmlns="http://www.w3.org/1999/xhtml" onclick="x()">html inside svg</div></foreignObject>
<a xlink:href="javascript:alert(1)"><text>link text</text></a>
<animate attributeName="href" to="javascript:alert(1)"/>
<set attributeName="onclick" to="alert(1)"/>
<g id="p1" class="df-panel df-inspector evil" data-df-ref="figure:curve/a" style="fill: url(http://evil.example/a.svg#x); stroke: #000; position: fixed">
<circle class="df-mark" data-df-ref="data:points#/rows/1" cx="1" cy="1" r="1" clip-path="url(#p1)" onclick="alert(2)" onmouseover="alert(3)"/>
<rect width="1" height="1" fill="url('http://evil.example/p.svg#g')" stroke="javascript:alert(1)" data-note="ok"/>
<use xlink:href="http://evil.example/x.svg#a"/><use href="#p1"/>
<image href="data:image/svg+xml;base64,PHN2Zz48c2NyaXB0PmFsZXJ0KDEpPC9zY3JpcHQ+PC9zdmc+" width="1" height="1"/>
<image xlink:href="file:///etc/passwd" width="1" height="1"/>
<image href="PNG_URL" width="1" height="1"/>
<text x="1" y="1">&lt;/script&gt;&lt;script&gt;alert(4)&lt;/script&gt;</text>
<title>&lt;b&gt;title&lt;/b&gt;</title>
</g></svg>""".replace("PNG_URL", PNG)


def test_hostile_svg_fragment_is_sanitized_and_reported() -> None:
    result = sanitize_fragment(HOSTILE_SVG, id_prefix="df-b-f1:")
    removed = {(item.kind, item.name): item.active for item in result.removed}
    for key in [("element", "script"), ("element", "style"), ("element", "foreignObject"), ("element", "a"),
                ("element", "animate"), ("element", "set"), ("attribute", "onload"), ("attribute", "onclick"),
                ("attribute", "onmouseover"), ("css", "fill url()"), ("reference", "href on use"), ("reference", "href on image")]:
        assert removed.get(key) is True, key


def test_hostile_svg_fragment_in_a_page() -> None:
    blocks = (BlockNode("f1", "figure", attrs=(("df-ref", "figure:curve"),), children=(BlockNode("c1", "caption", inlines=(text_node("Curve"),)),)),)
    result = render_document(SemanticDocument(blocks=blocks), document_id="main", fragments={"figure:curve": HOSTILE_SVG})
    root = parse(result.html)
    svg = root.xpath("//figure//svg")[0]
    tags = {node.tag.lower() for node in svg.iter() if isinstance(node.tag, str)}
    assert not tags & {"script", "style", "foreignobject", "a", "animate", "set", "div"}
    for tag, name, value in all_attributes(svg):
        assert not name.lower().startswith("on") and name != "style", (tag, name)
        assert "evil.example" not in value and "javascript" not in value.lower() and "file:" not in value
        if name in {"href", "xlink:href"}:
            assert value.startswith("#df-b-f1:") or value == PNG, value
    # Ids are prefixed, local references follow, and only handle classes from the contract survive.
    panel = root.get_element_by_id("df-b-f1:p1")
    assert panel.get("class") == "df-panel evil"  # df-inspector is a page class, not a fragment's
    assert panel.get("stroke") == "#000" and panel.get("fill") is None
    assert svg.xpath(".//circle")[0].get("clip-path") == "url(#df-b-f1:p1)"
    assert svg.xpath(".//rect")[0].get("fill") is None and svg.xpath(".//rect")[0].get("data-note") == "ok"
    assert svg.xpath(".//text")[-1].text == "</script><script>alert(4)</script>"
    assert len(root.xpath("//script")) == 2 and not root.xpath("//b")
    assert [item for item in result.diagnostics if item.code == "html.fragment_removed" and item.details["active"]]
    assert check_html_contract(result.html).ok


@pytest.mark.parametrize(("fragment", "error"), [
    ('<!DOCTYPE svg [<!ENTITY x "boom">]><svg xmlns="http://www.w3.org/2000/svg"><text>&x;</text></svg>', "DTD entities"),
    ('<!DOCTYPE svg [<!ENTITY a "aaaa"><!ENTITY b "&a;&a;&a;&a;">]><svg xmlns="http://www.w3.org/2000/svg"><text>&b;</text></svg>', "DTD entities"),
    ('<svg xmlns="http://www.w3.org/2000/svg"><g></svg>', "not well-formed"),
    ("<script>alert(1)</script>", "is not an svg element"),
    ('<html xmlns="http://www.w3.org/1999/xhtml"><body/></html>', "is not an svg element"),
])
def test_refused_fragments(fragment: str, error: str) -> None:
    result = sanitize_fragment(fragment, id_prefix="x:")
    assert result.root is None and error in result.error


def test_external_entity_is_not_loaded(tmp_path) -> None:
    secret = tmp_path / "secret.txt"
    secret.write_text("SECRET", encoding="utf-8")
    fragment = (
        f'<!DOCTYPE svg [<!ENTITY s SYSTEM "{secret.as_uri()}">]>'
        '<svg xmlns="http://www.w3.org/2000/svg"><text>&s;</text></svg>'
    )
    result = sanitize_fragment(fragment, id_prefix="x:")
    assert result.root is None or "SECRET" not in result.root.text_content()


def test_refused_fragment_in_a_page_is_an_error_and_shows_a_marker() -> None:
    blocks = (BlockNode("f1", "figure", attrs=(("df-ref", "figure:curve"),)),)
    result = render_document(SemanticDocument(blocks=blocks), document_id="main", fragments={"figure:curve": "<svg><g></svg>"})
    assert "html.fragment_rejected" in [item.code for item in result.errors]
    assert parse(result.html).xpath("//p[@class='df-missing']")


def test_xhtml_fragment_allowlist() -> None:
    fragment = (
        '<div xmlns="http://www.w3.org/1999/xhtml" style="background:url(http://evil.example/x)">'
        '<table><tr><td colspan="2" rowspan="x" onclick="a()">1</td></tr></table>'
        '<iframe src="http://evil.example"/><a href="javascript:alert(1)">x</a><img src="http://evil.example/t.png"/>'
        '<span data-df-ref="data:t#/rows/0" class="df-data">2</span></div>'
    )
    result = sanitize_fragment(fragment, id_prefix="x:")
    names = {(item.kind, item.name) for item in result.removed}
    assert {("attribute", "style"), ("attribute", "rowspan"), ("attribute", "onclick"), ("element", "iframe"), ("element", "a"), ("element", "img")} <= names
    tags = {node.tag for node in result.root.iter()}
    assert tags == {"div", "table", "tr", "td", "span"}
    td = next(node for node in result.root.iter() if node.tag == "td")
    assert td.attrs == {"colspan": "2"}


# --- script JSON and raw text ---------------------------------------------------

def test_script_json_escapes_everything_that_could_end_the_element() -> None:
    value = {"a": "</script><!-- <script> \u2028 \u2029 & > é", "</SCRIPT>": [1, None, True]}
    text = script_json(value)
    assert text.isascii()
    assert not re.search(r"[<>&\u2028\u2029]", text)
    import json
    assert json.loads(text) == value
    with pytest.raises(ValueError):
        script_json({"x": float("inf")})


# --- Content Security Policy ----------------------------------------------------

def test_csp_hashes_match_the_inlined_style_and_script() -> None:
    result = render_document(SemanticDocument(blocks=(BlockNode("p1", "paragraph", inlines=(text_node("x"),)),)), document_id="main", theme="body{color:#123}")
    root = parse(result.html)
    (meta,) = root.xpath("//meta[@http-equiv='Content-Security-Policy']")
    assert meta.getparent().tag == "head" and meta.getparent().index(meta) < meta.getparent().index(root.xpath("//style")[0])
    directives = {part.split()[0]: part.split()[1:] for part in meta.get("content").split(";") if part.strip()}
    assert directives["default-src"] == ["'none'"]
    assert directives["base-uri"] == ["'none'"] and directives["form-action"] == ["'none'"]
    assert directives["img-src"] == ["'self'", "data:"]

    def sha(text: str) -> str:
        return "'sha256-" + base64.b64encode(hashlib.sha256(text.encode("utf-8")).digest()).decode("ascii") + "'"

    (style,) = root.xpath("//style")
    assert directives["style-src"] == [sha(style.text)] and style.text.endswith("body{color:#123}")
    classic = [node for node in root.xpath("//script") if node.get("type") != "application/json"]
    assert len(classic) == 1 and classic[0].text == INSPECTOR_JS
    assert directives["script-src"] == [sha(classic[0].text)]
    assert "unsafe-inline" not in meta.get("content") and "unsafe-eval" not in meta.get("content")


@pytest.mark.parametrize("theme", [
    "@import url(https://example.org/x.css);",
    "@IMPORT 'x.css';",
    "body{background:url(https://example.org/x.png)}",
    "body{background:url( 'x.png' )}",
    "body{background:image-set('x.png' 1x)}",
    "body{background:u\\72l(x.png)}",
    "</style><script>alert(1)</script>",
])
def test_theme_css_that_could_load_or_break_out_is_refused(theme: str) -> None:
    document = SemanticDocument(blocks=(BlockNode("p1", "paragraph", inlines=(text_node("x"),)),))
    with pytest.raises(ValueError, match="theme CSS cannot be inlined"):
        render_document(document, document_id="main", theme=theme)


def test_theme_css_with_local_references_is_allowed() -> None:
    document = SemanticDocument(blocks=(BlockNode("p1", "paragraph", inlines=(text_node("x"),)),))
    result = render_document(document, document_id="main", theme=f"svg{{fill:url(#g)}} body{{background:url({PNG})}}")
    assert check_html_contract(result.html).ok


def test_inspector_script_uses_no_dangerous_apis() -> None:
    for pattern in ("innerHTML", "outerHTML", "insertAdjacentHTML", "eval(", "Function(", "document.write", "fetch(",
                    "XMLHttpRequest", "localStorage", "sessionStorage", "document.cookie", "import(", "http:", "https:"):
        assert pattern not in INSPECTOR_JS, pattern
    assert "textContent" in INSPECTOR_JS
