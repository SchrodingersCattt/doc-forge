"""Supported-subset LaTeX reader and writer.

This is not a TeX engine. Authoring macros, preamble layout, and custom
environments are reported and are not reconstructed. The native TeX → DOCX
converter remains the renderer for ``tex2docx``.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import replace
from pathlib import Path

from ..latex_syntax import parse_column_alignments as _parse_column_alignments
from ..pipeline.models import Diagnostic
from ..semantic import BlockNode, DocumentMetadata, InlineNode, Provenance, Reference, SemanticDocument
from .inlines import citation_keys, parse_latex_inlines
from .markdown import publish_text_export, render_latex, semantic_display_source
from .protocol import (
    FormatCapabilities,
    LossReport,
    ReadOptions,
    ReadResult,
    SourceContext,
    WriteOptions,
    WritePlan,
    WriteResult,
    ensure_publishable,
    export_losses,
    finding,
    require_valid_document,
)


MULTIPLE_FIGURE_GRAPHICS = "latex.figure_multiple_graphics"


_CAPABILITIES = FormatCapabilities(
    format_id="latex",
    node_kinds=("paragraph", "heading", "list", "table", "figure", "math", "code", "quote"),
    citations=True,
    media=True,
    annotations=False,
    preservation=("REBUILD",),
    notes=("Custom macros and preamble layout are outside the supported subset.",),
)

_BLOCK_ENVS = {
    "itemize", "enumerate", "quote", "quotation", "equation", "equation*",
    "align", "align*", "figure", "table", "tabular", "verbatim", "lstlisting",
}
_HEADINGS = {
    "section": "1",
    "subsection": "2",
    "subsubsection": "3",
    "paragraph": "4",
}


class LatexReader:
    format_id = "latex"

    def probe(self, source: Path) -> FormatCapabilities:
        return _CAPABILITIES

    def read(self, source: Path, *, options: ReadOptions) -> ReadResult:
        source = Path(source)
        text = source.read_text(encoding="utf-8-sig")
        diagnostics: list[Diagnostic] = []
        title = _command_arg(text, "title")
        body = _document_body(text)
        counter = _Counter()
        title_text = _plain(title, diagnostics)
        blocks, references = _parse_body(body, source.name, counter, diagnostics)
        document = SemanticDocument(
            metadata=DocumentMetadata(title=title_text),
            blocks=tuple(blocks),
            references=tuple(references),
        )
        return ReadResult(
            document=document,
            source=SourceContext("latex", hashlib.sha256(text.encode("utf-8")).hexdigest(), source.name),
            diagnostics=tuple(diagnostics),
            capabilities=_CAPABILITIES,
            origin_format="latex",
            origin_name=source.name,
            content_hash=document.semantic_hash(),
        )


class LatexWriter:
    format_id = "latex"

    def plan(self, document: SemanticDocument, *, source, options: WriteOptions) -> WritePlan:
        diagnostics, dropped = export_losses(document, _CAPABILITIES)
        return WritePlan("latex", "REBUILD", document, source, options, LossReport(options.loss_policy, diagnostics, dropped))

    def write(self, plan: WritePlan, output: Path) -> WriteResult:
        output = Path(output)
        require_valid_document(plan.document)
        ensure_publishable(plan.loss_report)
        if output.exists() and not plan.options.force:
            raise FileExistsError(f"Output exists; pass --force to overwrite: {output}")
        text = render_latex(plan.document, origin=plan.origin)
        report = publish_text_export(
            output, text, plan.document, plan.origin, force=plan.options.force, kind="latex",
        )
        return WriteResult(output, "REBUILD", plan.loss_report, report)


class _Counter:
    def __init__(self) -> None:
        self.value = 0

    def next(self, prefix: str) -> str:
        self.value += 1
        return f"{prefix}{self.value}"


def _plain(nodes_text: str, diagnostics: list[Diagnostic] | None = None) -> str:
    nodes = parse_latex_inlines(nodes_text) if diagnostics is None else _inlines(nodes_text, diagnostics)
    return "".join(node.plain() for node in nodes).strip()


def _inlines(raw: str, diagnostics: list[Diagnostic]):
    """Parse inline TeX and report every command outside the supported subset.

    Headings, list items, quotes, captions, and table cells go through here as
    well as paragraphs. The legacy ``tex2docx`` renderer warns about a command
    it drops wherever it appears, so the semantic read reports it in the same
    places.
    """

    unknown: list[str] = []
    inlines = parse_latex_inlines(raw, diagnostics=unknown)
    for command in sorted(set(unknown)):
        diagnostics.append(finding(
            "warning", "latex.unsupported_command",
            f"unsupported command \\{command} kept as text",
            category="loss",
            command=command,
        ))
    return inlines


def _strip_comments(text: str) -> str:
    return re.sub(r"(?<!\\)%.*", "", text)


def _document_body(text: str) -> str:
    text = _strip_comments(text)
    match = re.search(r"\\begin\{document\}", text)
    if not match:
        return text
    end = re.search(r"\\end\{document\}", text)
    return text[match.end(): end.start() if end else len(text)]


def _command_arg(text: str, command: str) -> str:
    cleaned = _strip_comments(text)
    match = re.search(rf"\\{command}\*?\{{", cleaned)
    if not match:
        return ""
    return _balanced(cleaned, match.end() - 1)[0]


def _balanced(text: str, brace_index: int) -> tuple[str, int]:
    if brace_index >= len(text) or text[brace_index] != "{":
        return "", brace_index
    depth = 0
    for cursor in range(brace_index, len(text)):
        char = text[cursor]
        if char == "{":
            depth += 1
        elif char == "}":
            depth -= 1
            if depth == 0:
                return text[brace_index + 1:cursor], cursor + 1
    return text[brace_index + 1:], len(text)


def _parse_body(text: str, filename: str, counter: _Counter, diagnostics: list[Diagnostic]) -> tuple[list[BlockNode], list[Reference]]:
    blocks: list[BlockNode] = []
    references: list[Reference] = []
    paragraph: list[str] = []

    def flush() -> None:
        raw = "".join(paragraph).strip()
        paragraph.clear()
        if not raw:
            return
        inlines = _inlines(raw, diagnostics)
        block = BlockNode(counter.next("b"), "paragraph", inlines=inlines, provenance=Provenance(filename))
        blocks.append(block)
        _refs(inlines, references, counter)

    index = 0
    while index < len(text):
        if text[index].isspace():
            if text[index] == "\n" and index + 1 < len(text) and text[index + 1] == "\n":
                flush()
            else:
                paragraph.append(text[index])
            index += 1
            continue
        if text.startswith("$$", index):
            flush()
            end = text.find("$$", index + 2)
            if end == -1:
                diagnostics.append(finding("error", "latex.unclosed_math", "unclosed display math"))
                break
            blocks.append(BlockNode(
                counter.next("b"), "math",
                attrs=(("tex", text[index + 2:end].strip()), ("display", "true")),
                provenance=Provenance(filename),
            ))
            index = end + 2
            continue
        if text.startswith("\\[", index):
            flush()
            end = text.find("\\]", index + 2)
            if end == -1:
                diagnostics.append(finding("error", "latex.unclosed_math", "unclosed display math"))
                break
            blocks.append(BlockNode(
                counter.next("b"), "math",
                attrs=(("tex", text[index + 2:end].strip()), ("display", "true")),
                provenance=Provenance(filename),
            ))
            index = end + 2
            continue
        if text[index] == "\\":
            command = _command_name(text, index)
            if command in _HEADINGS:
                flush()
                arg, index = _argument_after(text, index + 1 + len(command))
                inlines = _inlines(arg, diagnostics)
                blocks.append(BlockNode(
                    counter.next("b"), "heading", inlines=inlines,
                    attrs=(("level", _HEADINGS[command]),),
                    provenance=Provenance(filename),
                ))
                _refs(inlines, references, counter)
                continue
            if command == "begin":
                flush()
                env, after = _argument_after(text, index + len("\\begin"))
                alignments: tuple[str, ...] = ()
                if env.rstrip("*") == "tabular":
                    alignments, after = _read_tabular_spec(text, after)
                body, end = _environment_body(text, after, env)
                index = end
                blocks.extend(
                    _environment(
                        env, body, filename, counter, diagnostics, references,
                        alignments=alignments,
                    )
                )
                continue
            if command in {"end", "maketitle", "tableofcontents"}:
                flush()
                if command == "end":
                    _, index = _argument_after(text, index + len("\\end"))
                else:
                    index += 1 + len(command)
                continue
            if command in {"item"}:
                paragraph.append(text[index])
                index += 1 + len(command)
                continue
        paragraph.append(text[index])
        index += 1
    flush()
    return blocks, references


def _command_name(text: str, index: int) -> str:
    match = re.match(r"\\([A-Za-z]+)\*?", text[index:])
    return match.group(1) if match else ""


def _argument_after(text: str, index: int) -> tuple[str, int]:
    while index < len(text) and (text[index].isspace() or text[index] == "*"):
        index += 1
    if index < len(text) and text[index] == "{":
        return _balanced(text, index)
    return "", index


def _read_tabular_spec(text: str, index: int) -> tuple[tuple[str, ...], int]:
    """Read the optional position and column specification after ``\\begin{tabular}``."""

    while index < len(text) and text[index].isspace():
        index += 1
    if index < len(text) and text[index] == "[":
        end = text.find("]", index + 1)
        index = len(text) if end < 0 else end + 1
        while index < len(text) and text[index].isspace():
            index += 1
    alignments: tuple[str, ...] = ()
    if index < len(text) and text[index] == "{":
        spec, index = _balanced(text, index)
        alignments = _parse_column_alignments(spec)
    return alignments, index


def _skip_tabular_spec(text: str, index: int) -> int:
    """Skip the optional position and the column specification after ``\\begin{tabular}``."""

    _alignments, index = _read_tabular_spec(text, index)
    return index


def _environment_body(text: str, index: int, env: str) -> tuple[str, int]:
    pattern = re.compile(rf"\\(begin|end)\{{{re.escape(env)}\}}")
    depth = 1
    cursor = index
    while depth and cursor < len(text):
        match = pattern.search(text, cursor)
        if match is None:
            return text[index:], len(text)
        if match.group(1) == "begin":
            depth += 1
            cursor = match.end()
        else:
            depth -= 1
            if depth == 0:
                return text[index:match.start()], match.end()
            cursor = match.end()
    return text[index:], len(text)


def _environment(
    env: str,
    body: str,
    filename: str,
    counter: _Counter,
    diagnostics: list[Diagnostic],
    references: list[Reference],
    *,
    alignments: tuple[str, ...] = (),
) -> list[BlockNode]:
    provenance = Provenance(filename)
    name = env.rstrip("*")
    if name in {"itemize", "enumerate"}:
        items = []
        for raw in re.split(r"\\item\b", body)[1:]:
            inlines = _inlines(raw.strip(), diagnostics)
            items.append(BlockNode(counter.next("b"), "list_item", inlines=inlines, provenance=provenance))
            _refs(inlines, references, counter)
        return [BlockNode(
            counter.next("b"), "list", children=tuple(items),
            attrs=(("ordered", "true" if name == "enumerate" else "false"), ("start", "1")),
            provenance=provenance,
        )]
    if name in {"quote", "quotation"}:
        inlines = _inlines(" ".join(body.split()), diagnostics)
        return [BlockNode(counter.next("b"), "quote", inlines=inlines, provenance=provenance)]
    if name in {"equation", "align"}:
        return [BlockNode(
            counter.next("b"), "math",
            attrs=(("tex", semantic_display_source(env, body)), ("display", "true")),
            provenance=provenance,
        )]
    if name == "verbatim" or name == "lstlisting":
        return [BlockNode(counter.next("b"), "code", attrs=(("language", ""), ("code", body.strip("\n"))), provenance=provenance)]
    if name == "tabular":
        return [_tabular(body, provenance, counter, alignments, diagnostics=diagnostics)]
    if name == "figure":
        return [_figure(body, provenance, counter, diagnostics)]
    if name == "table":
        opened = re.search(r"\\begin\{tabular\*?\}", body)
        table_alignments: tuple[str, ...] = ()
        if opened:
            table_alignments, spec_end = _read_tabular_spec(body, opened.end())
            inner = _environment_body(body, spec_end, "tabular")[0]
        else:
            inner = body
        tabular = _tabular(inner, provenance, counter, table_alignments, diagnostics=diagnostics)
        caption = _command_arg(body, "caption")
        children = [replace(tabular, inlines=_float_labels(body))]
        if caption:
            children.append(BlockNode(counter.next("b"), "caption", inlines=_inlines(caption, diagnostics), attrs=(("kind", "table"),), provenance=provenance))
        return children
    diagnostics.append(finding(
        "warning", "latex.unsupported_environment", f"unsupported environment {env}",
        category="loss", environment=env,
    ))
    return [BlockNode(counter.next("b"), "opaque", attrs=(("environment", env), ("tex", body.strip())), provenance=provenance)]


def _tabular(
    body: str,
    provenance: Provenance,
    counter: _Counter,
    alignments: tuple[str, ...] = (),
    *,
    diagnostics: list[Diagnostic] | None = None,
) -> BlockNode:
    rows = []
    for raw in body.split("\\\\"):
        if not raw.strip() or raw.strip().startswith("\\hline"):
            raw = raw.replace("\\hline", "")
        if not raw.strip():
            continue
        cells = []
        for index, cell in enumerate(raw.split("&")):
            attrs = ()
            if index < len(alignments) and alignments[index]:
                attrs = (("alignment", alignments[index]),)
            cells.append(
                BlockNode(
                    counter.next("b"),
                    "table_cell",
                    inlines=(
                        parse_latex_inlines(cell.strip())
                        if diagnostics is None
                        else _inlines(cell.strip(), diagnostics)
                    ),
                    attrs=attrs,
                    provenance=provenance,
                )
            )
        rows.append(BlockNode(counter.next("b"), "table_row", children=tuple(cells), provenance=provenance))
    return BlockNode(counter.next("b"), "table", children=tuple(rows), provenance=provenance)


def _float_labels(body: str) -> tuple[InlineNode, ...]:
    """Label nodes owned by a float itself. A label inside the caption text stays on the caption."""

    # A label written in a cell already belongs to that cell.
    body = re.sub(r"\\begin\{tabular(\*?)\}.*?\\end\{tabular\1\}", "", body, flags=re.S)
    outside = body
    command = re.search(r"\\caption\*?(?:\[[^\]]*\])?\{", body)
    if command:
        depth, end = 1, command.end()
        while end < len(body) and depth:
            if body[end] == "\\":
                end += 1
            elif body[end] in "{}":
                depth += 1 if body[end] == "{" else -1
            end += 1
        outside = body[:command.start()] + body[end:]
    names = dict.fromkeys(re.findall(r"(?<!\\)\\label\{([^{}]+)\}", re.sub(r"(?<!\\)%.*", "", outside)))
    return tuple(node for name in names for node in parse_latex_inlines("\\label{" + name + "}"))


def _figure(body: str, provenance: Provenance, counter: _Counter, diagnostics: list[Diagnostic]) -> BlockNode:
    graphics = re.findall(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}", body)
    if not graphics:
        diagnostics.append(finding(
            "warning", "latex.figure_missing_graphic", "figure has no includegraphics",
            category="loss",
        ))
    caption = _command_arg(body, "caption")
    children = []
    if caption:
        children.append(BlockNode(counter.next("b"), "caption", inlines=_inlines(caption, diagnostics), provenance=provenance))
    figure = BlockNode(
        counter.next("b"), "figure", inlines=_float_labels(body), children=tuple(children),
        attrs=(("path", graphics[0].strip() if graphics else ""), ("resource", "")),
        provenance=provenance,
    )
    if len(graphics) > 1:
        diagnostics.append(finding(
            "warning", MULTIPLE_FIGURE_GRAPHICS, "figure projection keeps only the first includegraphics",
            category="loss", block=figure.id, graphics=len(graphics),
        ))
    return figure


def _refs(nodes, references: list[Reference], counter: _Counter) -> None:
    for key in citation_keys(nodes):
        if any(item.kind == "citation" and item.key == key for item in references):
            continue
        references.append(Reference(counter.next("r"), "citation", key))


__all__ = ["LatexReader", "LatexWriter"]
