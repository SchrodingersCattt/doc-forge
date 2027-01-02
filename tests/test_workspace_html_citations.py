"""Scientific HTML citations without a Word template or DOCX stage."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from docx import Document
from lxml import html

from docforge.bibliography.resolver import plan_citation_keys
from docforge.compile import BuildRequest, PlanningError, compile_targets, load_spec, plan_build
from docforge.data import DataRegistry, candidate_lock, write_lock, write_registry


def _workspace(root: Path, inheritance: str) -> None:
    write_registry(root, DataRegistry())
    write_lock(root, candidate_lock(root, DataRegistry()))
    (root / "main.md").write_text(
        "# Results\n\nSee \\cite{alpha,beta,gamma}.\n\nThen \\cite{alpha}.\n",
        encoding="utf-8",
    )
    (root / "si.md").write_text(
        "# Supplement\n\nSee \\cite{alpha} and \\cite{delta}.\n\n"
        "Inherited \\mainref{gamma} and local \\cite{delta}.\n",
        encoding="utf-8",
    )
    (root / "refs.json").write_text(json.dumps({
        "alpha": "Alpha reference.",
        "beta": "Beta reference.",
        "gamma": "Gamma reference.",
        "delta": "Delta reference.",
    }), encoding="utf-8")
    (root / "metadata.md").write_text("# TITLE\n\nSynthetic study\n\n# AUTHORS\n\nA. Person\n", encoding="utf-8")
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [
            {"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]},
            {
                "id": "si", "source": {"format": "markdown", "inputs": ["si.md"], "citations_from": "main"},
                "outputs": ["html"], "depends_on": ["main"],
            },
        ],
        "policy": {
            "compile": {"backends": {"scientific-html": {
                "bibliography": "refs.json",
                "metadata": "metadata.md",
                "citation_format": "bracketed",
                "citation_inheritance": inheritance,
            }}},
            "scientific": {},
        },
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")


def _page(directory: Path, name: str):
    return html.fromstring((directory / name).read_bytes())


def test_command_inheritance_keeps_mainref_and_s_sequence(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _workspace(root, "command")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    assert [build.output_format for build in result.plan.builds] == ["html", "html"]
    assert "docx" not in result.pipeline.report.lower()
    output = result.manifest.parent
    assert not list(output.rglob("*.docx"))
    main = _page(output, "main.html")
    si = _page(output, "si.html")
    assert main.xpath("//header/h1")[0].text == "Synthetic study"
    assert main.xpath("//header/p[@class='df-authors']")[0].text == "A. Person"
    assert "See [1–3]." in main.xpath("//p[starts-with(., 'See')]")[0].text_content()
    alpha = main.xpath("//a[text()='1']")[0]
    assert alpha.get("href").startswith("#")
    target = main.get_element_by_id(alpha.get("href")[1:])
    assert "Alpha reference." in target.text_content()
    assert "See [S1] and [S2]." in si.text_content()
    inherited = si.xpath("//p[starts-with(., 'Inherited')]")[0]
    assert inherited.text_content() == "Inherited [3] and local [S2]."
    local = inherited.xpath(".//a[text()='S2']")[0]
    assert "Delta reference." in si.get_element_by_id(local.get("href")[1:]).text_content()
    shared = inherited.xpath(".//a[text()='3']")[0]
    assert shared.get("href").startswith("main.html#")
    assert "Gamma reference." in main.get_element_by_id(shared.get("href").split("#", 1)[1]).text_content()


def test_same_key_keeps_mainref_and_local_numbers(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    write_registry(root, DataRegistry())
    write_lock(root, candidate_lock(root, DataRegistry()))
    (root / "main.md").write_text("# Results\n\nSee \\cite{alpha,beta,smith}.\n", encoding="utf-8")
    (root / "si.md").write_text(
        "# Supplement\n\nPrevious work \\mainref{smith}.\n\nAdditional discussion \\cite{smith}.\n",
        encoding="utf-8",
    )
    (root / "refs.json").write_text(json.dumps({
        "alpha": "Alpha reference.",
        "beta": "Beta reference.",
        "smith": "Smith reference.",
    }), encoding="utf-8")
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [
            {"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]},
            {
                "id": "si",
                "source": {"format": "markdown", "inputs": ["si.md"], "citations_from": "main"},
                "outputs": ["html"],
                "depends_on": ["main"],
            },
        ],
        "policy": {"compile": {"backends": {"scientific-html": {
            "bibliography": "refs.json", "citation_format": "bracketed", "citation_inheritance": "command",
        }}}, "scientific": {}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    assert [(build.target, build.output_format) for build in result.plan.builds if build.writes_citations] == [
        ("main", "html"), ("si", "html"),
    ]
    si = _page(result.manifest.parent, "si.html")
    inherited = si.xpath("//p[starts-with(., 'Previous')]")[0]
    local = si.xpath("//p[starts-with(., 'Additional')]")[0]
    assert inherited.text_content() == "Previous work [3]."
    assert local.text_content() == "Additional discussion [S1]."
    assert inherited.xpath(".//a")[0].get("href").startswith("main.html#")
    assert local.xpath(".//a")[0].get("href").startswith("#")
    assert "Smith reference." in si.get_element_by_id(local.xpath(".//a")[0].get("href")[1:]).text_content()


def test_html_and_docx_keep_one_citation_producer(tmp_path: Path) -> None:
    from docx import Document

    root = tmp_path / "study"
    root.mkdir()
    write_registry(root, DataRegistry())
    write_lock(root, candidate_lock(root, DataRegistry()))
    (root / "main.md").write_text("# Results\n\nSee \\cite{alpha}.\n", encoding="utf-8")
    (root / "refs.json").write_text(json.dumps({"alpha": "Alpha reference."}), encoding="utf-8")
    (root / "metadata.md").write_text("# TITLE\n\nSynthetic study\n", encoding="utf-8")
    Document().save(root / "template.docx")
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{
            "id": "main",
            "source": {"format": "markdown", "inputs": ["main.md"]},
            "outputs": ["docx", "html"],
        }],
        "policy": {
            "compile": {"backends": {
                "markdown-docx": {
                    "template": "template.docx", "metadata": "metadata.md", "bibliography": "refs.json",
                    "citation_format": "bracketed",
                },
                "scientific-html": {
                    "bibliography": "refs.json", "metadata": "metadata.md", "citation_format": "bracketed",
                },
            }},
            "scientific": {},
        },
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("docx", "html"), strict=True))
    assert result.success, result.pipeline.report
    writers = [build.output_format for build in result.plan.builds if build.writes_citations]
    assert writers == ["docx"]
    page = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert "[1]" in page
    assert page.count("Alpha reference.") == 1
    assert "Synthetic study" in html.fromstring(page.encode()).xpath("string(//body)")
    assert (result.manifest.parent / "main.citations.json").is_file()

    spec["policy"]["compile"]["backends"]["scientific-html"] = {}
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    inherited = compile_targets(root, load_spec(root), BuildRequest(formats=("docx", "html"), strict=True))
    assert inherited.success, inherited.pipeline.report
    assert (inherited.manifest.parent / "main.html").read_text(encoding="utf-8").count("Alpha reference.") == 1


def test_continue_inheritance_extends_the_main_sequence(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _workspace(root, "continue")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    output = result.manifest.parent
    si = _page(output, "si.html")
    text = si.xpath("//p[starts-with(., 'Inherited')]")[0].text_content()
    assert text == "Inherited [3] and local [4]."
    link = si.xpath("//a[text()='4']")[0]
    assert "Delta reference." in si.get_element_by_id(link.get("href")[1:]).text_content()
    shared = si.xpath("//a[text()='1']")[0]
    assert shared.get("href").startswith("main.html#")


def test_missing_citation_is_strict_and_preserves_the_previous_release(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _workspace(root, "command")
    out = tmp_path / "dist"
    first = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True), output_dir=out)
    assert first.success and first.pipeline.publication_status == "published"
    published = (out / "main.html").read_bytes()
    (root / "main.md").write_text("# Results\n\nSee \\cite{missing}.\n", encoding="utf-8")
    second = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True), output_dir=out)
    assert not second.success
    assert any(item.code == "workspace.citation_missing" for item in second.pipeline.diagnostics)
    assert (out / "main.html").read_bytes() == published
    draft = compile_targets(
        root, load_spec(root), BuildRequest(formats=("html",), strict=False, publish=False),
        output_dir=tmp_path / "draft",
    )
    assert draft.success, draft.pipeline.report
    assert any(item.code == "workspace.citation_missing" for item in draft.pipeline.diagnostics)
    draft_page = (draft.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert "Missing bibliography entries: missing" in draft_page


@pytest.mark.parametrize("citations_from", ["main", None])
def test_cross_format_citation_inheritance_is_rejected(tmp_path: Path, citations_from: str | None) -> None:
    root = tmp_path / "study"
    root.mkdir()
    write_registry(root, DataRegistry())
    write_lock(root, candidate_lock(root, DataRegistry()))
    (root / "main.md").write_text("# Results\n\nSee \\cite{alpha}.\n", encoding="utf-8")
    (root / "si.md").write_text("# Supplement\n\nSee \\cite{alpha}.\n", encoding="utf-8")
    (root / "refs.json").write_text(json.dumps({"alpha": "Alpha reference."}), encoding="utf-8")
    (root / "metadata.md").write_text("# TITLE\n\nSynthetic study\n", encoding="utf-8")
    Document().save(root / "template.docx")
    source: dict = {"format": "markdown", "inputs": ["si.md"]}
    if citations_from is not None:
        source["citations_from"] = citations_from
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [
            {"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["docx", "html"]},
            {"id": "si", "source": source, "outputs": ["html"], "depends_on": ["main"]},
        ],
        "policy": {"compile": {"backends": {
            "markdown-docx": {
                "template": "template.docx", "metadata": "metadata.md", "bibliography": "refs.json",
            },
            "scientific-html": {"bibliography": "refs.json", "citation_format": "bracketed"},
        }}, "scientific": {}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    with pytest.raises(PlanningError, match="not inherited across output formats"):
        plan_build(load_spec(root), BuildRequest(), workspace=root)


def test_shared_plan_matches_command_and_continue_modes() -> None:
    entries = {key: f"{key} reference." for key in ("alpha", "beta", "gamma", "delta")}
    base = {"alpha": 1, "beta": 2, "gamma": 3}
    cited = (("alpha", False), ("delta", False), ("gamma", True))
    _, command, inherited = plan_citation_keys(cited, entries, base, inheritance="command")
    assert command["alpha"] == "S1" and command["delta"] == "S2" and command["gamma"] == 3
    assert inherited["gamma"] == 3 and "alpha" not in inherited
    _, continued, _kept = plan_citation_keys(cited, entries, base, inheritance="continue")
    assert continued == {"alpha": 1, "delta": 4, "gamma": 3}
