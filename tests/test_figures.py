"""Figures use locked row evidence, portable inspection, and actual publication output."""

from __future__ import annotations

from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
from lxml import etree, html
from PIL import Image

from docforge.cli import main
from docforge.contracts import Actor, Binding, Capability, CapabilityReport, Receipt, ResourceRef, digest_bytes, read_receipt, write_receipt
from docforge.data import DataArtifact, DataError, DataRegistry, candidate_lock, read_registry, read_usage, write_lock, write_registry
from docforge.figures import FigureProvider, FigureSpec, PanelSpec, ProviderRender, inspect_figure, render_figure, resolve_figure, write_figure
from docforge.html import check_html_contract, render_document
from docforge.publish import VerificationError
from docforge.semantic import BlockNode, SemanticDocument, text_node


def _png(color: str) -> bytes:
    buffer = BytesIO()
    Image.new("RGB", (32, 24), color).save(buffer, format="PNG")
    return buffer.getvalue()


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    (tmp_path / "points.csv").write_text("sample,x,y,internal\na,0,12.6001,private\nb,2,14.001,private\n", encoding="utf-8")
    registry = DataRegistry((DataArtifact("points", "points.csv", "table", key=("sample",), units={"x": "m", "y": "s"}),))
    write_registry(tmp_path, registry)
    write_lock(tmp_path, candidate_lock(tmp_path, registry))
    (tmp_path / "asset.png").write_bytes(_png("#b24132"))
    (tmp_path / "scene.json").write_bytes(b'{"shape":"diamond"}')
    return tmp_path


def _spec(*panels: PanelSpec, columns: int = 1) -> FigureSpec:
    return FigureSpec("trend", 100, 70, panels, columns=columns)


def test_mixed_figure_figures_share_the_same_rows_and_version(workspace: Path) -> None:
    scenes = []
    fixture_report = CapabilityReport("fixture", (Capability("scene.static", "supported"),))

    def provider(context):
        scenes.append(context)
        assert context.inputs["scene"] == b'{"shape":"diamond"}'
        return ProviderRender(_png(context.settings["color"]), fixture_report)

    spec = _spec(
        PanelSpec("curve", "line", title="Response", dataset="data:points", x="x", y="y"),
        PanelSpec("overview", "asset", path="asset.png"),
        PanelSpec("scene-a", "scene", provider="fixture", inputs={"scene": "scene.json"}, settings={"color": "#36497a"}),
        PanelSpec("scene-b", "scene", provider="fixture", inputs={"scene": "scene.json"}, settings={"color": "#1f865b"}),
        columns=2,
    )
    providers = {"fixture": FigureProvider("fixture", digest_bytes(b"fixture provider"), provider)}
    figure = resolve_figure(spec, workspace=workspace, providers=providers)
    assert [context.panel_id for context in scenes] == ["scene-a", "scene-b"]
    assert figure.panels[2].raster != figure.panels[3].raster
    assert len({str(figure.panel_ref(panel.id)) for panel in spec.panels}) == 4

    inspector = inspect_figure(figure)
    resources = inspector.inspection["resources"]
    assert resources[str(figure.ref)]["panels"] == [
        str(figure.panel_ref(panel.spec.id)) for panel in figure.panels
    ]
    ref = str(figure.panels[0].points[0].ref)
    assert ResourceRef.parse(ref).selector == "row[sample=a]"
    assert resources[ref]["record"] == {"sample": "a", "x": "0", "y": "12.6001"}
    assert "private" not in inspector.fragment
    assert figure.usage.records[0].uses[0] == ref

    page = render_figure(figure, format="html")
    html_result = write_figure(page, workspace / "trend.html")
    assert check_html_contract(html_result.output).ok
    assert html.fromstring(page.payload).xpath("//*[@data-df-ref=$ref]", ref=ref)
    document = SemanticDocument(blocks=(BlockNode("f1", "figure", attrs={"df-ref": str(figure.ref)}, children=(
                                            BlockNode("caption", "caption", inlines=(text_node("Document caption."),)),
                                        )),
                                        BlockNode("f2", "figure", attrs={"df-ref": str(figure.ref)})))
    embedded = render_document(document, document_id="paper", fragments={str(figure.ref): inspector.fragment},
                               inspection=inspector.inspection)
    assert check_html_contract(embedded.html).ok
    embedded_root = html.fromstring(embedded.html)
    assert len(embedded_root.xpath('//*[contains(@class,"df-mark")][@data-df-ref=$ref]', ref=ref)) == 2
    assert embedded_root.xpath("//figure/figcaption/text()") == ["Document caption."]
    assert embedded_root.xpath("//*[@data-df-ref=$ref]", ref=str(figure.series_ref("curve")))

    png = render_figure(figure, format="png")
    with Image.open(BytesIO(png.payload)) as raster:
        assert raster.size == (591, 413)
        assert raster.info["dpi"][0] == pytest.approx(150, abs=0.05)
        assert raster.getcolors(10_000) and len(raster.getcolors(10_000)) > 4
    written = write_figure(png, workspace / "trend.png")
    receipt = read_receipt(workspace, written.receipt.name)
    assert receipt.outputs[0].digest == digest_bytes(written.output.read_bytes())
    assert read_usage(workspace, written.usage.name) == figure.usage
    svg = etree.fromstring(render_figure(figure, format="svg").payload)
    assert svg.attrib["width"] == "100mm" and svg.attrib["height"] == "70mm"
    assert len(svg.xpath('//*[local-name()="image"]')) == 3
    assert len(svg.xpath('//*[local-name()="circle"]')) == 2
    assert not svg.xpath('//*[@data-df-ref]')
    assert write_figure(render_figure(figure, format="pdf"), workspace / "trend.pdf").output.is_file()

    styled = replace(spec, panels=(replace(spec.panels[0], style={"color": "#2f4a63"}), *spec.panels[1:]))
    regenerated = resolve_figure(styled, workspace=workspace, providers=providers)
    assert regenerated.version != figure.version
    assert regenerated.panels[0].points == figure.panels[0].points
    assert regenerated.panel_ref("curve").unpinned() == figure.panel_ref("curve").unpinned()
    assert resolve_figure(spec, workspace=workspace, providers=providers).version == figure.version


def test_missing_lock_wrong_version_and_changed_bytes_are_refused(workspace: Path) -> None:
    spec = _spec(PanelSpec("first", "scatter", dataset="data:points", x="x", y="y"))
    with pytest.raises(DataError):
        resolve_figure(spec, workspace=workspace, lock="missing.lock.json")
    wrong = replace(spec, panels=(replace(spec.panels[0], dataset=f"data:points@{digest_bytes(b'other')}"),))
    with pytest.raises(DataError, match="version"):
        resolve_figure(wrong, workspace=workspace)
    (workspace / "points.csv").write_text("sample,x,y\na,1,2\n", encoding="utf-8")
    with pytest.raises(DataError, match="pinned resolution"):
        resolve_figure(spec, workspace=workspace)


def test_cli_and_verified_publication(workspace: Path) -> None:
    import json

    spec = _spec(PanelSpec("first", "scatter", dataset="data:points", x="x", y="y"))
    (workspace / "figure.json").write_text(json.dumps(spec.to_dict()), encoding="utf-8")
    target = workspace / "result.png"
    assert main(["figure", "inspect", "figure.json", "--workspace", str(workspace)]) == 0
    assert main(["figure", "export", "figure.json", "--workspace", str(workspace), "-o", str(target)]) == 0
    before = {item.name: item.read_bytes() for item in workspace.glob("result.png*")}
    artifact = render_figure(resolve_figure(spec, workspace=workspace))
    with pytest.raises(VerificationError, match="receipt"):
        write_figure(replace(artifact, payload=b"not the figure"), target, force=True)
    assert {item.name: item.read_bytes() for item in workspace.glob("result.png*")} == before


def test_documented_example_executes() -> None:
    text = (Path(__file__).parents[1] / "docs" / "figures.md").read_text(encoding="utf-8")
    fence = chr(96) * 3
    example = text.split(fence + "python", 1)[1].split(fence, 1)[0]
    exec(compile(example, "docs/figures.md", "exec"), {})


def test_rdkit_two_saved_scene_instances_export_offline(workspace: Path) -> None:
    rdkit = pytest.importorskip("rdkit")
    from rdkit import Chem
    from rdkit.Chem import rdDepictor
    from rdkit.Chem.Draw import rdMolDraw2D

    molecule = Chem.MolFromSmiles("CCO")
    rdDepictor.Compute2DCoords(molecule)
    (workspace / "structure.mol").write_text(Chem.MolToMolBlock(molecule), encoding="utf-8")
    captures = []

    def draw(context):
        saved = Chem.MolFromMolBlock(context.inputs["structure"].decode("utf-8"))
        assert saved.GetNumConformers() == 1
        renderer = rdMolDraw2D.MolDraw2DCairo(*context.size_px)
        renderer.DrawMolecule(saved, highlightAtoms=list(context.settings["highlight"]))
        renderer.FinishDrawing()
        png = renderer.GetDrawingText()
        captures.append(png)
        return ProviderRender(png, CapabilityReport("rdkit", (Capability("scene.static", "supported", "2D Cairo PNG"),)))

    provider = FigureProvider("rdkit", digest_bytes(f"rdkit-cairo:{rdkit.__version__}".encode()), draw)
    scenes = tuple(
        PanelSpec(f"scene-{index}", "scene", provider="rdkit", inputs={"structure": "structure.mol"},
                  settings={"highlight": [index]})
        for index in (0, 1)
    )
    figure = resolve_figure(_spec(
        PanelSpec("response", "scatter", dataset="data:points", x="x", y="y"),
        PanelSpec("overview", "asset", path="asset.png"), *scenes, columns=2,
    ), workspace=workspace, providers={"rdkit": provider})
    assert len(captures) == 2 and captures[0] != captures[1]
    (workspace / "structure.mol").unlink()
    assert write_figure(render_figure(figure, format="png"), workspace / "rdkit.png").output.is_file()
    assert check_html_contract(render_figure(figure, format="html").payload).ok


def test_failed_render_receipt_cannot_replace_published_figure(workspace: Path) -> None:
    spec = _spec(PanelSpec("curve", "scatter", dataset="data:points", x="x", y="y"))
    artifact = render_figure(resolve_figure(spec, workspace=workspace))
    destination = workspace / "result.png"
    published = write_figure(artifact, destination)
    paths = (published.output, published.receipt, published.usage)
    before = {path: path.read_bytes() for path in paths}
    failed = replace(artifact, receipt=replace(artifact.receipt, status="fail"))
    with pytest.raises(VerificationError, match="passing recorded render receipt"):
        write_figure(failed, destination, force=True)
    assert {path: path.read_bytes() for path in paths} == before


@pytest.mark.parametrize(("upstream", "private"), [
    ("figure:external#row[axis]", False),
    ("data:archive#/records/2", False),
    ("data:archive#row[axis]", False),
    ("data:archive#row[axis=C:/Users/example/observation.csv", True),
    ("data:archive#/C:~1Users~1example~1observation.csv", True),
])
def test_upstream_selector_privacy_preserves_safe_references(workspace: Path, upstream: str, private: bool) -> None:
    receipt = Receipt(
        "data.import", "data:points", Actor("tool", "archive"), "imported", "not_applicable",
        inputs=(Binding("input", upstream, digest_bytes(b"archived observation")),),
        outputs=(Binding("output", "data:points", digest_bytes((workspace / "points.csv").read_bytes())),),
    )
    write_receipt(receipt, workspace, "points.receipt.json")
    source = read_registry(workspace).get("points").with_changes(receipt="points.receipt.json")
    registry = DataRegistry((source,))
    write_registry(workspace, registry)
    write_lock(workspace, candidate_lock(workspace, registry))
    spec = _spec(PanelSpec("curve", "line", dataset="data:points", x="x", y="y"))
    figure = resolve_figure(spec, workspace=workspace)
    if private:
        with pytest.raises(ValueError, match="upstream evidence selector contains a machine path") as rejected:
            render_figure(figure, format="html")
        assert "observation.csv" not in str(rejected.value)
    else:
        rendered = render_figure(figure, format="html")
        assert check_html_contract(rendered.payload).ok and upstream.encode() in rendered.payload


def test_scene_pin_ids_do_not_conflate_dotted_panel_and_input_ids(workspace: Path) -> None:
    calls = []

    def draw(context):
        calls.append((context.panel_id, tuple(context.inputs)))
        return ProviderRender(_png("green"), CapabilityReport("fixture"))

    figure = resolve_figure(_spec(
        PanelSpec("a.b", "scene", provider="fixture", inputs={"c": "scene.json"}),
        PanelSpec("a", "scene", provider="fixture", inputs={"b.c": "scene.json"}),
    ), workspace=workspace, providers={"fixture": FigureProvider("fixture", digest_bytes(b"fixture provider"), draw)})
    assert calls == [("a.b", ("c",)), ("a", ("b.c",))]
    assert len({pin.id for pin in figure.pins if pin.role == "scene-input"}) == 2
    assert check_html_contract(render_figure(figure, format="html").payload).ok


def test_narrow_axis_keeps_distinct_endpoint_labels(workspace: Path) -> None:
    (workspace / "points.csv").write_text("sample,x,y,internal\na,1.00001,1,private\nb,1.00002,2,private\n", encoding="utf-8")
    write_lock(workspace, candidate_lock(workspace, read_registry(workspace)))
    figure = resolve_figure(_spec(PanelSpec("curve", "scatter", dataset="data:points", x="x", y="y")), workspace=workspace)
    svg = etree.fromstring(render_figure(figure, format="svg").payload)
    ticks = svg.xpath('//*[local-name()="text"]/text()')
    assert "1.00001" in ticks and "1.00002" in ticks
