"""One citation-command table across the semantic readers and legacy renderers."""

from __future__ import annotations

import warnings
from dataclasses import replace
from pathlib import Path

import pytest
from docx import Document
from docx.oxml.ns import qn

from docforge import convert, read, write
from docforge.adapters import latex as latex_adapter
from docforge.adapters.inlines import (
    citation_keys,
    parse_latex_inlines,
    parse_markdown_inlines,
    write_latex_inlines,
    write_markdown_inlines,
)
from docforge.adapters.protocol import ConversionError, is_loss
from docforge.latex_syntax import (
    CITATION_COMMANDS,
    CITATION_RE,
    parse_column_alignments,
    unsupported_citation_commands,
)
from docforge.markdown.citations import CITATION_RE as MARKDOWN_CITATION_RE
from docforge.markdown.citations import CitationStyle, replace_citations
from docforge.semantic import InlineNode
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


def _tex_without_bibliography(body: str) -> str:
    return "\\begin{document}\n\\section*{Intro}\n" + body + "\n\\end{document}\n"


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


def _losses(result) -> dict[str, list[dict]]:
    found: dict[str, list[dict]] = {}
    for item in result.loss_report.diagnostics:
        if is_loss(item):
            found.setdefault(item.code, []).append(dict(item.details))
    return found


def test_markdown_to_docx_without_template_reports_unresolved_citations(tmp_path: Path) -> None:
    source = tmp_path / "in.md"
    source.write_text("# Title\n\nText cites\\citep{k1} and \\mainref{k2}.\n", encoding="utf-8")
    output = tmp_path / "out.docx"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert(source, output, force=True)
    text = "\n".join(paragraph.text for paragraph in Document(str(output)).paragraphs)
    assert "\\citep{k1}" in text
    unresolved = _losses(result)["citation.unresolved"]
    assert [item["token"] for item in unresolved] == ["\\citep{k1}", "\\mainref{k2}"]
    assert all(item["category"] == "loss" for item in unresolved)


def test_loss_policy_error_refuses_unresolved_markdown_citation(tmp_path: Path) -> None:
    source = tmp_path / "in.md"
    source.write_text("# Title\n\nText cites\\cite{k1}.\n", encoding="utf-8")
    output = tmp_path / "out.docx"
    with pytest.raises(ConversionError) as caught:
        convert(source, output, force=True, loss_policy="error")
    assert caught.value.code == "LOSS_POLICY"
    assert [item.code for item in caught.value.diagnostics] == ["citation.unresolved"]
    assert not output.exists()


def test_semantic_write_to_docx_reports_unresolved_citation(tmp_path: Path) -> None:
    source = tmp_path / "in.tex"
    source.write_text(_tex(r"Text cites\mainref{KeyA}."), encoding="utf-8")
    loaded = read(source)
    edited = replace(loaded.document, metadata=replace(loaded.document.metadata, title="Edited"))
    output = tmp_path / "out.docx"
    with pytest.raises(ConversionError) as caught:
        write(edited, output, force=True, loss_policy="error")
    assert "citation.unresolved" in {item.code for item in caught.value.diagnostics}
    assert not output.exists()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = write(edited, output, force=True)
    assert output.exists()
    assert [item["token"] for item in _losses(result)["citation.unresolved"]] == ["\\mainref{KeyA}"]


def test_tex_to_docx_reports_keys_missing_from_bibliography(tmp_path: Path) -> None:
    source = tmp_path / "in.tex"
    source.write_text(_tex_without_bibliography(r"Text cites\cite{KeyA} and \citep{Missing}."), encoding="utf-8")
    bib = tmp_path / "ref.bib"
    bib.write_text("@article{KeyA,\n  author = {Alpha, A.},\n  title = {First},\n  year = {2020}\n}\n", encoding="utf-8")
    output = tmp_path / "out.docx"
    with pytest.raises(ConversionError) as caught:
        convert(source, output, force=True, bib=bib, loss_policy="error")
    assert [item.details["key"] for item in caught.value.diagnostics] == ["Missing"]
    assert not output.exists()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert(source, output, force=True, bib=bib)
    assert [item["key"] for item in _losses(result)["citation.unresolved"]] == ["Missing"]


def test_tex_to_docx_with_complete_bibliography_reports_no_citation_loss(tmp_path: Path) -> None:
    source = tmp_path / "in.tex"
    source.write_text(_tex_without_bibliography(r"Text cites\cite{KeyA}."), encoding="utf-8")
    bib = tmp_path / "ref.bib"
    bib.write_text("@article{KeyA,\n  author = {Alpha, A.},\n  title = {First},\n  year = {2020}\n}\n", encoding="utf-8")
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert(source, tmp_path / "out.docx", force=True, bib=bib, loss_policy="error")
    assert not [item for item in result.loss_report.diagnostics if item.code.startswith("citation.")]


def test_tex_to_docx_unsupported_citation_command_blocks_error_policy(tmp_path: Path) -> None:
    source = tmp_path / "in.tex"
    source.write_text(_tex(r"Text by \citet{KeyA}."), encoding="utf-8")
    with pytest.raises(ConversionError) as caught:
        convert(source, tmp_path / "out.docx", force=True, loss_policy="error")
    assert "latex.unsupported_command" in {item.code for item in caught.value.diagnostics}


_SI_BIB = "".join(
    f"@article{{{key},\n  author = {{Alpha, A.}},\n  title = {{Title}},\n  year = {{2020}}\n}}\n"
    for key in ("KeyA", "KeyB")
)


def _main_and_si(tmp_path: Path, si_body: str, main_body: str = r"Text cites\cite{KeyA}.") -> tuple[Path, Path, Path]:
    main = tmp_path / "main.tex"
    main.write_text(_tex_without_bibliography(main_body), encoding="utf-8")
    si = tmp_path / "si.tex"
    si.write_text(_tex_without_bibliography(si_body), encoding="utf-8")
    bib = tmp_path / "ref.bib"
    bib.write_text(_SI_BIB, encoding="utf-8")
    return main, si, bib


@pytest.mark.parametrize(
    ("target", "si_body", "main_body"),
    [
        ("main", r"Text cites\cite{Missing}.", r"Text cites\cite{KeyA}."),
        ("si", r"Text cites\mainref{KeyA}.", r"Text cites\cite{KeyA}."),
        ("si", r"Text cites\cite{KeyB}.", r"Text cites\cite{KeyA}."),
        # The SI output does not contain the main text, so its losses do not apply.
        ("si", r"Text cites\cite{KeyB}.", r"Text by \citet{KeyA}."),
    ],
)
def test_tex_to_docx_strict_publishes_resolved_citations_for_each_target(
    tmp_path: Path, target: str, si_body: str, main_body: str,
) -> None:
    main, si, bib = _main_and_si(tmp_path, si_body, main_body)
    output = tmp_path / "out.docx"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert(main, output, force=True, si=si, bib=bib, target=target, loss_policy="error")
    assert output.exists()
    assert not [item for item in result.loss_report.diagnostics if is_loss(item)]


@pytest.mark.parametrize(
    ("si_body", "code", "detail"),
    [
        (r"Text cites\cite{Missing}.", "citation.unresolved", ("key", "Missing")),
        # convert passes no inherited main-text numbers, so tex2docx lists a
        # \mainref key only when it is in the bibliography.
        (r"Text cites\mainref{Missing}.", "citation.unresolved", ("key", "Missing")),
        (r"Text by \citet{KeyB}.", "latex.unsupported_command", ("command", "citet")),
    ],
)
def test_tex_to_docx_strict_refuses_si_citation_losses(
    tmp_path: Path, si_body: str, code: str, detail: tuple[str, str],
) -> None:
    main, si, bib = _main_and_si(tmp_path, si_body)
    output = tmp_path / "si.docx"
    with pytest.raises(ConversionError) as caught:
        convert(main, output, force=True, si=si, bib=bib, target="si", loss_policy="error")
    assert caught.value.code == "LOSS_POLICY"
    found = [item for item in caught.value.diagnostics if item.code == code]
    assert [item.details.get(detail[0]) for item in found] == [detail[1]]
    assert not output.exists()


def test_tex_to_docx_warn_publishes_and_reports_si_missing_key(tmp_path: Path) -> None:
    main, si, bib = _main_and_si(tmp_path, r"Text cites\cite{KeyB} and \cite{Missing}.")
    output = tmp_path / "si.docx"
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        result = convert(main, output, force=True, si=si, bib=bib, target="si", loss_policy="warn")
    assert output.exists()
    assert [item["key"] for item in _losses(result)["citation.unresolved"]] == ["Missing"]


def test_markdown_reader_reports_unsupported_citation_commands(tmp_path: Path) -> None:
    source = tmp_path / "in.md"
    source.write_text(
        "# Title \\citeauthor{h}\n\nText \\citet{a}, \\citep[p.~5]{b}, and `\\citet{code}`.\n\n"
        "- Item \\parencite{c}\n",
        encoding="utf-8",
    )
    result = read(source)
    commands = [
        item.details["command"] for item in result.diagnostics if item.code == "citation.unsupported_command"
    ]
    assert commands == ["citeauthor", "citet", "citep", "parencite"]
    assert all(is_loss(item) for item in result.diagnostics if item.code == "citation.unsupported_command")
    with pytest.raises(ConversionError):
        convert(source, tmp_path / "out.tex", force=True, loss_policy="error")
    warned = convert(source, tmp_path / "out.tex", force=True)
    assert "citation.unsupported_command" in _losses(warned)


@pytest.mark.parametrize(
    ("text", "command"),
    [(r"\cite{a,b}", "cite"), (r"\citep{a}", "citep"), (r"\mainref{a}", "mainref")],
)
def test_both_readers_record_the_citation_command(text: str, command: str) -> None:
    for nodes in (parse_markdown_inlines(text), parse_latex_inlines(text)):
        (node,) = nodes
        assert node.kind == "citation"
        assert node.attr("command") == command
    assert write_markdown_inlines(parse_latex_inlines(text)) == text
    assert write_latex_inlines(parse_markdown_inlines(text)) == text


def test_citation_without_command_attr_writes_cite() -> None:
    node = InlineNode("citation", attrs=(("keys", "a"),))
    assert write_markdown_inlines((node,)) == r"\cite{a}"
    assert write_latex_inlines((node,)) == r"\cite{a}"


def test_semantic_validation_rejects_unknown_citation_command(tmp_path: Path) -> None:
    source = tmp_path / "in.md"
    source.write_text("# Title\n\nText \\cite{a}.\n", encoding="utf-8")
    document = read(source).document
    paragraph = next(block for block in document.blocks if block.kind == "paragraph")
    bad = InlineNode("citation", attrs=(("command", "citet"), ("keys", "a")))
    broken = replace(paragraph, inlines=paragraph.inlines + (bad,))
    document = replace(document, blocks=tuple(broken if block is paragraph else block for block in document.blocks))
    assert any("unsupported command citet" in error for error in document.validate())
    with pytest.raises(ConversionError) as caught:
        write(document, tmp_path / "out.tex", force=True)
    assert caught.value.code == "SEMANTIC_INVALID"


_MIXED = r"Text \cite{a}, \citep{b}, and \mainref{c}; then \mainref{a,b}."


def test_markdown_to_latex_to_markdown_keeps_citation_commands(tmp_path: Path) -> None:
    source = tmp_path / "in.md"
    source.write_text("# Title\n\n" + _MIXED + "\n", encoding="utf-8")
    convert(source, tmp_path / "mid.tex", force=True)
    tex = (tmp_path / "mid.tex").read_text(encoding="utf-8")
    assert _MIXED in tex
    assert r"\providecommand{\mainref}[1]{\cite{#1}}" in tex
    assert r"\providecommand{\citep}[1]{\cite{#1}}" in tex
    convert(tmp_path / "mid.tex", tmp_path / "back.md", force=True)
    assert _MIXED in (tmp_path / "back.md").read_text(encoding="utf-8")


def test_latex_to_markdown_to_latex_keeps_citation_commands(tmp_path: Path) -> None:
    source = tmp_path / "in.tex"
    source.write_text(_tex(_MIXED), encoding="utf-8")
    convert(source, tmp_path / "mid.md", force=True)
    assert _MIXED in (tmp_path / "mid.md").read_text(encoding="utf-8")
    convert(tmp_path / "mid.md", tmp_path / "back.tex", force=True)
    back = read(tmp_path / "back.tex")
    paragraph = next(block for block in back.document.blocks if block.kind == "paragraph")
    commands = [node.attr("command") for node in paragraph.inlines if node.kind == "citation"]
    assert commands == ["cite", "citep", "mainref", "mainref"]
    assert _MIXED in (tmp_path / "back.tex").read_text(encoding="utf-8")


def test_inherited_numbers_apply_only_to_mainref_like_tex2docx(tmp_path: Path) -> None:
    text = r"Text \mainref{KeyA} and \cite{KeyA} and \citep{KeyB}."
    rendered = replace_citations(
        text, {"KeyA": "S1", "KeyB": "S2"}, CitationStyle.BRACKETED, inherited={"KeyA": 1},
    )
    assert rendered == "Text [1] and [S1] and [S2]."
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        document = latex_to_docx(
            _tex("Main."), _tex(text), bib=BIB, output=tmp_path / "si.docx", target="si",
            inherited_citations={"KeyA": 1}, citation_prefix="S",
        )
    assert _superscript_hyperlink_texts(document) == ["1", "S1", "S2"]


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
