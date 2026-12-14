"""The element tree and the one serializer every generated HTML page goes through.

The renderer and the fragment sanitizer build ``Element`` nodes; nothing in
this package writes markup by joining strings.  ``serialize`` escapes every
text node and attribute value, refuses tag and attribute names it cannot
write safely, and refuses script or style text that could end its own
element.  A value therefore reaches the page either escaped or not at all.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterator


HTML = "html"
SVG = "svg"

# Elements that have no end tag in HTML syntax.
VOID_ELEMENTS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr",
})
# Elements whose content the HTML parser reads as raw text: nothing inside is
# escaped, so the text itself must not contain the sequence that ends them.
RAW_TEXT_ELEMENTS = frozenset({"script", "style"})
# The parser drops one newline directly after these start tags.
_LEADING_NEWLINE_ELEMENTS = frozenset({"pre", "textarea", "listing"})

_TAG = re.compile(r"[A-Za-z][A-Za-z0-9]*\Z")
_ATTRIBUTE = re.compile(r"[A-Za-z_][A-Za-z0-9_.:-]*\Z")
_RAW_TEXT_END = re.compile(r"</\s*(?:script|style)|<!--", re.IGNORECASE)


@dataclass
class Element:
    """One element: a tag, attributes in insertion order, and child elements or text."""

    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list["Element | str"] = field(default_factory=list)
    namespace: str = HTML

    def append(self, *children: "Element | str | None") -> "Element":
        """Append children (``None`` and empty text are skipped) and return this element."""

        for child in children:
            if child is None or child == "":
                continue
            self.children.append(child)
        return self

    def iter(self) -> Iterator["Element"]:
        """Yield this element and every descendant element, in document order."""

        yield self
        for child in self.children:
            if isinstance(child, Element):
                yield from child.iter()

    def text_content(self) -> str:
        """The concatenated text of this element and its descendants."""

        return "".join(child if isinstance(child, str) else child.text_content() for child in self.children)


def el(tag: str, attrs: dict[str, str] | None = None, *children: "Element | str | None", namespace: str = HTML) -> Element:
    """Build an element.  Attributes whose value is ``None`` are left out."""

    kept = {name: value for name, value in (attrs or {}).items() if value is not None}
    return Element(tag, kept, namespace=namespace).append(*children)


def clean_text(value: str) -> str:
    """Return *value* with characters that HTML cannot carry replaced by U+FFFD.

    Line ends are normalized to ``\\n`` the way the HTML parser does.  NUL,
    other control characters (tab and newline are kept), unpaired surrogates
    and Unicode noncharacters are replaced, so the page always encodes as
    UTF-8 and parses without character errors.
    """

    if "\r" in value:
        value = value.replace("\r\n", "\n").replace("\r", "\n")
    if value.isascii() and value.isprintable():
        return value
    return "".join(_clean_char(char) for char in value)


def _clean_char(char: str) -> str:
    code = ord(char)
    if code in (0x09, 0x0A):
        return char
    if code < 0x20 or 0x7F <= code <= 0x9F:
        return "�"
    if 0xD800 <= code <= 0xDFFF or 0xFDD0 <= code <= 0xFDEF or (code & 0xFFFE) == 0xFFFE:
        return "�"
    return char


def escape_text(value: str) -> str:
    """Escape a text node."""

    return clean_text(value).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def escape_attribute(value: str) -> str:
    """Escape a double-quoted attribute value."""

    return (
        clean_text(value).replace("&", "&amp;").replace('"', "&quot;").replace("<", "&lt;").replace(">", "&gt;")
    )


def serialize(node: Element | str) -> str:
    """Serialize an element tree, or escape a text node."""

    parts: list[str] = []
    _write(node, parts)
    return "".join(parts)


def serialize_document(root: Element) -> str:
    """Serialize *root* (the ``html`` element) as a complete HTML document."""

    if root.tag != "html" or root.namespace != HTML:
        raise ValueError("an HTML document is serialized from its html element")
    return "<!DOCTYPE html>\n" + serialize(root) + "\n"


def _write(node: Element | str, parts: list[str]) -> None:
    if isinstance(node, str):
        parts.append(escape_text(node))
        return
    if not isinstance(node, Element):
        raise TypeError(f"cannot serialize {type(node).__name__} as HTML")
    if node.namespace not in (HTML, SVG):
        raise ValueError(f"unknown markup namespace for <{node.tag}>: {node.namespace!r}")
    if _TAG.match(node.tag) is None:
        raise ValueError(f"refusing to write an element with the tag name {node.tag!r}")
    foreign = node.namespace == SVG
    if not foreign and node.tag != node.tag.lower():
        raise ValueError(f"HTML tag names are written in lower case: {node.tag!r}")
    parts.append("<" + node.tag)
    for name, value in node.attrs.items():
        if _ATTRIBUTE.match(name) is None:
            raise ValueError(f"refusing to write an attribute named {name!r} on <{node.tag}>")
        if not isinstance(value, str):
            raise TypeError(f"attribute {name} of <{node.tag}> must be text, got {type(value).__name__}")
        parts.append(f' {name}="{escape_attribute(value)}"')
    if foreign:
        if node.tag.lower() in RAW_TEXT_ELEMENTS:
            raise ValueError(f"refusing to write <{node.tag}> inside SVG")
        if not node.children:
            parts.append("/>")
            return
        parts.append(">")
        for child in node.children:
            _write(child, parts)
        parts.append(f"</{node.tag}>")
        return
    parts.append(">")
    if node.tag in VOID_ELEMENTS:
        if node.children:
            raise ValueError(f"<{node.tag}> cannot have content")
        return
    if node.tag in RAW_TEXT_ELEMENTS:
        parts.append(_raw_text(node))
    else:
        first = node.children[0] if node.children else None
        if node.tag in _LEADING_NEWLINE_ELEMENTS and isinstance(first, str) and clean_text(first).startswith("\n"):
            parts.append("\n")
        for child in node.children:
            _write(child, parts)
    parts.append(f"</{node.tag}>")


def _raw_text(node: Element) -> str:
    if any(not isinstance(child, str) for child in node.children):
        raise ValueError(f"<{node.tag}> holds text only")
    text = "".join(node.children)  # type: ignore[arg-type]
    if _RAW_TEXT_END.search(text):
        raise ValueError(
            f"<{node.tag}> text contains a sequence that would end the element or open a comment; "
            "it is written unescaped and must not contain '</script', '</style' or '<!--'"
        )
    if text != clean_text(text):
        raise ValueError(f"<{node.tag}> text contains characters that HTML cannot carry")
    return text


__all__ = [
    "HTML", "SVG", "RAW_TEXT_ELEMENTS", "VOID_ELEMENTS", "Element", "clean_text", "el", "escape_attribute",
    "escape_text", "serialize", "serialize_document",
]
