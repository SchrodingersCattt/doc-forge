"""Small inline codec for ordinary Markdown and the supported TeX subset.

The reversible docxmd codec remains the lossless bundle parser. This module
covers the semantic intersection used by Markdown ↔ LaTeX conversion and does
not import Word.
"""

from __future__ import annotations

import re

from ..latex_syntax import (
    CITATION_COMMANDS,
    CITATION_RE,
    citation_pattern,
    split_citation_keys,
    unsupported_citation_commands,
)
from ..semantic import InlineNode, text_node


_MD = re.compile(
    citation_pattern(keys_group="cite", command_group="cite_command")
    + r"|\\label\{(?P<label>[^}]+)\}"
    r"|\\(?:eq|auto)?ref\{(?P<ref>[^}]+)\}"
    r"|`(?P<code>[^`]+)`"
    r"|\$\$?(?P<math>[^$]+)\$\$?"
    r"|\*\*\*(?P<both>.+?)\*\*\*"
    r"|\*\*(?P<strong>.+?)\*\*"
    r"|\*(?P<emph>.+?)\*"
    r"|\[(?P<link>[^\]]+)\]\((?P<url>[^)]+)\)"
    r"|<sub>(?P<sub>.*?)</sub>"
    r"|<sup>(?P<sup>.*?)</sup>"
    r"|<u>(?P<u>.*?)</u>",
    re.DOTALL,
)


def parse_markdown_inlines(text: str) -> tuple[InlineNode, ...]:
    nodes: list[InlineNode] = []
    cursor = 0
    for match in _MD.finditer(text):
        if match.start() > cursor:
            nodes.append(text_node(text[cursor:match.start()]))
        if match.group("cite") is not None:
            nodes.append(citation_node(match.group("cite_command"), match.group("cite")))
        elif match.group("label") is not None:
            label = match.group("label").strip()
            nodes.append(InlineNode("span", text=label, attrs=(("label", label),)))
        elif match.group("ref") is not None:
            key = match.group("ref").strip()
            nodes.append(InlineNode("link", text=key, attrs=(("href", "#" + key),)))
        elif match.group("code") is not None:
            nodes.append(InlineNode("code", text=match.group("code")))
        elif match.group("math") is not None:
            nodes.append(InlineNode("math", text=match.group("math").strip(), attrs=(("display", "false"),)))
        elif match.group("both") is not None:
            nodes.append(InlineNode("strong", children=(InlineNode("emph", children=parse_markdown_inlines(match.group("both"))),)))
        elif match.group("strong") is not None:
            nodes.append(InlineNode("strong", children=parse_markdown_inlines(match.group("strong"))))
        elif match.group("emph") is not None:
            nodes.append(InlineNode("emph", children=parse_markdown_inlines(match.group("emph"))))
        elif match.group("link") is not None:
            nodes.append(InlineNode("link", attrs=(("href", match.group("url")),), children=parse_markdown_inlines(match.group("link"))))
        elif match.group("sub") is not None:
            nodes.append(InlineNode("subscript", children=parse_markdown_inlines(match.group("sub"))))
        elif match.group("sup") is not None:
            nodes.append(InlineNode("superscript", children=parse_markdown_inlines(match.group("sup"))))
        elif match.group("u") is not None:
            nodes.append(InlineNode("underline", children=parse_markdown_inlines(match.group("u"))))
        cursor = match.end()
    if cursor < len(text):
        nodes.append(text_node(text[cursor:]))
    return tuple(node for node in nodes if node.kind != "text" or node.text)


def write_markdown_inlines(nodes: tuple[InlineNode, ...]) -> str:
    return "".join(_write_markdown(node) for node in nodes)


def _write_markdown(node: InlineNode) -> str:
    inner = write_markdown_inlines(node.children)
    if node.kind == "text":
        return node.text
    if node.kind == "strong":
        return f"**{inner or node.text}**"
    if node.kind == "emph":
        return f"*{inner or node.text}*"
    if node.kind == "code":
        return f"`{node.text}`"
    if node.kind == "math":
        return f"${node.text}$"
    if node.kind == "link":
        if _is_crossref(node, inner):
            return "\\ref{" + node.attr("href")[1:] + "}"
        return f"[{inner or node.text}]({node.attr('href')})"
    if node.kind == "span" and node.attr("label"):
        return "\\label{" + node.attr("label") + "}"
    if node.kind == "subscript":
        return f"<sub>{inner or node.text}</sub>"
    if node.kind == "superscript":
        return f"<sup>{inner or node.text}</sup>"
    if node.kind == "underline":
        return f"<u>{inner or node.text}</u>"
    if node.kind == "citation":
        return citation_source(node)
    if node.kind == "break":
        return "\n"
    if node.kind == "strike":
        return f"~~{inner or node.text}~~"
    return inner or node.text


def write_latex_inlines(nodes: tuple[InlineNode, ...]) -> str:
    return "".join(_write_latex(node) for node in nodes)


def _write_latex(node: InlineNode) -> str:
    inner = write_latex_inlines(node.children)
    if node.kind == "text":
        return _escape_latex(node.text)
    if node.kind == "strong":
        return "\\textbf{" + (inner or _escape_latex(node.text)) + "}"
    if node.kind == "emph":
        return "\\emph{" + (inner or _escape_latex(node.text)) + "}"
    if node.kind == "code":
        return "\\texttt{" + _escape_latex(node.text) + "}"
    if node.kind == "math":
        body = node.text
        return f"$${body}$$" if node.attr("display") == "true" else f"${body}$"
    if node.kind == "link":
        if _is_crossref(node, inner):
            return "\\ref{" + node.attr("href")[1:] + "}"
        return "\\href{" + _escape_latex_url(node.attr("href")) + "}{" + (inner or _escape_latex(node.text)) + "}"
    if node.kind == "span" and node.attr("label"):
        return "\\label{" + node.attr("label") + "}"
    if node.kind == "subscript":
        return "\\textsubscript{" + (inner or _escape_latex(node.text)) + "}"
    if node.kind == "superscript":
        return "\\textsuperscript{" + (inner or _escape_latex(node.text)) + "}"
    if node.kind == "underline":
        return "\\underline{" + (inner or _escape_latex(node.text)) + "}"
    if node.kind == "citation":
        return citation_source(node)
    if node.kind == "break":
        return "\n"
    return inner or _escape_latex(node.text)


def _is_crossref(node: InlineNode, inner: str) -> bool:
    """A ``#label`` link whose visible text is the label is a TeX cross-reference."""

    href = node.attr("href")
    if not href.startswith("#") or len(href) < 2:
        return False
    return (inner or node.text) == href[1:]


def _escape_latex(text: str) -> str:
    sentinel = "\ue000"
    return (
        text.replace("\\", sentinel)
        .replace("{", r"\{")
        .replace("}", r"\}")
        .replace("$", r"\$")
        .replace("&", r"\&")
        .replace("%", r"\%")
        .replace("#", r"\#")
        .replace("_", r"\_")
        .replace("~", r"\textasciitilde{}")
        .replace("^", r"\textasciicircum{}")
        .replace(sentinel, r"\textbackslash{}")
    )


def _escape_latex_url(text: str) -> str:
    return text.replace("\\", r"\textbackslash{}").replace("%", r"\%").replace("#", r"\#").replace("_", r"\_")


_TEX_CMD = re.compile(r"\\([A-Za-z]+)\*?")


def parse_latex_inlines(text: str, *, diagnostics: list | None = None) -> tuple[InlineNode, ...]:
    """Parse a supported TeX inline subset. Unknown commands keep their argument text.

    Every command outside the subset is appended to ``diagnostics`` by name.
    Citation commands follow :data:`docforge.latex_syntax.CITATION_COMMANDS`,
    the same table the legacy ``tex2docx`` renderer uses. A citation-like
    command outside it (``\\citet``), or a supported one in a form the
    renderer does not accept (``\\citep[p.~5]{key}``, ``\\cite*{key}``), is
    reported like any other unknown command.
    """

    nodes: list[InlineNode] = []
    index = 0
    while index < len(text):
        if text[index] == "\\":
            citation = CITATION_RE.match(text, index)
            if citation is not None:
                nodes.append(citation_node(citation.group("command"), citation.group("keys")))
                index = citation.end()
                continue
            match = _TEX_CMD.match(text, index)
            if match is None:
                nodes.append(text_node(text[index]))
                index += 1
                continue
            command = match.group(1)
            index = match.end()
            if command in CITATION_COMMANDS:
                # A supported name in a form CITATION_RE rejected: starred,
                # optional argument, or no key list. Report it by its spelling.
                if diagnostics is not None:
                    diagnostics.append(match.group(0)[1:])
                continue
            argument, index = _braced(text, index)
            if command in {"textbf", "mathbf"}:
                nodes.append(InlineNode("strong", children=parse_latex_inlines(argument, diagnostics=diagnostics)))
            elif command in {"emph", "textit", "mathit"}:
                nodes.append(InlineNode("emph", children=parse_latex_inlines(argument, diagnostics=diagnostics)))
            elif command == "texttt":
                nodes.append(InlineNode("code", text=argument))
            elif command == "href":
                label, index = _braced(text, index)
                nodes.append(InlineNode("link", attrs=(("href", argument),), children=parse_latex_inlines(label, diagnostics=diagnostics)))
            elif command in {"textsubscript"}:
                nodes.append(InlineNode("subscript", children=parse_latex_inlines(argument, diagnostics=diagnostics)))
            elif command in {"textsuperscript"}:
                nodes.append(InlineNode("superscript", children=parse_latex_inlines(argument, diagnostics=diagnostics)))
            elif command == "underline":
                nodes.append(InlineNode("underline", children=parse_latex_inlines(argument, diagnostics=diagnostics)))
            elif command in {"label", "ref", "autoref", "eqref"}:
                if command == "label":
                    nodes.append(InlineNode("span", text=argument, attrs=(("label", argument),)))
                else:
                    nodes.append(InlineNode("link", text=argument, attrs=(("href", "#" + argument),)))
            else:
                if diagnostics is not None:
                    diagnostics.append(command)
                nodes.extend(parse_latex_inlines(argument, diagnostics=diagnostics))
            continue
        if text[index] == "$":
            end = text.find("$", index + 1)
            if end == -1:
                nodes.append(text_node(text[index:]))
                break
            nodes.append(InlineNode("math", text=text[index + 1:end].strip(), attrs=(("display", "false"),)))
            index = end + 1
            continue
        next_special = _next_special(text, index + 1)
        nodes.append(text_node(text[index:next_special]))
        index = next_special
    return tuple(node for node in nodes if node.kind != "text" or node.text)


def _next_special(text: str, start: int) -> int:
    positions = [len(text)]
    for mark in ("\\", "$"):
        found = text.find(mark, start)
        if found != -1:
            positions.append(found)
    return min(positions)


def _braced(text: str, index: int) -> tuple[str, int]:
    while index < len(text) and text[index].isspace():
        index += 1
    if index >= len(text) or text[index] != "{":
        return "", index
    depth = 0
    start = index + 1
    for cursor in range(index, len(text)):
        if text[cursor] == "{":
            depth += 1
        elif text[cursor] == "}":
            depth -= 1
            if depth == 0:
                return text[start:cursor], cursor + 1
    return text[start:], len(text)


def citation_node(command: str, raw_keys: str) -> InlineNode:
    """Build a ``citation`` inline that remembers the command that wrote it.

    ``command`` is a name from :data:`docforge.latex_syntax.CITATION_COMMANDS`
    and also fixes the numbering domain: ``\\mainref`` uses the inherited
    main-text numbers, ``\\cite`` and ``\\citep`` use the document's own.
    """

    if command not in CITATION_COMMANDS:
        raise ValueError(f"unsupported citation command: {command}")
    keys = ",".join(split_citation_keys(raw_keys))
    return InlineNode("citation", attrs=(("command", command), ("keys", keys)))


def citation_command(node: InlineNode) -> str:
    """The citation command of ``node``. A node without one is ``\\cite``."""

    return node.attr("command") or "cite"


def citation_source(node: InlineNode) -> str:
    """Write a citation node back as its TeX command.

    Markdown and LaTeX use the same spelling, so ``\\mainref`` stays
    ``\\mainref`` and ``\\citep`` stays ``\\citep``. A command outside the
    table is refused here and by :meth:`SemanticDocument.validate`.
    """

    command = citation_command(node)
    if command not in CITATION_COMMANDS:
        raise ValueError(f"unsupported citation command: {command}")
    return "\\" + command + "{" + node.attr("keys") + "}"


def iter_citations(nodes: tuple[InlineNode, ...]):
    """Yield every ``citation`` inline in ``nodes``, depth first."""

    for node in nodes:
        if node.kind == "citation":
            yield node
        yield from iter_citations(node.children)


def unsupported_citation_text(nodes: tuple[InlineNode, ...]) -> tuple[str, ...]:
    """Citation-like commands left in plain ``text`` inlines (``\\citet``).

    Code and math inlines are literal and are not checked. Names are returned
    without the backslash, once each, in order of first appearance.
    """

    found: dict[str, None] = {}

    def visit(items: tuple[InlineNode, ...]) -> None:
        for node in items:
            if node.kind == "text":
                for command in unsupported_citation_commands(node.text):
                    found.setdefault(command, None)
            elif node.kind not in {"code", "math"}:
                visit(node.children)

    visit(nodes)
    return tuple(found)


def citation_keys(nodes: tuple[InlineNode, ...]) -> tuple[str, ...]:
    found: list[str] = []
    for node in nodes:
        if node.kind == "citation":
            found.extend(part for part in node.attr("keys").split(",") if part)
        found.extend(citation_keys(node.children))
    return tuple(found)


__all__ = [
    "citation_command", "citation_keys", "citation_node", "citation_source", "iter_citations",
    "parse_latex_inlines", "parse_markdown_inlines", "unsupported_citation_text",
    "write_latex_inlines", "write_markdown_inlines",
]
