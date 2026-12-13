"""Attach explicit formula spans to math nodes without putting markers in TeX.

The marker scanner still skips math. A binding outside the formula can name
one exact source slice with ``span=``. That slice becomes an inspection handle
on the typeset formula. Arbitrary numbers in the formula are not bindings.
"""

from __future__ import annotations

import json
import re
from dataclasses import replace

from ..pipeline.models import Diagnostic
from ..semantic import BlockNode, InlineNode, SemanticDocument
from ._markers import Marker
from .service import BoundOccurrence


_FENCE = re.compile(r"^(```+|~~~+)")


def _regions(text: str) -> list[tuple[int, int, str]]:
    regions = []
    fence = ""
    lines = text.splitlines(keepends=True)
    offset = 0
    index = 0
    while index < len(lines):
        line = lines[index]
        body = line[:-1] if line.endswith("\n") else line
        stripped = body.strip()
        opener = _FENCE.match(stripped)
        if fence:
            offset += len(line)
            index += 1
            if stripped.startswith(fence):
                fence = ""
            continue
        if opener and len(set(opener.group(1))) == 1:
            fence = opener.group(1)[0] * 3
            offset += len(line)
            index += 1
            continue
        if stripped == "$$":
            start = offset + len(line)
            index += 1
            offset = start
            chunk = []
            while index < len(lines) and lines[index].strip() != "$$":
                chunk.append(lines[index][:-1] if lines[index].endswith("\n") else lines[index])
                offset += len(lines[index])
                index += 1
            if index < len(lines):
                end = offset
                offset += len(lines[index])
                index += 1
                regions.append((start, end, "\n".join(chunk).strip()))
            continue
        cursor = 0
        while cursor < len(body):
            if body[cursor] == "`":
                end = body.find("`", cursor + 1)
                cursor = len(body) if end < 0 else end + 1
                continue
            if body[cursor] == "$":
                end = body.find("$", cursor + 1)
                if end > cursor + 1:
                    regions.append((offset + cursor, offset + end + 1, body[cursor + 1:end].strip()))
                    cursor = end + 1
                    continue
            cursor += 1
        offset += len(line)
        index += 1
    return regions


def _nodes(document: SemanticDocument) -> list[BlockNode | InlineNode]:
    found: list[BlockNode | InlineNode] = []
    for block in document.walk():
        if block.kind == "math":
            found.append(block)
        for node in block.inlines:
            if node.kind == "math":
                found.append(node)
            found.extend(child for child in node.children if child.kind == "math")
    return found


def attach_math_spans(
    document: SemanticDocument, text: str, markers: list[Marker], resolved: list[BoundOccurrence | None],
    *, severity: str = "error",
) -> tuple[SemanticDocument, tuple[Diagnostic, ...]]:
    """Return ``document`` with ``math-bindings`` on formulas named by ``span``."""

    wanted = [
        (marker, item) for marker, item in zip(markers, resolved)
        if item is not None and item.span and item.ref is not None
    ]
    if not wanted:
        return document, ()
    regions = _regions(text)
    nodes = _nodes(document)
    diagnostics = []
    if len(regions) != len(nodes) or any(region[2] != (node.attr("tex") if isinstance(node, BlockNode) else node.text) for region, node in zip(regions, nodes)):
        diagnostics.append(Diagnostic(
            severity, "binding.math_span",
            "a formula span could not be aligned with the parsed math; keep the binding next to one formula",
        ))
        return document, tuple(diagnostics)
    attached: dict[int, list[dict[str, str]]] = {}
    used: dict[int, set[str]] = {}
    for marker, item in wanted:
        assert item is not None and item.ref is not None
        choice = None
        for index, (start, end, body) in enumerate(regions):
            if end <= marker.start:
                choice = index
        if choice is None or regions[choice][2].count(item.span) != 1:
            diagnostics.append(Diagnostic(
                severity, "binding.math_span",
                f"{item.occurrence} does not match one formula span {item.span!r}",
                details={"occurrence": str(item.occurrence), "span": item.span},
            ))
            continue
        if item.span in used.setdefault(choice, set()):
            diagnostics.append(Diagnostic(
                severity, "binding.math_span",
                f"{item.occurrence} repeats formula span {item.span!r}",
                details={"occurrence": str(item.occurrence), "span": item.span},
            ))
            continue
        used[choice].add(item.span)
        attached.setdefault(choice, []).append({
            "span": item.span, "ref": str(item.ref), "occurrence": str(item.occurrence), "state": item.state,
        })
    if not attached:
        return document, tuple(diagnostics)
    chosen = {id(nodes[index]): json.dumps(payload, ensure_ascii=False, separators=(",", ":")) for index, payload in attached.items()}

    def inline(node: InlineNode) -> InlineNode:
        children = tuple(inline(child) for child in node.children)
        encoded = chosen.get(id(node))
        if encoded is None and children == node.children:
            return node
        attrs = dict(node.attrs)
        if encoded is not None:
            attrs["math-bindings"] = encoded
        return replace(node, children=children, attrs=tuple(attrs.items()))

    def block(node: BlockNode) -> BlockNode:
        encoded = chosen.get(id(node))
        attrs = dict(node.attrs)
        if encoded is not None:
            attrs["math-bindings"] = encoded
        return replace(
            node, attrs=tuple(attrs.items()),
            inlines=tuple(inline(child) for child in node.inlines),
            children=tuple(block(child) for child in node.children),
        )

    return replace(document, blocks=tuple(block(node) for node in document.blocks)), tuple(diagnostics)
