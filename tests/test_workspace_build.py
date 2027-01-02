"""Scientific compilation through the normal CLI and Python service."""

from __future__ import annotations

import json
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import pytest
from docx import Document
from lxml import html as html_parser
from PIL import Image, ImageChops, ImageStat

from docforge.api import read
from docforge.arguments import Anchor, ArgumentGraph, Claim, Evidence, block_anchor_digest, record_review, write_graph
from docforge.cli import main
from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.contracts import Actor, digest_bytes
from docforge.data import DataResolver, candidate_lock, read_lock, read_registry, recorded_run, write_lock
from docforge.docxmd.verify import _soffice
from docforge.figures import load_figure, resolve_figure
from docforge.obligations import run_checks
from docforge.workspace import load_workspace_audit


def _write(root: Path, name: str, value: object) -> Path:
    path = root / name
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    root = tmp_path / "study"
    root.mkdir()
    with recorded_run(root, id="calibrate") as run:
        run.write_json("calibration", "calibration.json", {"offset": 0})
        run.write_json("internal-calibration", "internal.json", {"offset": "private-reading"})
    with recorded_run(root, id="observe") as run:
        run.input("data:calibration")
        run.input("data:internal-calibration")
        run.write_json("summary", "summary.json", {"mean": 2.25})
        run.write_table("points", "points.csv", [{"case": "a", "x": 1, "y": 2},
                                               {"case": "b", "x": 2, "y": 3}], key=["case"])
    registry = read_registry(root)
    lock = candidate_lock(root, registry)
    write_lock(root, lock)
    figure_file = _write(root, "trend.json", {
        "schema": "docforge.figure.v1", "id": "trend", "width_mm": 90, "height_mm": 50,
        "dpi": 150, "columns": 1,
        "panels": [{"id": "curve", "kind": "scatter", "dataset": "data:points", "x": "x", "y": "y"}],
    })
    figure = resolve_figure(load_figure(figure_file), workspace=root, lock=lock)
    for name in ("main", "supplement"):
        text = (
            "# " + name.title() + "\n\nThe points rise over the observed range.\n\n"
            "The mean is {{df result-text data:summary#/mean decimals=2}}.\n\n"
            "| Statistic | Estimate |\n| --- | ---: |\n"
            "| Mean | {{df result-cell data:summary#/mean decimals=2}} |\n\n"
            "![Observed points](docforge-figures/trend.png)\n"
        )
        (root / (name + ".md")).write_bytes(text.replace("\n", "\r\n").encode("utf-8"))
    paragraph = read(root / "main.md").document.blocks[1]
    graph = ArgumentGraph((Claim(
        "trend", "The points rise over the observed range.", "result",
        anchors=(Anchor("main", block=paragraph.id, block_digest=block_anchor_digest(paragraph)),),
        evidence=(Evidence("figure:trend/curve", "supports"), Evidence("data:summary#/mean", "context")),
    ),))
    version = DataResolver(root, registry, lock).resolve("data:summary#/mean").version
    graph = record_review(
        graph, "trend", actor=Actor("human", "reader"), verdict="accepted",
        evidence_versions={"figure:trend/curve": figure.version, "data:summary#/mean": version},
        root=root, relative_path="review.json", note="private reviewer note",
    )
    write_graph(graph, root)
    _write(root, "audit.json", {
        "schema": "docforge.audit.policy.v1", "id": "study", "version": "1",
        "obligations": [{"id": "checked-result", "target": "data:summary", "requires": [{
            "coverage": {"population": {"ids": ["a", "b"]}, "observations": {"ref": "data:points", "key": "case"}},
        }]}],
    })
    _write(root, "artifacts.json", {
        "schema": "docforge.audit.artifacts.v1", "artifacts": {
            "data:summary": {"path": "summary.json"}, "data:points": {"path": "points.csv", "key": "case"},
        },
    })
    target_options = {
        "figures": {"trend": "trend.json"}, "required": ["result-text", "result-cell"],
        "public_evidence": ["data:summary#/mean", "data:points", "data:calibration", "figure:trend/curve"],
    }
    _write(root, "docforge.pipeline.json", {
        "schema": "docforge.pipeline.v1",
        "documents": [
            {"id": name, "source": {"format": "markdown", "inputs": [name + ".md"]},
             "outputs": ["docx", "html", "pdf"], **({"depends_on": ["main"]} if name == "supplement" else {})}
            for name in ("main", "supplement")
        ],
        "policy": {
            "compile": {"backends": {"scientific-pdf": {"engine": "libreoffice"}}},
            "scientific": {"arguments": "docforge.arguments.json",
                           "audit": {"policy": "audit.json", "artifacts": "artifacts.json"},
                           "targets": {"main": target_options, "supplement": target_options}},
        },
    })
    audit = load_workspace_audit(root)
    outcomes = run_checks(audit.policy, audit.resolver, store=audit.store)
    assert list((root / "audit" / "receipts").glob("*.json")), outcomes
    return root


def _files(root: Path) -> dict[str, bytes]:
    return {item.relative_to(root).as_posix(): item.read_bytes() for item in root.rglob("*") if item.is_file()}


def test_manuscript_outputs_share_one_snapshot_and_content(workspace: Path) -> None:
    fitz = pytest.importorskip("pymupdf")
    if _soffice() is None:
        pytest.skip("this native-PDF test needs LibreOffice")
    result = compile_targets(workspace, load_spec(workspace), BuildRequest(strict=True))
    assert result.success, result.pipeline.report
    dist = workspace / "dist"
    manifest = json.loads((dist / "manifest.json").read_text(encoding="utf-8"))
    records = [entry["provenance"]["compile"] for entry in manifest["stages"].values()]
    assert len(records) == 6
    assert {record["snapshot"] for record in records} == {result.plan.snapshot.digest}
    expected_png = {record["scientific"]["figures"][0]["png"] for record in records}
    assert len(expected_png) == 1

    for name in ("main", "supplement"):
        html = (dist / (name + ".html")).read_text(encoding="utf-8")
        assert "2.25" in html and "figure:trend@" in html
        assert "private reviewer note" not in html
        page = html_parser.fromstring(html)
        assert page.xpath("//table/thead/tr/th/text()")[:2] == ["Statistic", "Estimate"]
        if name == "main":
            assert "claim:trend" in html and "figure:trend/curve" in html
        docx_path = dist / (name + ".docx")
        native = Document(docx_path)
        assert [[cell.text for cell in row.cells] for row in native.tables[0].rows] == [
            ["Statistic", "Estimate"], ["Mean", "2.25"],
        ]
        picture, = native.inline_shapes
        assert (picture.width.mm, picture.height.mm) == (90.0, 50.0)
        with ZipFile(docx_path) as docx:
            assert b"2.25" in docx.read("word/document.xml")
            media = [docx.read(member) for member in docx.namelist() if member.startswith("word/media/")]
            assert expected_png <= {digest_bytes(image) for image in media}
            figure_png = next(image for image in media if digest_bytes(image) in expected_png)
        with fitz.open(dist / (name + ".pdf")) as pdf:
            assert "2.25" in "".join(page.get_text() for page in pdf)
            images = [image for page in pdf for image in page.get_images()]
            assert images and images[0][2] > 30 and images[0][3] > 30
            image_rect, = (box for page in pdf for box in page.get_image_rects(images[0][0]))
            assert (image_rect.width * 25.4 / 72, image_rect.height * 25.4 / 72) == pytest.approx((90, 50), abs=0.2)
            embedded = pdf.extract_image(images[0][0])["image"]
            with Image.open(BytesIO(figure_png)) as expected, Image.open(BytesIO(embedded)) as actual:
                pixels = ImageChops.difference(expected.convert("RGB").resize((32, 32)),
                                               actual.convert("RGB").resize((32, 32)))
                assert max(ImageStat.Stat(pixels).mean) < 12
    assert "private reviewer note" not in json.dumps(manifest)


def test_figure_inspection_only_publishes_authorized_lineage(workspace: Path) -> None:
    from docforge.workspace import preview

    spec = load_spec(workspace)
    draft = preview(workspace, spec, ("main",), run_id="public-lineage")
    release = compile_targets(workspace, spec, BuildRequest(targets=("main",), formats=("html",), strict=True))
    for result in (draft, release):
        assert result.success, result.pipeline.report
        published = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
        assert "internal-calibration" not in published and "private-reading" not in published
        assert "review.json" not in published
        page = html_parser.fromstring(published)
        meta = json.loads(page.get_element_by_id("df-metadata").text)
        points_ref, = (ref for ref in meta["resources"] if ref.startswith("data:points@") and "#" not in ref)
        upstream, = meta["resources"][points_ref]["upstream"]
        assert upstream.startswith("data:calibration@sha256:")
        for ref in page.xpath("//tr/@data-df-ref"):
            assert ref.startswith("data:points@") and meta["resources"][ref]["upstream"] == [points_ref]
        assert page.xpath("//tr/@data-df-ref")
        value = meta["occurrences"]["occurrence:main/result-cell"]
        assert value["display"] == "2.25"
        assert meta["resources"][value["ref"]]["upstream"] == [upstream]

    before = _files(workspace / "dist")
    source = workspace / "main.md"
    source.write_bytes(source.read_bytes() + b"\r\n{{df calibration-value data:internal-calibration#/offset}}\r\n")
    draft = preview(workspace, spec, ("main",), run_id="private-binding")
    assert draft.success, draft.pipeline.report
    assert any(item.code == "binding.unauthorized" for item in draft.pipeline.diagnostics)
    staged = (draft.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert "[unauthorized]" in staged and "private-reading" not in staged and "internal-calibration" not in staged
    blocked = compile_targets(workspace, spec, BuildRequest(targets=("main",), formats=("html",), strict=True))
    assert not blocked.success and _files(workspace / "dist") == before
    assert any(item.code == "binding.unauthorized" for item in blocked.pipeline.diagnostics)


def test_reviewed_markdown_row_keeps_its_source_identity_in_a_scientific_header(workspace: Path) -> None:
    source = read(workspace / "main.md").document
    row = next(block for block in source.walk() if block.kind == "table_row")
    ref = "data:summary#/mean"
    data = DataResolver(workspace, read_registry(workspace), read_lock(workspace))
    graph = ArgumentGraph((Claim(
        "table-label", "The table identifies the estimate.", "result",
        anchors=(Anchor("main", block=row.id, block_digest=block_anchor_digest(row)),),
        evidence=(Evidence(ref, "context"),),
    ),))
    reviewed = record_review(
        graph, "table-label", actor=Actor("human", "reader"), verdict="accepted",
        evidence_versions={ref: data.resolve(ref).version}, root=workspace, relative_path="row-review.json",
    )
    write_graph(reviewed, workspace, overwrite=True)
    result = compile_targets(workspace, load_spec(workspace), BuildRequest(targets=("main",), formats=("html",), strict=True))
    assert result.success, result.pipeline.report
    page = html_parser.fromstring((result.manifest.parent / "main.html").read_bytes())
    assert page.xpath('//thead/tr[@data-df-ref="claim:table-label"]/th/text()') == ["Statistic", "Estimate"]


def test_tex_docx_uses_saved_figure_size(workspace: Path) -> None:
    (workspace / "main.tex").write_text(r"""\documentclass{article}
\begin{document}
The mean is \dfbind[decimals=2]{result-text}{data:summary#/mean}.

\begin{figure}
\includegraphics{docforge-figures/trend.png}
\caption{Observed points}
\end{figure}
\end{document}
""", encoding="utf-8")
    spec = json.loads((workspace / "docforge.pipeline.json").read_text(encoding="utf-8"))
    spec["documents"][0]["source"] = {"format": "latex", "main": "main.tex"}
    del spec["policy"]["scientific"]["arguments"]
    spec["policy"]["scientific"]["targets"]["main"]["required"] = ["result-text"]
    _write(workspace, "docforge.pipeline.json", spec)
    result = compile_targets(workspace, load_spec(workspace), BuildRequest(targets=("main",), formats=("docx",), strict=True))
    assert result.success, result.pipeline.report
    docx = Document(result.manifest.parent / "main.docx")
    picture, = docx.inline_shapes
    assert (picture.width.mm, picture.height.mm) == (90.0, 50.0)
    assert any("The mean is 2.25." in paragraph.text for paragraph in docx.paragraphs)


def test_preview_and_required_audit_preserve_release(workspace: Path, capsys) -> None:
    before_inputs = _files(workspace)
    argv = ["--workspace", str(workspace), "--run-id", "draft"]
    assert main(["preview", "main", *argv]) == 0
    preview = json.loads(capsys.readouterr().out)
    assert preview["status"] == "staged"
    assert (Path(preview["manifest"]).parent / "main.html").is_file()
    assert all((workspace / path).read_bytes() == data for path, data in before_inputs.items())

    argv = ["compile", "main", "--workspace", str(workspace), "--format", "docx", "--format", "html", "--strict"]
    assert main(argv) == 0, capsys.readouterr().err
    dist = _files(workspace / "dist")
    for receipt in (workspace / "audit" / "receipts").glob("*.json"):
        receipt.unlink()
    assert main(argv) == 1
    assert _files(workspace / "dist") == dist


def test_preview_limits_row_disclosure_and_retains_a_stale_figure_caption(workspace: Path) -> None:
    from docforge.workspace import preview

    spec_file = workspace / "docforge.pipeline.json"
    payload = json.loads(spec_file.read_text(encoding="utf-8"))
    target = payload["policy"]["scientific"]["targets"]["main"]
    target["public_evidence"].remove("data:points")
    _write(workspace, spec_file.name, payload)
    result = preview(workspace, load_spec(workspace), ("main",), run_id="private-rows")
    assert result.success, result.pipeline.report
    html = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert "Observed points" in html and "data:image/png;base64," in html
    assert "data:points" not in html

    with recorded_run(workspace, id="reobserve") as run:
        run.write_table("points", "points.csv", [{"case": "a", "x": 1, "y": 4}], key=["case"])
    result = preview(workspace, load_spec(workspace), ("main",), run_id="stale-figure")
    assert result.success, result.pipeline.report
    assert any(item.code == "workspace.figure_unavailable" for item in result.pipeline.diagnostics)
    html = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert "Observed points" in html and "2.25" in html


def test_preview_reads_relative_assets_from_the_staged_workspace_root(workspace: Path) -> None:
    from docforge.workspace import preview

    source = workspace / "text" / "main.md"
    source.parent.mkdir()
    source.write_text((workspace / "main.md").read_text(encoding="utf-8") +
                      "\n![Ordinary icon](../public-mark.png)\n", encoding="utf-8")
    Image.new("RGB", (8, 8), color="blue").save(workspace / "public-mark.png")
    spec = json.loads((workspace / "docforge.pipeline.json").read_text(encoding="utf-8"))
    spec["documents"][0]["source"]["inputs"] = ["text/main.md"]
    _write(workspace, "docforge.pipeline.json", spec)
    result = preview(workspace, load_spec(workspace), ("main",), run_id="nested")
    assert result.success, result.pipeline.report
    html = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert 'alt="Ordinary icon"' in html and "data:image/png;base64," in html


def test_preview_uses_the_same_programmatic_scene_provider_as_standalone_export(workspace: Path) -> None:
    from docforge.contracts import Capability, CapabilityReport
    from docforge.data import read_lock
    from docforge.figures import FigureProvider, ProviderRender
    from docforge.workspace import preview

    def render(context):
        return ProviderRender(context.inputs["raster"], CapabilityReport(
            "data:internal-calibration", (Capability("scene.capture", "supported", "data:internal-calibration"),),
        ))

    Image.new("RGB", (24, 20), color="#336699").save(workspace / "scene.png")
    figure_path = workspace / "trend.json"
    figure_spec = json.loads(figure_path.read_text(encoding="utf-8"))
    figure_spec["columns"] = 2
    figure_spec["panels"].append(
        {"id": "overview", "kind": "scene", "provider": "saved-scene", "inputs": {"raster": "scene.png"}},
    )
    _write(workspace, "trend.json", figure_spec)
    providers = {"saved-scene": FigureProvider("saved-scene", digest_bytes(b"saved-scene renderer v1"), render)}
    standalone = resolve_figure(
        load_figure(figure_path), workspace=workspace, lock=read_lock(workspace), providers=providers,
    )
    result = preview(
        workspace, load_spec(workspace), ("main",), run_id="external-scene", figure_providers=providers,
    )
    assert result.success, result.pipeline.report
    html = (result.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert str(standalone.panel_ref("overview")) in html
    assert str(standalone.ref) in html
    metadata = json.loads(html_parser.fromstring(html).get_element_by_id("df-metadata").text)
    capture = metadata["resources"][str(standalone.panel_ref("overview"))]["capabilities"]
    assert capture == {"capabilities": [{"name": "scene.capture", "status": "supported"}]}
    assert "internal-calibration" not in html
