"""Turn a build request into a plan over the existing ``PipelineRunner``.

``plan_build`` selects the requested targets and what they depend on,
resolves the configuration of every (target, backend) pair with
``docforge.contracts.resolve_config``, pins every input file by the digest of
its bytes on disk, and appends one ordinary ``StageSpec`` per build to the
consumer's own ``PipelineSpec``.  Nothing is rendered and nothing is written.

The planner is a thin layer: the stages it adds are run by ``PipelineRunner``
like any other stage, after which the consumer's gates, validators and
release policy apply unchanged.
"""

from __future__ import annotations

import dataclasses
import os
from copy import deepcopy
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePath
from typing import TYPE_CHECKING, Any, Mapping

from ..contracts import ConfigLayer, InputPin, ResolvedConfig, Snapshot, digest_file, digest_json, resolve_config, validate_id
from ..pipeline.models import DocumentSpec, PipelineSpec, StageSpec, confined_path
from .backends import Backend, backend_for, get_backend, registered_backends
from .inputs import implicit_files
from .profile import CompileProfile, CompileSettings
from .request import BuildRequest
from .source import DocumentSource, PlanningError
from .spec import FileBackedSpec, SpecOrigin


if TYPE_CHECKING:
    from ..figures import FigureProvider
    from ..workspace.service import WorkspacePlan


STAGE_KIND = "docforge.compile"
PLAN_SCHEMA = "docforge.compile.plan.v1"


@dataclass(frozen=True)
class PlannedBuild:
    """One (target, backend) pair of a plan.

    ``config`` is the resolved configuration.  ``pins`` are the inputs of
    this build: the source files, the listed resources, the files named by
    options and the resolved configuration itself.  ``citations_from`` is the
    dependency whose citation map this build reuses, or ``None``.
    """

    target: str
    backend: str
    output_format: str
    stage_id: str
    output: str
    source: DocumentSource
    config: ResolvedConfig
    pins: tuple[InputPin, ...]
    depends_on: tuple[str, ...] = ()
    writes_citations: bool = False
    citations_from: str | None = None

    @property
    def artifact_id(self) -> str:
        return f"{self.target}.{self.output_format}"

    @property
    def citations_artifact_id(self) -> str:
        return f"{self.target}.citations"

    @property
    def auxiliary_role(self) -> str:
        return f"{self.artifact_id}.files"

    def to_dict(self) -> dict[str, Any]:
        return {
            "target": self.target,
            "backend": self.backend,
            "format": self.output_format,
            "stage": self.stage_id,
            "output": self.output,
            "source": self.source.to_dict(),
            "config": self.config.to_manifest(),
            "pins": [pin.to_dict() for pin in self.pins],
            "depends_on": list(self.depends_on),
            "citations": {"writes": self.writes_citations, "from": self.citations_from},
        }


@dataclass(frozen=True)
class BuildPlan:
    """The outcome of ``plan_build``.

    ``targets`` are the selected targets and their dependencies in build
    order.  ``snapshot`` holds every pin of every build.  ``pipeline`` is the
    consumer's spec with the generated stages appended.
    """

    request: BuildRequest
    targets: tuple[str, ...]
    builds: tuple[PlannedBuild, ...]
    snapshot: Snapshot
    pipeline: PipelineSpec
    _planned_pipeline: PipelineSpec = field(repr=False, compare=False)
    spec_origin: SpecOrigin | None = None
    scientific: WorkspacePlan | None = None

    def build(self, stage_id: str) -> PlannedBuild:
        """Return the build run by stage *stage_id*; raise ``KeyError`` naming it otherwise."""

        for item in self.builds:
            if item.stage_id == stage_id:
                return item
        raise KeyError(f"the plan has no build for stage {stage_id!r}")

    def to_dict(self) -> dict[str, Any]:
        """The plan as JSON data, without absolute paths."""

        return {
            "schema": PLAN_SCHEMA,
            "request": self.request.to_dict(),
            "targets": list(self.targets),
            "builds": [item.to_dict() for item in self.builds],
            "snapshot": self.snapshot.to_dict(),
            **({"scientific": self.scientific.to_dict()} if self.scientific is not None else {}),
            "stages": [
                {"id": stage.id, "kind": stage.kind, "depends_on": list(stage.depends_on)}
                for stage in self.pipeline.stages
            ],
        }


def _documents(spec: PipelineSpec) -> dict[str, DocumentSpec]:
    documents: dict[str, DocumentSpec] = {}
    for document in spec.documents:
        if document.id in documents:
            raise PlanningError(f"the pipeline spec declares document {document.id!r} more than once")
        documents[document.id] = document
    return documents


def _closure(documents: Mapping[str, DocumentSpec], explicit: tuple[str, ...]) -> tuple[str, ...]:
    """Return *explicit* and everything they depend on, dependencies first."""

    order: list[str] = []

    def visit(name: str, chain: tuple[str, ...]) -> None:
        if name in order:
            return
        if name in chain:
            raise PlanningError(f"target dependency cycle: {' -> '.join((*chain[chain.index(name):], name))}")
        for dependency in documents[name].depends_on:
            if dependency not in documents:
                raise PlanningError(f"target {name!r} depends on {dependency!r}, which is not a document of the pipeline spec")
            visit(dependency, (*chain, name))
        order.append(name)

    for name in explicit:
        visit(name, ())
    return tuple(order)


def _formats(target: str, document: DocumentSpec, request: BuildRequest, *, explicit: bool) -> tuple[str, ...]:
    """The output formats to build for *target*.

    A target named in the request must declare every requested format.  A
    target that is built only because another one depends on it is built in
    the requested formats it declares.
    """

    declared = tuple(document.outputs)
    for item in declared:
        try:
            validate_id(item, label=f"output format of target {target!r}")
        except ValueError as exc:
            raise PlanningError(str(exc)) from None
    if len(set(declared)) != len(declared):
        raise PlanningError(f"target {target!r} declares an output format more than once: {', '.join(declared)}")
    if request.formats is None:
        if explicit and not declared:
            raise PlanningError(f"target {target!r} declares no outputs, so there is nothing to compile")
        return declared
    if not explicit:
        return tuple(item for item in request.formats if item in declared)
    missing = [item for item in request.formats if item not in declared]
    if missing:
        raise PlanningError(
            f"target {target!r} does not declare output format(s) {', '.join(missing)} "
            f"(declared: {', '.join(declared) or 'none'})"
        )
    return request.formats


def _pin(root: Path, role: str, pin_id: str, relative: str | PurePath, what: str) -> InputPin:
    """Pin one workspace file by the digest of its bytes on disk now."""

    shown = PurePath(relative).as_posix()
    try:
        path = confined_path(root, relative, allow_missing=False)
    except FileNotFoundError:
        raise PlanningError(f"{what} does not exist in the workspace: {shown}") from None
    except ValueError as exc:
        raise PlanningError(f"{what}: {exc}") from None
    if not path.is_file():
        raise PlanningError(f"{what} is not a file: {shown}")
    try:
        return InputPin(role, pin_id, digest_file(path), path=path.relative_to(root).as_posix())
    except ValueError as exc:
        raise PlanningError(f"{what}: {exc}") from None


def _resource_files(root: Path, target: str, source: DocumentSource) -> tuple[str, ...]:
    """Expand ``source.resources`` to a sorted list of files; a directory contributes every file under it."""

    found: set[str] = set()
    for entry in source.resources:
        what = f"target {target!r} resource {entry!r}"
        try:
            path = confined_path(root, entry, allow_missing=False)
        except FileNotFoundError:
            raise PlanningError(f"{what} does not exist in the workspace") from None
        except ValueError as exc:
            raise PlanningError(f"{what}: {exc}") from None
        if path.is_file():
            found.add(path.relative_to(root).as_posix())
            continue
        directory_files: set[str] = set()
        for current, directories, files in os.walk(path):
            for name in (*directories, *files):
                relative = (Path(current) / name).relative_to(root).as_posix()
                try:
                    # A link inside a listed directory would be read through; refuse it.
                    confined_path(root, relative, allow_missing=False)
                except (FileNotFoundError, ValueError) as exc:
                    raise PlanningError(f"{what}: {relative}: {exc}") from None
            directory_files.update((Path(current) / name).relative_to(root).as_posix() for name in files)
        if not directory_files:
            raise PlanningError(f"{what} is a directory without files")
        found.update(directory_files)
    return tuple(sorted(found))


def _option_files(config: Any) -> dict[str, PurePath]:
    """The files a resolved config names: its ``input_files()``, or every set path-typed option."""

    declared = getattr(config, "input_files", None)
    if callable(declared):
        files = dict(declared())
    else:
        files = {
            item.name: getattr(config, item.name)
            for item in dataclasses.fields(config)
            if isinstance(getattr(config, item.name), PurePath)
        }
    for name, value in files.items():
        if not isinstance(name, str) or not isinstance(value, (str, PurePath)):
            raise TypeError(f"{type(config).__name__}.input_files() must map option names to paths, got {name!r}: {value!r}")
    return {name: PurePath(value) for name, value in files.items()}


def _check_declared_values(settings: CompileSettings) -> None:
    """Refuse option values for a backend that is not registered or an option it does not have."""

    names = [backend.name for backend in registered_backends()]
    if settings.permitted_overrides is not None:
        known = {option for name in names for option in get_backend(name).option_names()}
        stray = sorted(set(settings.permitted_overrides) - known)
        if stray:
            raise PlanningError(
                f"policy.compile.permitted_overrides names {', '.join(stray)}, which is not an option of any "
                "registered backend"
            )
    scopes = [("policy.compile", settings.common)]
    scopes.extend((f"policy.compile.profiles.{name}", profile) for name, profile in settings.profiles.items())
    for scope, profile in scopes:
        for where, backend_name, values in profile.declared():
            if backend_name not in names:
                raise PlanningError(
                    f"{scope}.{where} names backend {backend_name!r}, which is not registered (registered: {', '.join(names)})"
                )
            options = get_backend(backend_name).option_names()
            unknown = sorted(key for key in values if key not in options)
            if unknown:
                raise PlanningError(f"{scope}.{where} sets unknown option(s) of backend {backend_name!r}: {', '.join(unknown)}")


def _resolve(
    settings: CompileSettings,
    profile: CompileProfile,
    request: BuildRequest,
    target: str,
    source: DocumentSource,
    backend: Backend,
) -> tuple[ResolvedConfig, frozenset[str]]:
    """Resolve the config of one pair; also return the options that were taken from the document source."""

    options = backend.option_names()
    project, specific = settings.layer_values(profile, target, backend.name)
    companions: dict[str, Any] = {}
    if source.format == "latex":
        for key in ("si", "bib"):
            value = getattr(source, key)
            if value is None or key not in options:
                continue
            if key in specific:
                raise PlanningError(
                    f"target {target!r}: {key!r} is declared in the document source and again in the "
                    f"policy.compile targets values of backend {backend.name!r}; keep one of them"
                )
            companions[key] = value
    overrides = {key: value for key, value in request.overrides.items() if key in options}
    permitted = None
    if settings.permitted_overrides is not None:
        permitted = [key for key in settings.permitted_overrides if key in options]
    layers = [
        ConfigLayer("project", project, source="policy.compile backends"),
        ConfigLayer("target", {**specific, **companions}, source=f"target {target}"),
        ConfigLayer("override", overrides, source="request overrides"),
    ]
    try:
        resolved = resolve_config(backend.config_schema, layers, permitted_overrides=permitted)
        if backend.check is not None:
            backend.check(resolved.value)
    except ValueError as exc:
        raise PlanningError(f"target {target!r}, backend {backend.name!r}: {exc}") from None
    return resolved, frozenset(companions)


def _one_citation_producer(builds: list[PlannedBuild]) -> list[PlannedBuild]:
    """Keep one producer of ``<target>.citations``.

    Template-backed DOCX already writes that artifact. Scientific HTML uses
    the same id when it numbers citations itself, so a request that builds
    both formats leaves the map to DOCX and lets HTML consume it.
    """

    docx_writers = {item.target for item in builds if item.output_format == "docx" and item.writes_citations}
    return [
        replace(item, writes_citations=False)
        if item.output_format == "html" and item.writes_citations and item.target in docx_writers
        else item
        for item in builds
    ]


def _other_citation_format(builds: list[PlannedBuild], dependency: str, output_format: str) -> str | None:
    """The format that writes ``dependency``'s citation map when this format does not."""

    formats = {
        item.output_format for item in builds if item.target == dependency and item.writes_citations
    }
    if not formats or output_format in formats:
        return None
    return sorted(formats)[0]


def _assign_citations(builds: list[PlannedBuild], documents: Mapping[str, DocumentSpec]) -> list[PlannedBuild]:
    """Decide for every build which dependency, if any, hands it citation numbers."""

    writers = {(item.target, item.output_format) for item in builds if item.writes_citations}
    assigned: list[PlannedBuild] = []
    for item in builds:
        dependencies = documents[item.target].depends_on
        candidates = [name for name in dependencies if (name, item.output_format) in writers]
        wanted = item.source.citations_from
        where = f"target {item.target!r} ({item.output_format})"
        chosen: str | None = None
        docx_owns_map = any(
            other.target == item.target and other.output_format == "docx" and other.writes_citations
            for other in builds
        )
        cross = [
            name for name in dependencies if _other_citation_format(builds, name, item.output_format)
        ]

        def reject_cross(name: str) -> None:
            other = _other_citation_format(builds, name, item.output_format)
            raise PlanningError(
                f"{where}: {name!r} writes its citation map as {other}, not as {item.output_format}. "
                "Citation numbers are not inherited across output formats, and this target will not "
                "number independently. Request the same outputs for both targets."
            )

        if wanted is not None:
            if wanted not in dependencies:
                raise PlanningError(f"{where}: citations_from names {wanted!r}, which is not in its depends_on")
            if not item.writes_citations and not docx_owns_map:
                raise PlanningError(
                    f"{where}: citations_from is set, but backend {item.backend!r} with this configuration "
                    "does not reuse citation numbers"
                )
            if item.writes_citations and wanted not in candidates:
                if _other_citation_format(builds, wanted, item.output_format):
                    reject_cross(wanted)
                raise PlanningError(f"{where}: citations_from names {wanted!r}, whose build writes no citation map")
            if item.writes_citations:
                chosen = wanted
        elif item.writes_citations and cross and not candidates:
            reject_cross(cross[0])
        elif item.writes_citations and len(candidates) > 1:
            raise PlanningError(
                f"{where} depends on several targets that write a citation map ({', '.join(candidates)}); "
                "name one in its source 'citations_from'"
            )
        elif item.writes_citations and candidates:
            chosen = candidates[0]
        if chosen is not None and getattr(item.config.value, "citation_base", None) is not None:
            raise PlanningError(
                f"{where} sets the citation_base option and would also reuse the citation numbers of its "
                f"dependency {chosen!r}; remove the option or the dependency"
            )
        assigned.append(replace(item, citations_from=chosen))
    return assigned


def _stage(item: PlannedBuild, snapshot: Snapshot) -> StageSpec:
    produces = [item.artifact_id, item.auxiliary_role]
    if item.writes_citations:
        produces.append(item.citations_artifact_id)
    return StageSpec(
        id=item.stage_id,
        kind=STAGE_KIND,
        depends_on=item.depends_on,
        consumes=(f"{item.citations_from}.citations",) if item.citations_from is not None else (),
        produces=tuple(produces),
        parameters={
            "target": item.target,
            "backend": item.backend,
            "format": item.output_format,
            "output": item.output,
            "config": item.config.digest,
            "snapshot": snapshot.digest,
        },
    )


def plan_build(
    spec: PipelineSpec | Mapping[str, Any], request: BuildRequest, *, workspace: Path | str,
    figure_providers: Mapping[str, FigureProvider] | None = None,
) -> BuildPlan:
    """Plan *request* against *spec* for the project at *workspace*.

    Raises ``PlanningError`` (a ``ValueError``) naming the target, key or
    path when the request cannot be planned: an unknown target or profile, a
    dependency cycle, an invalid source declaration, a format without a
    registered backend, an option that is unknown or may not be overridden,
    or an input file that is missing or leaves the workspace.
    """

    spec_origin = spec.origin if isinstance(spec, FileBackedSpec) else None
    # Take ownership of the declaration, including nested parameters on every gate and stage.
    declared = spec if isinstance(spec, PipelineSpec) else PipelineSpec.from_dict(spec)
    spec = deepcopy(declared)
    spec_pin = InputPin("pipeline-spec", "declaration", digest_json(spec.to_dict()))
    if not isinstance(request, BuildRequest):
        raise TypeError(f"plan_build expects a BuildRequest, got {type(request).__name__}")
    request = BuildRequest.from_dict(deepcopy(request.to_dict()))
    root = Path(workspace).resolve()
    if not root.is_dir():
        raise PlanningError(f"workspace is not a directory: {workspace}")
    documents = _documents(spec)
    if "scientific" in spec.policy:
        from ..workspace.backends import register_workspace_backends

        register_workspace_backends()
    settings = CompileSettings.from_policy(spec.policy.get("compile"), documents=documents)
    _check_declared_values(settings)
    profile = settings.profile(request.profile)
    if settings.permitted_overrides is not None:
        refused = sorted(set(request.overrides) - set(settings.permitted_overrides))
        if refused:
            raise PlanningError(
                f"override of {', '.join(refused)} is not permitted: policy.compile.permitted_overrides allows "
                f"{', '.join(settings.permitted_overrides) or 'no option'}"
            )
    unknown = [name for name in request.targets if name not in documents]
    if unknown:
        raise PlanningError(
            f"unknown target(s) {', '.join(unknown)} (documents of the pipeline spec: {', '.join(documents) or 'none'})"
        )
    explicit = request.targets or tuple(documents)
    if not explicit:
        raise PlanningError("the pipeline spec declares no documents, so there is nothing to compile")
    order = _closure(documents, explicit)

    builds: list[PlannedBuild] = []
    stages_of: dict[str, list[str]] = {}
    overridden: set[str] = set()
    taken = {stage.id for stage in spec.stages}
    for target in order:
        document = documents[target]
        try:
            validate_id(target, label="compile target id")
        except ValueError as exc:
            raise PlanningError(str(exc)) from None
        formats = _formats(target, document, request, explicit=target in explicit)
        stages_of[target] = []
        if not formats:
            continue
        source = DocumentSource.from_mapping(target, document.source)
        shared = [
            _pin(root, "source", f"{target}.{name}", path, f"target {target!r} source file")
            for name, path in source.files()
        ]
        shared.extend(
            _pin(root, "resource", f"{target}.resource-{index}", path, f"target {target!r} resource")
            for index, path in enumerate(_resource_files(root, target, source), start=1)
        )
        for output_format in formats:
            backend = backend_for(source.format, output_format)
            if backend is None or ("scientific" not in spec.policy and backend.name in {"scientific-html", "scientific-pdf"}):
                raise PlanningError(
                    f"target {target!r}: no registered backend builds {output_format!r} from a {source.format} source "
                    f"(registered: {', '.join(item.name for item in registered_backends())})"
                )
            resolved, from_source = _resolve(settings, profile, request, target, source, backend)
            overridden.update(key for key in request.overrides if key in backend.option_names())
            pins = list(shared)
            option_files = _option_files(resolved.value)
            effective = source
            if source.format == "latex":
                companions = {
                    name: option_files[name].as_posix() if name in option_files else None
                    for name in from_source
                }
                effective = replace(source, **companions)
                pins.extend(
                    _pin(root, "source", f"{target}.{key}", value, f"target {target!r}: source {key!r}")
                    for key in ("si", "bib")
                    if (value := getattr(source, key)) is not None and key not in from_source
                )
            for option, path in sorted(option_files.items()):
                from_declaration = option in from_source and path.as_posix() == getattr(source, option)
                role = "source" if from_declaration else "option-file"
                pin_id = f"{target}.{option}" if from_declaration else f"{target}.{backend.name}.{option}"
                pins.append(_pin(
                    root, role, pin_id, path, f"target {target!r}, backend {backend.name!r}: option {option!r}",
                ))
            try:
                pins.extend(
                    _pin(root, "implicit-resource", f"{target}.{backend.name}.resource-{index}", path,
                         f"target {target!r} implicit resource")
                    for index, path in enumerate(implicit_files(root, backend.name, effective, resolved.value), start=1)
                )
                pins.append(InputPin("config", f"{target}.{backend.name}", resolved.digest))
            except (OSError, ValueError) as exc:
                raise PlanningError(f"target {target!r}, backend {backend.name!r}: {exc}") from None
            stage_id = f"compile.{target}.{output_format}"
            if stage_id in taken:
                raise PlanningError(f"the pipeline spec already has a stage named {stage_id!r}; rename that stage")
            stages_of[target].append(stage_id)
            builds.append(PlannedBuild(
                target=target,
                backend=backend.name,
                output_format=output_format,
                stage_id=stage_id,
                output=f"{target}.{output_format}",
                source=effective,
                config=resolved,
                pins=tuple(pins),
                depends_on=tuple(stage for name in document.depends_on for stage in stages_of[name]),
                writes_citations=backend.citations is not None and bool(backend.citations(resolved.value)),
            ))
    unused = sorted(set(request.overrides) - overridden)
    if unused:
        raise PlanningError(
            f"override option(s) {', '.join(unused)} are not options of any selected backend "
            f"({', '.join(sorted({item.backend for item in builds})) or 'none selected'})"
        )
    if not builds:
        raise PlanningError("the request selects no build: no selected target declares a requested output format")
    builds = _assign_citations(_one_citation_producer(builds), documents)
    unique = {(pin.role, pin.id): pin for item in builds for pin in item.pins}
    spec_pins = (spec_pin, spec_origin.pin(root)) if spec_origin else (spec_pin,)
    scientific = None
    if "scientific" in spec.policy:
        from ..workspace.service import prepare_workspace

        scientific = prepare_workspace(root, spec, tuple(builds), request, figure_providers=figure_providers)
    snapshot = Snapshot((*unique.values(), *spec_pins, *(scientific.pins if scientific is not None else ())))
    release = replace(spec.release, warnings_as_errors=spec.release.warnings_as_errors or request.strict)
    pipeline = replace(spec, stages=(*spec.stages, *(_stage(item, snapshot) for item in builds)), release=release)
    if scientific is not None:
        pipeline = scientific.configure_pipeline(pipeline, tuple(builds))
    return BuildPlan(
        request=request, targets=order, builds=tuple(builds), snapshot=snapshot, pipeline=pipeline,
        _planned_pipeline=deepcopy(pipeline), spec_origin=spec_origin, scientific=scientific,
    )


__all__ = ["PLAN_SCHEMA", "STAGE_KIND", "BuildPlan", "PlannedBuild", "plan_build"]
