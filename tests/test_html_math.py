"""Offline MathML for a fixed TeX subset, including explicit formula spans."""

from __future__ import annotations

import json
from pathlib import Path

from lxml import html

from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.data import candidate_lock, read_registry, recorded_run, write_lock
from docforge.adapters.inlines import parse_markdown_inlines
from docforge.html import render_document
from docforge.html.markup import serialize
from docforge.html.typeset import typeset_math
from docforge.semantic import BlockNode, SemanticDocument, text_node


def _math(tex: str):
    rendered = typeset_math(tex)
    assert rendered is not None
    return html.fromstring(f"<div>{serialize(rendered)}</div>")


def test_supported_math_sets_signs_subscripts_and_uncertainty() -> None:
    negative = _math("-1.5")
    assert negative.xpath(".//mn")[0].text == "-1.5"
    sub = _math("x_{i}")
    assert sub.xpath(".//msub/mi")[0].text == "x"
    assert sub.xpath(".//msub//mi")[-1].text == "i"
    uncertainty = _math(r"1.2 \pm 0.03")
    assert [node.text for node in uncertainty.xpath(".//mn")] == ["1.2", "0.03"]
    assert uncertainty.xpath(".//mo")[0].text == "±"
    assert typeset_math(r"\begin{align} a &= b \end{align}") is None


def test_page_typesets_supported_math_and_reports_the_rest() -> None:
    document = SemanticDocument(blocks=(
        BlockNode("p", "paragraph", inlines=(text_node("Value "),) + parse_markdown_inlines(
            r"$-1.5$ and $x_{i}$ and $1.2 \pm 0.03$."
        )),
        BlockNode("bad", "math", attrs={"tex": r"\begin{align} a &= b \end{align}", "display": "true"}),
    ))
    result = render_document(document, document_id="main")
    assert result.ok, [item.message for item in result.errors]
    root = html.fromstring(result.html)
    assert root.xpath("//mn[text()='-1.5']")
    assert root.xpath("//msub")
    assert root.xpath("//mo[text()='±']")
    assert "Unsupported formula shown as source." in root.text_content()
    assert r"\begin{align} a &= b \end{align}" in root.text_content()
    assert not root.xpath("//script[@src] | //link[@href]")
    assert "http:" not in result.html.split("<article", 1)[-1]
    assert "cdn" not in result.html.lower()


def test_keyboard_handles_open_two_formula_spans(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    with recorded_run(root, id="fit") as run:
        run.write_json("fit", "fit.json", {
            "energy": {"value": -1.25, "unit": "eV", "uncertainty": 0.03},
            "sigma": {"value": 0.03, "unit": "eV"},
        })
    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "main.md").write_text(
        "The fit is $E=-1.25\\pm 0.03$"
        " {{df energy data:fit#/energy decimals=2 span=\"-1.25\"}}"
        " {{df sigma data:fit#/sigma decimals=2 span=\"0.03\"}}"
        " in the text.\n",
        encoding="utf-8",
    )
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": [
            "data:fit#/energy", "data:fit#/sigma",
        ]}}}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    result = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    page = html.fromstring((result.manifest.parent / "main.html").read_bytes())
    handles = page.xpath("//*[@data-df-ref and @role='button' and @tabindex='0']")
    labels = {node.get("data-df-occurrence"): node.text_content() for node in handles}
    assert labels["occurrence:main/energy"] == "-1.25"
    assert labels["occurrence:main/sigma"] == "0.03"
    assert "E=-1.25" in page.xpath("//*[@data-tex]")[0].get("data-tex").replace(" ", "")
    metadata = json.loads(page.get_element_by_id("df-metadata").text)
    energy = metadata["occurrences"]["occurrence:main/energy"]
    sigma = metadata["occurrences"]["occurrence:main/sigma"]
    assert energy["source_revision"] == sigma["source_revision"]
    assert str(metadata["resources"][energy["ref"]]["value"]["value"]) == "-1.25"
