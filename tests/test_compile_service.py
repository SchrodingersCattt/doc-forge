"""Running compile plans on PipelineRunner, the ``docforge compile`` command and legacy equivalence."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

import pytest
from docx import Document

from docforge.cli import main
from docforge.compile import (
    BuildRequest,
    PlanningError,
    compile_targets,
    load_spec,
    plan_build,
    run_plan,
)
from docforge.contracts import absolute_path_locations
from docforge.pipeline import Registry, ValidationReport

BODY = """# Results

A paragraph with **bold**, *italic* and `code` text.

## Details

- first item
- second item

| Name | Value |
| --- | --- |
| alpha | 1.5 |
| beta | 2.0 |

Closing paragraph.
"""

TEMPLATE_OPTIONS = {"template": "template.docx", "metadata": "meta.md", "bibliography": "refs.json"}


def _spec() -> dict:
    return {
        "schema": "docforge.pipeline.v1",
        "documents": [
            {"id": "note", "source": {"format": "markdown", "inputs": ["text/body.md"]}, "outputs": ["docx"]},
            {"id": "main", "source": {"format": "markdown", "inputs": ["text/main.md"]}, "outputs": ["docx"]},
            {
                "id": "si", "source": {"format": "markdown", "inputs": ["text/si.md"]}, "outputs": ["docx"],
                "depends_on": ["main"],
            },
        ],
        "policy": {"compile": {
            "targets": {
                "main": {"markdown-docx": dict(TEMPLATE_OPTIONS)},
                "si": {"markdown-docx": {**TEMPLATE_OPTIONS, "numbering_prefix": "S"}},
            },
            "profiles": {"draft": {"backends": {"markdown-docx": {"title": "Draft title"}}}},
        }},
    }


def _workspace(root: Path) -> Path:
    (root / "text").mkdir(parents=True)
    (root / "text" / "body.md").write_text(BODY, encoding="utf-8")
    (root / "text" / "main.md").write_text("# Introduction\n\nMain \\citep{shared}.\n", encoding="utf-8")
    (root / "text" / "si.md").write_text("# Supplement\n\nSupplement \\mainref{shared}\\citep{extra}.\n", encoding="utf-8")
    (root / "refs.json").write_text(
        json.dumps({"shared": "Shared. Synthetic Journal. 2020.", "extra": "Extra. Synthetic Journal. 2021."}),
        encoding="utf-8",
    )
    (root / "meta.md").write_text("# TITLE\n\nSynthetic title\n", encoding="utf-8")
    template = Document()
    template.add_paragraph("Sample body")
    template.save(root / "template.docx")
    (root / "docforge.pipeline.json").write_text(json.dumps(_spec()), encoding="utf-8")
    return root


def _part(path: Path, name: str = "word/document.xml") -> bytes:
    with zipfile.ZipFile(path) as package:
        return package.read(name)


def _tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def _manifest(directory: Path) -> dict:
    return json.loads((directory / "manifest.json").read_text(encoding="utf-8"))


def _compile_provenance(manifest: dict) -> dict[str, dict]:
    return {
        stage: result["provenance"]["compile"]
        for stage, result in manifest["stages"].items()
        if "compile" in result["provenance"]
    }


def test_standalone_markdown_matches_legacy_md2docx(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    options = {"title": "Synthetic note", "numbering_prefix": "S", "font_family": "Arial", "heading_before": 6}
    result = compile_targets(root, _spec(), BuildRequest(targets=("note",), overrides=options), output_dir=tmp_path / "out")
    assert result.success, result.pipeline.report
    legacy = tmp_path / "legacy.docx"
    code = main([
        "md2docx", str(root / "text" / "body.md"), "-o", str(legacy), "--title", "Synthetic note",
        "--numbering-prefix", "S", "--font", "Arial", "--heading-before", "6",
    ])
    assert code == 0
    # Compared byte for byte: nothing in this part differs between two runs.
    assert _part(tmp_path / "out" / "note.docx") == _part(legacy)


def test_template_backed_build_matches_legacy_and_hands_off_citations(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    result = compile_targets(root, _spec(), BuildRequest(targets=("si",)), output_dir=tmp_path / "out")
    assert result.success, result.pipeline.report
    out = tmp_path / "out"
    assert {item.id for item in result.pipeline.artifacts} == {"main.docx", "main.citations", "si.docx", "si.citations"}
    si_text = "\n".join(paragraph.text for paragraph in Document(out / "si.docx").paragraphs)
    assert "[1,S1]" in si_text
    assert "S1.\tExtra." in si_text and "Shared." not in si_text
    citations = json.loads((out / "main.citations.json").read_text(encoding="utf-8"))
    assert citations["citation_map"] == {"shared": 1}
    assert absolute_path_locations(citations) == ()
    # No assembly sidecar directory leaks into the publication.
    assert not (out / "_manifests").exists()

    legacy = tmp_path / "legacy" / "main.docx"
    code = main([
        "md2docx", str(root / "text" / "main.md"), "-o", str(legacy), "--template", str(root / "template.docx"),
        "--metadata", str(root / "meta.md"), "--bibliography", str(root / "refs.json"),
    ])
    assert code == 0
    assert _part(out / "main.docx") == _part(legacy)


def test_supplement_uses_local_numbers_for_citep_even_for_a_shared_key(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    (root / "text" / "si.md").write_text("# Supplement\n\nLocal \\citep{shared,extra}.\n", encoding="utf-8")
    result = compile_targets(root, _spec(), BuildRequest(targets=("si",)), output_dir=tmp_path / "out")
    assert result.success, result.pipeline.report
    paragraphs = [paragraph.text for paragraph in Document(tmp_path / "out" / "si.docx").paragraphs]
    assert "Local [S1–S2]." in paragraphs
    assert any(text.startswith("S1.\tShared.") for text in paragraphs)
    assert any(text.startswith("S2.\tExtra.") for text in paragraphs)


def test_manifest_records_resolved_config_and_one_snapshot(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    request = BuildRequest(targets=("note", "si"), profile="draft")
    result = compile_targets(root, _spec(), request, output_dir=tmp_path / "out")
    assert result.success, result.pipeline.report
    manifest = _manifest(tmp_path / "out")
    assert absolute_path_locations(manifest) == ()
    provenance = _compile_provenance(manifest)
    assert set(provenance) == {"compile.note.docx", "compile.main.docx", "compile.si.docx"}
    assert {item["snapshot"] for item in provenance.values()} == {result.plan.snapshot.digest}
    for build in result.plan.builds:
        recorded = provenance[build.stage_id]
        assert recorded["config"] == build.config.to_manifest()
        assert recorded["config"]["values"]["title"] == "Draft title"
        assert recorded["config"]["origins"]["title"] == "project"
        assert recorded["pins"] == [pin.to_dict() for pin in build.pins]
    assert provenance["compile.si.docx"]["citations_from"] == "main"
    assert provenance["compile.si.docx"]["config"]["values"]["numbering_prefix"] == "S"


def test_python_and_cli_requests_resolve_identically(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _workspace(tmp_path / "ws")
    request = BuildRequest(targets=("note", "si"), profile="draft", overrides={"keep_comments": True, "title": "42"})
    python = compile_targets(root, load_spec(root), request, output_dir=tmp_path / "py", run_id="python")
    assert python.success, python.pipeline.report

    argv = [
        "compile", "note", "si", "--workspace", str(root), "--profile", "draft",
        "--set", "keep_comments=true", "--set", 'title="42"',
    ]
    assert main([*argv, "--plan"]) == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed == python.plan.to_dict()

    assert main([*argv, "--output-dir", str(tmp_path / "cli"), "--run-id", "cli"]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["success"] is True and summary["snapshot"] == python.plan.snapshot.digest

    from_python = _compile_provenance(_manifest(tmp_path / "py"))
    from_cli = _compile_provenance(_manifest(tmp_path / "cli"))
    assert {key: (value["config"], value["snapshot"]) for key, value in from_python.items()} == {
        key: (value["config"], value["snapshot"]) for key, value in from_cli.items()
    }


def test_set_value_without_json_is_text(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _workspace(tmp_path / "ws")
    assert main(["compile", "note", "--workspace", str(root), "--set", "title=plain text", "--plan"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["builds"][0]["config"]["values"]["title"] == "plain text"
    assert plan["builds"][0]["config"]["origins"]["title"] == "override"


def test_failed_required_gate_leaves_previous_publication_byte_identical(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    out = tmp_path / "out"
    first = compile_targets(root, _spec(), BuildRequest(targets=("note",)), output_dir=out)
    assert first.success and first.pipeline.publication_status == "published"
    published = _tree(out)

    (root / "text" / "body.md").write_text(BODY + "\nA new paragraph.\n", encoding="utf-8")
    spec = _spec()
    spec["gates"] = [{"id": "review", "kind": "review-signed-off", "required": True}]
    registry = Registry()
    registry.register_gate("review-signed-off", lambda context: ValidationReport("fail", ({
        "severity": "error", "code": "review.missing", "message": "no sign-off recorded",
    },)))
    second = compile_targets(root, spec, BuildRequest(targets=("note",)), output_dir=out, registry=registry)
    assert not second.success
    assert second.pipeline.publication_status == "failed"
    assert [item.code for item in second.pipeline.diagnostics] == ["review.missing"]
    assert _tree(out) == published
    assert not (tmp_path / "out.previous").exists()
    # The registry passed in is not modified.
    assert set(registry.stages) == set()


def test_input_changed_between_plan_and_run_fails_the_stage(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    plan = plan_build(_spec(), BuildRequest(targets=("note",)), workspace=root)
    (root / "text" / "body.md").write_text(BODY + "\nEdited after planning.\n", encoding="utf-8")
    result = run_plan(plan, root, output_dir=tmp_path / "out")
    assert not result.success
    stage = result.pipeline.stage_results["compile.note.docx"]
    assert stage.status == "fail"
    (diagnostic,) = stage.diagnostics
    assert diagnostic.code == "compile.input_changed"
    assert "text/body.md" in diagnostic.message
    assert not (tmp_path / "out").exists()


def test_input_removed_between_plan_and_run_fails_the_stage(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    plan = plan_build(_spec(), BuildRequest(targets=("main",)), workspace=root)
    (root / "refs.json").unlink()
    result = run_plan(plan, root, output_dir=tmp_path / "out")
    codes = [item.code for item in result.pipeline.stage_results["compile.main.docx"].diagnostics]
    assert codes == ["compile.input_missing"]


def test_degraded_capability_is_a_warning_and_fails_under_strict(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    lenient = compile_targets(
        root, _spec(), BuildRequest(targets=("note",), overrides={"skip_images": True}), output_dir=tmp_path / "a",
    )
    assert lenient.success
    assert [item.code for item in lenient.pipeline.diagnostics] == ["capability.degraded"]
    strict = compile_targets(
        root, _spec(), BuildRequest(targets=("note",), overrides={"skip_images": True}, strict=True),
        output_dir=tmp_path / "b",
    )
    assert not strict.success
    assert not (tmp_path / "b").exists()


def test_backend_failure_names_the_target(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    (root / "template.docx").write_bytes(b"this is not a DOCX package")
    result = compile_targets(root, _spec(), BuildRequest(targets=("main",)), output_dir=tmp_path / "out")
    (diagnostic,) = result.pipeline.stage_results["compile.main.docx"].diagnostics
    assert diagnostic.code == "compile.backend_failed"
    assert "target main: backend markdown-docx failed" in diagnostic.message


def test_latex_target_builds_with_companions(tmp_path: Path) -> None:
    root = tmp_path / "ws"
    (root / "tex").mkdir(parents=True)
    (root / "tex" / "main.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\\section{Intro}\nText \\cite{a}. See Section~\\ref{sec:more}.\n"
        "\\bibliography{refs}\n\\end{document}\n", encoding="utf-8",
    )
    (root / "tex" / "si.tex").write_text(
        "\\documentclass{article}\n\\begin{document}\n\\section{More}\\label{sec:more}\nText.\n\\end{document}\n",
        encoding="utf-8",
    )
    (root / "tex" / "refs.bib").write_text("@article{a, title={A title}, author={Doe, J.}, year={2020}}\n", encoding="utf-8")
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{
            "id": "paper", "outputs": ["docx"],
            "source": {"format": "latex", "main": "tex/main.tex", "si": "tex/si.tex", "bib": "tex/refs.bib"},
        }],
    }
    result = compile_targets(root, spec, BuildRequest(), output_dir=tmp_path / "out")
    assert result.success, result.pipeline.report
    text = "\n".join(paragraph.text for paragraph in Document(tmp_path / "out" / "paper.docx").paragraphs)
    assert "See Section S1" in text
    config = result.plan.builds[0].config.to_manifest()
    assert config["values"]["si"] == "tex/si.tex" and config["origins"]["si"] == "target"
    assert {pin.path for pin in result.plan.snapshot.pins if pin.path} == {"tex/main.tex", "tex/si.tex", "tex/refs.bib"}


def test_cli_exit_codes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    root = _workspace(tmp_path / "ws")
    assert main(["compile", "missing", "--workspace", str(root)]) == 2
    assert "unknown target(s) missing" in capsys.readouterr().err
    assert main(["compile", "note", "--workspace", str(root), "--set", "novalue"]) == 2
    (root / "template.docx").write_bytes(b"this is not a DOCX package")
    assert main(["compile", "main", "--workspace", str(root), "--output-dir", str(tmp_path / "out")]) == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out)["success"] is False
    assert "compile.backend_failed" in captured.err


def test_no_publish_stages_the_build(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    result = compile_targets(root, _spec(), BuildRequest(targets=("note",), publish=False), output_dir=tmp_path / "out")
    assert result.success and result.pipeline.publication_status == "staged"
    assert not (tmp_path / "out").exists()


def test_load_spec_finds_exactly_one_spec(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    assert load_spec(root).documents[0].id == "note"
    (root / "docforge.pipeline.yaml").write_text("schema: docforge.pipeline.v1\n", encoding="utf-8")
    with pytest.raises(PlanningError, match="more than one pipeline spec"):
        load_spec(root)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(PlanningError, match="no pipeline spec"):
        load_spec(empty)
    assert load_spec(empty, root / "docforge.pipeline.json").documents[1].id == "main"


def test_compile_stage_kind_is_reserved(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    registry = Registry().register_stage("docforge.compile", lambda context: None)
    with pytest.raises(ValueError, match="reserved for compile"):
        compile_targets(root, _spec(), BuildRequest(targets=("note",)), output_dir=tmp_path / "out", registry=registry)
    with pytest.raises(ValueError, match="run id"):
        compile_targets(root, _spec(), BuildRequest(targets=("note",)), output_dir=tmp_path / "out", run_id="../x")


def test_effective_tex_companion_is_pinned(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    for name, text in (("main", "Main text."), ("alpha", "Original."), ("beta", "Actual.")):
        (root / f"{name}.tex").write_text(
            "\\begin{document}\n" + text + "\n\\end{document}\n", encoding="utf-8",
        )
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [{"id": "note", "source": {"format": "latex", "main": "main.tex", "si": "alpha.tex"},
                       "outputs": ["docx"]}],
        "policy": {"compile": {"permitted_overrides": ["si", "target"]}},
    }
    request = BuildRequest(strict=True, overrides={"si": "beta.tex", "target": "si"})
    plan = plan_build(spec, request, workspace=root)
    assert {pin.path for pin in plan.snapshot.pins if pin.path} == {"main.tex", "beta.tex"}
    (root / "beta.tex").write_text("\\begin{document}\nChanged.\n\\end{document}\n", encoding="utf-8")
    assert plan_build(spec, request, workspace=root).snapshot.digest != plan.snapshot.digest
    old = run_plan(plan, root, output_dir=tmp_path / "out")
    assert not old.success
    assert [(item.code, item.details.get("path")) for item in old.pipeline.diagnostics] == [
        ("compile.input_changed", "beta.tex"),
    ]
    good = compile_targets(root, spec, request, output_dir=tmp_path / "out")
    assert good.success, good.pipeline.report
    assert b"Changed." in _part(tmp_path / "out" / "note.docx")


def test_resource_added_after_planning_blocks_old_release(tmp_path: Path) -> None:
    from PIL import Image

    root = _workspace(tmp_path / "ws")
    figures = root / "figures"
    figures.mkdir()
    (figures / "labels.txt").write_text("Labels.", encoding="utf-8")
    (root / "text" / "body.md").write_text("# Results\n\n![Marker](../figures/mark.png)\n", encoding="utf-8")
    spec = _spec()
    spec["documents"][0]["source"]["resources"] = ["figures/labels.txt", "figures"]
    request = BuildRequest(targets=("note",), strict=True)
    plan = plan_build(spec, request, workspace=root)
    Image.new("RGB", (8, 8), color="red").save(figures / "mark.png")
    result = run_plan(plan, root, output_dir=tmp_path / "out")
    assert not result.success
    assert any(
        item.code == "compile.resources_changed" and item.details["added"] == ["figures/mark.png"]
        for item in result.pipeline.diagnostics
    )
    assert not (tmp_path / "out").exists()
    fresh = plan_build(spec, request, workspace=root)
    assert fresh.snapshot.digest != plan.snapshot.digest
    assert {pin.path for pin in fresh.snapshot.pins if pin.role == "implicit-resource"} == {"figures/mark.png"}
    result = run_plan(fresh, root, output_dir=tmp_path / "out")
    assert result.success, result.pipeline.report
    assert _part(tmp_path / "out" / "note.docx", "word/media/image1.png")


def test_implicit_tex_include_is_pinned(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    (root / "main.tex").write_text(
        "\\begin{document}\n\\input{paragraph}\n\\end{document}\n", encoding="utf-8",
    )
    (root / "paragraph.tex").write_text("Included text.\n", encoding="utf-8")
    spec = {"schema": "docforge.pipeline.v1",
            "documents": [{"id": "note", "source": {"format": "latex", "main": "main.tex"}, "outputs": ["docx"]}]}
    request = BuildRequest(strict=True)
    plan = plan_build(spec, request, workspace=root)
    assert {pin.path for pin in plan.snapshot.pins if pin.role == "implicit-resource"} == {"paragraph.tex"}
    result = run_plan(plan, root, output_dir=tmp_path / "out")
    assert result.success, result.pipeline.report
    assert b"Included text." in _part(tmp_path / "out" / "note.docx")


def test_file_declaration_change_blocks_plan_and_changes_snapshot(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    request = BuildRequest(targets=("note",), strict=True)
    plan = plan_build(load_spec(root), request, workspace=root)
    assert plan.snapshot.get("pipeline-spec", "file").path == "docforge.pipeline.json"
    result = run_plan(plan, root, output_dir=tmp_path / "out")
    assert result.success, result.pipeline.report
    before = _tree(tmp_path / "out")
    spec = _spec()
    spec["release"] = {"required_artifacts": ["a-new-required-output"]}
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    fresh = plan_build(load_spec(root), request, workspace=root)
    assert fresh.snapshot.digest != plan.snapshot.digest
    assert fresh.snapshot.get("pipeline-spec", "declaration") == plan_build(
        spec, request, workspace=root,
    ).snapshot.get("pipeline-spec", "declaration")
    result = run_plan(plan, root, output_dir=tmp_path / "out")
    assert not result.success
    assert any(item.code == "compile.spec_changed" for item in result.pipeline.diagnostics)
    assert _tree(tmp_path / "out") == before
    result = run_plan(fresh, root, output_dir=tmp_path / "out")
    assert any(item.code == "pipeline.required_artifact_missing" for item in result.pipeline.diagnostics)
    assert _tree(tmp_path / "out") == before


def test_missing_promised_output_preserves_previous_publication(tmp_path: Path) -> None:
    from dataclasses import dataclass

    from docforge.compile import Backend, BackendResult, register_backend, unregister_backend
    from docforge.contracts import CapabilityReport

    @dataclass(frozen=True)
    class PreviewConfig:
        pass

    failure = ""

    def build(context):
        artifacts = []
        if failure != "primary":
            context.output.write_text("Preview.\n", encoding="utf-8")
            artifacts.append(context.output_artifact("text/plain"))
        if failure != "citations":
            context.citations_output.write_text("{}\n", encoding="utf-8")
            artifacts.append(context.citations_artifact())
        return BackendResult(tuple(artifacts), CapabilityReport("markdown-preview"))

    root = _workspace(tmp_path / "ws")
    spec = _spec()
    spec["documents"][0]["outputs"] = ["preview"]
    request = BuildRequest(targets=("note",), strict=True)
    output = tmp_path / "out"
    register_backend(Backend("markdown-preview", ("markdown",), "preview", PreviewConfig, build,
                             citations=lambda config: True))
    try:
        result = compile_targets(root, spec, request, output_dir=output)
        assert result.success, result.pipeline.report
        before = _tree(output)
        for failure, expected in (("primary", "note.preview"), ("citations", "note.citations")):
            result = compile_targets(root, spec, request, output_dir=output)
            assert not result.success
            assert [(item.code, item.details.get("artifact")) for item in result.pipeline.diagnostics] == [
                ("compile.required_output_missing", expected),
            ]
            assert _tree(output) == before
    finally:
        unregister_backend("markdown-preview")


def test_compile_cli_preserves_builtin_pipeline_registrations(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    spec = _spec()
    spec["stages"] = [{
        "id": "copy", "kind": "copy-artifact", "produces": ["note-copy"],
        "parameters": {"source": "text/body.md", "artifact_id": "note-copy", "role": "copy", "output": "copy.md"},
    }]
    spec["gates"] = [{"id": "document", "kind": "artifact-presence", "parameters": {"required": ["note.docx"]}}]
    spec["validators"] = [{"id": "preserved", "kind": "artifact-presence", "parameters": {"artifacts": ["note-copy"]}}]
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")
    assert main(["compile", "note", "--workspace", str(root), "--strict"]) == 0
    assert (root / "dist" / "copy.md").read_text(encoding="utf-8") == BODY


@pytest.mark.parametrize("section", ["gates", "validators"])
def test_compile_cli_missing_required_artifact_preserves_release(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], section: str,
) -> None:
    root = _workspace(tmp_path / "ws")
    command = ["compile", "note", "--workspace", str(root), "--strict"]
    assert main(command) == 0
    prior = _tree(root / "dist")
    capsys.readouterr()
    spec = _spec()
    spec[section] = [{
        "id": "citation-map",
        "kind": "artifact-presence",
        "required": True,
        "parameters": {"required": ["note.citations"]},
    }]
    (root / "docforge.pipeline.json").write_text(json.dumps(spec), encoding="utf-8")

    assert main(command) == 1
    assert "note.citations" in capsys.readouterr().err
    assert _tree(root / "dist") == prior


@pytest.mark.parametrize("typed_spec", [False, True])
def test_saved_plan_owns_and_checks_nested_pipeline_parameters(tmp_path: Path, typed_spec: bool) -> None:
    from docforge.pipeline import ArtifactPresenceValidator, PipelineSpec

    root = _workspace(tmp_path / "ws")
    required = ["note.citations"]
    spec = _spec()
    spec["gates"] = [{
        "id": "verify",
        "kind": "consumer-check",
        "parameters": {"required": required},
    }]
    declaration = PipelineSpec.from_dict(spec) if typed_spec else spec
    request = BuildRequest(targets=("note",), strict=True)
    saved = plan_build(declaration, request, workspace=root)

    def consumer_check(context):
        parameters = context.spec.gates[0].parameters
        return ArtifactPresenceValidator(parameters["required"]).validate(context)

    registry = Registry()
    registry.register_gate("consumer-check", consumer_check)
    output = tmp_path / "out"

    required[:] = ["note.docx"]
    fresh = plan_build(declaration, request, workspace=root)
    assert fresh.snapshot.digest != saved.snapshot.digest
    published = run_plan(fresh, root, output_dir=output, registry=registry)
    assert published.success, published.pipeline.report
    prior = _tree(output)
    stale = run_plan(saved, root, output_dir=output, registry=registry)
    assert not stale.success
    assert "note.citations" in stale.pipeline.report
    assert _tree(output) == prior

    saved.pipeline.gates[0].parameters["required"].clear()
    with pytest.raises(PlanningError, match="executable pipeline declaration changed"):
        run_plan(saved, root, output_dir=output, registry=registry)
    assert _tree(output) == prior


def test_fenced_markdown_image_example_is_literal(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    body = root / "text" / "body.md"
    image = "![Marker](../../assets/example.png)"
    body.write_text(f"# Example\n\n```markdown\n{image}\n```\n", encoding="utf-8")
    spec = _spec()
    request = BuildRequest(targets=("note",), strict=True)
    plan = plan_build(spec, request, workspace=root)
    assert not any(pin.role == "implicit-resource" for pin in plan.snapshot.pins)
    result = run_plan(plan, root, output_dir=tmp_path / "out")
    assert result.success, result.pipeline.report
    assert image.encode() in _part(tmp_path / "out" / "note.docx")

    body.write_text(image + "\n", encoding="utf-8")
    with pytest.raises(PlanningError, match="outside the workspace"):
        plan_build(spec, request, workspace=root)


@pytest.mark.parametrize("reference_kind", ["absolute", "linked", "cancelled-link"])
def test_markdown_image_reference_is_checked_before_resolution(tmp_path, directory_link, reference_kind):
    from PIL import Image

    root = _workspace(tmp_path / "ws")
    assets = root / "images"
    assets.mkdir()
    image = assets / "marker.png"
    Image.new("RGB", (2, 2), "black").save(image)
    if reference_kind == "absolute":
        reference = image.as_posix()
        error = "workspace-relative files"
    else:
        directory_link(root / "text" / "linked-images", assets)
        reference = "linked-images/marker.png" if reference_kind == "linked" else "linked-images/../marker.png"
        error = "symlink or junction"

    body = root / "text" / "body.md"
    source = f"![Marker]({reference})\n".encode()
    body.write_bytes(source)
    request = BuildRequest(targets=("note",), strict=True)
    with pytest.raises(PlanningError, match=error):
        plan_build(_spec(), request, workspace=root)
    assert body.read_bytes() == source

    literal = "\n".join((chr(96) * 3 + "markdown", source.decode().strip(), chr(96) * 3, ""))
    body.write_text(literal, encoding="utf-8")
    plan = plan_build(_spec(), request, workspace=root)
    assert not any(pin.role == "implicit-resource" for pin in plan.snapshot.pins)
