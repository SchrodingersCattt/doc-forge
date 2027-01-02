"""Acceptance clauses of the scientific compiler roadmap, checked on real builds and fresh processes."""

from __future__ import annotations

import json
import shutil
import subprocess
import sys
from dataclasses import replace
from io import BytesIO
from pathlib import Path

import pytest
from docx import Document
from lxml import etree, html
from PIL import Image, ImageDraw

from docforge.api import convert, read
from docforge.arguments import Anchor
from docforge.arguments.anchors import resolve_block
from docforge.cli import main
from docforge.compile import BuildRequest, compile_targets, load_spec
from docforge.contracts import Actor, Capability, CapabilityReport, digest_bytes, digest_json
from docforge.data import DataArtifact, DataRegistry, candidate_lock, write_lock, write_registry
from docforge.docxmd.verify import _soffice
from docforge.figures import FigureProvider, FigureSpec, PanelSpec, ProviderRender, capture_files, load_figure, render_figure
from docforge.figures import pack_figure, resolve_figure, save_captures, write_figure
from docforge.html import check_html_contract, render_document
from docforge.obligations import record_exception, run_checks
from docforge.workspace import load_workspace_audit, preview
from test_scientific_acceptance import _benchmark, _contents, _docx_artifacts, _document, _json, _release, _strict_docx

COVERAGE_RECEIPT = "audit/receipts/o.replicate-coverage.r0.json"
SVG = ('<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" viewBox="0 0 40 20">'
       '<defs><clipPath id="edge"><rect x="2" y="2" width="36" height="16"/></clipPath></defs>'
       '<g clip-path="url(#edge)"><rect width="40" height="20" fill="#dd8833"/></g>{}</svg>')


def _run_audit(root: Path) -> None:
    audit = load_workspace_audit(root)
    run_checks(audit.policy, audit.resolver, store=audit.store)


def _edit_json(path: Path, change) -> None:
    payload = json.loads(path.read_text(encoding="utf-8"))
    change(payload)
    path.write_text(json.dumps(payload, indent=2), encoding="utf-8")


def _dispositions(root: Path, *rows: str) -> None:
    (root / "dispositions.csv").write_text("\n".join(("sample,reason", *rows)) + "\n", encoding="utf-8")


# -- acceptance 5: every negative case refuses a strict release, and the draft stays readable ------------------


def _evidence_removed(root: Path) -> None:
    (root / COVERAGE_RECEIPT).unlink()


def _case_omitted(root: Path) -> None:
    _dispositions(root, "rep-d,excluded by protocol")
    _run_audit(root)


def _case_replaced_by_duplicate(root: Path) -> None:
    _dispositions(root, "rep-d,excluded by protocol", "rep-d,excluded by protocol")
    _run_audit(root)


def _unrelated_evidence(root: Path) -> None:
    _dispositions(root, "rep-d,excluded by protocol", "another-study,instrument failure")
    _run_audit(root)


def _evidence_of_another_version(root: Path) -> None:
    _dispositions(root, "rep-d,excluded by protocol", "rep-e,reason rewritten after the check")


def _required_check_fails(root: Path) -> None:
    _edit_json(root / "audit.json", lambda item: item["obligations"][0]["requires"][0]["coverage"].update(min_count=4))
    _run_audit(root)


def _pass_written_by_hand(root: Path) -> None:
    _case_omitted(root)

    def forge(receipt) -> None:
        receipt["status"] = "pass"
        receipt["digest"] = digest_json({key: value for key, value in receipt.items() if key not in ("digest", "created_at")})

    _edit_json(root / COVERAGE_RECEIPT, forge)


def _more_plots(root: Path) -> None:
    _case_omitted(root)
    figure = resolve_figure(load_figure(root / "figures" / "response.json"), workspace=root)
    for index in range(3):
        write_figure(render_figure(figure), root / "figures" / f"extra-{index}.png")


@pytest.mark.parametrize(("damage", "code"), [
    (_evidence_removed, "audit.missing"),
    (_case_omitted, "audit.failed"),
    (_case_replaced_by_duplicate, "audit.failed"),
    (_unrelated_evidence, "audit.failed"),
    (_evidence_of_another_version, "audit.stale"),
    (_required_check_fails, "audit.failed"),
    (_pass_written_by_hand, "audit.invalid"),
    (_more_plots, "audit.failed"),
], ids=lambda item: item.__name__.strip("_") if callable(item) else None)
def test_strict_release_refuses_inadequate_evidence_and_draft_stays_readable(
    tmp_path: Path, capsys, damage, code: str,
) -> None:
    root = tmp_path / "benchmark"
    _benchmark(root)
    assert _strict_docx(root).success
    published = _contents(root / "dist")

    damage(root)
    refused = _strict_docx(root)
    assert not refused.success
    findings = [item for item in refused.pipeline.diagnostics if item.code == code and item.severity == "error"]
    assert findings, refused.pipeline.report
    assert "for obligation replicate-coverage requirement 0; run docforge obligations plan" in findings[0].message
    arguments = ["obligations", "plan", "--workspace", str(root), "--spec", str(root / "docforge.pipeline.json")]
    assert main(arguments) in {0, 1}
    tasks = capsys.readouterr().out
    assert "replicate-coverage" in tasks
    if damage in (_case_omitted, _case_replaced_by_duplicate, _unrelated_evidence, _more_plots):
        assert "rep-e" in tasks
    assert _contents(root / "dist") == published

    draft = preview(root, load_spec(root), ("main",), run_id="draft")
    assert draft.success, draft.pipeline.report
    assert "12.61" in (draft.manifest.parent / "main.html").read_text(encoding="utf-8")
    assert any(item.code == code and item.severity == "warning" for item in draft.pipeline.diagnostics)
    assert _contents(root / "dist") == published


@pytest.mark.parametrize(("actor", "allowed"), [("lead", True), ("author", False)])
def test_only_an_authorized_scoped_exception_releases_a_failed_requirement(tmp_path: Path, actor: str, allowed: bool) -> None:
    root = tmp_path / "benchmark"
    _benchmark(root)

    def permit(policy) -> None:
        policy["roles"] = {"approver": ["human:lead"]}
        policy["obligations"][0]["exceptions"] = {"allowed": True, "roles": ["approver"]}

    _edit_json(root / "audit.json", permit)
    _case_omitted(root)
    assert not _strict_docx(root).success
    audit = load_workspace_audit(root)
    try:
        receipt = record_exception(
            audit.policy, "replicate-coverage", audit.resolver, approver=Actor("human", actor), role="approver",
            reason="The missing disposition is recorded in the protocol log.",
        )
        audit.store.write(receipt)
    except ValueError:
        assert not allowed
    assert _strict_docx(root).success is allowed


# -- acceptance 4: analysis and rendering are separate operations ----------------------------------------------


def test_style_only_edit_keeps_data_identities_and_runs_no_analysis(tmp_path: Path, monkeypatch) -> None:
    root = tmp_path / "benchmark"
    _benchmark(root)
    assert _release(root, strict=True).success

    def handles() -> tuple[set[str], set[str]]:
        _, metadata = _document(root, "main")
        refs = set(metadata["resources"])
        return {ref for ref in refs if ref.startswith("data:")}, {ref for ref in refs if ref.startswith("figure:")}

    data_before, figure_before = handles()
    scientific = {path: payload for path, payload in _contents(root).items()
                  if not path.startswith(("dist/", ".docforge/", "figures/"))}

    def unexpected(*args, **kwargs):
        raise AssertionError("a style edit started an analysis")

    monkeypatch.setattr("docforge.data.emit.recorded_run", unexpected)
    monkeypatch.setattr("docforge.data.recorded_run", unexpected)
    monkeypatch.setitem(sys.modules, "reduce_replicates", None)

    def restyle(figure) -> None:
        figure["panels"][0]["style"] = {"color": "#aa3311", "marker_size": 4}
        figure["height_mm"] = 70

    _edit_json(root / "figures" / "response.json", restyle)
    # The audit receipts stay valid: nothing is checked again before this strict release.
    restyled = _release(root, strict=True)
    assert restyled.success, restyled.pipeline.report
    data_after, figure_after = handles()
    assert data_after == data_before
    assert figure_after and not figure_after & figure_before
    assert all((root / path).read_bytes() == payload for path, payload in scientific.items())


OFFLINE_EXPORT = """import socket, subprocess, sys
def refuse(*args, **kwargs):
    raise AssertionError('rendering used the network or another program')
socket.socket.connect = subprocess.Popen.__init__ = refuse
for name in ('rdkit', 'ase', 'matplotlib', 'reduce_replicates'):
    sys.modules[name] = None
from docforge.cli import main
raise SystemExit(main(sys.argv[1:]))
"""


def _fresh_export(root: Path, figure: str, output: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", OFFLINE_EXPORT, "figure", "export", figure, "--workspace", str(root), "-o", str(root / output)],
        cwd=root, capture_output=True, text=True,
    )


def test_render_only_needs_the_plot_table_and_no_raw_files_or_analysis_code(tmp_path: Path) -> None:
    root = tmp_path / "benchmark"
    _benchmark(root)
    complete = resolve_figure(load_figure(root / "figures" / "response.json"), workspace=root)

    archive = tmp_path / "archive"
    assert main(["figure", "pack", "response", "--workspace", str(root), "-o", str(archive)]) == 0
    assert main(["figure", "pack", "response", "--workspace", str(root), "-o", str(archive)]) == 2
    shutil.rmtree(root)
    names = {path.name for path in archive.rglob("*") if path.is_file()}
    assert "results.csv" in names and not names & {"replicates.csv", "reduce_replicates.py", "summary.json"}
    done = _fresh_export(archive, "response", "response.png")
    assert done.returncode == 0, done.stderr
    assert (archive / "response.png").read_bytes() == render_figure(complete).payload
    receipt = json.loads((archive / "receipts" / "results.import.json").read_text(encoding="utf-8"))
    assert receipt["evidence"] == "imported"
    assert receipt["inputs"][0]["digest"] == complete.panels[0].points[0].ref.version

    (archive / "results.csv").write_bytes((archive / "results.csv").read_bytes().replace(b"12.601", b"12.602"))
    changed = _fresh_export(archive, "response", "changed.png")
    assert changed.returncode != 0 and not (archive / "changed.png").exists()


# -- acceptance 3 and 6: one heterogeneous figure, one snapshot, no live scene viewer --------------------------


def _scene_provider(calls: list[str]) -> dict[str, FigureProvider]:
    def draw(context):
        calls.append(context.panel_id)
        geometry = json.loads(context.inputs["scene"])
        image = Image.new("RGB", context.size_px, "white")
        pen = ImageDraw.Draw(image)
        scale = min(context.size_px) / 4
        points = [(scale * (x + 1), scale * (y + 1)) for x, y in geometry["nodes"]]
        for start, stop in geometry["edges"]:
            pen.line((points[start], points[stop]), fill=context.settings["color"], width=3)
        buffer = BytesIO()
        image.save(buffer, format="PNG")
        return ProviderRender(buffer.getvalue(), CapabilityReport("geometry", (Capability("scene.static", "supported"),)))

    return {"geometry": FigureProvider("geometry", digest_bytes(b"geometry v1"), draw)}


def _heterogeneous(root: Path) -> FigureSpec:
    pytest.importorskip("pymupdf")
    shutil.copy(Path(__file__).parent / "fixtures" / "scientific" / "scene.json", root / "scene.json")
    (root / "scheme.svg").write_text(SVG.format(""), encoding="utf-8")
    spec = FigureSpec("response", 120, 80, (
        PanelSpec("curve", "scatter", title="Replicates", dataset="data:results", x="x", y="value"),
        PanelSpec("scheme", "asset", title="Scheme", path="scheme.svg"),
        PanelSpec("structure", "scene", provider="geometry", inputs={"scene": "scene.json"}, settings={"color": "#25547a"}),
    ), columns=2, column_widths=(2, 1), legend="bottom", min_panel_mm=(20, 10))
    _json(root, "figures/response.json", spec.to_dict())
    return spec


def test_heterogeneous_figure_uses_one_snapshot_in_html_docx_and_pdf_without_its_viewer(tmp_path: Path) -> None:
    fitz = pytest.importorskip("pymupdf")
    if _soffice() is None:
        pytest.skip("native scientific PDF acceptance needs LibreOffice")
    root = tmp_path / "structure"
    _benchmark(root, ("docx", "html", "pdf"))
    spec = _heterogeneous(root)
    calls: list[str] = []
    live = resolve_figure(spec, workspace=root, providers=_scene_provider(calls))
    assert calls == ["structure"]
    save_captures(live, root)

    result = compile_targets(root, load_spec(root), BuildRequest(targets=("main",), strict=True))
    assert result.success, result.pipeline.report
    assert calls == ["structure"]
    manifest = json.loads((root / "dist" / "manifest.json").read_text(encoding="utf-8"))
    stages = [stage["provenance"]["compile"] for stage in manifest["stages"].values()]
    assert len(stages) == 3 and {stage["snapshot"] for stage in stages} == {result.plan.snapshot.digest}
    assert {stage["scientific"]["figures"][0]["ref"] for stage in stages} == {str(live.ref)}
    png = render_figure(live)
    assert {stage["scientific"]["figures"][0]["png"] for stage in stages} == {png.digest}
    _, metadata = _document(root, "main")
    assert metadata["snapshot"] == result.plan.snapshot.digest
    _, _, media = _docx_artifacts(root / "dist" / "main.docx")
    assert [digest_bytes(item) for item in media] == [png.digest]
    with fitz.open(root / "dist" / "main.pdf") as pdf:
        assert "12.61" in "".join(page.get_text() for page in pdf) and any(page.get_images() for page in pdf)


def test_saved_scene_exports_in_a_fresh_process_and_refuses_stale_or_altered_state(tmp_path: Path) -> None:
    root = tmp_path / "structure"
    _benchmark(root)
    spec = _heterogeneous(root)
    missing = _fresh_export(root, "response", "early.png")
    assert missing.returncode == 2 and "saved capture" in missing.stderr
    live = resolve_figure(spec, workspace=root, providers=_scene_provider([]))
    pack_figure(spec, workspace=root, output=tmp_path / "pack", providers=_scene_provider([]))
    packed = _fresh_export(tmp_path / "pack", "response", "packed.png")
    assert packed.returncode == 0, packed.stderr
    assert (tmp_path / "pack" / "packed.png").read_bytes() == render_figure(live).payload
    image, = save_captures(live, root)
    with pytest.raises(FileExistsError):
        save_captures(live, root)

    done = _fresh_export(root, "response", "standalone.png")
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["figure"] == str(live.ref)
    assert (root / "standalone.png").read_bytes() == render_figure(live).payload

    recolored = replace(spec.panels[2], settings={"color": "#000000"})
    _json(root, "figures/response.json", replace(spec, panels=(*spec.panels[:2], recolored)).to_dict())
    stale = _fresh_export(root, "response", "stale.png")
    assert stale.returncode == 2 and "stale" in stale.stderr
    _json(root, "figures/response.json", spec.to_dict())
    saved = image.read_bytes()
    Image.new("RGB", (30, 30), "red").save(image)
    altered = _fresh_export(root, "response", "altered.png")
    assert altered.returncode == 2 and "does not match its receipt" in altered.stderr
    image.write_bytes(saved)
    (root / "scene.json").write_text('{"nodes": [[0, 0], [1, 1]], "edges": [[0, 1]]}', encoding="utf-8")
    assert "stale" in _fresh_export(root, "response", "moved.png").stderr
    assert capture_files("response", spec.panels[2])[0] == image.relative_to(root).as_posix()


def test_supplement_numbers_follow_the_current_main_document(tmp_path: Path) -> None:
    root = tmp_path / "benchmark"
    _benchmark(root)
    template = Document()
    template.add_paragraph("Sample body")
    template.save(root / "template.docx")
    (root / "meta.md").write_text("# TITLE\n\nReplicate benchmark\n", encoding="utf-8")
    _json(root, "refs.json", {"first": "First. 2019.", "shared": "Shared. 2020."})
    options = {"template": "template.docx", "metadata": "meta.md", "bibliography": "refs.json", "citation_format": "bracketed"}
    _edit_json(root / "docforge.pipeline.json", lambda spec: spec["policy"]["compile"].update(targets={
        "main": {"markdown-docx": options}, "supplement": {"markdown-docx": {**options, "numbering_prefix": "S"}},
    }))
    main_source, supplement = root / "main.md", root / "supplement.md"
    body = main_source.read_text(encoding="utf-8")
    main_source.write_text(body + "\n\nMethod \\citep{shared}.\n", encoding="utf-8")
    supplement.write_text(supplement.read_text(encoding="utf-8") + "\n\nMethod \\mainref{shared}.\n", encoding="utf-8")

    def shown() -> tuple[str, str, set[str]]:
        result = compile_targets(root, load_spec(root), BuildRequest(targets=("supplement",), strict=True))
        assert result.success, result.pipeline.report
        tree, metadata = _document(root, "supplement")
        _, paragraphs, _ = _docx_artifacts(root / "dist" / "supplement.docx")
        word, = (text for text in paragraphs if text.startswith("Method "))
        page, = (p.text_content() for p in tree.xpath("//main//p") if p.text_content().startswith("Method "))
        return word, page, {ref for ref in metadata["resources"] if ref.startswith("figure:")}

    word, page, figures = shown()
    assert word == page == "Method [1]."
    # A new citation and a new leading figure renumber the main document. The supplement names itself alone.
    main_source.write_text(
        "Protocol \\citep{first}.\n\n![Earlier copy](docforge-figures/response.png)\n\n" + body + "\n\nMethod \\citep{shared}.\n",
        encoding="utf-8",
    )
    word, page, renumbered = shown()
    assert word == page == "Method [2]."
    assert renumbered == figures


# -- slice V4: composition --------------------------------------------------------------------------------------


@pytest.fixture
def plots(tmp_path: Path) -> Path:
    (tmp_path / "left.csv").write_text("case,group,x,y\na,low,0,1\nb,low,1,2\nc,high,0,3\nd,high,1,5\n", encoding="utf-8")
    (tmp_path / "right.csv").write_text("case,group,x,y\na,high,0,10\nb,high,4,12\nc,mid,2,9\n", encoding="utf-8")
    units = {"left": {"x": "m", "y": "s"}, "right": {"x": "mm", "y": "s"}}
    registry = DataRegistry(tuple(
        DataArtifact(name, name + ".csv", "table", key=("case",), units=unit) for name, unit in units.items()
    ))
    write_registry(tmp_path, registry)
    write_lock(tmp_path, candidate_lock(tmp_path, registry))
    return tmp_path


def _pair(**options) -> FigureSpec:
    extra = options.pop("extra", ())
    return FigureSpec("pair", 140, 70, (
        PanelSpec("left", "line", dataset="data:left", x="x", y="y", series="group"),
        PanelSpec("right", "scatter", dataset="data:right", x="x", y="y", series="group"), *extra,
    ), columns=2, **options)


def _marks(figure, ref) -> etree._Element:
    tree = html.fromstring(render_figure(figure, format="html").payload)
    mark, = tree.xpath('//*[local-name()="circle"][@data-df-ref=$ref]', ref=str(ref))
    return mark


def test_shared_domain_and_legend_use_actual_records_with_one_color_per_series(plots: Path) -> None:
    spec = _pair(shared_y=(("left", "right"),), legend="bottom")
    assert FigureSpec.from_dict(json.loads(json.dumps(spec.to_dict()))) == spec
    figure = resolve_figure(spec, workspace=plots)
    left, right = figure.panels
    assert left.y_domain == right.y_domain == (1, 12) and left.x_domain != right.x_domain
    assert [entry.label for entry in figure.legend] == ["low", "high", "mid"]
    colors = {entry.label: entry.color for entry in figure.legend}
    assert dict(left.colors)["high"] == dict(right.colors)["high"] == colors["high"]
    # On one shared scale, 12 on the right is above 5 on the left. Alone, each would touch the top of its panel.
    top, lower = _marks(figure, right.points[1].ref), _marks(figure, left.points[3].ref)
    assert float(top.get("cy")) < float(lower.get("cy"))
    assert top.get("fill") == lower.get("fill") == colors["high"]
    independent = resolve_figure(_pair(), workspace=plots)
    assert _marks(independent, right.points[1].ref).get("cy") == _marks(independent, left.points[3].ref).get("cy")

    svg = etree.fromstring(render_figure(figure, format="svg").payload)
    lines = svg.xpath('//*[local-name()="polyline"]')
    assert [len(line.get("points").split()) for line in lines] == [2, 2]
    assert {"low", "high", "mid"} <= set(svg.xpath('//*[local-name()="text"]/text()'))
    with Image.open(BytesIO(render_figure(figure).payload)) as raster:
        present = {"#%02x%02x%02x" % color[1][:3] for color in raster.getcolors(1_000_000)}
    assert set(colors.values()) <= present


def test_inset_sits_on_its_host_keeps_its_identity_and_cannot_hide_a_record(plots: Path) -> None:
    def inset(box) -> PanelSpec:
        return PanelSpec("detail", "scatter", dataset="data:right", x="x", y="y", inset={"panel": "left", "box": box})

    figure = resolve_figure(_pair(extra=(inset([0.3, 0.02, 0.35, 0.3]),)), workspace=plots)
    tree = html.fromstring(render_figure(figure, format="html").payload)
    groups = tree.xpath('//*[local-name()="g"][@data-df-ref=$ref]', ref=str(figure.panel_ref("detail")))
    assert len(groups) == 1 and groups[0].xpath('.//*[local-name()="circle"]')
    frame = groups[0].xpath('./*[local-name()="rect"]')[0]
    host_x = [float(_marks(figure, point.ref).get("cx")) for point in figure.panels[0].points]
    assert min(host_x) < float(frame.get("x")) < float(frame.get("x")) + float(frame.get("width")) < max(host_x)
    with pytest.raises(ValueError, match="inside its host"):
        inset([0.8, 0, 0.4, 0.3])
    with pytest.raises(ValueError, match="needs a host"):
        _pair(extra=(replace(inset([0, 0, 0.3, 0.3]), inset={"panel": "absent", "box": [0, 0, 0.3, 0.3]}),))
    with pytest.raises(ValueError, match=r"inset detail covers the plotted record row\[case=c\] of left"):
        resolve_figure(_pair(extra=(inset([0, 0.3, 0.4, 0.4]),)), workspace=plots)


@pytest.mark.parametrize(("options", "message"), [
    ({"shared_x": (("left", "right"),)}, "different units"),
    ({"min_panel_mm": (80, 10)}, "below the declared minimum"),
    ({"shared_y": (("left", "absent"),)}, "two or more plot panels"),
    ({"column_widths": (1, 2, 3)}, "must list 2 positive numbers"),
    ({"legend": "left"}, "'top' or 'bottom'"),
])
def test_layout_constraints_that_cannot_hold_are_refused(plots: Path, options: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        resolve_figure(_pair(**options), workspace=plots)


def test_earlier_figure_declarations_keep_their_digest() -> None:
    spec = FigureSpec("trend", 100, 70, (
        PanelSpec("curve", "line", title="R", dataset="data:points", x="x", y="y"), PanelSpec("o", "asset", path="a.png"),
    ), columns=2)
    assert digest_json(spec.to_dict()) == "sha256:62a6c9223576f16fe8a86f074c3aa0f569f1213ba28015ce8c65ae1711b4c780"


def test_external_svg_stays_vector_in_svg_and_reports_raster_elsewhere(tmp_path: Path) -> None:
    pytest.importorskip("pymupdf")
    (tmp_path / "scheme.svg").write_text(SVG.format(""), encoding="utf-8")
    spec = FigureSpec("schemes", 80, 40, tuple(PanelSpec(name, "asset", path="scheme.svg") for name in ("one", "two")), columns=2)
    figure = resolve_figure(spec, workspace=tmp_path)
    artifact = render_figure(figure, format="svg")
    svg = etree.fromstring(artifact.payload)
    assert not svg.xpath('//*[local-name()="image"]')
    ids = svg.xpath("//@id")
    assert len(ids) == len(set(ids)) and {"one--edge", "two--edge"} <= set(ids)
    assert set(svg.xpath('//*[starts-with(@clip-path, "url(#")]/@clip-path')) == {
        "url(#one--edge)", "url(#two--edge)", "url(#one--clip)", "url(#two--clip)",
    }

    def vector(item) -> str:
        return next(entry.status for entry in item.capabilities.capabilities if entry.name == "figure.vector")

    assert vector(artifact) == "supported"
    page = render_figure(figure, format="html")
    assert vector(page) == "degraded" and check_html_contract(page.payload).ok
    with Image.open(BytesIO(render_figure(figure).payload)) as raster:
        assert raster.getpixel((raster.width // 4, raster.height // 2))[:3] == pytest.approx((0xDD, 0x88, 0x33), abs=3)


def test_pdf_export_keeps_vector_marks_text_and_size_or_reports_the_loss(plots: Path, monkeypatch) -> None:
    fitz = pytest.importorskip("pymupdf")
    (plots / "scheme.svg").write_text(SVG.format(""), encoding="utf-8")
    spec = _pair(legend="top", extra=(PanelSpec("scheme", "asset", path="scheme.svg"),))
    figure = resolve_figure(spec, workspace=plots)
    artifact = render_figure(figure, format="pdf")
    assert artifact.payload == render_figure(figure, format="pdf").payload
    with fitz.open(stream=artifact.payload, filetype="pdf") as pdf:
        page = pdf[0]
        assert not page.get_images() and len(page.get_drawings()) >= 7
        assert {"low", "high", "mid"} <= set(page.get_text().split())
        size = tuple(value * 25.4 / 72 for value in (page.rect.width, page.rect.height))
        assert size == pytest.approx((140, 70), abs=0.01)
    written = write_figure(artifact, plots / "pair.pdf")
    assert written.digest == digest_bytes((plots / "pair.pdf").read_bytes())

    def status(item) -> str:
        return next(entry.status for entry in item.capabilities.capabilities if entry.name == "figure.vector")

    assert status(artifact) == "supported"
    monkeypatch.setitem(sys.modules, "pymupdf", None)
    native = resolve_figure(_pair(), workspace=plots)
    raster = render_figure(native, format="pdf")
    assert status(raster) == "unavailable"
    assert write_figure(raster, plots / "raster.pdf").output.is_file()


@pytest.mark.parametrize("hostile", [
    "<script>alert(1)</script>", '<rect onload="alert(1)"/>', '<image href="https://example.invalid/a.png"/>',
    '<use xlink:href="other.svg#part"/>', '<rect style="fill:url(https://example.invalid/a)"/>',
    "<style>@import 'https://example.invalid/a.css';</style>", "<foreignObject/>", "<style>rect { fill: red }</style>",
    '<defs><linearGradient id="fade"/></defs>',
])
def test_hostile_svg_asset_is_refused(tmp_path: Path, hostile: str) -> None:
    (tmp_path / "scheme.svg").write_text(SVG.format(hostile), encoding="utf-8")
    spec = FigureSpec("scheme", 80, 40, (PanelSpec("one", "asset", path="scheme.svg"),))
    with pytest.raises(ValueError, match="panel one"):
        resolve_figure(spec, workspace=tmp_path)


def test_plot_exported_as_svg_by_another_program_is_usable(tmp_path: Path) -> None:
    pytest.importorskip("pymupdf")
    pyplot = pytest.importorskip("matplotlib.figure")
    drawing = pyplot.Figure(figsize=(2, 1))
    drawing.add_axes((0, 0, 1, 1)).plot([0, 1], [0, 1], color="#cc2200", linewidth=8)
    drawing.savefig(tmp_path / "plot.svg")
    figure = resolve_figure(FigureSpec("plot", 60, 30, (PanelSpec("one", "asset", path="plot.svg"),)), workspace=tmp_path)
    with Image.open(BytesIO(render_figure(figure).payload)) as raster:
        center = raster.getpixel((raster.width // 2, raster.height // 2))
    assert center[:3] == pytest.approx((0xCC, 0x22, 0), abs=3)
    assert etree.fromstring(render_figure(figure, format="svg").payload) is not None


# -- slice V5: a float label is a semantic anchor ---------------------------------------------------------------


def test_float_labels_are_anchors_links_and_survive_a_latex_round_trip(tmp_path: Path) -> None:
    Image.new("RGB", (9, 9)).save(tmp_path / "x.png")
    source = tmp_path / "a.tex"
    source.write_text(r"""\documentclass{article}
\begin{document}
See \ref{fig:a}, \ref{tab:b} and \ref{tab:c}.

\begin{figure}
\includegraphics{x.png}
\caption{Observed {nested} points}
% \label{fig:commented}
\label{fig:a}
\end{figure}

\begin{table}
\caption{Inside\label{tab:b}}
\begin{tabular}{l}
a \\
\end{tabular}
\end{table}

\begin{table}
\caption{Outside}
\begin{tabular}{l}
b \\
\end{tabular}
\label{tab:c}
\end{table}
\end{document}
""", encoding="utf-8")
    (tmp_path / "out").mkdir()
    convert(source, tmp_path / "out" / "b.tex")
    (tmp_path / "out" / "c").mkdir()
    for path in (source, tmp_path / "out" / "b.tex"):
        loaded = read(path)
        assert "latex.float_label" not in {item.code for item in loaded.diagnostics}
        for label, kind in (("fig:a", "figure"), ("tab:b", "caption"), ("tab:c", "table")):
            resolution = resolve_block(loaded.document, Anchor("a", label=label))
            assert resolution.state == "resolved" and resolution.block.kind == kind
        assert resolve_block(loaded.document, Anchor("a", label="fig:commented")).state == "unresolved"
        page = render_document(loaded.document, document_id="a")
        assert "html.unresolved_reference" not in {item.code for item in page.diagnostics}
        tree = html.fromstring(page.html)
        target, = tree.xpath("//a[text()='fig:a']/@href")
        assert tree.get_element_by_id(target[1:]).tag == "figure"
    result = convert(source, tmp_path / "out" / "c" / "c.md")
    assert {item.details["label"] for item in result.loss_report.diagnostics if item.code == "markdown.float_label"} == {"fig:a", "tab:c"}
