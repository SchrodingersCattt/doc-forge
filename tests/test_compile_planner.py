"""Planning a compile request: layering, pins, generated stages and refusals."""

from __future__ import annotations

import copy
import json
from pathlib import Path

import pytest

from docforge.compile import (
    STAGE_KIND,
    Backend,
    BackendResult,
    BuildRequest,
    MarkdownDocxConfig,
    PlanningError,
    get_backend,
    plan_build,
    register_backend,
    unregister_backend,
)
from docforge.contracts import CapabilityReport, absolute_path_locations


def _spec(**compile_policy: object) -> dict:
    spec = {
        "schema": "docforge.pipeline.v1",
        "documents": [
            {"id": "main", "source": {"format": "markdown", "inputs": ["text/main.md"]}, "outputs": ["docx"]},
            {
                "id": "si", "source": {"format": "markdown", "inputs": ["text/si.md"], "resources": ["figures"]},
                "outputs": ["docx"], "depends_on": ["main"],
            },
        ],
        "stages": [],
        "gates": [],
    }
    if compile_policy:
        spec["policy"] = {"compile": compile_policy}
    return spec


def _workspace(root: Path) -> Path:
    (root / "text").mkdir(parents=True)
    (root / "figures" / "nested").mkdir(parents=True)
    (root / "text" / "main.md").write_text("# Main\n\nText.\n", encoding="utf-8")
    (root / "text" / "si.md").write_text("# Supplement\n\nText.\n", encoding="utf-8")
    (root / "figures" / "a.png").write_bytes(b"not really a png")
    (root / "figures" / "nested" / "b.svg").write_text("<svg/>", encoding="utf-8")
    return root


def _tree(root: Path) -> dict[str, bytes]:
    return {path.relative_to(root).as_posix(): path.read_bytes() for path in sorted(root.rglob("*")) if path.is_file()}


def test_plan_orders_dependencies_pins_inputs_and_writes_nothing(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    before = _tree(root)
    plan = plan_build(_spec(), BuildRequest(targets=("si",)), workspace=root)
    assert _tree(root) == before
    assert plan.targets == ("main", "si")
    assert [item.stage_id for item in plan.builds] == ["compile.main.docx", "compile.si.docx"]
    stage = plan.pipeline.stages[-1]
    assert stage.kind == STAGE_KIND and stage.depends_on == ("compile.main.docx",)
    paths = {pin.path for pin in plan.snapshot.pins if pin.path}
    assert paths == {"text/main.md", "text/si.md", "figures/a.png", "figures/nested/b.svg"}
    assert {pin.role for pin in plan.snapshot.pins} == {"source", "resource", "config", "pipeline-spec"}
    data = plan.to_dict()
    json.dumps(data)
    assert absolute_path_locations(data) == ()
    assert data["snapshot"]["digest"] == plan.snapshot.digest


def test_layers_resolve_in_order_with_origins(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    spec = _spec(
        backends={"markdown-docx": {"title": "common", "numbering_prefix": ""}},
        targets={"si": {"markdown-docx": {"numbering_prefix": "S", "keep_comments": True}}},
        profiles={
            "draft": {
                "backends": {"markdown-docx": {"title": "draft"}},
                "targets": {"si": {"markdown-docx": {"keep_comments": False}}},
            },
        },
    )
    plan = plan_build(spec, BuildRequest(targets=("si",), profile="draft", overrides={"skip_images": True}), workspace=root)
    manifest = plan.builds[-1].config.to_manifest()
    assert manifest["values"]["title"] == "draft"
    assert manifest["values"]["numbering_prefix"] == "S"
    assert manifest["values"]["keep_comments"] is False
    assert manifest["values"]["skip_images"] is True
    assert manifest["origins"]["title"] == "project"
    assert manifest["origins"]["numbering_prefix"] == "target"
    assert manifest["origins"]["skip_images"] == "override"
    assert manifest["origins"]["columns"] == "backend-default"
    # Same request, same digests.
    again = plan_build(spec, BuildRequest(targets=("si",), profile="draft", overrides={"skip_images": True}), workspace=root)
    assert again.snapshot.digest == plan.snapshot.digest


def test_changing_a_source_changes_the_snapshot(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    first = plan_build(_spec(), BuildRequest(), workspace=root)
    (root / "figures" / "a.png").write_bytes(b"changed")
    assert plan_build(_spec(), BuildRequest(), workspace=root).snapshot.digest != first.snapshot.digest


@pytest.mark.parametrize(
    ("mutate", "request_kwargs", "message"),
    [
        (lambda spec: None, {"targets": ("nope",)}, "unknown target.*nope"),
        (lambda spec: None, {"profile": "missing"}, "unknown compile profile 'missing'"),
        (lambda spec: None, {"formats": ("pdf",)}, "target 'main' does not declare output format.*pdf"),
        (lambda spec: spec["documents"][0].update(outputs=["docx", "pdf"]), {"targets": ("main",)},
         "target 'main': no registered backend builds 'pdf'"),
        (lambda spec: None, {"overrides": {"no_such": 1}}, "no_such.*not options of any selected backend"),
        (lambda spec: spec["policy"]["compile"].update(permitted_overrides=["title"]), {"overrides": {"line_numbers": "on"}},
         "override of line_numbers is not permitted"),
        (lambda spec: spec["policy"]["compile"].update(permitted_overrides=["nonsense"]), {},
         "permitted_overrides names nonsense"),
        (lambda spec: spec["policy"]["compile"].update(profiles={"bad": {"documents": []}}), {},
         "profiles.bad must not declare documents"),
        (lambda spec: spec["policy"]["compile"].update(profiles={"bad": {"outputs": ["docx"]}}), {},
         "must not declare outputs"),
        (lambda spec: spec["policy"]["compile"].update(profiles={"bad": {"backends": {"sources": {}}}}), {},
         "must not declare sources"),
        (lambda spec: spec["policy"]["compile"].update(targets={"ghost": {}}), {}, "ghost.*not a document"),
        (lambda spec: spec["policy"]["compile"].update(backends={"word": {}}), {}, "backend 'word', which is not registered"),
        (lambda spec: spec["policy"]["compile"].update(backends={"markdown-docx": {"colour": "red"}}), {},
         "unknown option.*colour"),
        (lambda spec: spec["policy"]["compile"].update(backends={"markdown-docx": {"line_numbers": "on"}}), {},
         "target 'main', backend 'markdown-docx'.*require --template"),
        (lambda spec: spec["policy"]["compile"].update(
            backends={"markdown-docx": {"template": "t.docx", "metadata": "m.md", "sidecar_dir": "side"}}), {},
         "sidecar_dir cannot be used in a compile build"),
        (lambda spec: spec["documents"][0].update(depends_on=["si"]), {}, "dependency cycle: main -> si -> main"),
        (lambda spec: spec["documents"][1].update(depends_on=["absent"]), {}, "depends on 'absent'"),
        (lambda spec: spec["documents"][0]["source"].update(inputs=["text/missing.md"]), {},
         "target 'main' source file does not exist in the workspace: text/missing.md"),
        (lambda spec: spec["documents"][0]["source"].update(inputs=["../outside.md"]), {}, "workspace-relative"),
        (lambda spec: spec["documents"][0]["source"].update(inputs=["C:/outside.md"]), {}, "workspace-relative"),
        (lambda spec: spec["documents"][0]["source"].update(path="x.md"), {}, "unknown source key.*path"),
        (lambda spec: spec["documents"][0]["source"].update(format="rst"), {}, "source 'format' must be one of"),
        (lambda spec: spec["documents"][0]["source"].update(citations_from="si"), {}, "not in its depends_on"),
        (lambda spec: spec["documents"][1]["source"].update(citations_from="main"), {"targets": ("si",)},
         "does not reuse citation numbers"),
        (lambda spec: spec["documents"][1]["source"].update(resources=["figures/none.png"]), {}, "does not exist"),
        (lambda spec: spec["stages"].append({"id": "compile.main.docx", "kind": "x"}), {}, "already has a stage named"),
    ],
)
def test_planning_refusals(tmp_path: Path, mutate, request_kwargs: dict, message: str) -> None:
    root = _workspace(tmp_path / "ws")
    spec = copy.deepcopy(_spec(backends={}))
    mutate(spec)
    with pytest.raises(PlanningError, match=message):
        plan_build(spec, BuildRequest(**request_kwargs), workspace=root)


def test_option_file_is_pinned_and_must_exist(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    options = {"template": "template.docx", "metadata": "meta.md"}
    spec = _spec(targets={"main": {"markdown-docx": options}})
    (root / "meta.md").write_text("# TITLE\n\nT\n", encoding="utf-8")
    with pytest.raises(PlanningError, match="option 'template' does not exist in the workspace: template.docx"):
        plan_build(spec, BuildRequest(targets=("main",)), workspace=root)
    (root / "template.docx").write_bytes(b"x")
    plan = plan_build(spec, BuildRequest(targets=("main",)), workspace=root)
    pins = {pin.id: pin for pin in plan.snapshot.pins}
    assert pins["main.markdown-docx.template"].role == "option-file"
    assert pins["main.markdown-docx.template"].path == "template.docx"
    assert plan.builds[0].writes_citations


def test_resource_directory_through_a_link_is_refused(tmp_path: Path, directory_link) -> None:
    root = _workspace(tmp_path / "ws")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("x", encoding="utf-8")
    directory_link(root / "figures" / "linked", outside)
    with pytest.raises(PlanningError, match="symlink or junction"):
        plan_build(_spec(), BuildRequest(targets=("si",)), workspace=root)


def test_backend_registry_refuses_duplicates_and_accepts_new_formats(tmp_path: Path) -> None:
    existing = get_backend("markdown-docx")
    with pytest.raises(ValueError, match="duplicate backend registration: markdown-docx"):
        register_backend(existing)

    def build(context):  # never called: the test only plans
        raise AssertionError

    clash = Backend("other-docx", ("markdown",), "docx", MarkdownDocxConfig, build)
    with pytest.raises(ValueError, match="already builds docx from markdown"):
        register_backend(clash)

    extra = Backend("markdown-txt", ("markdown",), "txt", MarkdownDocxConfig, build)
    register_backend(extra)
    try:
        root = _workspace(tmp_path / "ws")
        spec = _spec()
        spec["documents"][0]["outputs"] = ["docx", "txt"]
        plan = plan_build(spec, BuildRequest(targets=("main",)), workspace=root)
        assert [item.backend for item in plan.builds] == ["markdown-docx", "markdown-txt"]
    finally:
        unregister_backend("markdown-txt")
    assert BackendResult((), CapabilityReport("markdown-txt")).artifacts == ()


def test_strict_request_turns_warnings_into_errors(tmp_path: Path) -> None:
    root = _workspace(tmp_path / "ws")
    plan = plan_build(_spec(), BuildRequest(strict=True), workspace=root)
    assert plan.pipeline.release.warnings_as_errors is True
    assert plan_build(_spec(), BuildRequest(), workspace=root).pipeline.release.warnings_as_errors is False


def test_build_request_validation() -> None:
    with pytest.raises(ValueError, match="more than once"):
        BuildRequest(targets=("main", "main"))
    with pytest.raises(ValueError, match="must be JSON data"):
        BuildRequest(overrides={"title": object()})
    with pytest.raises(ValueError, match="unknown field"):
        BuildRequest.from_dict({"targets": [], "shell": "rm"})
    request = BuildRequest(targets=("si",), profile="draft", formats=("docx",), overrides={"title": "x"})
    assert BuildRequest.from_dict(request.to_dict()) == request
