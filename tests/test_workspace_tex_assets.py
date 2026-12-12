"""Shared scientific TeX graphics through the actual HTML and Word builds."""

from __future__ import annotations

import json
from base64 import b64decode
from pathlib import Path
from zipfile import ZipFile

import pytest
from docx import Document
from lxml import html
from PIL import Image

from docforge.compile import BuildRequest, PlanningError, compile_targets, load_spec, run_plan
from docforge.contracts import digest_bytes
from docforge.data import DataRegistry, candidate_lock, read_registry, recorded_run, write_lock, write_registry
from docforge.workspace import preview


def _declare(
    root: Path, source: str, *, figures: dict[str, str] | None = None,
    public_evidence: tuple[str, ...] = ("data:points",), required: tuple[str, ...] = (),
) -> None:
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "main", "source": {"format": "latex", "main": source}, "outputs": ["docx", "html"]}],
        "policy": {"scientific": {"targets": {
            "main": {"figures": figures or {}, "public_evidence": public_evidence, "required": required},
        }}},
    }
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")


def _tex_source(path: Path, *graphic_names: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    graphics = "\n".join(r"\includegraphics[width=0.6\linewidth]{" + name + "}" for name in graphic_names)
    path.write_text(
        r"\documentclass{article}" "\n"
        r"\begin{document}" "\n"
        r"\section*{Results}" "\n\n"
        r"\begin{figure}" "\n"
        r"\centering" "\n"
        f"{graphics}\n"
        r"\caption{Observed points.}" "\n"
        r"\end{figure}" "\n"
        r"\end{document}" "\n",
        encoding="utf-8",
    )


def _png(path: Path, color: str) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (47, 29), color).save(path)
    return path.read_bytes()


@pytest.mark.parametrize(("source", "graphic", "resolved", "shadowed"), [
    ("main.tex", "ordinary.png", "ordinary.png", None),
    ("papers/main.tex", "../assets/ordinary.png", "assets/ordinary.png", None),
    ("papers/main.tex", "panels/ordinary.png", "papers/figures/panels/ordinary.png", "papers/panels/ordinary.png"),
])
def test_authored_tex_graphic_shares_exact_asset_in_word_html_and_preview(
    tmp_path: Path, source: str, graphic: str, resolved: str, shadowed: str | None,
) -> None:
    _tex_source(tmp_path / source, graphic)
    payload = _png(tmp_path / resolved, "red")
    if shadowed:
        _png(tmp_path / shadowed, "blue")
    registry = DataRegistry()
    write_registry(tmp_path, registry)
    write_lock(tmp_path, candidate_lock(tmp_path, registry))
    _declare(tmp_path, source)
    spec = load_spec(tmp_path)

    release = compile_targets(tmp_path, spec, BuildRequest(strict=True))
    draft = preview(tmp_path, spec, ("main",))
    for result in (release, draft):
        assert result.success, result.pipeline.report
        projection = result.plan.scientific.targets["main"]
        figure, = [block for block in projection.document.walk() if block.kind == "figure"]
        assert figure.attr("path") == resolved
        assert [(asset.path, asset.payload) for asset in projection.assets] == [(resolved, payload)]
        assert any(pin.path == resolved and pin.digest == digest_bytes(payload) for pin in result.plan.scientific.files)
        page = html.fromstring((result.manifest.parent / "main.html").read_bytes())
        image, = page.xpath("//figure/img/@src")
        assert image.startswith("data:image/png;base64,")
        assert b64decode(image.split(",", 1)[1]) == payload
        assert page.xpath("//figure/figcaption/text()") == ["Observed points."]

    docx = release.manifest.parent / "main.docx"
    assert len(Document(docx).inline_shapes) == 1
    with ZipFile(docx) as archive:
        assert [archive.read(name) for name in archive.namelist() if name.startswith("word/media/")] == [payload]


@pytest.mark.parametrize("include_second", [False, True])
def test_multi_graphic_tex_float_blocks_release_and_reports_preview(tmp_path: Path, include_second: bool) -> None:
    source = tmp_path / "main.tex"
    with recorded_run(tmp_path, id="observe") as run:
        run.write_table("points", "points.csv", [{"id": "a", "x": 1, "y": 2}, {"id": "b", "x": 2, "y": 3}], key=["id"])
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    panel = {"dataset": "data:points", "x": "x", "y": "y"}
    figures = {}
    for figure_id, panels in {
        "combined": [{"id": "dots", "kind": "scatter", **panel}, {"id": "curve", "kind": "line", **panel}],
        "second": [{"id": "curve", "kind": "line", **panel}],
    }.items():
        figure = {
            "schema": "docforge.figure.v1", "id": figure_id, "width_mm": 90, "height_mm": 55,
            "dpi": 150, "columns": len(panels), "panels": panels,
        }
        figures[figure_id] = f"{figure_id}.json"
        (tmp_path / figures[figure_id]).write_text(json.dumps(figure), encoding="utf-8")
    _declare(tmp_path, source.name, figures=figures)
    _tex_source(source, "docforge-figures/combined.png")
    spec = load_spec(tmp_path)

    release = compile_targets(tmp_path, spec, BuildRequest(strict=True))
    assert release.success, release.pipeline.report
    assert len(Document(release.manifest.parent / "main.docx").inline_shapes) == 1
    page = html.fromstring((release.manifest.parent / "main.html").read_bytes())
    assert len(page.xpath("//figure[starts-with(@data-df-ref, 'figure:combined@')]")) == 1
    for panel_name in ("dots", "curve"):
        assert len(page.xpath("//*[starts-with(@data-df-ref, $prefix)]", prefix=f"figure:combined/{panel_name}@")) == 1
    manifest = release.manifest.read_bytes()

    _tex_source(source, "docforge-figures/combined.png", "docforge-figures/second.png")
    if include_second:
        command = r"\includegraphics[width=0.6\linewidth]{docforge-figures/second.png}"
        (tmp_path / "more-graphics.tex").write_text(command, encoding="utf-8")
        source.write_text(source.read_text(encoding="utf-8").replace(command, r"\input{more-graphics}"), encoding="utf-8")
    for strict in (True, False):
        refused = compile_targets(tmp_path, spec, BuildRequest(strict=strict))
        assert not refused.success
        problem, = [item for item in refused.pipeline.diagnostics if item.code == "latex.figure_multiple_graphics"]
        assert problem.severity == "error"
        assert problem.details["graphics"] == 2 and problem.details["target"] == "main"
        assert "mixed-panel saved figure" in problem.message
        assert release.manifest.read_bytes() == manifest

    draft = preview(tmp_path, spec, ("main",))
    assert draft.success, draft.pipeline.report
    warning, = [item for item in draft.pipeline.diagnostics if item.code == "latex.figure_multiple_graphics"]
    assert warning.severity == "warning"
    page = html.fromstring((draft.manifest.parent / "main.html").read_bytes())
    assert len(page.xpath("//figure[starts-with(@data-df-ref, 'figure:combined@')]")) == 1
    assert not page.xpath("//figure[starts-with(@data-df-ref, 'figure:second@')]")
    assert page.xpath("//figure/figcaption/text()") == ["Observed points."]


def test_nested_tex_includes_share_resolved_figures_bindings_and_source_revision(tmp_path: Path) -> None:
    source = tmp_path / "paper" / "main.tex"
    source.parent.mkdir()
    source.write_text(
        r"\documentclass{article}" "\n"
        r"\begin{document}" "\n"
        r"% \input{unused-comment.tex}" "\n"
        r"\input{sections/results}" "\n\n"
        r"Canonical reading: \dfbind[decimals=1]{canonical-reading}{data:value#/reading}." "\n"
        r"\end{document}" "\n",
        encoding="utf-8",
    )
    (source.parent / "unused-comment.tex").write_text("\nCommented include must stay out of the output.\n", encoding="utf-8")
    fragment = source.parent / "sections" / "results.tex"
    fragment.parent.mkdir()
    fragment.write_text(r"\include{details}", encoding="utf-8")
    details = fragment.with_name("details.tex")
    details.write_text(
        r"Result: \dfbind[decimals=1]{reading}{data:value#/reading}." "\n\n"
        r"\begin{figure}" "\n"
        r"\includegraphics{../assets/photo.png}" "\n"
        r"\caption{Included figure.}" "\n"
        r"\end{figure}" "\n",
        encoding="utf-8",
    )
    payload = _png(tmp_path / "assets" / "photo.png", "red")
    with recorded_run(tmp_path, id="observe") as run:
        run.write_json("value", "value.json", {"reading": 2.5})
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    _declare(tmp_path, "paper/main.tex", public_evidence=("data:value#/reading",), required=("reading",))
    spec = load_spec(tmp_path)
    source_bytes = source.read_bytes()
    first_fragment_bytes = fragment.read_bytes()
    details_bytes = details.read_bytes()
    first = compile_targets(tmp_path, spec, BuildRequest(strict=True))
    draft = preview(tmp_path, spec, ("main",))
    for result in (first, draft):
        assert result.success, result.pipeline.report
        provenance = result.plan.scientific.stage_provenance("main")
        assert provenance["canonical_source_revision"] == digest_bytes(source_bytes)
        assert provenance["source_revision"] != provenance["canonical_source_revision"]
        page = html.fromstring((result.manifest.parent / "main.html").read_bytes())
        metadata = json.loads(page.get_element_by_id("df-metadata").text)
        assert metadata["source_revision"] == provenance["source_revision"]
        assert metadata["canonical_source_revision"] == provenance["canonical_source_revision"]
        for occurrence, name, raw, line in (
            ("reading", "details.tex", details_bytes, 1),
            ("canonical-reading", "main.tex", source_bytes, 6),
        ):
            entry = metadata["occurrences"][f"occurrence:main/{occurrence}"]
            assert entry["display"] == "2.5" and entry["source_revision"] == provenance["source_revision"]
            assert (entry["source"], entry["source_file_revision"], entry["line"]) == (name, digest_bytes(raw), line)
            paragraph, = page.xpath("//p[.//*[@data-df-occurrence=$anchor]]", anchor=f"occurrence:main/{occurrence}")
            assert paragraph.get("id", "").startswith("df-b-")
            assert paragraph.get("data-df-source") is None
        assert "paper/sections/details.tex" not in page.get_element_by_id("df-metadata").text
        uri, = page.xpath("//figure/img/@src")
        assert b64decode(uri.split(",", 1)[1]) == payload
        pinned_paths = {pin.path for pin in result.plan.scientific.files}
        assert {"paper/sections/results.tex", "paper/sections/details.tex"} <= pinned_paths
        assert "paper/unused-comment.tex" not in pinned_paths
        assert "Commented include must stay out" not in page.text_content()
    assert source.read_bytes() == source_bytes and fragment.read_bytes() == first_fragment_bytes
    assert details.read_bytes() == details_bytes
    word = first.manifest.parent / "main.docx"
    assert any("Result: 2.5." in paragraph.text for paragraph in Document(word).paragraphs)
    assert any("Canonical reading: 2.5." in paragraph.text for paragraph in Document(word).paragraphs)
    with ZipFile(word) as archive:
        assert [archive.read(name) for name in archive.namelist() if name.startswith("word/media/")] == [payload]

    details.write_bytes(details_bytes.replace(b"Included figure.", b"Changed included figure."))
    previous_manifest = first.manifest.read_bytes()
    refused = run_plan(first.plan, tmp_path)
    assert not refused.success
    assert any(item.code in {"workspace.input_changed", "compile.input_changed"} for item in refused.pipeline.diagnostics)
    assert first.manifest.read_bytes() == previous_manifest
    changed = preview(tmp_path, spec, ("main",))
    assert changed.success, changed.pipeline.report
    assert changed.plan.snapshot.digest != draft.plan.snapshot.digest
    assert changed.plan.scientific.targets["main"].revision != draft.plan.scientific.targets["main"].revision
    assert changed.plan.scientific.targets["main"].canonical_revision == draft.plan.scientific.targets["main"].canonical_revision


@pytest.mark.parametrize("include_arguments", [False, True])
def test_tex_binding_preserves_single_file_locator_and_omits_cross_file_marker_locator(
    tmp_path: Path, include_arguments: bool,
) -> None:
    arguments = "{reading}{data:value#/reading}"
    (tmp_path / "arguments.tex").write_text(arguments, encoding="utf-8")
    command = r"\input{arguments}" if include_arguments else arguments
    (tmp_path / "main.tex").write_text(
        r"\begin{document}" "\n"
        r"Value: \dfbind[decimals=1]" + command + ".\n"
        r"\end{document}" "\n",
        encoding="utf-8",
    )
    with recorded_run(tmp_path, id="observe") as run:
        run.write_json("value", "value.json", {"reading": 2.5})
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    _declare(tmp_path, "main.tex", public_evidence=("data:value#/reading",), required=("reading",))
    result = compile_targets(tmp_path, load_spec(tmp_path), BuildRequest(strict=True))
    assert result.success, result.pipeline.report
    page = html.fromstring((result.manifest.parent / "main.html").read_bytes())
    metadata = json.loads(page.get_element_by_id("df-metadata").text)
    entry = metadata["occurrences"]["occurrence:main/reading"]
    paragraph, = page.xpath("//p[.//*[@data-df-occurrence='occurrence:main/reading']]")
    assert paragraph.text_content() == "Value: 2.5."
    assert paragraph.get("id", "").startswith("df-b-")
    assert "source" not in entry and "source_file_revision" not in entry
    if include_arguments:
        assert "line" not in entry
        assert paragraph.get("data-df-source") is None
    else:
        assert entry["line"] == 2
        assert paragraph.get("data-df-source") == "main.tex"
    native = Document(result.manifest.parent / "main.docx")
    assert any("Value: 2.5." in paragraph.text for paragraph in native.paragraphs)


def test_repeated_tex_include_reports_both_duplicates_at_the_authored_location(tmp_path: Path) -> None:
    (tmp_path / "main.tex").write_text(
        r"\begin{document}" "\n"
        r"\input{measurements}" "\n\n"
        r"\input{measurements}" "\n"
        r"\end{document}" "\n",
        encoding="utf-8",
    )
    fragment = b"\xef\xbb\xbf% Comment\r\n" + rb"Reading: \dfbind{reading}{data:value#/reading}." + b"\r\n"
    (tmp_path / "measurements.tex").write_bytes(fragment)
    with recorded_run(tmp_path, id="observe") as run:
        run.write_json("value", "value.json", {"reading": 2.5})
    write_lock(tmp_path, candidate_lock(tmp_path, read_registry(tmp_path)))
    _declare(tmp_path, "main.tex", public_evidence=("data:value#/reading",))
    spec = load_spec(tmp_path)

    failed = compile_targets(tmp_path, spec, BuildRequest(strict=True))
    assert not failed.success
    draft = preview(tmp_path, spec, ("main",))
    assert draft.success, draft.pipeline.report
    for result, severity in ((failed, "error"), (draft, "warning")):
        duplicates = [item for item in result.pipeline.diagnostics if item.code == "binding.duplicate"]
        assert len(duplicates) == 2
        assert all(item.severity == severity and item.details == {
            "source": "measurements.tex", "source_file_revision": digest_bytes(fragment), "line": 2,
            "occurrence": "occurrence:main/reading",
        } for item in duplicates)
    page = html.fromstring((draft.manifest.parent / "main.html").read_bytes())
    assert not page.xpath("//*[@data-df-occurrence='occurrence:main/reading']")


@pytest.mark.parametrize(("command", "code"), [
    (r"\input{absent}", "missing"),
    (r"\include{main}", "cycle"),
    (r"\input {absent}", "unsupported"),
])
def test_tex_include_failures_block_publication_and_explain_preview(tmp_path: Path, command: str, code: str) -> None:
    (tmp_path / "main.tex").write_text(
        r"\begin{document}" "\nRetained text.\n\n" + command + "\n" + r"\end{document}",
        encoding="utf-8",
    )
    registry = DataRegistry()
    write_registry(tmp_path, registry)
    write_lock(tmp_path, candidate_lock(tmp_path, registry))
    _declare(tmp_path, "main.tex")
    spec = load_spec(tmp_path)
    blocked = compile_targets(tmp_path, spec, BuildRequest(strict=True))
    assert not blocked.success
    problem, = [item for item in blocked.pipeline.diagnostics if item.code == f"workspace.tex_include_{code}"]
    assert problem.severity == "error"
    draft = preview(tmp_path, spec, ("main",))
    assert draft.success, draft.pipeline.report
    problem, = [item for item in draft.pipeline.diagnostics if item.code == f"workspace.tex_include_{code}"]
    assert problem.severity == "warning"
    assert r"\input" not in draft.plan.scientific.targets["main"].text
    assert r"\include" not in draft.plan.scientific.targets["main"].text


def test_tex_include_cannot_leave_the_workspace(tmp_path: Path) -> None:
    root = tmp_path / "work"
    root.mkdir()
    (tmp_path / "outside.tex").write_text("This is outside the workspace.", encoding="utf-8")
    (root / "main.tex").write_text(r"\begin{document}\input{../outside}\end{document}", encoding="utf-8")
    registry = DataRegistry()
    write_registry(root, registry)
    write_lock(root, candidate_lock(root, registry))
    _declare(root, "main.tex")
    spec = load_spec(root)
    with pytest.raises(PlanningError, match="outside the workspace"):
        compile_targets(root, spec, BuildRequest(strict=True))
    with pytest.raises(PlanningError, match="outside the workspace"):
        preview(root, spec, ("main",))
