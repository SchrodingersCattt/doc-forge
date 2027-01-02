"""Typeset TeX to MathML with a pinned, offline KaTeX build.

KaTeX runs at build time and only its MathML is written into the page. The
manuscript does not load KaTeX, a font, or any other script. TeX KaTeX cannot
parse is left as source by the caller; this module does not invent a second
math grammar.
"""

from __future__ import annotations

import hashlib
import shutil
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Any

from lxml import html as lxml_html

from .markup import Element, el


_VENDOR = Path(__file__).with_name("vendor") / "katex"
_KATEX = _VENDOR / "katex.min.js"
_RENDER = _VENDOR / "render.js"
_VERSION = _VENDOR / "VERSION"
# Leaves may form a visible scalar. Structural elements keep their arguments apart.
_LEAVES = {"mn", "mi", "mo", "mtext"}
_HIDDEN = {"mphantom", "mpadded", "annotation"}
_STRUCTURAL = {
    "mfrac", "msqrt", "mroot", "msub", "msup", "msubsup", "munder", "mover", "munderover",
    "mmultiscripts", "mtable", "mtr", "mtd", "menclose", "mphantom", "mpadded",
}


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


def _file_sha256(path: Path) -> str | None:
    if not path.is_file():
        return None
    return hashlib.sha256(path.read_bytes()).hexdigest()


@lru_cache(maxsize=1)
def renderer_identity() -> dict[str, Any]:
    """The Node and vendored KaTeX that will typeset formulas in this process.

    Looked up on first use, not at import. The scientific toolchain snapshot
    records this dict.
    """

    node = shutil.which("node")
    node_version = None
    if node:
        try:
            completed = subprocess.run(
                [node, "--version"], capture_output=True, text=True, timeout=5, check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            completed = None
        if completed is not None and completed.returncode == 0:
            node_version = completed.stdout.strip()
    katex_sha = _file_sha256(_KATEX)
    bridge_sha = _file_sha256(_RENDER)
    return {
        "available": bool(node and node_version and katex_sha and bridge_sha),
        "node": node_version,
        "katex": _VERSION.read_text(encoding="utf-8").strip() if _VERSION.is_file() else None,
        "katex_sha256": katex_sha,
        "bridge_sha256": bridge_sha,
    }


@lru_cache(maxsize=256)
def _render_mathml(tex: str, display: bool, identity: tuple[str | None, str | None, str | None]) -> str | None:
    node = shutil.which("node")
    if node is None or not identity[0] or not _KATEX.is_file() or not _RENDER.is_file():
        return None
    try:
        completed = subprocess.run(
            [node, str(_RENDER), "display" if display else "inline"],
            input=tex,
            capture_output=True,
            encoding="utf-8",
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

    ident = renderer_identity()
    identity = (ident.get("node"), ident.get("katex_sha256"), ident.get("bridge_sha256"))
    markup = _render_mathml(tex.strip(), display, identity)  # type: ignore[arg-type]
    if markup is None:
        return None
    return _parse_mathml(markup)


def _leaf_text(node: Element) -> str:
    if node.tag not in _LEAVES:
        return ""
    return normalize_math_text("".join(child for child in node.children if isinstance(child, str)))


def _element_children(node: Element) -> list[Element]:
    return [child for child in node.children if isinstance(child, Element) and child.tag not in _HIDDEN]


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
    """Mark one visible scalar whose text is the span. Return spans that were not found.

    A minus sign and the digits KaTeX writes next to it may form that scalar.
    Text is not concatenated across a fraction, script, root, table, or
    phantom, and a hidden token is not a handle. A second span that overlaps
    a span already bound, such as ``1.25`` inside ``-1.25``, is left unbound.
    """

    missing = []
    claimed: set[int] = set()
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
        found = _match_scalar(math, target)
        if found is None:
            missing.append(span)
            continue
        parent, start, end = found
        elements = _element_children(parent)
        covered: set[int] = set()
        for element in elements[start:end]:
            covered |= _subtree_ids(element)
        if id(parent) in claimed or covered & claimed:
            missing.append(span)
            continue
        node = elements[start] if end == start + 1 else _wrap(parent, elements[start:end])
        node.attrs["data-bind"] = str(spans.index(span))
        claimed |= _subtree_ids(node)
    return missing


def _subtree_ids(node: Element) -> set[int]:
    found = {id(node)}
    for child in node.children:
        if isinstance(child, Element):
            found |= _subtree_ids(child)
    return found


def _match_scalar(node: Element, target: str) -> tuple[Element, int, int] | None:
    best: tuple[tuple[int, int, int], Element, int, int] | None = None

    def consider(parent: Element, start: int, end: int, depth: int) -> None:
        nonlocal best
        if parent.tag in _STRUCTURAL and end > start + 1:
            return
        choice = (end - start, -depth, start)
        if best is None or choice < best[0]:
            best = (choice, parent, start, end)

    def sequences(current: Element, children: list[Element], depth: int) -> None:
        index = 0
        while index < len(children):
            if children[index].tag not in _LEAVES:
                _walk(children[index], depth + 1)
                index += 1
                continue
            end = index
            while end < len(children) and children[end].tag in _LEAVES:
                end += 1
            texts = [_leaf_text(children[cursor]) for cursor in range(index, end)]
            for start in range(len(texts)):
                combined = ""
                for stop in range(start, len(texts)):
                    combined += texts[stop]
                    if combined == target:
                        consider(current, index + start, index + stop + 1, depth)
                        break
                    if len(combined) > len(target):
                        break
            index = end

    def _walk(current: Element, depth: int) -> None:
        if current.tag in _HIDDEN:
            return
        children = _element_children(current)
        if current.tag in _STRUCTURAL:
            for index, child in enumerate(children):
                if child.tag in _LEAVES and _leaf_text(child) == target:
                    consider(current, index, index + 1, depth)
                elif child.tag not in _LEAVES:
                    _walk(child, depth + 1)
            return
        sequences(current, children, depth)

    _walk(node, 0)
    if best is None:
        return None
    return best[1], best[2], best[3]


def clear_typeset_markers(node: Element) -> None:
    node.attrs.pop("data-bind", None)
    for child in node.children:
        if isinstance(child, Element):
            clear_typeset_markers(child)
