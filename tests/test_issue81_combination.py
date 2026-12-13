"""Cross-check the scientific HTML slices on one merged tree.

The four drafts stay separate. This module is the temporary combination
check: ordered Markdown, HTML citations, formula spans and lineage have to
agree in the shared workspace, renderer and inspector.
"""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path

from PIL import Image
from docx import Document
from lxml import html

from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.data import DataRegistry, candidate_lock, read_registry, recorded_run, write_lock, write_registry


def _png(path: Path, color: tuple[int, int, int]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (4, 4), color).save(path)


def _compile(root: Path, documents: list[dict], scientific: dict, backends: dict, **request):
    try:
        registry = read_registry(root)
    except FileNotFoundError:
        registry = DataRegistry()
        write_registry(root, registry)
    write_lock(root, candidate_lock(root, registry))
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": documents,
        "policy": {"scientific": scientific, "compile": {"backends": backends}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    return compile_targets(root, load_spec(root), BuildRequest(**request))


def test_ordered_html_combines_citations_formula_and_lineage(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    _png(root / "main" / "figure 1.png", (10, 20, 30))
    _png(root / "si" / "figure 1.png", (200, 10, 10))
    with recorded_run(root, id="read", parameters={
        "source": "private/unpublished.csv",
        "comment": "Internal experimental results",
    }) as run:
        run.write_json("obs", "obs.json", {"value": -1.25, "unit": "eV"})
    with recorded_run(root, id="derive") as run:
        run.input("data:obs")
        run.write_json("fit", "fit.json", {"energy": {"value": -1.25, "unit": "eV"}})
    (root / "refs.json").write_text(json.dumps({
        "alpha": "Alpha reference.",
        "beta": "Beta reference.",
        "smith": "Smith reference.",
    }), encoding="utf-8")
    (root / "main" / "a.md").write_text(
        "# Main\n\n"
        "See \\cite{alpha,beta,smith}.\n\n"
        "Energy {{df prose data:fit#/energy decimals=2}}.\n\n"
        "| Quantity | Value |\n| --- | --- |\n"
        "| Energy | {{df cell data:fit#/energy decimals=2}} |\n\n"
        "The fit is $E=-1.25$ {{df formula data:fit#/energy decimals=2 span=\"-1.25\"}} in the text.\n\n"
        "![Main](figure 1.png)\n",
        encoding="utf-8",
    )
    (root / "si" / "b.md").write_text(
        "# Supplement\n\n"
        "Previous work \\mainref{smith}.\n\n"
        "Additional discussion \\cite{smith}.\n\n"
        "![Supplement](figure 1.png)\n",
        encoding="utf-8",
    )
    public = ["data:fit", "data:fit#/energy", "data:obs"]
    result = _compile(
        root,
        [
            {"id": "main", "source": {"format": "markdown", "inputs": ["main/a.md"]}, "outputs": ["html"]},
            {
                "id": "si",
                "source": {"format": "markdown", "inputs": ["si/b.md"], "citations_from": "main"},
                "outputs": ["html"],
                "depends_on": ["main"],
            },
        ],
        {"targets": {"main": {"public_evidence": public}, "si": {"public_evidence": public}}},
        {"scientific-html": {"bibliography": "refs.json", "citation_format": "bracketed", "citation_inheritance": "command"}},
        formats=("html",),
        strict=True,
    )
    assert result.success, result.pipeline.report
    assert [build.output_format for build in result.plan.builds] == ["html", "html"]
    assert [(build.target, build.output_format) for build in result.plan.builds if build.writes_citations] == [
        ("main", "html"), ("si", "html"),
    ]
    output = result.manifest.parent
    assert not list(output.rglob("*.docx"))
    page = html.fromstring((output / "main.html").read_bytes())
    colors = []
    for src in page.xpath("//img/@src"):
        colors.append(Image.open(BytesIO(__import__("base64").b64decode(src.split(",", 1)[1]))).getpixel((0, 0))[:3])
    assert colors == [(10, 20, 30)]
    si = html.fromstring((output / "si.html").read_bytes())
    si_colors = []
    for src in si.xpath("//img/@src"):
        si_colors.append(Image.open(BytesIO(__import__("base64").b64decode(src.split(",", 1)[1]))).getpixel((0, 0))[:3])
    assert si_colors == [(200, 10, 10)]
    inherited = si.xpath("//p[starts-with(., 'Previous')]")[0]
    local = si.xpath("//p[starts-with(., 'Additional')]")[0]
    assert inherited.text_content() == "Previous work [3]."
    assert local.text_content() == "Additional discussion [S1]."
    assert inherited.xpath(".//a")[0].get("href").startswith("main.html#")
    meta = json.loads(page.get_element_by_id("df-metadata").text)
    prose = meta["occurrences"]["occurrence:main/prose"]["ref"]
    cell = meta["occurrences"]["occurrence:main/cell"]["ref"]
    formula = meta["occurrences"]["occurrence:main/formula"]["ref"]
    assert prose == cell == formula
    handle = page.xpath("//*[@data-df-occurrence='occurrence:main/formula']")[0]
    assert handle.get("data-df-state") == "current"
    assert handle.text_content().replace("\u2212", "-") == "-1.25"
    assert page.xpath("//math")
    text = (output / "main.html").read_text(encoding="utf-8")
    assert "private/unpublished.csv" not in text
    assert "Internal experimental results" not in text
    assert "script src" not in text
    upstream = [
        item for key, entry in meta["resources"].items()
        if key.startswith("data:fit@") for item in entry.get("upstream", [])
    ]
    assert any(item.startswith("data:obs@") for item in upstream)


def test_html_and_docx_keep_a_single_citation_producer(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    (root / "main.md").write_text("# Results\n\nSee \\cite{alpha}.\n", encoding="utf-8")
    (root / "refs.json").write_text(json.dumps({"alpha": "Alpha reference."}), encoding="utf-8")
    (root / "metadata.md").write_text("# TITLE\n\nSynthetic study\n", encoding="utf-8")
    Document().save(root / "template.docx")
    result = _compile(
        root,
        [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["docx", "html"]}],
        {"targets": {"main": {}}},
        {
            "markdown-docx": {
                "template": "template.docx", "metadata": "metadata.md", "bibliography": "refs.json",
                "citation_format": "bracketed",
            },
            "scientific-html": {"bibliography": "refs.json", "citation_format": "bracketed"},
        },
        formats=("docx", "html"),
        strict=True,
    )
    assert result.success, result.pipeline.report
    assert [build.output_format for build in result.plan.builds if build.writes_citations] == ["docx"]
    assert "[1]" in (result.manifest.parent / "main.html").read_text(encoding="utf-8")
