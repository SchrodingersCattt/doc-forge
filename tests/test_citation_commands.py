"""One citation-command table across the semantic readers and legacy renderers."""

from __future__ import annotations

import warnings
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn

from docforge import convert, read
from docforge.adapters import latex as latex_adapter
from docforge.adapters.inlines import citation_keys, parse_latex_inlines, parse_markdown_inlines
from docforge.latex_syntax import (
    CITATION_COMMANDS,
    CITATION_RE,
    parse_column_alignments,
    unsupported_citation_commands,
)
from docforge.markdown.citations import CITATION_RE as MARKDOWN_CITATION_RE
from docforge.markdown.citations import CitationStyle, replace_citations
from docforge.tex import converter
from docforge.tex.converter import latex_to_docx
from docforge.tex.tokenize import tokenize_tex

BIB = {
    "KeyA": {"author": "Alpha, A.", "title": "First", "journal": "J. Test", "year": "2020"},
    "KeyB": {"author": "Beta, B.", "title": "Second", "journal": "J. Test", "year": "2021"},
    "KeyC": {"author": "Gamma, C.", "title": "Third", "journal": "J. Test", "year": "2022"},
}


def _tex(body: str) -> str:
    return "\\begin{document}\n\\section*{Intro}\n" + body + "\n\n\\bibliography{ref}\n\\end{document}\n"


def _body_paragraph(document) -> str:
    return next(p.text for p in document.paragraphs if p.text.startswith("Text"))


def _superscript_hyperlink_texts(document) -> list[str]:
    found = []
    for link in document.element.body.iter(qn("w:hyperlink")):
        for run in link.iter(qn("w:r")):
            align = run.find(f"{qn('w:rPr')}/{qn('w:vertAlign')}")
            if align is not None and align.get(qn("w:val")) == "superscript":
                found.append("".join(node.text or "" for node in run.iter(qn("w:t"))))
    return found


def _render(tmp_path: Path, body: str):
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        document = latex_to_docx(_tex(body), bib=BIB, output=tmp_path / "out.docx")
    messages = [str(item.message) for item in caught if issubclass(item.category, UserWarning)]
    return document, messages


def _hub_unknown(tmp_path: Path, body: str) -> set[str]:
    source = tmp_path / "in.tex"
    source.write_text(_tex(body), encoding="utf-8")
    result = read(source)
    return {
        str(item.details.get("command"))
        for item in result.diagnostics
        if item.code == "latex.unsupported_command"
    }


def test_citation_table_holds_cite_citep_and_mainref() -> None:
    assert set(CITATION_COMMANDS) == {"cite", "citep", "mainref"}
    assert CITATION_COMMANDS["mainref"].inherited is True
    assert CITATION_COMMANDS["cite"].inherited is False
    assert CITATION_COMMANDS["citep"].inherited is False


@pytest.mark.parametrize(
    ("text", "command", "keys"),
    [
        (r"\cite{a,b}", "cite", "a,b"),
        (r"\citep{a}", "citep", "a"),
        (r"\mainref{a}", "mainref", "a"),
        (r"\citep {a}", "citep", "a"),
    ],
)
def test_shared_citation_regex_accepts_supported_forms(text: str, command: str, keys: str) -> None:
    match = CITATION_RE.fullmatch(text)
    assert match is not None
    assert match.group("command") == command
    assert match.group("keys") == keys


@pytest.mark.parametrize("text", [r"\citet{a}", r"\cite*{a}", r"\citep[p.~5]{a}", r"\citeauthor{a}", r"\citep{}"])
def test_shared_citation_regex_rejects_unsupported_forms(text: str) -> None:
    assert CITATION_RE.match(text) is None
    assert MARKDOWN_CITATION_RE.match(text) is None


def test_unsupported_citation_commands_lists_each_command_once() -> None:
    text = r"\cite{a} \citet{b} \citet{c} \citep[p.~5]{d} \parencite{e} \mainref{f}"
    assert unsupported_citation_commands(text) == ("citet", "citep", "parencite")


def test_tex2docx_renders_citep_like_cite(tmp_path: Path) -> None:
    document, messages = _render(
        tmp_path, r"Text cites\cite{KeyA}, then\citep{KeyB}, then\citep {KeyC}."
    )
    assert _body_paragraph(document) == "Text cites1, then2, then3."
    assert _superscript_hyperlink_texts(document) == ["1", "2", "3"]
    references = [p.text for p in document.paragraphs if p.text.startswith("[")]
    assert [item[:3] for item in references] == ["[1]", "[2]", "[3]"]
    assert not [message for message in messages if "unrendered_command" in message]


def test_hub_read_of_citep_agrees_with_tex2docx(tmp_path: Path) -> None:
    source = tmp_path / "in.tex"
    source.write_text(_tex(r"Text cites\cite{KeyA}, then\citep{KeyB}, then\mainref{KeyC}."), encoding="utf-8")
    result = read(source)
    paragraph = next(block for block in result.document.blocks if block.kind == "paragraph")
    assert citation_keys(paragraph.inlines) == ("KeyA", "KeyB", "KeyC")
    assert [item.key for item in result.document.references] == ["KeyA", "KeyB", "KeyC"]
    unknown = {
        str(item.details.get("command"))
        for item in result.diagnostics
        if item.code == "latex.unsupported_command"
    }
    assert not unknown & set(CITATION_COMMANDS)


def test_citet_is_reported_by_both_tex2docx_and_hub(tmp_path: Path) -> None:
    body = r"Text by \citet{KeyA} with a note\footnote{aside}."
    document, messages = _render(tmp_path, body)
    assert "Text by KeyA with a note" in _body_paragraph(document)
    unrendered = [message for message in messages if message.startswith("tex.unrendered_command:")]
    assert any("\\citet;" in message for message in unrendered)
    assert any("\\footnote;" in message for message in unrendered)
    assert {"citet", "footnote"} <= _hub_unknown(tmp_path, body)


def test_citation_with_optional_argument_is_reported_by_both(tmp_path: Path) -> None:
    body = r"Text cites\citep[p.~5]{KeyA}."
    _document, messages = _render(tmp_path, body)
    assert any(message.startswith("tex.unrendered_command: tex2docx does not render \\citep;") for message in messages)
    assert "citep" in _hub_unknown(tmp_path, body)


def test_tex2docx_reports_each_unrendered_command_once(tmp_path: Path) -> None:
    _document, messages = _render(tmp_path, "Text \\footnote{a} and \\footnote{b}.\n\nText \\noindent again.")
    unrendered = [message for message in messages if message.startswith("tex.unrendered_command:")]
    assert len([message for message in unrendered if "\\footnote;" in message]) == 1
    assert not [message for message in unrendered if "noindent" in message]


def test_hub_reports_unknown_commands_outside_paragraphs(tmp_path: Path) -> None:
    body = "\n".join([
        r"\subsection{Head \citet{KeyA}}",
        r"\begin{itemize}",
        r"\item Item \footnote{x}",
        r"\end{itemize}",
        r"\begin{tabular}{ll}",
        r"a & \textsc{b} \\",
        r"\end{tabular}",
    ])
    assert {"citet", "footnote", "textsc"} <= _hub_unknown(tmp_path, body)


def test_tex2docx_renders_every_inline_command_the_hub_models() -> None:
    """A command the hub reads without a diagnostic must not be dropped by tex2docx."""

    candidates = [
        "textbf", "mathbf", "emph", "textit", "mathit", "texttt", "textsubscript",
        "textsuperscript", "underline", "label", "ref", "autoref", "eqref",
        "cite", "citep", "mainref", "citet", "footnote", "textsc", "parencite",
    ]
    for name in candidates:
        source = "\\" + name + "{x}"
        hub_unknown: list[str] = []
        parse_latex_inlines(source, diagnostics=hub_unknown)
        remainder = CITATION_RE.sub("", source)
        legacy_unknown: list[str] = []
        tokenize_tex(remainder, unknown_commands=legacy_unknown)
        if not hub_unknown:
            assert legacy_unknown == [], name
        assert set(legacy_unknown) <= set(hub_unknown), name


def test_tex2docx_renders_underline_subscript_and_mathit(tmp_path: Path) -> None:
    document, messages = _render(tmp_path, r"Text \underline{under} H\textsubscript{2}O \mathit{x}.")
    paragraph = next(p for p in document.paragraphs if p.text.startswith("Text"))
    runs = {run.text: run for run in paragraph.runs}
    assert runs["under"].underline is True
    assert runs["2"].font.subscript is True
    assert runs["x"].italic is True
    assert not [message for message in messages if "unrendered_command" in message]


def test_markdown_paths_share_the_citation_table() -> None:
    nodes = parse_markdown_inlines(r"See \cite{a}, \citep{b}, \mainref{c}, and \citet{d}.")
    assert citation_keys(nodes) == ("a", "b", "c")
    rendered = replace_citations(
        r"See \cite{a}, \citep{b}, \mainref{c}, and \citet{d}.",
        {"a": 1, "b": 2, "c": 3},
        CitationStyle.BRACKETED,
    )
    assert rendered == r"See [1], [2], [3], and \citet{d}."


def test_markdown_inline_renderer_warns_on_literal_citations(tmp_path: Path) -> None:
    source = tmp_path / "in.md"
    source.write_text(
        "# Title\n\nText cites\\citep{k1}, \\cite{k2}, \\citet{k3}, and `\\cite{code}`.\n",
        encoding="utf-8",
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        convert(source, tmp_path / "out.docx", force=True)
    messages = [str(item.message) for item in caught]
    assert any(message.startswith("citation.unresolved: \\citep{k1}") for message in messages)
    assert any(message.startswith("citation.unresolved: \\cite{k2}") for message in messages)
    assert any(message.startswith("citation.unsupported_command: \\citet ") for message in messages)
    assert not [message for message in messages if "code" in message]


@pytest.mark.xfail(
    strict=True,
    reason=(
        "Legacy no-template md2docx has no bibliography input and prints citation tokens "
        "verbatim, but convert() still returns a clean loss report. Fixing it needs "
        "api._legacy_docx or the md2docx launcher."
    ),
)
def test_markdown_to_docx_without_template_reports_unresolved_citations(tmp_path: Path) -> None:
    source = tmp_path / "in.md"
    source.write_text("# Title\n\nText cites\\citep{k1}.\n", encoding="utf-8")
    output = tmp_path / "out.docx"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert(source, output, force=True)
    text = "\n".join(paragraph.text for paragraph in Document(str(output)).paragraphs)
    reported = any("citation" in item.code for item in result.loss_report.diagnostics)
    assert "\\citep{" not in text or reported


def test_column_alignment_parser_is_shared() -> None:
    assert latex_adapter._parse_column_alignments is parse_column_alignments
    assert converter._parse_column_alignments is parse_column_alignments


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ("lcr", ("left", "center", "right")),
        ("|l|c|r|", ("left", "center", "right")),
        ("l p{3cm} r", ("left", "right")),
        ("@{}l>{\\bfseries}c<{x}r@{}", ("left", "center", "right")),
        # Characterizes main @1b7630d: both former copies returned these values.
        ("m{2cm}b[t]{1cm}l", ("center", "left")),
        ("*{3}{c}", ("center",)),
        ("!{\\vrule}l", ("left",)),
        ("", ()),
    ],
)
def test_column_alignment_parser_behaviour(spec: str, expected: tuple[str, ...]) -> None:
    assert parse_column_alignments(spec) == expected
