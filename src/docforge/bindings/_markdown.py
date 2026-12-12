"""Literal scalar encoding for the native Markdown reader."""

from __future__ import annotations

import re

from ..semantic import BlockNode, InlineNode, SemanticDocument


_MARKDOWN_SYNTAX = frozenset(r"\[]{}*_<>#!|&~$()=")
_LEADING_TOKEN = re.compile(r"\s*(?:\w+|\S)")


def literal(value: str, *, before: str, after: str, categorical: bool, protect_start: bool = False) -> str:
    """Keep Markdown syntax inert while leaving ordinary scalar text unstyled."""
    from ..markdown.launcher import BOND_HYPHEN_RE

    quoted = [char in _MARKDOWN_SYNTAX for char in value]
    # Strip operations at line and cell boundaries must not eat value spaces.
    for match in re.finditer(r"^\s+|\s+$", value):
        quoted[match.start():match.end()] = [True] * len(match[0])

    # Block directives can be formed partly by the following authored text.
    if protect_start or (not before.strip() and (categorical or (value.isdecimal() and after.startswith(".")))):
        token = _LEADING_TOKEN.match(value)
        if token:
            quoted[:token.end()] = [True] * token.end()

    # Preprocessing can remove a comment even inside a native code span.
    # The backticks around '<' interrupt its opener before the reader sees it.
    for match in re.finditer(r"<!--", value):
        quoted[match.start() + 1] = False
    # A lone backtick can be ordinary prose. The readback check catches
    # contexts where it would instead close or open a literal span.
    if "`" in value:
        quoted[value.index("`")] = False

    # Global typography normalization runs before inline parsing. Interrupt
    # an element-pair hyphen, including when an element comes from the source.
    start = len(before)
    end = start + len(value)
    for match in BOND_HYPHEN_RE.finditer(before + value + after):
        if match.start() < end and match.end() > start:
            hyphen = match.end(1)
            quoted[min(max(hyphen, start), end - 1) - start] = True

    # The table scanner treats a closing backtick after an odd backslash
    # run as escaped, including inside a code span.
    for match in re.finditer(r"\\+", value):
        if len(match[0]) % 2 and (match.end() == len(value) or value[match.end()] == "`"):
            quoted[match.start():match.end()] = [False] * len(match[0])
        elif len(match[0]) % 2:
            quoted[match.end()] = True

    parts: list[str] = []
    cursor = 0
    for end in range(1, len(value) + 1):
        if end == len(value) or quoted[end] != quoted[cursor]:
            part = value[cursor:end]
            parts.append(f"`{part}`" if quoted[cursor] else part)
            cursor = end
    if value.endswith("\\") and not quoted[-1] and after.startswith("|"):
        # An unquoted trailing slash must not escape a table column boundary.
        parts.append(" ")
    return "".join(parts)


def readback_signature(document: SemanticDocument) -> tuple[object, ...]:
    """Compare the document structure and exact text through literal spans."""
    def inlines(nodes: tuple[InlineNode, ...]) -> tuple[object, ...]:
        result: list[object] = []
        text: list[str] = []
        for node in nodes:
            if node.kind in {"text", "code"} or (node.kind == "span" and node.attr("df-occurrence")):
                text.append(node.text)
            else:
                if text:
                    result.append("".join(text))
                    text.clear()
                result.append((node.kind, node.text, node.attrs, inlines(node.children)))
        if text:
            result.append("".join(text))
        return tuple(result)

    def block(node: BlockNode) -> tuple[object, ...]:
        return node.kind, node.attrs, inlines(node.inlines), tuple(map(block, node.children))

    return document.metadata, tuple(map(block, document.blocks)), document.references, document.resources
