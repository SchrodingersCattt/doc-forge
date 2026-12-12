"""Publication safeguards over scientific data and canonical inputs."""

from __future__ import annotations

import json
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from runpy import run_path
from zipfile import ZipFile

import pytest
from docx import Document
from lxml import html
from PIL import Image

from docforge.api import read
from docforge.arguments import Anchor, ArgumentGraph, Claim, Evidence, block_anchor_digest, record_review, write_graph
from docforge.cli import main
from docforge.compile import BuildRequest, PlanningError, compile_targets, load_spec, plan_build, run_plan
from docforge.contracts import Actor, Capability, CapabilityReport, digest_bytes
from docforge.data import DataResolver, candidate_lock, read_lock, read_registry, recorded_run, write_lock
from docforge.figures import FigureProvider, ProviderRender
from docforge.obligations import FileEvidenceResolver, ReceiptStore, evaluate, load_policy, run_checks
from docforge.workspace import load_workspace_audit, preview


def _json(root: Path, name: str, payload: object) -> Path:
    path = root / name
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _files(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in root.rglob("*") if path.is_file()}


def _lock(root: Path) -> None:
    write_lock(root, candidate_lock(root, read_registry(root)))


@pytest.fixture
def project(tmp_path: Path) -> tuple[Path, dict]:
    root = tmp_path / "project"
    root.mkdir()
    with recorded_run(root, id="observe") as run:
        run.write_table("points", "points.csv", [{"case": "a", "x": 1, "y": 2}, {"case": "b", "x": 2, "y": 3}],
                        key=["case"])
    _lock(root)
    for name in ("main", "supplement"):
        (root / f"{name}.md").write_bytes(f"# {name.title()}\r\n\r\nNotes on the measurements.\r\n".encode())
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": name, "source": {"format": "markdown", "inputs": [f"{name}.md"]},
                       "outputs": ["html", "docx"]} for name in ("main", "supplement")],
        "policy": {"scientific": {}},
    }
    _json(root, "docforge.pipeline.json", spec)
    return root, spec


def _compile(root: Path, *, strict: bool = False, formats: tuple[str, ...] = ("html",), **kwargs):
    return compile_targets(root, load_spec(root), BuildRequest(targets=("main",), formats=formats, strict=strict), **kwargs)


@pytest.mark.parametrize("destination", ["dist", "dist.previous", ".docforge-failed-repeat"])
def test_publication_refuses_to_replace_directories_that_hold_canonical_inputs(project, destination: str) -> None:
    root, spec = project
    assert _compile(root).success
    assert _compile(root).success
    protected = root / destination
    if not protected.exists():
        protected.mkdir()
        (protected / "manifest.json").write_bytes((root / "dist" / "manifest.json").read_bytes())
    (protected / "accepted.md").write_bytes((root / "main.md").read_bytes())
    spec["documents"][0]["source"]["inputs"] = [f"{destination}/accepted.md"]
    _json(root, "docforge.pipeline.json", spec)
    before = _files(root)

    with pytest.raises(PlanningError, match="overlaps input"):
        _compile(root, run_id="repeat")

    assert _files(root) == before


def test_publication_cannot_enter_a_declared_resource_tree_or_consume_an_unselected_source(project) -> None:
    root, spec = project
    resources = root / "materials"
    resources.mkdir()
    (resources / "asset.txt").write_text("source material", encoding="utf-8")
    spec["documents"][0]["source"]["resources"] = ["materials"]
    _json(root, "docforge.pipeline.json", spec)
    with pytest.raises(PlanningError, match="overlaps input 'materials'"):
        _compile(root, output_dir=resources / "release")
    assert not (resources / "release").exists()

    (root / "nested").mkdir()
    (root / "nested/supplement.md").write_bytes((root / "supplement.md").read_bytes())
    spec["documents"][1]["source"]["inputs"] = ["nested/supplement.md"]
    _json(root, "docforge.pipeline.json", spec)
    with pytest.raises(PlanningError, match="overlaps input 'nested/supplement.md'"):
        _compile(root, output_dir=root / "nested")


@pytest.mark.parametrize("destination", ["dist", "dist.previous"])
def test_main_release_preserves_unselected_markdown_image(project, destination: str) -> None:
    root, spec = project
    assert _compile(root).success
    assert _compile(root).success
    asset = f"{destination}/supplement-evidence.png"
    Image.new("RGB", (16, 8), color="#2266aa").save(root / asset)
    (root / "text").mkdir()
    (root / "text/supplement.md").write_text(
        f"# Supplement\n\n![Supplement evidence](../{asset})\n", encoding="utf-8",
    )
    spec["documents"][1]["source"]["inputs"] = ["text/supplement.md"]
    _json(root, "docforge.pipeline.json", spec)
    before = _files(root)

    with pytest.raises(PlanningError, match="overlaps input.*supplement-evidence.png"):
        _compile(root)

    assert _files(root) == before
    draft = preview(root, load_spec(root), ("supplement",))
    assert draft.success, draft.pipeline.report
    page = html.parse(str(draft.manifest.parent / "supplement.html"))
    src, = page.xpath('//img[@alt="Supplement evidence"]/@src')
    assert src.startswith("data:image/png;base64,")


def test_implicit_input_protection_includes_previously_published_artifacts(project) -> None:
    root, spec = project
    Image.new("RGB", (16, 8), color="#2266aa").save(root / "evidence.png")
    spec["stages"] = [{"id": "retain-evidence", "kind": "copy-artifact", "produces": ["evidence"], "parameters": {
        "source": "evidence.png", "artifact_id": "evidence", "role": "evidence", "output": "supplement-evidence.png",
    }}]
    _json(root, "docforge.pipeline.json", spec)
    result = _compile(root)
    assert result.success, result.pipeline.report
    assert "supplement-evidence.png" in (root / "dist/manifest.json").read_text(encoding="utf-8")

    del spec["stages"]
    (root / "supplement.md").write_text(
        "# Supplement\n\n![Supplement evidence](dist/supplement-evidence.png)\n", encoding="utf-8",
    )
    _json(root, "docforge.pipeline.json", spec)
    before = _files(root)
    with pytest.raises(PlanningError, match="overlaps input 'dist/supplement-evidence.png'"):
        _compile(root)
    assert _files(root) == before


@pytest.mark.parametrize(("command", "dependency"), [
    (r"\input{dist/accepted}", "accepted.tex"),
    (r"\includegraphics{dist/accepted.png}", "accepted.png"),
    (r"\lstinputlisting{dist/accepted.txt}", "accepted.txt"),
])
def test_main_release_preserves_unselected_tex_dependencies(project, command: str, dependency: str) -> None:
    root, spec = project
    assert _compile(root).success
    path = root / "dist" / dependency
    if path.suffix == ".png":
        Image.new("RGB", (16, 8), color="#2266aa").save(path)
    else:
        path.write_text("A fragment from the prior publication", encoding="utf-8")
    (root / "fragment.tex").write_text(command, encoding="utf-8")
    (root / "supplement.tex").write_text(r"\input{fragment}", encoding="utf-8")
    spec["documents"][1]["source"] = {"format": "latex", "main": "supplement.tex"}
    _json(root, "docforge.pipeline.json", spec)
    before = _files(root)

    with pytest.raises(PlanningError, match="overlaps input 'dist/accepted"):
        _compile(root)

    assert _files(root) == before


def test_main_release_preserves_tex_companion_dependencies_declared_through_a_profile(project) -> None:
    root, spec = project
    assert _compile(root).success
    (root / "dist/accepted.txt").write_text("A published table reused by the supplement", encoding="utf-8")
    (root / "primary.tex").write_text(r"\section{Observations}", encoding="utf-8")
    (root / "auxiliary.tex").write_text(r"\lstinputlisting{dist/accepted.txt}", encoding="utf-8")
    spec["documents"][1]["source"] = {"format": "latex", "main": "primary.tex"}
    spec["policy"]["compile"] = {"profiles": {"publication": {"targets": {
        "supplement": {"tex-docx": {"si": "auxiliary.tex", "target": "si"}},
    }}}}
    _json(root, "docforge.pipeline.json", spec)
    before = _files(root)

    with pytest.raises(PlanningError, match="overlaps input 'dist/accepted.txt'"):
        _compile(root)

    assert _files(root) == before


def test_main_release_ignores_missing_unused_sources_and_literal_image_examples(project) -> None:
    root, spec = project
    assert _compile(root).success
    (root / "supplement.md").write_text(
        "# Supplement\n\n```markdown\n![Literal image example](dist/main.html)\n```\n", encoding="utf-8",
    )
    spec["documents"][1]["source"]["inputs"].append("missing/other.md")
    spec["policy"]["compile"] = {"targets": {"supplement": {"markdown-docx": {"template": "missing/base.docx"}}}}
    _json(root, "docforge.pipeline.json", spec)
    result = _compile(root)
    assert result.success, result.pipeline.report


def test_main_release_protects_an_unselected_template_declared_in_a_profile(project) -> None:
    root, spec = project
    assert _compile(root).success
    Document().save(root / "dist/supplement-template.docx")
    spec["policy"]["compile"] = {"profiles": {"publication": {"targets": {
        "supplement": {"markdown-docx": {"template": "dist\\supplement-template.docx"}},
    }}}}
    _json(root, "docforge.pipeline.json", spec)
    before = _files(root)

    with pytest.raises(PlanningError, match="overlaps input 'dist/supplement-template.docx'"):
        _compile(root)

    assert _files(root) == before


def _published_input(root: Path, spec: dict, name: str, payload: bytes, *, owned: bool) -> Path:
    location = root / "dist" / name
    if owned:
        (root / name).write_bytes(payload)
        spec["stages"] = [{"id": "source-asset", "kind": "copy-artifact", "produces": ["asset"], "parameters": {
            "source": name, "artifact_id": "asset", "role": "asset", "output": name,
        }}]
        _json(root, "docforge.pipeline.json", spec)
    result = _compile(root)
    assert result.success, result.pipeline.report
    if owned:
        assert name in (root / "dist/manifest.json").read_text(encoding="utf-8")
        del spec["stages"]
    else:
        location.write_bytes(payload)
    return location


@pytest.mark.parametrize(("kind", "owned"), [("asset", False), ("scene", True)])
def test_main_release_protects_unselected_figure_panel_files(project, kind: str, owned: bool) -> None:
    root, spec = project
    png = BytesIO()
    Image.new("RGB", (16, 8), color="#2266aa").save(png, format="PNG")
    asset = _published_input(root, spec, "panel.png", png.getvalue(), owned=owned)
    # Build the plan before the figure's independent declaration is updated.
    # The output check should look at its current paths without rendering it.
    panel = {"id": "overview", "kind": kind}
    if kind == "asset":
        panel["path"] = "separate/panel.png"
    else:
        panel.update(provider="custom-scene", inputs={"snapshot": "separate/panel.png"})
    figure_spec = {"schema": "docforge.figure.v1", "id": "overview", "width_mm": 65, "height_mm": 35, "panels": [panel]}
    _json(root, "supplement-figure.json", figure_spec)
    spec["policy"]["scientific"]["targets"] = {"supplement": {"figures": {"overview": "supplement-figure.json"}}}
    _json(root, "docforge.pipeline.json", spec)
    (root / "supplement.md").write_text(
        "# Supplement\n\n![Saved panel](docforge-figures/overview.png)\n", encoding="utf-8",
    )
    parsed = load_spec(root)
    request = BuildRequest(targets=("main",), formats=("html",), strict=True)
    plan = plan_build(parsed, request, workspace=root)
    if kind == "asset":
        panel["path"] = asset.relative_to(root).as_posix()
    else:
        panel["inputs"]["snapshot"] = asset.relative_to(root).as_posix()
    _json(root, "supplement-figure.json", figure_spec)
    before = _files(root)

    with pytest.raises(PlanningError, match="overlaps input 'dist/panel.png'"):
        run_plan(plan, root)
    assert _files(root) == before

    calls = []

    def render_scene(context):
        calls.append(context.panel_id)
        return ProviderRender(context.inputs["snapshot"], CapabilityReport("scene", (Capability("scene.capture", "supported"),)))

    providers = {"custom-scene": FigureProvider("custom-scene", digest_bytes(b"saved scene renderer"), render_scene)}
    draft = preview(root, parsed, ("supplement",), figure_providers=providers)
    assert draft.success, draft.pipeline.report
    assert calls == (["overview"] if kind == "scene" else [])
    page = html.parse(str(draft.manifest.parent / "supplement.html"))
    assert page.xpath('//image[starts-with(@href,"data:image/png;base64,")]')


@pytest.mark.parametrize(("kind", "owned"), [("code", True), ("unregistered-input", False)])
def test_main_release_protects_transitive_registered_producer_files(project, kind: str, owned: bool) -> None:
    root, spec = project
    source = b"def result(value):\n    return value / 2\n"
    raw = b"5\n"
    if kind == "code":
        published = _published_input(root, spec, "reduce.py", source, owned=owned)
        code, observation = published, root / "raw.txt"
        observation.write_bytes(raw)
    else:
        published = _published_input(root, spec, "raw.txt", raw, owned=owned)
        observation, code = published, root / "reduce.py"
        code.write_bytes(source)

    with recorded_run(root, id="reduce", code=[code.relative_to(root).as_posix()]) as run:
        run.input(observation.relative_to(root))
        result = run_path(str(code))["result"](float(observation.read_text(encoding="utf-8")))
        run.write_json("intermediate", "intermediate.json", {"mean": result})
    with recorded_run(root, id="report") as run:
        run.input("data:intermediate")
        result = json.loads((root / "intermediate.json").read_text(encoding="utf-8"))
        run.write_json("supplement-summary", "supplement-summary.json", result)
    _lock(root)
    ref = "data:supplement-summary#/mean"
    (root / "supplement.md").write_text(f"# Supplement\n\nThe mean is {{{{df mean {ref}}}}}.\n", encoding="utf-8")
    spec["policy"]["scientific"]["targets"] = {"supplement": {"public_evidence": [ref], "required": ["mean"]}}
    _json(root, "docforge.pipeline.json", spec)
    before = _files(root)

    with pytest.raises(PlanningError, match=f"overlaps input 'dist/{published.name}'"):
        _compile(root, strict=True)

    assert _files(root) == before
    released = compile_targets(
        root, load_spec(root), BuildRequest(targets=("supplement",), formats=("html",), strict=True),
        output_dir=root / "supplement-release",
    )
    assert released.success, released.pipeline.report
    page = html.parse(str(released.manifest.parent / "supplement.html"))
    assert page.xpath('//*[@data-df-occurrence="occurrence:supplement/mean"]/text()') == ["2.5"]


def test_main_release_needs_no_unavailable_unselected_scientific_resources(project) -> None:
    root, spec = project
    with recorded_run(root, id="unavailable") as run:
        run.write_json("unavailable", "unavailable.json", {"mean": 2})
    _lock(root)
    pending = read_registry(root).get("unavailable")
    (root / pending.path).unlink()
    (root / pending.receipt).write_text("corrupt receipt", encoding="utf-8")
    (root / "invalid-figure.json").write_text("invalid figure declaration", encoding="utf-8")
    _json(root, "unavailable-scene.json", {
        "schema": "docforge.figure.v1", "id": "scene", "width_mm": 65, "height_mm": 35,
        "panels": [{"id": "overview", "kind": "scene", "provider": "unconfigured-scene", "inputs": {"snapshot": "missing.png"}}],
    })
    spec["policy"]["scientific"]["targets"] = {"supplement": {
        "figures": {"unavailable": "missing-figure.json", "invalid": "invalid-figure.json", "scene": "unavailable-scene.json"},
        "public_evidence": ["data:unavailable#/mean"],
    }}
    _json(root, "docforge.pipeline.json", spec)
    result = _compile(root, strict=True)
    assert result.success, result.pipeline.report


def test_publication_protects_spec_origin_outside_the_workspace(project) -> None:
    root, spec = project
    output = root.parent / "release"
    output.mkdir()
    spec_file = _json(output, "accepted.json", spec)
    with pytest.raises(PlanningError, match="overlaps input 'accepted.json'"):
        compile_targets(root, load_spec(root, spec_file), BuildRequest(formats=("html",)), output_dir=output)
    assert json.loads(spec_file.read_text(encoding="utf-8")) == spec


def _configure_audit(root: Path, spec: dict) -> None:
    (root / "main.md").write_text("# Study\n\n![Observed points](docforge-figures/points.png)\n", encoding="utf-8")
    _json(root, "figure.json", {
        "schema": "docforge.figure.v1", "id": "points", "width_mm": 85, "height_mm": 50,
        "panels": [{"id": "curve", "kind": "scatter", "dataset": "data:points", "x": "x", "y": "y"}],
    })
    _json(root, "population.json", {"expected": ["a", "b"]})
    _json(root, "audit.json", {
        "schema": "docforge.audit.policy.v1", "id": "study", "version": "1",
        "obligations": [{"id": "coverage", "target": "data:points", "requires": [{"coverage": {
            "population": {"ref": "data:external-population#/expected"},
            "observations": {"ref": "data:points", "key": "case"},
        }}]}],
    })
    _audit_map(root, "points.csv")
    spec["policy"]["scientific"] = {
        "audit": {"policy": "audit.json", "artifacts": "audit-map.json"},
        "targets": {"main": {"figures": {"points": "figure.json"}, "public_evidence": ["data:points"]}},
    }
    _json(root, "docforge.pipeline.json", spec)
    audit = load_workspace_audit(root)
    run_checks(audit.policy, audit.resolver, store=audit.store)
    assert not evaluate(audit.policy, audit.resolver, audit.store).unmet()


def _audit_map(root: Path, points: str) -> None:
    _json(root, "audit-map.json", {"schema": "docforge.audit.artifacts.v1", "artifacts": {
        "data:points": {"path": points, "key": "case"}, "data:external-population": {"path": "population.json"},
    }})


def test_publication_refuses_coverage_for_different_materialized_data(project) -> None:
    root, spec = project
    _configure_audit(root, spec)
    assert _compile(root, strict=True).success
    before = _files(root / "dist")

    (root / "old-points.csv").write_bytes((root / "points.csv").read_bytes())
    with recorded_run(root, id="reobserve") as run:
        run.write_table("points", "points.csv", [{"case": "a", "x": 1, "y": 2}], key=["case"])
    _lock(root)
    _audit_map(root, "old-points.csv")
    policy = load_policy(root / "audit.json")
    resolver = FileEvidenceResolver.from_file(root, root / "audit-map.json")
    standalone = ReceiptStore(root, "standalone-receipts")
    run_checks(policy, resolver, store=standalone)
    assert not evaluate(policy, resolver, standalone).unmet()

    for strict in (False, True):
        build = _compile(root, strict=strict)
        assert not build.success
        assert any(item.code == "audit.unavailable" and "materialized data" in item.message
                   for item in build.pipeline.diagnostics)
        assert _files(root / "dist") == before

    draft = preview(root, load_spec(root), ("main",))
    assert draft.success
    assert any(item.code == "audit.unavailable" and item.severity == "warning" for item in draft.pipeline.diagnostics)
    inspection = html.parse(str(draft.manifest.parent / "main.html"))
    assert len(inspection.xpath('//*[contains(@class,"df-mark")]')) == 1


def test_default_publication_requires_receipts_but_preview_remains_readable(project) -> None:
    root, spec = project
    _configure_audit(root, spec)
    assert _compile(root, strict=True).success
    before = _files(root / "dist")
    for receipt in (root / "audit/receipts").glob("o.*.json"):
        receipt.unlink()

    build = _compile(root)
    assert not build.success
    assert any(item.code == "audit.missing" and item.severity == "error" for item in build.pipeline.diagnostics)
    assert _files(root / "dist") == before

    draft = preview(root, load_spec(root), ("main",))
    assert draft.success
    assert any(item.code == "audit.missing" and item.severity == "warning" for item in draft.pipeline.diagnostics)


def test_default_publication_can_report_an_unmet_advisory_obligation(project) -> None:
    root, spec = project
    _configure_audit(root, spec)
    advisory = json.loads((root / "audit.json").read_text(encoding="utf-8"))
    advisory["obligations"][0]["severity"] = "advisory"
    _json(root, "audit.json", advisory)
    for receipt in (root / "audit/receipts").glob("o.*.json"):
        receipt.unlink()
    build = _compile(root)
    assert build.success, build.pipeline.report
    assert any(item.code == "audit.missing" and item.severity == "warning" for item in build.pipeline.diagnostics)


def test_combined_release_embeds_ordinary_markdown_images_in_both_outputs(project) -> None:
    root, spec = project
    (root / "media").mkdir()
    Image.new("RGB", (12, 10), color="#2266aa").save(root / "media/ordinary.png")
    (root / "main.md").write_text("# Main\n\n![Ordinary image](media/ordinary.png)\n", encoding="utf-8")
    build = _compile(root, formats=("docx", "html"), strict=True)
    assert build.success, build.pipeline.report
    assert len(Document(root / "dist/main.docx").inline_shapes) == 1
    page = html.parse(str(root / "dist/main.html"))
    src, = page.xpath('//img[@alt="Ordinary image"]/@src')
    assert src.startswith("data:image/png;base64,")


def test_scientific_template_drops_core_comment_and_keeps_author_metadata(project) -> None:
    root, spec = project
    template = Document()
    template.add_paragraph("Sample body")
    template.core_properties.comments = "private template comment"
    template.core_properties.keywords = "public keywords"
    template.save(root / "template.docx")
    (root / "metadata.md").write_text("# TITLE\n\nPublic title\n\n# AUTHORS\n\nA. Author\n", encoding="utf-8")
    spec["policy"]["compile"] = {"backends": {"markdown-docx": {"template": "template.docx", "metadata": "metadata.md"}}}
    _json(root, "docforge.pipeline.json", spec)
    build = _compile(root, formats=("docx",), strict=True)
    assert build.success, build.pipeline.report
    published = Document(root / "dist/main.docx").core_properties
    assert (published.title, published.author, published.keywords) == ("Public title", "A. Author", "public keywords")
    assert published.comments == ""
    with ZipFile(root / "dist/main.docx") as package:
        assert b"private template comment" not in package.read("docProps/core.xml")
    assert Document(root / "template.docx").core_properties.comments == "private template comment"

    legacy = root / "legacy.docx"
    assert main(["md2docx", str(root / "main.md"), "-o", str(legacy), "--template", str(root / "template.docx"),
                 "--metadata", str(root / "metadata.md")]) == 0
    assert Document(legacy).core_properties.comments == "private template comment"


def test_scene_provider_free_form_diagnostic_stays_local(project) -> None:
    root, spec = project
    _configure_audit(root, spec)
    figure = json.loads((root / "figure.json").read_text(encoding="utf-8"))
    figure["panels"].append({"id": "scene", "kind": "scene", "provider": "scene", "inputs": {"image": "scene.png"}})
    _json(root, "figure.json", figure)
    image = BytesIO()
    Image.new("RGB", (16, 12), color="#2266aa").save(image, format="PNG")
    (root / "scene.png").write_bytes(image.getvalue())

    def render_scene(context):
        return ProviderRender(context.inputs["image"], CapabilityReport(
            "scene", (Capability("scene.capture", "supported", "A reviewer memo kept with the saved scene."),),
        ))

    provider = FigureProvider("scene", digest_bytes(b"scene renderer"), render_scene)
    build = _compile(root, strict=True, figure_providers={"scene": provider})
    assert build.success, build.pipeline.report
    rendered = (root / "dist/main.html").read_text(encoding="utf-8")
    assert "reviewer memo" not in rendered
    page = html.fromstring(rendered)
    records = json.loads(page.get_element_by_id("df-metadata").text)["resources"]
    scene, = (entry for ref, entry in records.items() if ref.startswith("figure:points/scene@"))
    assert scene["capabilities"] == {"subject": "scene", "capabilities": [{"name": "scene.capture", "status": "supported"}]}


def test_main_release_ignores_independent_claim_and_checks_real_premises(project) -> None:
    root, spec = project
    spec["policy"]["scientific"]["arguments"] = "docforge.arguments.json"
    _json(root, "docforge.pipeline.json", spec)
    claims = []
    data = "data:points"
    version = DataResolver(root, read_registry(root), read_lock(root)).resolve_table(data).version
    for target in ("main", "supplement"):
        para = read(root / f"{target}.md").document.blocks[1]
        claims.append(Claim(target, "Notes on the measurements.", "result",
                            anchors=(Anchor(target, block=para.id, block_digest=block_anchor_digest(para)),),
                            evidence=(Evidence(data, "supports"),)))

    def review(graph: ArgumentGraph, round_id: str) -> None:
        for claim in reversed(graph.claims):
            graph = record_review(graph, claim.id, actor=Actor("human", "reviewer"), verdict="accepted", evidence_versions={data: version},
                                  root=root, relative_path=f"{claim.id}.{round_id}.review.json")
        write_graph(graph, root, overwrite=True)

    review(ArgumentGraph(tuple(claims)), "initial")
    released = _compile(root, strict=True)
    assert released.success, released.pipeline.report
    before = _files(root / "dist")

    dependent = replace(claims[0], evidence=(*claims[0].evidence, Evidence("claim:supplement", "supports")))
    review(ArgumentGraph((dependent, claims[1])), "dependent")
    blocked = _compile(root, strict=True)
    assert not blocked.success
    assert any(item.code == "argument.anchor.unchecked" and item.details["document"] == "supplement"
               for item in blocked.pipeline.diagnostics)
    assert _files(root / "dist") == before
