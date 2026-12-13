"""Typeset TeX to MathML with a pinned, offline KaTeX build.

KaTeX runs at build time and only its MathML is written into the page. The
manuscript does not load KaTeX, a font, or any other script. TeX KaTeX cannot
parse is left as source by the caller; this module does not invent a second
math grammar.
"""

from __future__ import annotations

import shutil
import subprocess
from functools import lru_cache
from pathlib import Path

from lxml import html as lxml_html

from .markup import Element, el


_VENDOR = Path(__file__).with_name("vendor") / "katex"
_KATEX = _VENDOR / "katex.min.js"
_RENDER = _VENDOR / "render.js"
_NODE = shutil.which("node")


def normalize_math_text(value: str) -> str:
    """Compare a formula slice with a formatted value without changing digits.

    Unicode minus and ``\\pm`` match the ASCII forms the quantity formatter
    uses. Spaces are ignored. ``1.20`` stays distinct from ``1.2``.
    """

    return (
        value.replace("\u2212", "-")
        .replace("\u2013", "-")
        .replace("\u00a0", "")
        .replace("\\pm", "±")
        .replace(" ", "")
    )


def _convert(node) -> Element:
    children: list[Element | str] = []
    if node.text:
        children.append(node.text)
    for child in list(node):
        children.append(_convert(child))
        if child.tail:
            children.append(child.tail)
    tag = node.tag
    if not isinstance(tag, str):
        raise ValueError("math markup contained a non-element")
    attrs = {str(name): str(value) for name, value in node.attrib.items()}
    return el(tag.split("}", 1)[-1], attrs, *children)


def _parse_mathml(markup: str) -> Element | None:
    try:
        root = lxml_html.fromstring(markup)
    except Exception:
        return None
    found = root.xpath("//*[local-name()='math']")
    if not found:
        return None
    return _convert(found[0])


@lru_cache(maxsize=256)
def _render_mathml(tex: str, display: bool) -> str | None:
    if _NODE is None or not _KATEX.is_file() or not _RENDER.is_file():
        return None
    try:
        completed = subprocess.run(
            [_NODE, str(_RENDER), "display" if display else "inline"],
            input=tex,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
            cwd=str(_VENDOR),
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if completed.returncode or not completed.stdout.strip():
        return None
    return completed.stdout


def typeset_math(tex: str, *, display: bool = False) -> Element | None:
    """Return a ``<math>`` element, or ``None`` when TeX cannot be typeset offline."""

    markup = _render_mathml(tex.strip(), display)
    if markup is None:
        return None
    return _parse_mathml(markup)


def _visible_text(node: Element) -> str:
    if node.tag == "annotation":
        return ""
    parts: list[str] = []
    for child in node.children:
        if isinstance(child, str):
            parts.append(child)
        elif child.tag != "annotation":
            parts.append(_visible_text(child))
    return "".join(parts)


def _element_children(node: Element) -> list[Element]:
    return [child for child in node.children if isinstance(child, Element) and child.tag != "annotation"]


def _wrap(parent: Element, chosen: list[Element]) -> Element:
    group = el("mrow")
    group.children = list(chosen)
    rewritten: list[Element | str] = []
    inserted = False
    chosen_ids = {id(child) for child in chosen}
    for child in parent.children:
        if id(child) in chosen_ids:
            if not inserted:
                rewritten.append(group)
                inserted = True
            continue
        rewritten.append(child)
    parent.children = rewritten
    return group


def bind_math_spans(math: Element, tex: str, spans: list[dict[str, str]]) -> list[dict[str, str]]:
    """Mark the MathML whose visible text is each span. Return spans that were not found.

    A span may be one token or several adjacent tokens, such as a minus sign
    and the digits KaTeX writes separately. The match is the shortest such
    sequence. Spans that do not appear once in ``tex`` are not marked.
    """

    missing = []
    pending = sorted(
        (span for span in spans if span.get("span")),
        key=lambda span: len(span.get("span", "")),
        reverse=True,
    )
    for span in pending:
        literal = str(span.get("span", ""))
        if tex.count(literal) != 1:
            missing.append(span)
            continue
        target = normalize_math_text(literal)
        found = _shortest(math, target)
        if found is None:
            missing.append(span)
            continue
        parent, start, end = found
        elements = _element_children(parent)
        node = elements[start] if end == start + 1 else _wrap(parent, elements[start:end])
        node.attrs["data-bind"] = str(spans.index(span))
    return missing


def _shortest(node: Element, target: str) -> tuple[Element, int, int] | None:
    best: tuple[tuple[int, int, int], Element, int, int] | None = None

    def consider(parent: Element, start: int, end: int, depth: int) -> None:
        nonlocal best
        choice = (end - start, -depth, start)
        if best is None or choice < best[0]:
            best = (choice, parent, start, end)

    def walk(current: Element, depth: int) -> None:
        children = _element_children(current)
        texts = [normalize_math_text(_visible_text(child)) for child in children]
        for start in range(len(children)):
            combined = ""
            for end in range(start, len(children)):
                combined += texts[end]
                if combined == target:
                    consider(current, start, end + 1, depth)
                    break
                if len(combined) > len(target):
                    break
        for child in children:
            walk(child, depth + 1)

    walk(node, 0)
    if best is None:
        return None
    return best[1], best[2], best[3]


def clear_typeset_markers(node: Element) -> None:
    node.attrs.pop("data-bind", None)
    for child in node.children:
        if isinstance(child, Element):
            clear_typeset_markers(child)
