"""Executable, public-safe acceptance cases across the scientific compiler."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from docx import Document
from lxml import etree, html
from PIL import Image, ImageDraw

from docforge.arguments import Anchor, ArgumentGraph, Claim, Evidence, Relation, RelationAnchor, annotate_document, assess_claims
from docforge.arguments import check_arguments, record_review
from docforge.bindings import read_bound_source
from docforge.cli import main
from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.contracts import Actor, Binding, Capability, CapabilityReport, Receipt, ResourceRef, digest_bytes, read_receipt, write_receipt
from docforge.data import DataArtifact, DataError, DataRegistry, DataResolver, UsageRecord, candidate_lock, import_artifact, impact, read_lock
from docforge.data import read_registry, recorded_run, write_lock, write_registry
from docforge.docxmd.verify import _soffice
from docforge.figures import FigureProvider, FigureSpec, PanelSpec, ProviderRender, inspect_figure, load_figure, render_figure
from docforge.figures import resolve_figure, write_figure
from docforge.html import check_html_contract, render_document
from docforge.obligations import run_checks
from docforge.semantic import BlockNode, SemanticDocument, text_node
from docforge.workspace import load_workspace_audit

FIXTURES = Path(__file__).parent / "fixtures" / "scientific"
MEAN = "data:results#row[sample=mean]/value"
FIG_NS = "http://schemas.openxmlformats.org/drawingml/2006/wordprocessingDrawing"
WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
WORD = {"w": WORD_NS}
MM_PER_INCH = 25.4
MM_PER_POINT = MM_PER_INCH / 72
EMU_PER_MM = 36_000
# At 150 dpi a half-pixel rounds by at most 0.085 mm. Allow 0.1 mm
# for that, the PNG resolution metadata, and native PDF coordinate rounding.
FIGURE_SIZE_TOLERANCE_MM = 0.1
WORD_FIGURE_SIZE_TOLERANCE_MM = 0.01


def _json(root: Path, name: str, value: object) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, indent=2), encoding="utf-8")
    return path


def _fixture(root: Path, fixture: str, name: str | None = None) -> Path:
    path = root / (name or fixture)
    path.write_bytes((FIXTURES / fixture).read_bytes())
    return path


def _contents(directory: Path) -> dict[str, bytes]:
    return {path.relative_to(directory).as_posix(): path.read_bytes() for path in directory.rglob("*") if path.is_file()}


def _data(root: Path, *, mode: str = "pinned") -> DataResolver:
    return DataResolver(root, read_registry(root), read_lock(root), mode=mode)


def _accept(root: Path) -> None:
    write_lock(root, candidate_lock(root, read_registry(root)))


def _run_replicate_analysis(root: Path) -> None:
    script = _fixture(root, "reduce_replicates.py")
    program = """import runpy, sys
for backend in ('docforge.figures', 'docforge.plotting', 'docforge.compile',
                'docforge.workspace', 'matplotlib'):
    sys.modules[backend] = None
from docforge.adapters import legacy
def unexpected(*args, **kwargs):
    raise AssertionError('analysis invoked a legacy document renderer')
legacy.run_md2docx = legacy.run_tex2docx = unexpected
script, workspace = sys.argv[1:]
sys.argv = [script, workspace]
runpy.run_path(script, run_name='__main__')
"""
    subprocess.run(
        [sys.executable, "-c", program, str(script), str(root)],
        cwd=root, check=True,
    )


def _write_coverage_policy(root: Path) -> None:
    (root / "dispositions.csv").write_text(
        "sample,reason\nrep-d,excluded by protocol\nrep-e,instrument failure\n", encoding="utf-8",
    )
    _json(root, "audit.json", {
        "schema": "docforge.audit.policy.v1", "id": "benchmark", "version": "1",
        "obligations": [{"id": "replicate-coverage", "target": "data:summary", "requires": [
            {"coverage": {
                "population": {"ids": ["rep-a", "rep-b", "rep-c", "rep-d", "rep-e"]},
                "observations": {"ref": "data:successful", "key": "sample"},
                "allow_excluded": True, "exclusions": {"ref": "data:dispositions", "key": "sample", "reason": "reason"},
                "min_count": 3,
            }},
            {"check": {"kind": "unique-keys", "inputs": {"rows": "data:successful"}, "parameters": {"key": "sample"}}},
        ]}],
    })
    _json(root, "audit-artifacts.json", {
        "schema": "docforge.audit.artifacts.v1",
        "artifacts": {
            "data:summary": {"path": "summary.json"},
            "data:successful": {"path": "successful.csv", "key": "sample"},
            "data:dispositions": {"path": "dispositions.csv", "key": "sample"},
        },
    })


def _benchmark(root: Path, formats: tuple[str, ...] = ("docx", "html")) -> None:
    root.mkdir()
    _fixture(root, "replicates.csv")
    import_artifact(root, id="replicates", path="replicates.csv", format="table", key=("sample",), units={"response": "s"})
    _run_replicate_analysis(root)
    _accept(root)
    _write_coverage_policy(root)
    targets = {}
    documents = []
    for name, source, figure_id in (
        ("main", "benchmark.md", "response"), ("supplement", "benchmark-si.md", "supplement"),
    ):
        _fixture(root, source, name + ".md")
        figure = FigureSpec(figure_id, 92, 56, (PanelSpec(
            "curve", "scatter", title="Replicate estimates", dataset="data:results", x="x", y="value",
        ),))
        figure_path = f"figures/{figure_id}.json"
        _json(root, figure_path, figure.to_dict())
        required = ["prose", "table", "estimate"] if name == "main" else ["supplement"]
        targets[name] = {
            "figures": {figure_id: figure_path}, "required": required,
            "public_evidence": [MEAN, "data:results", "data:summary#/estimate", f"figure:{figure_id}/curve"],
        }
        documents.append({
            "id": name, "source": {"format": "markdown", "inputs": [name + ".md"]},
            "outputs": list(formats), **({"depends_on": ["main"]} if name == "supplement" else {}),
        })
    _json(root, "docforge.pipeline.json", {
        "schema": "docforge.pipeline.v1", "documents": documents,
        "policy": {
            "compile": {"backends": {"scientific-pdf": {"engine": "libreoffice"}}} if "pdf" in formats else {},
            "scientific": {"targets": targets, "audit": {"policy": "audit.json", "artifacts": "audit-artifacts.json"}},
        },
    })
    audit = load_workspace_audit(root)
    run_checks(audit.policy, audit.resolver, store=audit.store)


def _release(root: Path, *, strict: bool = False, formats: tuple[str, ...] | None = None):
    return compile_targets(root, load_spec(root), BuildRequest(strict=strict, formats=formats))


def _strict_docx(root: Path):
    return _release(root, strict=True, formats=("docx",))


def _assert_evidence_refused(root: Path, published: dict[str, bytes], code: str) -> None:
    try:
        attempt = _strict_docx(root)
    except DataError as error:
        assert error.code == code
    else:
        assert not attempt.success
        assert any(item.code == code for item in attempt.pipeline.diagnostics), attempt.pipeline.report
    assert _contents(root / "dist") == published


def _document(root: Path, name: str):
    path = root / "dist" / f"{name}.html"
    assert check_html_contract(path).ok
    tree = html.parse(str(path)).getroot()
    return tree, json.loads(tree.get_element_by_id("df-metadata").text)


def _docx_artifacts(path: Path):
    with ZipFile(path) as archive:
        root = etree.fromstring(archive.read("word/document.xml"))
        paragraphs = ["".join(node.xpath(".//w:t/text()", namespaces=WORD))
                      for node in root.xpath("/w:document/w:body/w:p", namespaces=WORD)]
        media = [archive.read(member) for member in archive.namelist() if member.startswith("word/media/")]
    return root, paragraphs, media


def _assert_bound_word_table(document: etree._Element) -> None:
    tables = document.xpath("/w:document/w:body/w:tbl", namespaces=WORD)
    assert len(tables) == 1, "expected one native Word table in the benchmark"
    rows = [
        ["".join(cell.xpath(".//w:t/text()", namespaces=WORD)) for cell in row.xpath("w:tc", namespaces=WORD)]
        for row in tables[0].xpath("w:tr", namespaces=WORD)
    ]
    assert rows == [["Statistic", "Estimate"], ["Mean", "12.61 s"]]


def test_scientific_benchmark_links_prose_cells_figures_and_supplement(tmp_path: Path, capsys) -> None:
    root = tmp_path / "benchmark"
    _benchmark(root)
    original = _contents(root)
    expected = _data(root).resolve(MEAN)
    exact = str(expected.quantity.value)
    row = str(ResourceRef("data", "results", version=expected.version, selector="row[sample=mean]"))
    result = _release(root, strict=True)
    assert result.success, result.pipeline.report

    assert main(["compile", "--workspace", str(root), "--strict", "--plan"]) == 0
    assert json.loads(capsys.readouterr().out)["snapshot"]["digest"] == result.plan.snapshot.digest
    manifest = json.loads((root / "dist" / "manifest.json").read_text(encoding="utf-8"))
    stages = [stage["provenance"]["compile"] for stage in manifest["stages"].values()]
    assert {stage["snapshot"] for stage in stages} == {result.plan.snapshot.digest}
    usages = []
    for target, figure_id in (("main", "response"), ("supplement", "supplement")):
        tree, metadata = _document(root, target)
        assert metadata["snapshot"] == result.plan.snapshot.digest
        assert metadata["resources"][str(expected.ref)]["value"]["value"] == exact
        assert metadata["resources"][str(expected.ref)]["value"]["unit"] == "s"
        assert metadata["resources"][row]["record"]["value"] == exact
        assert tree.xpath('//*[contains(@class,"df-mark")][@data-df-ref=$ref]', ref=row)
        assert "synthetic-unshared-reading" not in etree.tostring(tree, encoding="unicode")
        figure = resolve_figure(load_figure(root / "figures" / f"{figure_id}.json"), workspace=root)
        usages.append(figure.usage)
        report = read_bound_source(root / f"{target}.md", document_id=target, resolver=_data(root))
        usages.extend(UsageRecord.from_dict(item) for item in report.usage)
        xml, paragraphs, media = _docx_artifacts(root / "dist" / f"{target}.docx")
        assert any("12.61 s" in paragraph for paragraph in paragraphs)
        assert [digest_bytes(payload) for payload in media] == [render_figure(figure).digest]
        extents = xml.findall(f".//{{{FIG_NS}}}extent")
        assert len(extents) == 1
        embedded_size = tuple(int(extents[0].attrib[axis]) / EMU_PER_MM for axis in ("cx", "cy"))
        assert embedded_size == pytest.approx((92, 56), abs=WORD_FIGURE_SIZE_TOLERANCE_MM)
        if target == "main":
            table, = tree.xpath("//table[.//*[@data-df-occurrence='occurrence:main/table']]")
            assert table.xpath("thead/tr/th/text()") == ["Statistic", "Estimate"]
            assert table.xpath("tbody/tr[td[1]='Mean']/td[2]//*[@data-df-occurrence='occurrence:main/table']/text()") == ["12.61 s"]
            _assert_bound_word_table(xml)
            uncertainty = metadata["resources"][str(_data(root).resolve("data:summary#/estimate").ref)]
            assert uncertainty["value"]["uncertainty"] == "0.006"
    reverse = impact(root, read_registry(root), str(expected.ref), usages)
    consumers = {entry.consumer for entry in reverse.consumers}
    assert {"occurrence:main/prose", "occurrence:main/table", "occurrence:supplement/supplement"} <= consumers
    assert any(item.startswith("figure:response/curve@") for item in consumers)
    assert any(item.startswith("figure:supplement/curve@") for item in consumers)
    assert all((root / path).read_bytes() == data for path, data in original.items())


def test_scientific_citation_handoff_matches_legacy_main_and_supplement(tmp_path: Path) -> None:
    root = tmp_path / "benchmark"
    _benchmark(root)
    template = Document()
    template.add_paragraph("Sample body")
    template.save(root / "template.docx")
    (root / "meta.md").write_text("# TITLE\n\nReplicate benchmark\n", encoding="utf-8")
    _json(root, "refs.json", {
        "protocol": "Protocol reference. Synthetic Journal. 2019.",
        "shared": "Shared reference. Synthetic Journal. 2020.",
        "supplement-only": "Supplement reference. Synthetic Journal. 2021.",
    })
    options = {
        "template": "template.docx", "metadata": "meta.md", "bibliography": "refs.json",
        "citation_format": "bracketed",
    }
    spec = json.loads((root / "docforge.pipeline.json").read_bytes())
    spec["policy"]["compile"]["targets"] = {
        "main": {"markdown-docx": options},
        "supplement": {"markdown-docx": {**options, "numbering_prefix": "S"}},
    }
    _json(root, "docforge.pipeline.json", spec)
    for target, citations in (
        ("main", "Protocol \\citep{protocol}.\n\nShared method \\citep{shared}."),
        ("supplement", "New method \\citep{supplement-only}.\n\nShared method \\mainref{shared}."),
    ):
        with (root / f"{target}.md").open("a", encoding="utf-8") as source:
            source.write(f"\n\n{citations}\n")

    result = compile_targets(root, load_spec(root), BuildRequest(targets=("supplement",)), run_id="citations")
    assert result.success, result.pipeline.report
    expected_maps = {
        "main": {"protocol": 1, "shared": 2},
        "supplement": {"shared": 2, "supplement-only": "S1"},
    }
    expected_citations = {
        "main": {"Protocol [1].", "Shared method [2]."},
        "supplement": {"New method [S1].", "Shared method [2]."},
    }
    legacy = tmp_path / "legacy"
    legacy.mkdir()
    (legacy / "docforge-figures").mkdir()
    for target, figure_id in (("main", "response"), ("supplement", "supplement")):
        figure = resolve_figure(load_figure(root / "figures" / f"{figure_id}.json"), workspace=root)
        write_figure(render_figure(figure), legacy / "docforge-figures" / f"{figure_id}.png")
        source = legacy / f"{target}.md"
        source.write_bytes((root / source.name).read_bytes())
        bound = read_bound_source(source, document_id=target, resolver=_data(root))
        assert bound.ok, bound.diagnostics
        source.write_bytes(bound.resolved_source.encode("utf-8"))
        output = legacy / f"{target}.docx"
        flags = ["--citation-base", str(legacy / "main.manifest.json"), "--numbering-prefix", "S"] if target == "supplement" else []
        assert main([
            "md2docx", str(source), "-o", str(output), "--sidecar-dir", str(legacy),
            "--template", str(root / "template.docx"), "--metadata", str(root / "meta.md"),
            "--bibliography", str(root / "refs.json"), "--citation-format", "bracketed", *flags,
        ]) == 0

        published = root / "dist"
        map_path = published / f"{target}.citations.json"
        citation_map = json.loads(map_path.read_bytes())["citation_map"]
        direct_map = json.loads((legacy / f"{target}.manifest.json").read_bytes())["citation_map"]
        assert citation_map == direct_map == expected_maps[target]
        xml, paragraphs, compiled_media = _docx_artifacts(published / output.name)
        direct_xml, direct_paragraphs, direct_media = _docx_artifacts(output)
        assert paragraphs == direct_paragraphs
        compiled_image, = compiled_media
        direct_image, = direct_media
        with Image.open(BytesIO(compiled_image)) as compiled, Image.open(BytesIO(direct_image)) as direct:
            assert (compiled.mode, compiled.size, compiled.tobytes()) == (direct.mode, direct.size, direct.tobytes())
        assert expected_citations[target] <= set(paragraphs)
        if target == "main":
            _assert_bound_word_table(xml)
            _assert_bound_word_table(direct_xml)
            assert any("Shared reference." in paragraph for paragraph in paragraphs)
        else:
            assert any("Supplement reference." in paragraph for paragraph in paragraphs)
            assert all("Shared reference." not in paragraph for paragraph in paragraphs)
        tree, _ = _document(root, target)
        assert expected_citations[target] <= {p.text_content() for p in tree.xpath("//main//p")}


def test_scientific_coverage_replay_and_bad_inputs_preserve_release(tmp_path: Path, capsys) -> None:
    root = tmp_path / "benchmark"
    _benchmark(root)
    accepted_input = _contents(root)
    assert _strict_docx(root).success
    published = _contents(root / "dist")
    prior = _data(root).resolve(MEAN)

    dispositions = root / "dispositions.csv"
    dispositions.write_text("sample,reason\nrep-d,excluded by protocol\n", encoding="utf-8")
    assert main([
        "obligations", "run", "--workspace", str(root), "--spec", str(root / "docforge.pipeline.json"), "--json",
    ]) == 0
    outcomes = json.loads(capsys.readouterr().out)
    assert any(item["outcome"] == "fail" for item in outcomes)
    assert main([
        "obligations", "gate", "--workspace", str(root), "--spec", str(root / "docforge.pipeline.json"),
        "--strict", "--json",
    ]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "fail"
    rejected = _strict_docx(root)
    assert not rejected.success
    assert any(item.code == "audit.failed" and "docforge obligations plan" in item.message
               for item in rejected.pipeline.diagnostics)
    coverage = read_receipt(root, "audit/receipts/o.replicate-coverage.r0.json")
    assert coverage.status == "fail" and "rep-e" in json.dumps(coverage.parameters)
    assert _contents(root / "dist") == published

    source = root / "main.md"
    source.write_text(source.read_text(encoding="utf-8") + "\n{{df private data:summary#/private}}\n", encoding="utf-8")
    live = _contents(root)
    assert main(["preview", "main", "--workspace", str(root), "--run-id", "observations-draft"]) == 0
    draft = json.loads(capsys.readouterr().out)
    html_path = Path(draft["manifest"]).parent / "main.html"
    assert "12.61" in html_path.read_text(encoding="utf-8")
    assert "synthetic-unshared-reading" not in html_path.read_text(encoding="utf-8")
    assert all((root / path).read_bytes() == payload for path, payload in live.items())
    assert _contents(root / "dist") == published

    # Restore the coverage record. An unauthorized requested pin and corrupt evidence still refuse publication.
    for name, payload in accepted_input.items():
        (root / name).write_bytes(payload)
    original_source = source.read_text(encoding="utf-8")
    wrong = digest_bytes(b"an unavailable version")
    pinned = str(ResourceRef("data", "results", version=wrong, selector="row[sample=mean]/value"))
    source.write_text(original_source.replace(MEAN, pinned), encoding="utf-8")
    assert not _strict_docx(root).success and _contents(root / "dist") == published
    source.write_text(original_source, encoding="utf-8")
    (root / "results.csv").write_text("sample,x,value\nmean,bad\n", encoding="utf-8")
    _assert_evidence_refused(root, published, "data.corrupt")
    (root / "results.csv").write_bytes(accepted_input["results.csv"])

    observations = root / "replicates.csv"
    observations.write_text(observations.read_text(encoding="utf-8").replace("12.601", "12.6011"), encoding="utf-8")
    _assert_evidence_refused(root, published, "data.stale")

    archive = tmp_path / "accepted"
    archive.mkdir()
    for name, payload in accepted_input.items():
        path = archive / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(payload)
    replay = _data(archive).resolve(str(prior.ref))
    assert replay.version == prior.version and replay.quantity == prior.quantity


def test_scientific_tensor_review_invalidates_equal_rounding_after_reanalysis(tmp_path: Path) -> None:
    root = tmp_path
    source = _fixture(root, "tensor.tex")
    axes = [
        {"direction": "parallel", "condition": "held", "value": "12.6031"},
        {"direction": "perpendicular", "condition": "held", "value": "4.2"},
    ]
    _json(root, "axes.json", axes)
    import_artifact(root, id="axes", path="axes.json", format="json")

    def analyze() -> None:
        observations = json.loads((root / "axes.json").read_text(encoding="utf-8"))
        with recorded_run(root, id="select-conditioned-response") as run:
            run.input("data:axes")
            run.write_json("tensor", "tensor.json", {
                item["direction"]: {"value": float(item["value"]), "unit": "Pa", "uncertainty": 0.02}
                for item in observations
            })
        _accept(root)

    analyze()
    ref = "data:tensor#/parallel"
    before = read_bound_source(source, document_id="tensor", resolver=_data(root))
    version = _data(root).resolve(ref).version
    assert before.ok and "12.60" in before.resolved_source
    graph = ArgumentGraph((
        Claim("parallel", "First-axis response was measured.", "observation", scope="held condition",
              anchors=(Anchor("tensor", label="par:held"),), evidence=(Evidence(ref, "supports"),)),
        Claim("qualified", "The inference applies at the held condition.", "interpretation",
              scope="first axis at the held condition", assumptions=("condition was held",),
              anchors=(Anchor("tensor", label="par:interpretation"),)),
    ), (
        Relation("conditional-inference", "inference", "qualified", source="parallel",
                 anchor=RelationAnchor("tensor", connective="Therefore", label="par:interpretation")),
    ))
    for claim in ("parallel", "qualified"):
        graph = record_review(graph, claim, actor=Actor("human", "reviewer"), verdict="accepted",
                              evidence_versions={ref: version}, root=root, relative_path=f"{claim}.review.json")
    assert check_arguments(graph, documents={"tensor": before.document}, evidence_versions={ref: version},
                           receipts_root=root, strict=True).ok

    axes[0]["value"] = "12.6041"
    _json(root, "axes.json", axes)
    import_artifact(root, id="axes", path="axes.json", format="json")
    analyze()
    after = read_bound_source(source, document_id="tensor", resolver=_data(root))
    changed = _data(root).resolve(ref).version
    assert changed != version and after.resolved_source == before.resolved_source
    assert all(
        result.review.state == "stale"
        for result in assess_claims(graph, evidence_versions={ref: changed}, receipts_root=root).values()
    )
    annotated, metadata = annotate_document(after.document, "tensor", graph, evidence_versions={ref: changed}, receipts_root=root)
    inspection = {**after.inspection, "resources": {**after.inspection["resources"], **metadata["resources"]}}
    page = render_document(annotated, document_id="tensor", inspection=inspection)
    assert check_html_contract(page.html).ok
    assert html.fromstring(page.html).xpath("//*[@data-df-occurrence='occurrence:tensor/tensor-value']")
    assert metadata["resources"]["claim:qualified"]["scope"] == "first axis at the held condition"
    assert metadata["resources"]["claim:qualified"]["reassess"] is True


def test_scientific_mixed_structure_renders_from_archived_materialized_state(tmp_path: Path) -> None:
    root = tmp_path
    _fixture(root, "scene.json")
    plot_file = root / "structure.csv"
    plot_file.write_text("sample,x,y\na,1,4\nb,2,7\n", encoding="utf-8")
    absent = digest_bytes(b"archived observations")
    receipt = Receipt(
        "data.import", "data:structure-points", Actor("tool", "archive"), "imported", "not_applicable",
        inputs=(Binding("archived-observations", f"data:archived-observations@{absent}", absent),),
        outputs=(Binding("output", "data:structure-points", digest_bytes(plot_file.read_bytes())),),
    )
    write_receipt(receipt, root, "structure.receipt.json")
    write_registry(root, DataRegistry((DataArtifact("structure-points", plot_file.name, "table", key=("sample",),
                                                   receipt="structure.receipt.json"),)))
    _accept(root)
    Image.new("RGB", (25, 20), "#a45232").save(root / "asset.png")
    calls: list[str] = []

    def draw_scene(context):
        geometry = json.loads(context.inputs["scene"])
        calls.append(context.panel_id)
        image = Image.new("RGB", (100, 80), "white")
        draw = ImageDraw.Draw(image)
        x_offset = context.settings["offset"]
        points = [(20 + x * 20 + x_offset, 68 - y * 22) for x, y in geometry["nodes"]]
        for start, stop in geometry["edges"]:
            draw.line((points[start], points[stop]), fill="#25547a", width=3)
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return ProviderRender(buffer.getvalue(), CapabilityReport("geometry-fixture", (Capability("scene.static", "supported"),)))

    provider = {"geometry": FigureProvider("geometry", digest_bytes(b"fixture geometry v1"), draw_scene)}
    scene_panels = tuple(PanelSpec(
        f"scene-{name}", "scene", provider="geometry", inputs={"scene": "scene.json"}, settings={"offset": shift},
    ) for name, shift in (("a", 0), ("b", 12)))
    spec = FigureSpec("structure", 110, 85, (
        PanelSpec("measurements", "line", dataset="data:structure-points", x="x", y="y"),
        PanelSpec("overview", "asset", path="asset.png"), *scene_panels,
    ), columns=2)
    figure = resolve_figure(spec, workspace=root, providers=provider)
    assert calls == ["scene-a", "scene-b"] and figure.panels[2].raster != figure.panels[3].raster
    table_ref = str(figure.panels[0].points[0].ref.without_selector())
    view = inspect_figure(figure)
    assert view.inspection["resources"][table_ref]["evidence"] == "imported"
    assert view.inspection["resources"][table_ref]["upstream"] == [f"data:archived-observations@{absent}"]
    restored = resolve_figure(replace(spec, panels=(replace(spec.panels[0], style={"color": "#284366"}), *spec.panels[1:])),
                              workspace=root, providers=provider)
    assert restored.version != figure.version and restored.panels[0].points == figure.panels[0].points

    (root / "scene.json").unlink()
    plot_file.unlink()
    png_path = write_figure(render_figure(figure), root / "standalone.png").output
    with Image.open(png_path) as png:
        size_mm = tuple(pixels * MM_PER_INCH / dpi for pixels, dpi in zip(png.size, png.info["dpi"]))
        assert size_mm == pytest.approx((110, 85), abs=FIGURE_SIZE_TOLERANCE_MM)
    svg_path = write_figure(render_figure(figure, format="svg"), root / "standalone.svg").output
    svg = etree.parse(str(svg_path)).getroot()
    dimensions = [svg.attrib[name] for name in ("width", "height")]
    assert all(value.endswith("mm") for value in dimensions)
    assert [float(value[:-2]) for value in dimensions] == pytest.approx((110, 85), abs=FIGURE_SIZE_TOLERANCE_MM)
    assert len(svg.xpath('//*[local-name()="image"]')) == 3
    assert check_html_contract(render_figure(figure, format="html").payload).ok
    for number in ("Figure 1", "Figure S1"):
        document = SemanticDocument(blocks=(BlockNode("f1", "figure", attrs={"df-ref": str(figure.ref)}, children=(
            BlockNode("caption", "caption", inlines=(text_node(number + ". Geometry and observations."),)),
        )),))
        embedded = render_document(document, document_id="paper", fragments={str(figure.ref): view.fragment}, inspection=view.inspection)
        assert check_html_contract(embedded.html).ok
        page = html.fromstring(embedded.html)
        assert number in page.xpath("string(//figure/figcaption)")
        assert page.xpath("//*[@data-df-ref=$ref]", ref=str(figure.panel_ref("scene-a")))


def test_scientific_native_pdf_preserves_content_caption_and_aspect(tmp_path: Path) -> None:
    fitz = pytest.importorskip("pymupdf")
    if _soffice() is None:
        pytest.skip("native scientific PDF acceptance needs LibreOffice")
    root = tmp_path / "native"
    _benchmark(root, ("docx", "html", "pdf"))
    result = _release(root)
    assert result.success, result.pipeline.report
    manifest = json.loads((root / "dist" / "manifest.json").read_text(encoding="utf-8"))
    provenance = {stage: entry["provenance"]["compile"] for stage, entry in manifest["stages"].items()}
    assert len(provenance) == 6 and {entry["snapshot"] for entry in provenance.values()} == {result.plan.snapshot.digest}
    for target, figure_id, caption in (
        ("main", "response", "Replicate response"), ("supplement", "supplement", "Supplementary response"),
    ):
        figure = resolve_figure(load_figure(root / "figures" / f"{figure_id}.json"), workspace=root)
        standalone = write_figure(render_figure(figure, format="pdf"), tmp_path / f"{figure_id}.pdf")
        with fitz.open(standalone.output) as exported_figure:
            assert len(exported_figure) == 1
            page = exported_figure[0]
            size_mm = (page.rect.width * MM_PER_POINT, page.rect.height * MM_PER_POINT)
            assert size_mm == pytest.approx((92, 56), abs=FIGURE_SIZE_TOLERANCE_MM)
        rendered = [provenance[f"compile.{target}.{kind}"] for kind in ("docx", "html", "pdf")]
        png_digest = render_figure(figure).digest
        for entry in rendered:
            embedded, = entry["scientific"]["figures"]
            assert embedded["ref"] == str(figure.ref)
            assert embedded["png"] == png_digest
        assert rendered[-1]["backend_provenance"]["source_docx_sha256"] == sha256(
            (root / "dist" / f"{target}.docx").read_bytes()
        ).hexdigest()
        with fitz.open(root / "dist" / f"{target}.pdf") as exported:
            assert any("12.61 s" in page.get_text() for page in exported)
            pages_with_caption = [page for page in exported if page.search_for(caption)]
            assert len(pages_with_caption) == 1
            page = pages_with_caption[0]
            images = page.get_image_info()
            assert len(images) == 1
            x0, y0, x1, y1 = images[0]["bbox"]
            assert 0 <= x0 < x1 <= page.rect.width and 0 <= y0 < y1 <= page.rect.height
            image_size = ((x1 - x0) * MM_PER_POINT, (y1 - y0) * MM_PER_POINT)
            assert image_size == pytest.approx((92, 56), abs=FIGURE_SIZE_TOLERANCE_MM)
            caption_box, = page.search_for(caption)
            assert x0 <= caption_box.x0 < caption_box.x1 <= x1
            assert 0 <= (caption_box.y0 - y1) * MM_PER_POINT <= 5
