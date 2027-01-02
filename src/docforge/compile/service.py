"""Run a compile plan on the existing ``PipelineRunner``.

``compile_targets`` is the one entry point the command line and Python
callers share: it plans the request, registers the stage kind the plan's
stages use, and hands the generated ``PipelineSpec`` to ``PipelineRunner``.
Staging, verification, the manifest, publication and keeping the previous
release when the build fails are the runner's existing behavior.

Each compile stage checks its pinned inputs against the bytes on disk before
and after it renders, so a file that changed between planning and the build
(or during the build) fails the stage instead of being published under a
snapshot it does not match.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from ..contracts import digest_file, portable_path, validate_id
from ..pipeline.adapters import ArtifactPresenceValidator, CopyArtifactStage
from ..pipeline.models import (
    RELEASE_GATE_KIND, RELEASE_POLICY_KEY, Diagnostic, GateSpec, PipelineSpec, StageContext, StageResult, ValidationReport,
    confined_path, new_run_id,
)
from ..pipeline.runner import PipelineResult, PipelineRunner, Registry
from .backends import BackendResult, BuildContext, get_backend
from .inputs import declared_input_files, implicit_files, materialized_inputs
from .planner import STAGE_KIND, BuildPlan, PlannedBuild, _resource_files, plan_build
from .profile import CompileSettings
from .request import BuildRequest
from .source import SOURCE_FORMATS, DocumentSource, PlanningError
from .spec import read_spec_file


if TYPE_CHECKING:
    from ..figures import FigureProvider
    from ..protected.release import ReleaseGuard


SPEC_FILE_NAMES = ("docforge.pipeline.json", "docforge.pipeline.yaml", "docforge.pipeline.yml")


@dataclass(frozen=True)
class BuildResult:
    """The plan that was run and the runner's result."""

    plan: BuildPlan
    pipeline: PipelineResult

    @property
    def success(self) -> bool:
        return self.pipeline.success

    @property
    def manifest(self) -> Path | None:
        """The ``manifest.json`` of the publication, the staged build or the failure receipt."""

        return self.pipeline.manifest

    def to_dict(self) -> dict[str, Any]:
        """A summary as JSON data: no absolute path, and the plan in full."""

        return {
            "success": self.pipeline.success,
            "publication_status": self.pipeline.publication_status,
            "run_id": self.pipeline.run_id,
            "snapshot": self.plan.snapshot.digest,
            "artifacts": [item.to_dict() for item in self.pipeline.artifacts],
            "diagnostics": [item.to_dict() for item in self.pipeline.diagnostics],
            "plan": self.plan.to_dict(),
        }


def load_spec(workspace: Path | str, path: Path | str | None = None) -> PipelineSpec:
    """Read the pipeline spec of *workspace*.

    With *path*, that file is read (a relative path is relative to the
    current directory, as on the command line).  Without it, the workspace
    root must contain exactly one of ``docforge.pipeline.json``,
    ``docforge.pipeline.yaml`` and ``docforge.pipeline.yml``.  YAML needs the
    optional PyYAML dependency.
    """

    root = Path(workspace).resolve()
    if path is not None:
        return read_spec_file(Path(path), root)
    if not root.is_dir():
        raise PlanningError(f"workspace is not a directory: {root.name or root}")
    found = [name for name in SPEC_FILE_NAMES if (root / name).is_file()]
    if not found:
        raise PlanningError(f"no pipeline spec in the workspace root; expected one of: {', '.join(SPEC_FILE_NAMES)}")
    if len(found) > 1:
        raise PlanningError(f"more than one pipeline spec in the workspace root: {', '.join(found)}; keep one")
    return read_spec_file(root / found[0], root)


def _changed_inputs(root: Path, build: PlannedBuild) -> list[Diagnostic]:
    """Compare every file pin of *build* with the file now on disk."""

    diagnostics: list[Diagnostic] = []
    for pin in build.pins:
        if not pin.path:
            continue  # the resolved-config pin has no file
        details = {"target": build.target, "pin": pin.id, "path": pin.path}
        try:
            current = digest_file(confined_path(root, pin.path, allow_missing=False))
        except FileNotFoundError:
            diagnostics.append(Diagnostic(
                "error", "compile.input_missing",
                f"target {build.target}: input {pin.path} was pinned at planning time and no longer exists",
                details=details,
            ))
            continue
        except (OSError, ValueError) as exc:
            diagnostics.append(Diagnostic(
                "error", "compile.input_invalid", f"target {build.target}: input {pin.path} cannot be read: {exc}",
                details=details,
            ))
            continue
        if current != pin.digest:
            diagnostics.append(Diagnostic(
                "error", "compile.input_changed",
                f"target {build.target}: input {pin.path} changed after the build was planned",
                details={**details, "planned": pin.digest, "found": current},
            ))
    return diagnostics


def _check_spec(root: Path, plan: BuildPlan) -> list[Diagnostic]:
    if plan.spec_origin is None:
        return []
    origin = plan.spec_origin
    relative = plan.snapshot.get("pipeline-spec", "file").path
    shown = relative or origin.path.name
    try:
        path = confined_path(root, relative, allow_missing=False) if relative else origin.path
        if digest_file(path) == origin.digest:
            return []
    except (OSError, ValueError):
        pass
    return [Diagnostic(
        "error", "compile.spec_changed", f"pipeline spec {shown} changed or is unavailable since planning",
        details={"path": shown, "planned": origin.digest},
    )]


def _check_resource_sets(root: Path, build: PlannedBuild) -> list[Diagnostic]:
    try:
        actual = {
            "resource": set(_resource_files(root, build.target, build.source)),
            "implicit-resource": set(implicit_files(root, build.backend, build.source, build.config.value)),
        }
    except (OSError, ValueError) as exc:
        return [Diagnostic("error", "compile.input_invalid", f"target {build.target}: cannot check resources: {exc}")]
    diagnostics = []
    for role, current in actual.items():
        expected = {pin.path for pin in build.pins if pin.role == role}
        if current != expected:
            diagnostics.append(Diagnostic(
                "error", "compile.resources_changed", f"target {build.target}: {role} files changed after planning",
                details={"target": build.target, "kind": role, "added": sorted(current - expected),
                         "removed": sorted(expected - current)},
            ))
    return diagnostics


def _check_artifacts(build: PlannedBuild, context: BuildContext, result: BackendResult) -> list[Diagnostic]:
    expected = [(build.artifact_id, build.output, context.output)]
    if context.citations_output is not None:
        expected.append((build.citations_artifact_id, context.citations_output.name, context.citations_output))
    provided = {(item.id, item.path) for item in result.artifacts}
    return [
        Diagnostic(
            "error", "compile.required_output_missing",
            f"target {build.target}: backend {build.backend} did not produce {artifact_id} at {relative}",
            details={"target": build.target, "backend": build.backend, "artifact": artifact_id, "path": relative},
        )
        for artifact_id, relative, path in expected if (artifact_id, relative) not in provided or not path.is_file()
    ]


def _copy_artifact(context: StageContext) -> StageResult:
    parameters = context.parameters
    missing = [key for key in ("source", "artifact_id", "role") if not parameters.get(key)]
    if missing:
        raise ValueError(f"copy-artifact parameters missing: {', '.join(missing)}")
    return CopyArtifactStage(
        name=context.stage.id, source=str(parameters["source"]), artifact_id=str(parameters["artifact_id"]),
        role=str(parameters["role"]), output=parameters.get("output"),
        media_type=str(parameters.get("media_type", "application/octet-stream")), schema=parameters.get("schema"),
    ).run(context)


def _artifact_presence(context: StageContext) -> ValidationReport:
    required = context.parameters.get("required", context.parameters.get("artifacts", ()))
    return ArtifactPresenceValidator(tuple(str(item) for item in required)).validate(context)


class CompileStage:
    """The stage implementation of kind ``docforge.compile`` for one plan."""

    def __init__(self, plan: BuildPlan) -> None:
        self.plan = plan
        self.name = STAGE_KIND
        self.consumes = ()
        self.produces = ()

    def run(self, context: StageContext) -> StageResult:
        build = self.plan.build(context.stage.id)
        root = context.source_root
        scientific = self.plan.scientific
        if scientific is not None and any(item.severity == "error" for item in scientific.diagnostics):
            return StageResult(status="fail", diagnostics=(Diagnostic(
                "error", "workspace.release_blocked", "scientific checks failed before document rendering",
            ),))
        changed = [*_check_spec(root, self.plan), *_changed_inputs(root, build)]
        if scientific is not None:
            changed.extend(scientific.verify(root))
        if changed:
            return StageResult(status="fail", diagnostics=tuple(changed))
        changed = _check_resource_sets(root, build)
        if changed:
            return StageResult(status="fail", diagnostics=tuple(changed))
        backend = get_backend(build.backend)
        citation_base = None
        if build.citations_from is not None:
            ref = context.inputs[f"{build.citations_from}.citations"]
            citation_base = context.output_path(ref.path)
        build_context = BuildContext(
            target=build.target,
            backend=build.backend,
            output_format=build.output_format,
            source=build.source,
            config=build.config.value,
            workspace=root,
            output=context.output_path(build.output),
            output_name=build.output,
            snapshot=self.plan.snapshot,
            strict=self.plan.request.strict,
            stage=context,
            citation_base=citation_base,
            citations_output=context.output_path(f"{build.target}.citations.json") if build.writes_citations else None,
        )
        render_root = root
        try:
            with materialized_inputs(root, build.pins) as render_root:
                # Validate the copied source itself before the legacy reader can open dependencies.
                implicit_files(render_root, build.backend, build.source, build.config.value)
                projection = None
                if scientific is not None:
                    projection = scientific.materialize(build.target, render_root)
                    if projection.digest != self.plan.snapshot.get("scientific-projection", build.target).digest:
                        raise PlanningError("scientific projection changed after planning")
                    implicit_files(render_root, build.backend, build.source, build.config.value)
                render_context = replace(
                    build_context, workspace=render_root, stage=replace(context, source_root=render_root),
                    projection=projection,
                )
                result = backend.build(render_context)
        except Exception as exc:  # noqa: BLE001 - reported as a diagnostic naming the target
            return StageResult(status="fail", diagnostics=(Diagnostic(
                "error", "compile.backend_failed",
                f"target {build.target}: backend {build.backend} failed: {type(exc).__name__}: "
                f"{str(exc).replace(str(render_root), '<workspace>')}",
                details={"target": build.target, "backend": build.backend},
            ),))
        # Refuse inputs that changed during rendering even though the renderer used verified copies.
        changed = [*_check_spec(root, self.plan), *_changed_inputs(root, build), *_check_resource_sets(root, build)]
        missing = _check_artifacts(build, build_context, result)
        if changed or missing:
            return StageResult(status="fail", diagnostics=(*changed, *missing, *result.diagnostics))
        provenance = {
            "compile": {
                "target": build.target,
                "backend": build.backend,
                "format": build.output_format,
                "snapshot": self.plan.snapshot.digest,
                "config": build.config.to_manifest(),
                "pins": [pin.to_dict() for pin in build.pins],
                "citations_from": build.citations_from,
                "capabilities": result.capabilities.to_dict(),
                "limitations": list(backend.limitations),
                "backend_provenance": dict(result.provenance),
                **({"scientific": scientific.stage_provenance(build.target)} if scientific is not None else {}),
            },
        }
        return StageResult(
            artifacts=result.artifacts,
            diagnostics=(*result.diagnostics, *result.capabilities.to_diagnostics()),
            provenance=provenance,
        )


def _registry(plan: BuildPlan, consumer: Registry | None) -> Registry:
    registry = Registry()
    registry.register_stage("copy-artifact", _copy_artifact)
    registry.register_gate("artifact-presence", _artifact_presence)
    registry.register_validator("artifact-presence", _artifact_presence)
    if consumer is not None:
        if not isinstance(consumer, Registry):
            raise TypeError(f"registry must be a docforge.pipeline.Registry, got {type(consumer).__name__}")
        registry.stages.update(consumer.stages)
        registry.gates.update(consumer.gates)
        registry.validators.update(consumer.validators)
    if STAGE_KIND in registry.stages:
        raise ValueError(f"the consumer registry already registers stage kind {STAGE_KIND!r}; it is reserved for compile")
    registry.register_stage(STAGE_KIND, CompileStage(plan))
    if plan.scientific is not None:
        plan.scientific.register_validation(registry)
    return registry


def run_plan(
    plan: BuildPlan,
    workspace: Path | str,
    *,
    output_dir: Path | str | None = None,
    registry: Registry | None = None,
    run_id: str | None = None,
    release_guard: ReleaseGuard | None = None,
) -> BuildResult:
    """Run *plan* with ``PipelineRunner`` and return the result.

    *workspace* must be the directory the plan was made for; every pinned
    input is checked against it again.  *registry* holds the consumer's own
    stages, gates and validators and is not modified.  ``output_dir``
    defaults to ``<workspace>/dist`` as for ``docforge pipeline``. A modified
    pipeline declaration raises ``PlanningError`` before execution.

    With *release_guard* the build is published only if the guard verifies
    the release approvals; a specification that declares
    ``policy.protected_release`` cannot be published without one.
    """

    if not isinstance(plan, BuildPlan):
        raise TypeError(f"run_plan expects a BuildPlan, got {type(plan).__name__}")
    if run_id is not None:
        # The run id becomes part of directory names beside the publication.
        validate_id(run_id, label="run id")
    pipeline = deepcopy(plan.pipeline)
    if pipeline != plan._planned_pipeline:
        raise PlanningError("the executable pipeline declaration changed after planning; create a new plan")
    if plan.scientific is not None:
        run_id = run_id or new_run_id()
        _check_scientific_output(plan, Path(workspace), output_dir, run_id)
    stages = _registry(plan, registry)
    if plan.request.publish and (release_guard is not None or RELEASE_POLICY_KEY in pipeline.policy):
        destination = Path(output_dir or Path(workspace) / "dist")

        def authorized(_context: StageContext) -> ValidationReport:
            if release_guard is None:
                return ValidationReport("fail", (Diagnostic(
                    "error", "release.unauthorized",
                    "this specification requires an authorized release; use 'docforge protected release'",
                ),))
            return release_guard.check(plan, Path(workspace), destination)

        stages.register_gate(RELEASE_GATE_KIND, authorized)
        pipeline = replace(pipeline, gates=(*pipeline.gates, GateSpec(RELEASE_GATE_KIND, RELEASE_GATE_KIND)))
    runner = PipelineRunner(stages, toolchain=plan.scientific.toolchain if plan.scientific else None)
    result = runner.run(
        pipeline,
        Path(workspace),
        output_dir=None if output_dir is None else Path(output_dir),
        publish=plan.request.publish,
        run_id=run_id,
    )
    return BuildResult(plan=plan, pipeline=result)


def _check_scientific_output(plan: BuildPlan, workspace: Path, output_dir: Path | str | None, run_id: str) -> None:
    """Protect inputs from the runner's whole-directory replacement operations."""
    from ..workspace.inputs import declared_scientific_paths
    from ..workspace.policy import ScientificPolicy

    scientific = plan.scientific
    assert scientific is not None
    workspace = workspace.resolve()
    target = Path(output_dir or workspace / "dist").resolve()
    replaced = [target.parent / f".docforge-failed-{run_id}"]
    if plan.request.publish:
        replaced.extend((target, target.with_name(target.name + ".previous")))

    files = {pin.path for pin in plan.snapshot.pins if pin.path}
    directories = {pin.path for pin in scientific.files if pin.directory}
    files.update(pin.path for pin in scientific.files if not pin.directory)
    files.update(scientific.protected_paths)
    files.update(declared_scientific_paths(workspace, ScientificPolicy.from_spec(plan.pipeline)))
    settings = CompileSettings.from_policy(
        plan.pipeline.policy.get("compile"), documents=(document.id for document in plan.pipeline.documents),
    )
    profiles = (settings.common, *settings.profiles.values())
    for document in plan.pipeline.documents:
        if document.source.get("format") not in SOURCE_FORMATS:
            continue
        source = DocumentSource.from_mapping(document.id, document.source)
        files.update(path for _, path in source.files())
        files.update(path for path in (source.si, source.bib) if path)
        directories.update(source.resources)
        backend = "markdown-docx" if source.format == "markdown" else "tex-docx"
        options = [
            values for profile in profiles
            for values in (profile.backends.get(backend, {}), profile.targets.get(document.id, {}).get(backend, {}))
        ]
        files.update(declared_input_files(workspace, source, options))
    files.update(portable_path(str(item.parameters["source"])) for item in plan.pipeline.stages
                 if item.kind == "copy-artifact" and "source" in item.parameters)

    protected = [(workspace / path, path, False) for path in sorted(files)]
    protected.extend((workspace / path, path, True) for path in sorted(directories))
    if plan.spec_origin is not None:
        origin = plan.spec_origin.path
        protected.append((origin, origin.name, False))
    destinations = [(folder.name, {folder, folder.resolve()}) for folder in replaced]
    for path, label, tree in protected:
        locations = {path}
        try:
            locations.add(path.resolve())
        except (OSError, RuntimeError):
            pass  # The lexical path still protects the declaration if it cannot be resolved.
        for location in locations:
            for name, candidates in destinations:
                if any(location.is_relative_to(folder) or (tree and folder.is_relative_to(location)) for folder in candidates):
                    raise PlanningError(f"scientific publication directory {name!r} overlaps input {label!r}")


def compile_targets(
    workspace: Path | str,
    spec: PipelineSpec | Any,
    request: BuildRequest,
    *,
    output_dir: Path | str | None = None,
    registry: Registry | None = None,
    run_id: str | None = None,
    figure_providers: Mapping[str, FigureProvider] | None = None,
) -> BuildResult:
    """Plan *request* against *spec* and run it; see ``plan_build`` and ``run_plan``.

    A request that cannot be planned raises ``PlanningError`` before anything
    is written.  A build that fails returns a result with ``success`` false;
    the previous publication in ``output_dir`` is then left as it was.
    """

    plan = plan_build(spec, request, workspace=workspace, figure_providers=figure_providers)
    return run_plan(plan, workspace, output_dir=output_dir, registry=registry, run_id=run_id)


__all__ = ["SPEC_FILE_NAMES", "BuildResult", "CompileStage", "compile_targets", "load_spec", "run_plan"]
