"""LaTeX tabular alignment and table-caption write-back (issue #80)."""

from __future__ import annotations

import zipfile
from pathlib import Path
from xml.etree import ElementTree as ET

from docx import Document
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn

from docforge import convert, read
from docforge.adapters.markdown import render_latex, render_markdown
from docforge.cli import main as cli_main

W_NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}

IONS_TABLE = r"""
\begin{table}
\caption{Ions}
\begin{tabular}{lr}
ion & charge \\
Na & +1 \\
\end{tabular}
\end{table}
"""

BARE_TABULAR = r"""
\begin{tabular}{lr}
ion & charge \\
Na & +1 \\
\end{tabular}
"""

LCR_TABLE = r"""
\begin{table}
\caption{Three}
\begin{tabular}{lcr}
a & b & c \\
1 & 2 & 3 \\
\end{tabular}
\end{table}
"""

CAPTION_AFTER = r"""
\begin{table}
\begin{tabular}{lr}
ion & charge \\
Na & +1 \\
\end{tabular}
\caption{Ions after}
\end{table}
"""

TABLE_STAR = r"""
\begin{table*}
\caption{Wide}
\begin{tabular}{lr}
ion & charge \\
Na & +1 \\
\end{tabular}
\end{table*}
"""

EMPTY_CELLS = r"""
\begin{table}
\caption{Empty}
\begin{tabular}{lr}
ion & charge \\
 &  \\
\end{tabular}
\end{table}
"""


def _cell_alignments(table_block) -> list[list[str]]:
    rows = []
    for row in table_block.children:
        if row.kind != "table_row":
            continue
        rows.append([cell.attr("alignment") for cell in row.children])
    return rows


def _docx_w_jc(path: Path) -> list[list[str | None]]:
    with zipfile.ZipFile(path) as archive:
        root = ET.fromstring(archive.read("word/document.xml"))
    tables = []
    for tbl in root.findall(".//w:tbl", W_NS):
        table_rows = []
        for tr in tbl.findall("w:tr", W_NS):
            row = []
            for tc in tr.findall("w:tc", W_NS):
                paragraph = tc.find("w:p", W_NS)
                jc = None
                if paragraph is not None:
                    p_pr = paragraph.find("w:pPr", W_NS)
                    if p_pr is not None:
                        node = p_pr.find("w:jc", W_NS)
                        if node is not None:
                            jc = node.get(qn("w:val"))
                row.append(jc)
            table_rows.append(row)
        tables.append(table_rows)
    return tables


def _write(tmp_path: Path, name: str, text: str) -> Path:
    path = tmp_path / name
    path.write_text(text.strip() + "\n", encoding="utf-8")
    return path


def test_semantic_read_stores_lr_alignment_and_caption(tmp_path: Path) -> None:
    source = _write(tmp_path, "ions.tex", IONS_TABLE)
    loaded = read(source)
    table = next(block for block in loaded.document.blocks if block.kind == "table")
    assert _cell_alignments(table) == [["left", "right"], ["left", "right"]]
    caption = next(block for block in loaded.document.blocks if block.kind == "caption")
    assert caption.attr("kind") == "table"
    assert caption.plain() == "Ions"


def test_render_latex_keeps_lr_colspec_and_caption(tmp_path: Path) -> None:
    source = _write(tmp_path, "ions.tex", IONS_TABLE)
    loaded = read(source)
    tex = render_latex(loaded.document)
    assert r"\begin{tabular}{lr}" in tex
    assert r"\caption{Ions}" in tex
    assert r"\begin{table}" in tex and r"\end{table}" in tex
    assert "\n\nIons\n" not in tex


def test_api_and_cli_docx_use_left_right_w_jc(tmp_path: Path) -> None:
    source = _write(tmp_path, "ions.tex", IONS_TABLE)
    api_out = tmp_path / "api.docx"
    convert(source, api_out, force=True)
    assert len(Document(api_out).tables) == 1
    assert _docx_w_jc(api_out) == [[["left", "right"], ["left", "right"]]]
    body = "\n".join(paragraph.text for paragraph in Document(api_out).paragraphs)
    assert "Ions" in body
    assert "Table 1. Ions" in body

    cli_out = tmp_path / "cli.docx"
    assert cli_main(["tex2docx", str(source), "-o", str(cli_out), "--force"]) == 0
    assert _docx_w_jc(cli_out) == [[["left", "right"], ["left", "right"]]]
    api_table = Document(api_out).tables[0]
    cli_table = Document(cli_out).tables[0]
    assert [
        [cell.paragraphs[0].alignment for cell in row.cells] for row in api_table.rows
    ] == [
        [cell.paragraphs[0].alignment for cell in row.cells] for row in cli_table.rows
    ]
    assert api_table.rows[0].cells[0].paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.LEFT
    assert api_table.rows[0].cells[1].paragraphs[0].alignment == WD_ALIGN_PARAGRAPH.RIGHT


def test_bare_tabular_legacy_emits_w_tbl_with_alignments(tmp_path: Path) -> None:
    """Choice A: bare tabular has the same DOCX table parity as a wrapped table."""

    source = _write(tmp_path, "bare.tex", BARE_TABULAR)
    loaded = read(source)
    table = next(block for block in loaded.document.blocks if block.kind == "table")
    assert _cell_alignments(table) == [["left", "right"], ["left", "right"]]

    output = tmp_path / "bare.docx"
    convert(source, output, force=True)
    document = Document(output)
    assert len(document.tables) == 1
    assert _docx_w_jc(output) == [[["left", "right"], ["left", "right"]]]


def test_markdown_pipe_alignment_still_round_trips(tmp_path: Path) -> None:
    source = tmp_path / "pipes.md"
    source.write_text("| Left | Right |\n| :--- | ---: |\n| Na | +1 |\n", encoding="utf-8")
    loaded = read(source)
    table = next(block for block in loaded.document.blocks if block.kind == "table")
    assert _cell_alignments(table) == [["left", "right"], ["left", "right"]]
    markdown = render_markdown(loaded.document)
    assert "| :--- | ---: |" in markdown

    output = tmp_path / "pipes.docx"
    convert(source, output, force=True)
    assert _docx_w_jc(output) == [[["left", "right"], ["left", "right"]]]


def test_lcr_caption_after_table_star_and_empty_cells(tmp_path: Path) -> None:
    lcr = read(_write(tmp_path, "lcr.tex", LCR_TABLE))
    table = next(block for block in lcr.document.blocks if block.kind == "table")
    assert _cell_alignments(table) == [["left", "center", "right"], ["left", "center", "right"]]
    tex = render_latex(lcr.document)
    assert r"\begin{tabular}{lcr}" in tex
    assert r"\caption{Three}" in tex

    after = read(_write(tmp_path, "after.tex", CAPTION_AFTER))
    assert any(block.kind == "caption" and block.plain() == "Ions after" for block in after.document.blocks)
    assert r"\caption{Ions after}" in render_latex(after.document)

    starred = read(_write(tmp_path, "star.tex", TABLE_STAR))
    assert any(block.kind == "table" for block in starred.document.blocks)
    assert any(block.kind == "caption" and block.plain() == "Wide" for block in starred.document.blocks)
    out = tmp_path / "star.docx"
    convert(_write(tmp_path, "star2.tex", TABLE_STAR), out, force=True)
    assert len(Document(out).tables) == 1
    assert _docx_w_jc(out) == [[["left", "right"], ["left", "right"]]]

    empty = read(_write(tmp_path, "empty.tex", EMPTY_CELLS))
    table = next(block for block in empty.document.blocks if block.kind == "table")
    assert len(table.children) >= 1
    assert _cell_alignments(table)[0] == ["left", "right"]


def test_vertical_rules_in_colspec_are_ignored(tmp_path: Path) -> None:
    source = _write(
        tmp_path,
        "rules.tex",
        r"""
\begin{tabular}{|l|r|}
ion & charge \\
Na & +1 \\
\end{tabular}
""",
    )
    loaded = read(source)
    table = next(block for block in loaded.document.blocks if block.kind == "table")
    assert _cell_alignments(table) == [["left", "right"], ["left", "right"]]
    assert r"\begin{tabular}{lr}" in render_latex(loaded.document)

def test_tabularx_is_not_treated_as_bare_tabular(tmp_path: Path) -> None:
    """tabularx is not a tabular/tabular* environment; do not emit w:tbl or fail validation."""

    source = _write(
        tmp_path,
        "tabularx.tex",
        r"""
\begin{tabularx}{\textwidth}{lr}
ion & charge \\
Na & +1 \\
\end{tabularx}
""",
    )
    output = tmp_path / "tabularx.docx"
    convert(source, output, force=True)
    document = Document(output)
    assert len(document.tables) == 0
    assert _docx_w_jc(output) == []
