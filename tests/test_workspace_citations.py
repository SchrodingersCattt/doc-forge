"""Citation handoff from template-backed Word to scientific HTML."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from docx import Document
from lxml import html

from docforge.adapters.inlines import parse_markdown_inlines
from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.data import DataRegistry, candidate_lock, write_lock, write_registry
from docforge.semantic import BlockNode, SemanticDocument
from docforge.workspace.backends import _apply_citation_map


def _citation_workspace(root: Path, citation_format: str, template_superscript: bool) -> None:
    (root / "main.md").write_text(
        "# Results\n\n"
        r"Initial \cite{alpha,beta,gamma,main-only}." "\n\n"
        r"Cluster \citep{gamma,alpha}   \cite{beta}\cite{alpha} onward." "\n\n"
        "| Study |\n| --- |\n"
        r"| Reports **earlier \cite{gamma} \citep{alpha}**. |" "\n",
        encoding="utf-8",
    )
    (root / "si.md").write_text(
        "# Supplement\n\n"
        r"Initial \cite{alpha,delta}." "\n\n"
        r"Cluster \citep{delta,alpha}  \mainref{gamma,alpha}\mainref{beta}"
        r" onward \mainref{alpha} then \citep{alpha} and \mainref{delta}." "\n",
        encoding="utf-8",
    )
    (root / "refs.json").write_text(
        json.dumps({key: f"Reference {key}. Journal. 2024." for key in ("alpha", "beta", "gamma", "delta", "main-only")}),
        encoding="utf-8",
    )
    (root / "metadata.md").write_text("# TITLE\n\nSynthetic study\n", encoding="utf-8")
    template = Document()
    template.add_paragraph("Sample body.")
    if template_superscript:
        template.add_paragraph().add_run("1–3").font.superscript = True
    template.save(root / "template.docx")
    registry = DataRegistry()
    write_registry(root, registry)
    write_lock(root, candidate_lock(root, registry))
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [
            {"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["docx", "html"]},
            {
                "id": "si", "source": {"format": "markdown", "inputs": ["si.md"]},
                "outputs": ["docx", "html"], "depends_on": ["main"],
            },
        ],
        "policy": {
            "compile": {"backends": {"markdown-docx": {
                "template": "template.docx", "metadata": "metadata.md", "bibliography": "refs.json",
                "citation_format": citation_format,
            }}},
            "scientific": {},
        },
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")


@pytest.mark.parametrize(
    ("citation_format", "template_superscript", "resolved_format"),
    [
        ("template", False, "bracketed"),
        ("template", True, "superscript"),
        ("superscript-bracketed", False, "superscript-bracketed"),
    ],
)
def test_main_and_supplement_citations_match_in_word_and_html(
    tmp_path: Path, citation_format: str, template_superscript: bool, resolved_format: str,
) -> None:
    _citation_workspace(tmp_path, citation_format, template_superscript)
    result = compile_targets(tmp_path, load_spec(tmp_path), BuildRequest(strict=True))
    assert result.success, result.pipeline.report
    output = result.manifest.parent
    superscript = resolved_format.startswith("superscript")
    brackets = resolved_format != "superscript"
    space = "" if superscript else " "

    def visible(label: str) -> str:
        return f"[{label}]" if brackets else label

    expected = {
        "main": (
            f"Cluster{space}{visible('1–3')} onward.",
            [visible("1–3")],
        ),
        "si": (
            f"Cluster{space}{visible('1–3,S1–S2')} onward{space}{visible('1')}"
            f" then{space}{visible('S1')} and{space}{visible('S2')}.",
            [visible(value) for value in ("1–3,S1–S2", "1", "S1", "S2")],
        ),
    }
    for target, (text, labels) in expected.items():
        page = html.fromstring((output / f"{target}.html").read_bytes())
        html_paragraph, = page.xpath("//p[starts-with(., 'Cluster')]")
        native = Document(output / f"{target}.docx")
        native_paragraph = next(p for p in native.paragraphs if p.text.startswith("Cluster"))
        assert html_paragraph.text_content() == native_paragraph.text == text
        expected_superscripts = labels if superscript else []
        assert html_paragraph.xpath(".//sup/text()") == expected_superscripts
        assert [run.text for run in native_paragraph.runs if run.font.superscript] == expected_superscripts
        record = json.loads((output / f"{target}.citations.json").read_text(encoding="utf-8"))
        assert record["citation_format"] == resolved_format
        assert record["inherited_citation_map"] == ({"alpha": 1, "beta": 2, "gamma": 3} if target == "si" else {})
        assert record["citation_map"]["alpha"] == ("S1" if target == "si" else 1)
        if target == "main":
            html_cell, = page.xpath("//table//td")
            native_cell = native.tables[0].cell(1, 0)
            assert html_cell.text_content() == native_cell.text == f"Reports earlier{space}{visible('1,3')}."
            assert html_cell.xpath(".//strong//sup/text()") == ([visible("1,3")] if superscript else [])


def test_html_accepts_older_portable_citation_records(tmp_path: Path) -> None:
    sidecar = tmp_path / "si.citations.json"
    sidecar.write_text(json.dumps({
        "schema": "docforge.compile.citations.v1", "citation_map": {"alpha": 1, "beta": 2, "extra": "S1"},
    }), encoding="utf-8")
    stage = SimpleNamespace(inputs={"si.citations": sidecar}, artifact_path=lambda path: path)
    context = SimpleNamespace(target="si", stage=stage)
    document = SemanticDocument(blocks=(BlockNode(
        id="p", kind="paragraph", inlines=parse_markdown_inlines(r"See \mainref{beta,alpha} \cite{extra}."),
    ),))
    rendered = _apply_citation_map(document, context, "template")
    assert rendered.blocks[0].plain() == "See [1–2,S1]."
    rendered = _apply_citation_map(document, context, "superscript")
    assert rendered.blocks[0].plain() == "See1–2,S1."
    assert [node.text for node in rendered.blocks[0].inlines if node.kind == "superscript"] == ["1–2,S1"]
