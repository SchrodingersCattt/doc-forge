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
    assert negative.xpath(".//mo")[0].text == "−"
    assert negative.xpath(".//mn")[0].text == "1.5"
    sub = _math("x_{i}")
    assert sub.xpath(".//msub/mi")[0].text == "x"
    assert sub.xpath(".//msub//mi")[-1].text == "i"
    uncertainty = _math(r"1.2 \pm 0.03")
    assert [node.text for node in uncertainty.xpath(".//mn")] == ["1.2", "0.03"]
    assert "±" in [node.text for node in uncertainty.xpath(".//mo")]
    power = _math("x^12")
    assert power.xpath(".//msup/mn")[0].text == "1"
    assert power.xpath(".//mrow/mn")[-1].text == "2"
    product = _math("ab_i")
    assert product.xpath(".//mrow/mi")[0].text == "a"
    assert product.xpath(".//msub/mi")[0].text == "b"
    assert product.xpath(".//mi[@mathvariant='bold']") == []
    bold = _math(r"\mathbf{x}")
    assert bold.xpath(".//mi[@mathvariant='bold']")[0].text == "x"
    assert typeset_math(r"\notacommand{x}") is None


def test_page_typesets_supported_math_and_reports_the_rest() -> None:
    document = SemanticDocument(blocks=(
        BlockNode("p", "paragraph", inlines=(text_node("Value "),) + parse_markdown_inlines(
            r"$-1.5$ and $x_{i}$ and $1.2 \pm 0.03$."
        )),
        BlockNode("bad", "math", attrs={"tex": r"\notacommand{x}", "display": "true"}),
    ))
    result = render_document(document, document_id="main")
    assert result.ok, [item.message for item in result.errors]
    root = html.fromstring(result.html)
    assert root.xpath("//mo[text()='−']") and root.xpath("//mn[text()='1.5']")
    assert root.xpath("//msub")
    assert root.xpath("//mo[text()='±']")
    assert "Unsupported formula shown as source." in root.text_content()
    assert r"\notacommand{x}" in root.text_content()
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
    labels = {node.get("data-df-occurrence"): node.text_content().replace("\u2212", "-") for node in handles}
    assert labels["occurrence:main/energy"] == "-1.25"
    assert labels["occurrence:main/sigma"] == "0.03"
    assert all(node.get("data-df-state") == "current" for node in handles)
    assert "E=-1.25" in page.xpath("//*[@data-tex]")[0].get("data-tex").replace(" ", "")
    metadata = json.loads(page.get_element_by_id("df-metadata").text)
    energy = metadata["occurrences"]["occurrence:main/energy"]
    sigma = metadata["occurrences"]["occurrence:main/sigma"]
    assert energy["source_revision"] == sigma["source_revision"]
    assert str(metadata["resources"][energy["ref"]]["value"]["value"]) == "-1.25"
    renderer = result.plan.scientific.toolchain["math_renderer"]
    assert renderer["available"] is True
    assert renderer["katex"] == "0.16.25"
    assert renderer["node"]
    assert renderer["katex_sha256"] and renderer["bridge_sha256"]


def test_fraction_and_phantom_are_not_a_flattened_scalar() -> None:
    from docforge.html.typeset import bind_math_spans

    fraction = typeset_math(r"x=\frac12")
    assert fraction is not None
    missing = bind_math_spans(fraction, r"x=\frac12", [{"span": "12"}])
    assert [item["span"] for item in missing] == ["12"]
    assert all("data-bind" not in element.attrs for element in fraction.iter())
    hidden = typeset_math(r"\phantom{12}")
    assert hidden is not None
    missing = bind_math_spans(hidden, r"\phantom{12}", [{"span": "12"}])
    assert [item["span"] for item in missing] == ["12"]
    number = typeset_math("-1.25")
    assert number is not None
    assert bind_math_spans(number, "-1.25", [{"span": "-1.25"}]) == []


def test_overlapping_spans_do_not_nest_handles() -> None:
    from docforge.html.typeset import bind_math_spans

    math = typeset_math("-1.25")
    assert math is not None
    spans = [{"span": "-1.25"}, {"span": "1.25"}]
    missing = bind_math_spans(math, "-1.25", spans)
    assert [item["span"] for item in missing] == ["1.25"]
    bound = [element for element in math.iter() if "data-bind" in element.attrs]
    assert len(bound) == 1
    assert bound[0].text_content().replace("\u2212", "-") == "-1.25"

    def nests(node, inside: bool = False) -> bool:
        here = "data-bind" in node.attrs
        if here and inside:
            return True
        return any(nests(child, inside or here) for child in node.children if isinstance(child, type(node)))

    assert not nests(math)
    pair = typeset_math(r"-1.25 \pm 0.03")
    assert pair is not None
    assert bind_math_spans(pair, r"-1.25 \pm 0.03", [{"span": "-1.25"}, {"span": "0.03"}]) == []


def test_fraction_span_is_not_a_current_handle(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    with recorded_run(root, id="fit") as run:
        run.write_json("fit", "fit.json", {"value": 12})
    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "main.md").write_text(
        "Ratio $x=\\frac12$ {{df ratio data:fit#/value span=\"12\"}} here.\n",
        encoding="utf-8",
    )
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": ["data:fit#/value"]}}}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    refused = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert not refused.success
    assert any(item.code == "binding.math_unrendered" for item in refused.pipeline.diagnostics)


def test_formula_span_must_match_the_formatted_value(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    with recorded_run(root, id="fit") as run:
        run.write_json("fit", "fit.json", {"energy": {"value": -1.5, "unit": "eV"}})
    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "main.md").write_text(
        "The fit is $E=-1.25$ {{df energy data:fit#/energy decimals=2 span=\"-1.25\"}} in the text.\n",
        encoding="utf-8",
    )
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": ["data:fit#/energy"]}}}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    refused = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert not refused.success
    assert any(item.code == "binding.math_mismatch" for item in refused.pipeline.diagnostics)
    draft = compile_targets(
        root, load_spec(root), BuildRequest(formats=("html",), strict=False, publish=False),
        output_dir=tmp_path / "draft",
    )
    assert draft.success, draft.pipeline.report
    page = html.fromstring((draft.manifest.parent / "main.html").read_bytes())
    assert "Formula span does not match the formatted evidence." in page.text_content()
    assert page.xpath("//*[@data-df-occurrence='occurrence:main/energy' and @data-df-state='current']") == []
    metadata = json.loads(page.get_element_by_id("df-metadata").text)
    assert metadata["occurrences"]["occurrence:main/energy"]["state"] == "unavailable"


def test_trailing_zero_does_not_match_a_shorter_formatted_value(tmp_path: Path) -> None:
    root = tmp_path / "study"
    root.mkdir()
    with recorded_run(root, id="fit") as run:
        run.write_json("fit", "fit.json", {"width": {"value": 1.2, "unit": "mm"}})
    write_lock(root, candidate_lock(root, read_registry(root)))
    (root / "main.md").write_text(
        "Width $1.20$ {{df width data:fit#/width unit=false span=\"1.20\"}} mm.\n",
        encoding="utf-8",
    )
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "markdown", "inputs": ["main.md"]}, "outputs": ["html"]}],
        "policy": {"scientific": {"targets": {"main": {"public_evidence": ["data:fit#/width"]}}}, "compile": {"backends": {}}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    refused = compile_targets(root, load_spec(root), BuildRequest(formats=("html",), strict=True))
    assert not refused.success
    assert any(item.code == "binding.math_mismatch" for item in refused.pipeline.diagnostics)
