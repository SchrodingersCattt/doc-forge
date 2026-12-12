"""Decide what untrusted input may reach a generated page.

Three kinds of input are filtered here: link targets, image paths and
pre-rendered SVG/HTML fragments.  Everything is allowlist based: what is not
named below is removed and reported.  The functions return ``Element`` trees
or plain strings; escaping is done by ``markup.serialize``.

``script_json`` writes JSON for a ``<script type="application/json">``
element so that no value can end the element or be read as markup.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

from lxml import etree

from ..contracts import ATTR_OCCURRENCE, ATTR_REF, ATTR_STATE, HANDLE_CLASSES, is_absolute_path
from .markup import HTML, SVG, Element
from .metadata import is_path_text


LINK_SCHEMES = frozenset({"http", "https", "mailto"})

_SCHEME = re.compile(r"([A-Za-z][A-Za-z0-9+.-]*):")
_URL_WHITESPACE = re.compile(r"[\t\n\r]")


@dataclass(frozen=True)
class UrlDecision:
    """The outcome of a link check: ``url`` is what may be written, or ``None`` with a ``reason``."""

    url: str | None
    reason: str = ""
    scheme: str = ""


def check_link(value: str) -> UrlDecision:
    """Allow ``http``, ``https``, ``mailto``, ``#fragment`` and relative links; refuse everything else.

    The value is read the way a browser reads it: tabs and line breaks are
    removed and surrounding spaces and control characters are trimmed before
    the scheme is looked at, so ``java\\nscript:`` is still ``javascript:``.
    A relative link must stay relative: a leading ``/`` or ``\\`` (a rooted or
    network path) and any backslash are refused.
    """

    url = _URL_WHITESPACE.sub("", value).strip("".join(chr(code) for code in range(0x21)))
    if not url:
        return UrlDecision(None, "empty link target")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in url):
        return UrlDecision(None, "link target contains control characters")
    if url.startswith("#"):
        return UrlDecision(url)
    match = _SCHEME.match(url)
    if match is not None:
        scheme = match.group(1).lower()
        if scheme not in LINK_SCHEMES:
            return UrlDecision(None, f"link scheme {scheme!r} is not allowed", scheme)
        if scheme != "mailto" and not url[match.end():].startswith("//"):
            return UrlDecision(None, f"{scheme} link has no host", scheme)
        return UrlDecision(url, scheme=scheme)
    if "\\" in url or url.startswith("/"):
        return UrlDecision(None, "rooted and network paths are not allowed in a relative link")
    return UrlDecision(url)


def check_image_path(value: str) -> UrlDecision:
    """Allow a relative image path that stays under the page's directory.

    Backslashes are read as ``/``.  A path with a scheme, a drive, a leading
    ``/`` or a ``..`` segment is refused.  The returned URL is percent-encoded.
    """

    path = value.strip().replace("\\", "/")
    if not path:
        return UrlDecision(None, "empty image path")
    if any(ord(char) < 0x20 or ord(char) == 0x7F for char in path):
        return UrlDecision(None, "image path contains control characters")
    if is_absolute_path(path) or _SCHEME.match(path) is not None:
        return UrlDecision(None, "image path is absolute or has a scheme")
    segments = [segment for segment in path.split("/") if segment not in ("", ".")]
    if not segments or ".." in segments:
        return UrlDecision(None, "image path leaves the document directory")
    return UrlDecision(quote("/".join(segments), safe="/"))


_CSS_URL = re.compile(r"url\(\s*(['\"]?)(.*?)\1\s*\)", re.IGNORECASE | re.DOTALL)
_CSS_IMPORT = re.compile(r"@import|image-set\(|src\(", re.IGNORECASE)


def css_external_reference(css: str) -> str:
    """Return the first thing in a style sheet that could load a resource, or ``""``.

    ``@import``, ``image-set(``, ``src(`` and every ``url(...)`` whose target
    is not a ``#fragment`` or a PNG/JPEG ``data:`` URL count.  CSS escapes
    (a backslash) are refused as a whole, since they can spell any of these.
    """

    if "\\" in css:
        return "a CSS escape (backslash)"
    found = _CSS_IMPORT.search(css)
    if found is not None:
        return found.group(0)
    for match in _CSS_URL.finditer(css):
        target = "".join(match.group(2).split())
        if not (target.startswith("#") or _DATA_IMAGE.match(target)):
            return match.group(0)
    return ""


def script_json(value: Any) -> str:
    """Serialize JSON data for a ``<script type="application/json">`` element.

    The output is ASCII.  ``<``, ``>`` and ``&`` are written as ``\\u003c``,
    ``\\u003e`` and ``\\u0026`` and every non-ASCII character (including
    U+2028 and U+2029) as a ``\\uXXXX`` escape, so the text contains nothing
    the HTML parser treats as markup and nothing that ends the element.
    These characters can only occur inside JSON strings, where the escapes
    mean the same character.  Keys are sorted; NaN and infinities are refused.
    """

    text = json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return text.replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


# --- fragments ---------------------------------------------------------------

SVG_NAMESPACE = "http://www.w3.org/2000/svg"
XHTML_NAMESPACE = "http://www.w3.org/1999/xhtml"
XLINK_NAMESPACE = "http://www.w3.org/1999/xlink"

SVG_ELEMENTS = frozenset({
    "svg", "g", "defs", "symbol", "use", "title", "desc", "path", "rect", "circle", "ellipse", "line",
    "polyline", "polygon", "text", "tspan", "textPath", "image", "clipPath", "mask", "pattern", "marker",
    "linearGradient", "radialGradient", "stop",
})
HTML_ELEMENTS = frozenset({
    "div", "span", "p", "figure", "figcaption", "table", "caption", "thead", "tbody", "tfoot", "tr", "th", "td",
    "ul", "ol", "li", "strong", "em", "b", "i", "code", "pre", "sub", "sup", "br",
})
_TEXT_ONLY = frozenset({"title", "desc"})

# Presentation attributes: also the only CSS properties kept from a style attribute.
PAINT_ATTRIBUTES = frozenset({
    "fill", "fill-opacity", "fill-rule", "stroke", "stroke-width", "stroke-opacity", "stroke-linecap",
    "stroke-linejoin", "stroke-miterlimit", "stroke-dasharray", "stroke-dashoffset", "opacity", "color",
    "font-family", "font-size", "font-style", "font-weight", "font-variant", "font-stretch", "text-anchor",
    "dominant-baseline", "alignment-baseline", "baseline-shift", "letter-spacing", "word-spacing",
    "text-decoration", "clip-path", "clip-rule", "mask", "marker-start", "marker-mid", "marker-end",
    "stop-color", "stop-opacity", "visibility", "display", "shape-rendering", "text-rendering",
    "image-rendering", "paint-order", "vector-effect", "writing-mode", "direction",
})
_SVG_ATTRIBUTES = frozenset({
    "viewBox", "width", "height", "x", "y", "x1", "y1", "x2", "y2", "cx", "cy", "r", "rx", "ry", "d", "points",
    "transform", "preserveAspectRatio", "dx", "dy", "rotate", "textLength", "lengthAdjust", "gradientUnits",
    "gradientTransform", "spreadMethod", "offset", "fx", "fy", "patternUnits", "patternTransform",
    "patternContentUnits", "clipPathUnits", "maskUnits", "maskContentUnits", "markerWidth", "markerHeight",
    "markerUnits", "refX", "refY", "orient", "startOffset", "method", "spacing", "pathLength", "version",
})
_HTML_ATTRIBUTES = frozenset({"colspan", "rowspan", "scope", "title", "dir"})
_COMMON_ATTRIBUTES = frozenset({"role", "lang", "aria-label", "aria-hidden"})
_ID_REFERENCE_ATTRIBUTES = frozenset({"aria-labelledby", "aria-describedby"})
_CONTRACT_ATTRIBUTES = frozenset({ATTR_REF, ATTR_OCCURRENCE, ATTR_STATE})

_ID = re.compile(r"[A-Za-z0-9_.:-]+\Z")
_CLASS_TOKEN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*\Z")
_DATA_ATTRIBUTE = re.compile(r"data-[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_ROLE = re.compile(r"[a-z]+(?:-[a-z]+)*\Z")
_INTEGER = re.compile(r"[0-9]{1,4}\Z")
_LOCAL_URL = re.compile(r"url\(\s*#([A-Za-z0-9_.:-]+)\s*\)")
_CSS_FUNCTION = re.compile(r"([A-Za-z-]+)\s*\(")
_CSS_FUNCTIONS = frozenset({"rgb", "rgba", "hsl", "hsla", "url"})
_CSS_FORBIDDEN = re.compile(r"[\\<>{};@]|/\*|expression|javascript:", re.IGNORECASE)
_DATA_IMAGE = re.compile(r"data:image/(?:png|jpeg);base64,[A-Za-z0-9+/]+={0,2}\Z")

_PARSER_OPTIONS = dict(
    resolve_entities=False, no_network=True, load_dtd=False, dtd_validation=False, huge_tree=False,
    remove_comments=True, remove_pis=True,
)


@dataclass(frozen=True)
class Removal:
    """Something the sanitizer took out of a fragment.

    ``kind`` is ``element``, ``attribute``, ``reference``, ``css`` or
    ``entity``.  ``active`` is true for content that could run code or fetch
    a resource (scripts, event handlers, ``foreignObject``, external
    references, CSS ``url()``); false for content that is only outside the
    allowlist.
    """

    kind: str
    name: str
    active: bool
    count: int = 1

    def to_dict(self) -> dict[str, object]:
        return {"kind": self.kind, "name": self.name, "active": self.active, "count": self.count}


@dataclass(frozen=True)
class SanitizedFragment:
    """A sanitized fragment: its root element, or ``None`` with the reason it was refused."""

    root: Element | None
    removed: tuple[Removal, ...] = ()
    error: str = ""


class _Sanitizer:
    def __init__(self, id_prefix: str) -> None:
        self.id_prefix = id_prefix
        self.removed: dict[tuple[str, str, bool], int] = {}

    def note(self, kind: str, name: str, *, active: bool) -> None:
        key = (kind, name, active)
        self.removed[key] = self.removed.get(key, 0) + 1

    def removals(self) -> tuple[Removal, ...]:
        return tuple(Removal(kind, name, active, count) for (kind, name, active), count in sorted(self.removed.items()))

    # -- elements ------------------------------------------------------------

    def element(self, node: Any, *, inside_svg: bool) -> Element | None:
        """Convert one parsed element, or return ``None`` when it is removed with its content."""

        qname = etree.QName(node)
        local, namespace = qname.localname, qname.namespace
        if namespace == SVG_NAMESPACE or (namespace is None and (inside_svg or local == "svg")):
            kind = SVG
        elif namespace in (XHTML_NAMESPACE, None) and not inside_svg:
            kind = HTML
        else:
            self.note("element", local, active=_is_active_element(local))
            return None
        allowed = SVG_ELEMENTS if kind == SVG else HTML_ELEMENTS
        if local not in allowed:
            self.note("element", local, active=_is_active_element(local))
            return None
        result = Element(local, self.attributes(node, local, kind), namespace=kind)
        if local in _TEXT_ONLY and kind == SVG:
            if any(isinstance(child.tag, str) for child in node):
                self.note("element", f"markup inside {local}", active=False)
            result.append("".join(node.itertext()))
            return result
        result.append(node.text)
        for child in node:
            if isinstance(child.tag, str):
                result.append(self.element(child, inside_svg=kind == SVG))
            else:
                self.note("entity", "entity reference", active=False)
            result.append(child.tail)
        return result

    # -- attributes ----------------------------------------------------------

    def attributes(self, node: Any, tag: str, kind: str) -> dict[str, str]:
        raw: dict[str, str] = {}
        style = ""
        href: str | None = None
        for qualified, value in node.attrib.items():
            name = etree.QName(qualified)
            if name.namespace == XLINK_NAMESPACE and name.localname == "href":
                href = value if href is None else href
            elif name.namespace is not None:
                self.note("attribute", name.localname, active=False)
            elif name.localname == "href":
                href = value
            elif name.localname == "style":
                style = value
            else:
                raw[name.localname] = value
        attrs: dict[str, str] = {}
        for name, value in raw.items():
            kept = self.attribute(name, value, kind)
            if kept is not None:
                attrs[name] = kept
        if style:
            if kind == SVG:
                # A style declaration wins over the presentation attribute of the same name.
                attrs.update(self.style(style))
            else:
                self.note("attribute", "style", active=False)
        if href is not None:
            target = self.href(href, tag, kind)
            if target is not None:
                attrs["href"] = target
        return attrs

    def attribute(self, name: str, value: str, kind: str) -> str | None:
        if (name.startswith(("data-", "aria-")) or name == "title") and is_path_text(value):
            self.note("attribute", name, active=False)
            return None
        if name in _CONTRACT_ATTRIBUTES:
            return value
        if name == "id":
            if _ID.match(value) is None:
                self.note("attribute", "id", active=False)
                return None
            return self.id_prefix + value
        if name == "class":
            tokens = [token for token in value.split() if self.class_token(token)]
            return " ".join(tokens) if tokens else None
        if name in _ID_REFERENCE_ATTRIBUTES:
            tokens = value.split()
            if not tokens or any(_ID.match(token) is None for token in tokens):
                self.note("attribute", name, active=False)
                return None
            return " ".join(self.id_prefix + token for token in tokens)
        if name == "role":
            if _ROLE.match(value) is None:
                self.note("attribute", name, active=False)
                return None
            return value
        if name in _COMMON_ATTRIBUTES:
            return value
        if kind == SVG and name in PAINT_ATTRIBUTES:
            return self.css_value(name, value)
        if kind == SVG and name in _SVG_ATTRIBUTES:
            return value
        if kind == HTML and name in _HTML_ATTRIBUTES:
            if name in ("colspan", "rowspan") and _INTEGER.match(value) is None:
                self.note("attribute", name, active=False)
                return None
            return value
        if _DATA_ATTRIBUTE.match(name) is not None and not name.startswith("data-df-"):
            return value
        self.note("attribute", name, active=name.lower().startswith("on"))
        return None

    def class_token(self, token: str) -> bool:
        # Names starting with df- belong to the page; a fragment may use only the handle classes.
        if _CLASS_TOKEN.match(token) is None or (token.startswith("df-") and token not in HANDLE_CLASSES):
            self.note("attribute", "class token", active=False)
            return False
        return True

    def css_value(self, name: str, value: str) -> str | None:
        """Return a paint value that references nothing outside the fragment, or ``None``."""

        text = value.strip()
        functions = {match.group(1).lower() for match in _CSS_FUNCTION.finditer(text)}
        if not text or _CSS_FORBIDDEN.search(text) or not functions <= _CSS_FUNCTIONS:
            self.note("css", name, active=True)
            return None
        if "url" in functions:
            rewritten, count = _LOCAL_URL.subn(lambda match: f"url(#{self.id_prefix}{match.group(1)})", text)
            if count != len(re.findall(r"url\s*\(", text, flags=re.IGNORECASE)):
                self.note("css", f"{name} url()", active=True)
                return None
            return rewritten
        return text

    def style(self, value: str) -> dict[str, str]:
        """Turn a style attribute into presentation attributes; drop what is not one."""

        attrs: dict[str, str] = {}
        if "/*" in value or "\\" in value:
            self.note("css", "style", active=True)
            return attrs
        for declaration in value.split(";"):
            if not declaration.strip():
                continue
            name, colon, text = declaration.partition(":")
            name = name.strip().lower()
            if not colon or name not in PAINT_ATTRIBUTES:
                self.note("css", f"style property {name or '?'}", active="url" in declaration.lower() or "@" in declaration)
                continue
            kept = self.css_value(name, text)
            if kept is not None:
                attrs[name] = kept
        return attrs

    def href(self, value: str, tag: str, kind: str) -> str | None:
        text = value.strip()
        if kind == SVG and text.startswith("#") and _ID.match(text[1:]) is not None:
            return "#" + self.id_prefix + text[1:]
        if kind == SVG and tag == "image":
            # Generators wrap base64 payloads; white space is not part of the data.
            compact = "".join(text.split())
            if _DATA_IMAGE.match(compact) is not None:
                return compact
        self.note("reference", f"href on {tag}", active=True)
        return None


def _is_active_element(name: str) -> bool:
    return name.lower() in {
        "script", "foreignobject", "iframe", "object", "embed", "style", "link", "a", "animate", "set",
        "animatetransform", "animatemotion", "handler", "listener", "audio", "video", "form", "base", "meta",
    }


def sanitize_fragment(fragment: str | bytes, *, id_prefix: str) -> SanitizedFragment:
    """Parse a pre-rendered SVG or XHTML fragment and keep only allowlisted content.

    The fragment must be well-formed XML with an ``svg`` root or one of the
    HTML container elements in ``HTML_ELEMENTS``.  A fragment that does not
    parse, declares DTD entities, or has another root is refused as a whole
    (``root`` is ``None`` and ``error`` says why).

    Kept: elements in ``SVG_ELEMENTS`` / ``HTML_ELEMENTS`` and the geometry,
    paint, ARIA, ``data-*`` and handle attributes.  Removed and listed in
    ``removed``: every other element with its content (``script``,
    ``foreignObject``, ``style``, ``a``, animation elements, ...), event
    handler attributes, ``href`` values other than ``#id`` (or a PNG/JPEG
    ``data:`` URL on ``image``), paint values with a non-local ``url()`` or an
    unknown function, comments, processing instructions and entity references.
    A ``style`` attribute on an SVG element is rewritten as presentation
    attributes; properties that are not presentation attributes are removed.

    Every ``id`` is prefixed with *id_prefix*, and ``#id`` references inside
    the fragment are rewritten the same way, so a fragment cannot collide
    with or point at anything else in the page.  The handle attributes
    (``data-df-ref``, ``data-df-occurrence``, ``data-df-state``) are passed
    through unchanged for the renderer to validate.
    """

    if isinstance(fragment, str):
        payload = fragment.encode("utf-8", errors="replace")
    elif isinstance(fragment, bytes):
        payload = fragment
    else:
        raise TypeError(f"a fragment is SVG or XHTML text, got {type(fragment).__name__}")
    if _ID.match(id_prefix) is None:
        raise ValueError(f"fragment id prefix is not usable in an id: {id_prefix!r}")
    try:
        root = etree.fromstring(payload, parser=etree.XMLParser(**_PARSER_OPTIONS))
    except etree.XMLSyntaxError as error:
        return SanitizedFragment(None, error=f"fragment is not well-formed XML: {error.msg}")
    declared = root.getroottree().docinfo.internalDTD
    if declared is not None and any(True for _ in declared.entities()):
        return SanitizedFragment(None, error="fragment declares DTD entities")
    sanitizer = _Sanitizer(id_prefix)
    converted = sanitizer.element(root, inside_svg=False)
    if converted is None:
        return SanitizedFragment(
            None, sanitizer.removals(),
            f"fragment root <{etree.QName(root).localname}> is not an svg element or an allowed HTML container",
        )
    return SanitizedFragment(converted, sanitizer.removals())


__all__ = [
    "HTML_ELEMENTS", "LINK_SCHEMES", "PAINT_ATTRIBUTES", "SVG_ELEMENTS", "Removal", "SanitizedFragment",
    "UrlDecision", "check_image_path", "check_link", "css_external_reference", "sanitize_fragment", "script_json",
]
