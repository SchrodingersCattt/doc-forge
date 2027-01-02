"""Regression coverage for the renderer, inspector, and publication gate."""

from __future__ import annotations

import base64
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest
from lxml import html as lxml_html

from docforge.api import read
from docforge.cli import main
from docforge.contracts import digest_bytes
from docforge.html import check_html_contract, render_document, render_resource_page, render_source, write_html
from docforge.publish import VerificationError
from docforge.semantic import BlockNode, InlineNode, SemanticDocument, text_node

FIXTURES = Path(__file__).parent / "fixtures" / "html"
FIRST = digest_bytes(b"first")
SECOND = digest_bytes(b"second")
REF = f"data:sample@{FIRST}#/value"
OCCURRENCE = "occurrence:main/marked"


def _document(*blocks: BlockNode) -> SemanticDocument:
    return SemanticDocument(blocks=blocks)


def _inline(ref: str, occurrence: str = "") -> InlineNode:
    attrs = {"df-ref": ref}
    if occurrence:
        attrs["df-occurrence"] = occurrence
    return InlineNode("span", text="Measurement", attrs=attrs)


def _sample(inspection=None):
    document = _document(BlockNode("p1", "paragraph", inlines=(_inline(REF, OCCURRENCE),)))
    return render_document(document, document_id="main", inspection=inspection)


def _codes(source) -> set[str]:
    return {item.code for item in check_html_contract(source).diagnostics}


def _metadata_with(result, update) -> str:
    node = lxml_html.fromstring(result.html).get_element_by_id("df-metadata")
    metadata = json.loads(node.text)
    update(metadata)
    return result.html.replace(node.text, json.dumps(metadata), 1)


def test_pinned_fragments_and_standalone_panels_must_match() -> None:
    first, second = (f"figure:curve@{version}" for version in (FIRST, SECOND))
    panel = f"figure:curve/a@{FIRST}"
    fragment = f'<svg><g class="df-panel" data-df-ref="{panel}"/></svg>'
    document = _document(
        BlockNode("f1", "figure", attrs={"df-ref": first + "#plot"}),
        BlockNode("f2", "figure", attrs={"df-ref": second}),
    )
    inspection = {"resources": {ref: {"state": "current"} for ref in (first, second, panel)}}
    result = render_document(document, document_id="main", inspection=inspection, fragments={first: fragment, "figure:curve": fragment})
    assert [item.code for item in result.errors] == ["html.figure_fragment_missing"]
    root = lxml_html.fromstring(result.html)
    assert root.get_element_by_id("df-b-f1").xpath(".//svg//g[@data-df-ref=$ref]", ref=panel)
    assert not root.get_element_by_id("df-b-f2").xpath(".//svg")

    wrong = render_resource_page(fragment, ref=second, inspection=inspection)
    assert [item.code for item in wrong.errors] == ["html.figure_fragment_mismatch"]
    right = render_resource_page(fragment, ref=first, inspection=inspection)
    assert check_html_contract(right.html).ok
    assert "html.contract.figure_fragment_mismatch" in _codes(
        right.html.replace(f'data-df-ref="{panel}"', f'data-df-ref="figure:curve/a@{SECOND}"')
    )


@pytest.mark.parametrize("nested", [False, True])
def test_table_rows_and_caption_keep_their_handles(nested: bool) -> None:
    row = BlockNode("r1", "table_row", attrs={"df-ref": "data:row"}, children=(BlockNode("c1", "table_cell"),))
    table = BlockNode("t1", "table", attrs={"df-ref": "data:table"}, children=(row,))
    caption = BlockNode("cap", "caption", attrs={"kind": "table", "df-ref": "claim:caption"}, inlines=(text_node("Values"),))
    blocks = (BlockNode("q1", "quote", children=(table, caption)),) if nested else (table, caption)
    result = render_document(_document(*blocks), document_id="main")
    root = lxml_html.fromstring(result.html)
    assert root.xpath("//table[@data-df-ref='data:table']/tbody/tr[@data-df-ref='data:row']")
    assert root.xpath("//table/caption[@data-df-ref='claim:caption']")
    assert check_html_contract(result.html).ok


def test_present_but_empty_references_are_diagnosed() -> None:
    result = render_document(_document(
        BlockNode("p1", "paragraph", attrs={"df-ref": ""}, inlines=(_inline(""),)),
    ), document_id="main")
    fragment = render_resource_page('<svg><g data-df-ref=""/></svg>', ref="figure:curve")
    assert [item.code for item in result.errors] == ["html.invalid_handle"] * 2
    assert [item.code for item in fragment.errors] == ["html.invalid_handle"]


@pytest.mark.parametrize("section", ["resources", "occurrences"])
def test_current_markup_cannot_override_stale_metadata(tmp_path: Path, section: str) -> None:
    inspection = {"resources": {REF: {"state": "current"}}}
    key = REF if section == "resources" else OCCURRENCE
    inspection.setdefault(section, {})[key] = {"state": "stale"}
    result = _sample(inspection)
    output = tmp_path / "page.html"
    published = write_html(result, output)
    before = {file.name: file.read_bytes() for file in (output, published.checksum)}
    anchor = f'data-df-occurrence="{OCCURRENCE}"'
    edited = replace(result, html=result.html.replace(
        f'{anchor} data-df-state="stale"', f'{anchor} data-df-state="current"',
    ))
    with pytest.raises(VerificationError) as caught:
        write_html(edited, output, force=True)
    assert {item.code for item in caught.value.diagnostics} == {"html.contract.unverified_state"}
    assert {file.name: file.read_bytes() for file in tmp_path.iterdir()} == before


@pytest.mark.parametrize("key", ["snapshot", "resources", "occurrences", "relations", "build"])
def test_metadata_requires_every_fixed_section(key: str) -> None:
    assert "html.contract.metadata" in _codes(_metadata_with(_sample(), lambda meta: meta.pop(key)))


@pytest.mark.parametrize("update", [
    {"snapshot": "not-a-digest"},
    {"source_revision": None},
    {"resources": {REF: {"value": float("nan")}}},
    {"resources": {REF: {"state": "maybe"}}},
    {"resources": {REF: {"upstream": ["missing-prefix"]}}},
    {"resources": {REF: {"record": {"serial": 9007199254740993}}}},
])
def test_existing_page_requires_strict_metadata(update: dict) -> None:
    assert "html.contract.metadata" in _codes(_metadata_with(_sample(), lambda meta: meta.update(update)))


def test_exact_inspector_values_refuse_unsafe_integers_and_accept_decimal_text() -> None:
    with pytest.raises(ValueError, match=r"record\.identifiers\[0\]"):
        _sample({"resources": {REF: {"record": {"identifiers": [9007199254740993]}}}})
    result = _sample({"resources": {REF: {"record": {"identifiers": ["9007199254740993", 9007199254740991]}}}})
    assert check_html_contract(result.html).ok


def test_fragment_metadata_never_publishes_machine_paths() -> None:
    path = "C:/Users/example/source.csv"
    fragment = f'<svg><g id="panel" data-source="{path}" data-label="series"/></svg>'
    result = render_resource_page(fragment, ref="figure:curve")
    root = lxml_html.fromstring(result.html)
    panel = root.get_element_by_id("df-resource:panel")
    assert panel.get("data-source") is None and panel.get("data-label") == "series"
    assert "html.fragment_removed" in {item.code for item in result.diagnostics}
    assert check_html_contract(result.html).ok
    edited = result.html.replace('data-label="series"', f'data-source="{path}"')
    assert "html.contract.absolute_path" in _codes(edited)


def test_trusted_inspector_and_its_startup_elements_are_required() -> None:
    result = _sample()
    scripts = lxml_html.fromstring(result.html).xpath("//script[not(@type)]")
    assert len(scripts) == 1
    assert "html.contract.inspector" in _codes(result.html.replace(f"<script>{scripts[0].text}</script>", ""))
    assert "html.contract.inspector" in _codes(result.html.replace('id="df-inspector-body"', 'id="other-body"'))
    assert "html.contract.csp" in _codes(result.html.replace("default-src 'none';", "default-src 'none'; script-src-elem 'none';"))


def test_large_offline_page_preserves_the_exact_inspector() -> None:
    result = _sample()
    padded = result.html.replace(
        "<script>", ("<p>" + "x" * 10_000 + "</p>") * 1000 + "<script>", 1
    )
    assert check_html_contract(padded).ok
    tampered = padded.replace("<script>", "<script>/* changed */", 1)
    assert {"html.contract.inspector", "html.contract.csp"} <= _codes(tampered)
    with_active_content = padded.replace("</body>", '<iframe src="https://example.invalid/"></iframe></body>')
    assert "html.contract.active_content" in _codes(with_active_content)


@pytest.mark.parametrize(("extension", "manuscript"), [
    ("md", "# Example\n\n![Image](fig/dot.png)\n"),
    ("tex", "\\begin{document}\n\\begin{figure}\n\\includegraphics{fig/dot.png}\n\\caption{Image}\n\\end{figure}\n\\end{document}\n"),
])
def test_cli_publishes_an_offline_image_and_source_revision(tmp_path: Path, extension: str, manuscript: str) -> None:
    source = tmp_path / "source" / f"paper.{extension}"
    picture = source.parent / "fig" / "dot.png"
    picture.parent.mkdir(parents=True)
    payload = (FIXTURES / "dot.png").read_bytes()
    picture.write_bytes(payload)
    source.write_text(manuscript, encoding="utf-8")
    destination = tmp_path / "site" / "paper.html"
    assert main(["html", str(source), "-o", str(destination)]) == 0
    root = lxml_html.parse(str(destination)).getroot()
    image, = root.xpath("//figure//img/@src")
    assert image.startswith("data:image/png;base64,") and base64.b64decode(image.split(",", 1)[1]) == payload
    assert root.xpath("//figure[starts-with(@data-df-source, $name)]", name=source.name)
    first = json.loads(root.get_element_by_id("df-metadata").text)["source_revision"]
    assert first == f"sha256:{read(source).source.sha256}"
    source.write_text(manuscript + "\n", encoding="utf-8")
    rerender = render_source(source, inspection={"snapshot": SECOND})
    assert rerender.metadata["source_revision"] != first
    assert rerender.metadata["snapshot"] == SECOND
    picture.unlink()
    assert main(["html", "--check", str(destination)]) == 0


def test_relative_image_is_verified_when_a_page_is_written(tmp_path: Path) -> None:
    result = render_document(_document(BlockNode("f1", "figure", attrs={"path": "dot.png"})), document_id="main")
    output = tmp_path / "page.html"
    with pytest.raises(VerificationError) as caught:
        write_html(result, output)
    assert "html.contract.image" in {item.code for item in caught.value.diagnostics}
    shutil.copyfile(FIXTURES / "dot.png", tmp_path / "dot.png")
    assert write_html(result, output).report.ok
    (tmp_path / "dot.png").unlink()
    assert "html.contract.image" in _codes(output)


def test_second_staging_allocation_failure_cleans_up_the_first(tmp_path: Path, monkeypatch) -> None:
    from docforge.html import write as writing

    stage = writing.staging_path

    def fail_checksum(path: Path) -> Path:
        if path.suffix == ".sha256":
            raise OSError("staging unavailable")
        return stage(path)

    monkeypatch.setattr(writing, "staging_path", fail_checksum)
    with pytest.raises(OSError, match="staging unavailable"):
        write_html(_sample(), tmp_path / "page.html")
    assert not list(tmp_path.iterdir())

def test_inspector_upstream_uses_whole_resource_state_and_exact_text() -> None:
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required to exercise the inspector")
    source = "data:summary"
    extras = {f"data:extra-{i}": {"state": "current", "label": f"Observation {i}"} for i in range(1, 9)}
    whole = REF.partition("#")[0]
    document = _document(BlockNode("p1", "paragraph", inlines=(_inline(source), _inline(REF, OCCURRENCE))))
    result = render_document(document, document_id="main", inspection={
        "resources": {
            source: {"state": "current", "label": "Derived measurement",
                     "value": {"value": "12.6", "unit": "cm"}, "upstream": [REF, *extras],
                     "producer": {"title": "Combine samples", "summary": "Reduce the input series.",
                                  "stage": "analysis", "code": ["reduce.py"]}},
            REF: {"state": "current", "label": "Primary sample", "value": {"value": "2.6", "unit": "cm"},
                  "record": {"serial": "9007199254740993"},
                  "upstream": ["data:archive"]},
            whole: {"state": "stale"},
            "data:archive": {"state": "current", "label": "Archive input", "upstream": [source],
                             "value": "Local source | SHA-256 " + "b" * 64},
            **extras,
        },
        "occurrences": {OCCURRENCE: {"state": "unavailable"}},
    })
    root = lxml_html.fromstring(result.html)
    payload = {
        "script": root.xpath("//script[not(@type)]")[0].text,
        "metadata": root.get_element_by_id("df-metadata").text,
        "handles": [dict(element.attrib) for element in root.xpath("//*[@data-df-ref]")],
    }
    subprocess.run([node, str(FIXTURES / "inspector.cjs")], input=json.dumps(payload), text=True, check=True)


@pytest.mark.parametrize("part", ["", "/panel/series"])
def test_nested_whole_figure_and_series_must_match_the_pinned_version(part: str) -> None:
    enclosing = f"figure:curve@{FIRST}"
    correct = f"figure:curve{part}@{FIRST}"
    wrong = f"figure:curve{part}@{SECOND}"
    svg = (
        f'<svg><g data-df-ref="figure:curve/panel@{FIRST}">'
        f'<circle id="item" data-df-ref="{correct}"/></g></svg>'
    )
    data = {"resources": {key: {"state": "current"} for key in (enclosing, correct, wrong)}}
    good = render_resource_page(svg, ref=enclosing, inspection=data)
    assert check_html_contract(good.html).ok
    root = lxml_html.fromstring(good.html)
    assert root.get_element_by_id("df-resource:item").get("data-df-ref") == correct
    role = 'data-df-state="current" tabindex="0" role="button"'
    changed = good.html.replace(f'data-df-ref="{correct}" {role}', f'data-df-ref="{wrong}" {role}')
    assert "html.contract.figure_fragment_mismatch" in _codes(changed)

    wrong_svg = svg.replace(f'id="item" data-df-ref="{correct}"', f'id="item" data-df-ref="{wrong}"')
    document = _document(BlockNode("f1", "figure", attrs={"df-ref": enclosing}))
    embedded = render_document(document, document_id="main", inspection=data, fragments={enclosing: wrong_svg})
    standalone = render_resource_page(wrong_svg, ref=enclosing, inspection=data)
    for result in (embedded, standalone):
        assert [item.code for item in result.errors] == ["html.figure_fragment_mismatch"]
        assert not lxml_html.fromstring(result.html).xpath("//svg")


def test_pinned_metadata_cannot_assert_a_different_version() -> None:
    resources = {REF: {"version": FIRST, "state": "current", "value": 1.5}}
    result = _sample({"resources": resources})
    assert check_html_contract(result.html).ok
    resources[REF]["version"] = SECOND
    with pytest.raises(ValueError, match="version disagrees with the pinned version"):
        _sample({"resources": resources})
    edited = _metadata_with(result, lambda meta: meta.update(resources=resources))
    assert "html.contract.metadata" in _codes(edited)


def test_source_and_staged_raster_bytes_must_really_decode(tmp_path: Path) -> None:
    payload = (FIXTURES / "dot.png").read_bytes()
    truncated = base64.b64encode(payload[:8]).decode("ascii")

    source = tmp_path / "paper.md"
    source.write_text("![Figure](plot.png)\n", encoding="utf-8")
    image = tmp_path / "plot.png"
    image.write_bytes(payload[:8])
    result = render_source(source)
    assert [item.code for item in result.errors] == ["html.image_unavailable"]
    target = tmp_path / "paper.html"
    assert main(["html", str(source), "-o", str(target)]) == 1
    assert not target.exists()

    image.write_bytes(payload)
    rendered = render_source(source)
    assert check_html_contract(rendered.html).ok
    good_uri, = lxml_html.fromstring(rendered.html).xpath("//img/@src")
    write_html(rendered, target)
    before = target.read_bytes()
    damaged = replace(rendered, html=rendered.html.replace(good_uri, f"data:image/png;base64,{truncated}"))
    with pytest.raises(VerificationError) as caught:
        write_html(damaged, target, force=True)
    assert "html.contract.image" in {item.code for item in caught.value.diagnostics}
    assert target.read_bytes() == before
    assert "html.contract.image" in _codes(rendered.html.replace(good_uri, good_uri.replace("image/png", "image/jpeg")))


def test_fragment_raster_validation_runs_before_embedding() -> None:
    invalid = "data:image/png;base64,iVBORw0KGgo="
    result = render_resource_page(f'<svg><image href="{invalid}"/></svg>', ref="figure:curve")
    assert [item.code for item in result.errors] == ["html.image_unavailable"]
    assert not lxml_html.fromstring(result.html).xpath("//svg")
