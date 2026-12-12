"""Compile backends: what turns one target's sources into one output format.

A backend is a name, the source formats it reads, the output format it
writes, a frozen config dataclass and a ``build`` function.  The planner
picks the backend for a target by ``(source format, output format)``; there
is at most one backend for each such pair.

This is not a second target registry.  Targets are the ``DocumentSpec``
items of the pipeline spec; a backend only says how a format is produced.

``markdown-docx`` and ``tex-docx`` wrap the existing renderers and are
registered when this module is imported.  Another package adds a format with
``register_backend``.
"""

from __future__ import annotations

import dataclasses
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping

from ..contracts import CapabilityReport, Snapshot, validate_id
from ..pipeline.models import ArtifactRef, Diagnostic, StageContext, confined_path
from .source import SOURCE_FORMATS, DocumentSource


if TYPE_CHECKING:
    from ..workspace.service import DocumentProjection


# No dot or underscore: pin ids are ``<target>.<backend>.<option>`` and must
# split one way only.
_BACKEND_NAME = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class BuildContext:
    """Everything one backend build may use.

    ``workspace`` contains verified copies of the planned inputs with their
    project-relative layout; a build reads from it and never writes into it.  ``output`` is the file to write, inside the staging directory
    that becomes the publication directory.  ``config`` is the resolved
    config instance of the backend's schema.  ``snapshot`` is the pinned
    input set of the whole build.  ``citation_base`` is the staged citation
    map of the dependency this target reuses citation numbers from, and
    ``citations_output`` is where this build must write its own citation map;
    each is ``None`` when it does not apply.
    """

    target: str
    backend: str
    output_format: str
    source: DocumentSource
    config: Any
    workspace: Path
    output: Path
    output_name: str
    snapshot: Snapshot
    strict: bool
    stage: StageContext
    citation_base: Path | None = None
    citations_output: Path | None = None
    projection: DocumentProjection | None = None

    @property
    def artifact_id(self) -> str:
        """Id of the output artifact: ``<target>.<format>``."""

        return f"{self.target}.{self.output_format}"

    @property
    def auxiliary_role(self) -> str:
        """Role every additional file of this build must carry to be accepted by the runner."""

        return f"{self.artifact_id}.files"

    def source_path(self, relative: str | Path) -> Path:
        """Resolve a workspace-relative input path; it must exist and stay inside the workspace."""

        return confined_path(self.workspace, relative, allow_missing=False)

    def output_path(self, relative: str | Path) -> Path:
        """Resolve a path inside the staging directory for an additional output file."""

        return self.stage.output_path(relative)

    def output_artifact(self, media_type: str) -> ArtifactRef:
        """The ``ArtifactRef`` for ``output``; the runner adds its size and digest."""

        return ArtifactRef(self.artifact_id, "document", self.output_name, media_type)

    def citations_artifact(self) -> ArtifactRef:
        """The ``ArtifactRef`` for ``citations_output``."""

        if self.citations_output is None:
            raise ValueError(f"target {self.target!r} was not planned to write a citation map")
        return ArtifactRef(f"{self.target}.citations", "citation-map", self.citations_output.name, "application/json")


@dataclass(frozen=True)
class BackendResult:
    """What a backend build returns.

    ``artifacts`` must contain ``BuildContext.output_artifact(...)``.
    ``capabilities`` states what this build did relative to what it was
    asked; every statement that is not ``supported`` becomes a warning.
    ``provenance`` is extra JSON data recorded with the stage.
    """

    artifacts: tuple[ArtifactRef, ...]
    capabilities: CapabilityReport
    diagnostics: tuple[Diagnostic, ...] = ()
    provenance: Mapping[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.capabilities, CapabilityReport):
            raise TypeError(
                f"BackendResult.capabilities must be a CapabilityReport, got {type(self.capabilities).__name__}"
            )
        object.__setattr__(self, "artifacts", tuple(self.artifacts))
        object.__setattr__(self, "diagnostics", tuple(self.diagnostics))


@dataclass(frozen=True)
class Backend:
    """One way to produce an output format.

    ``config_schema`` is a frozen dataclass; its fields are the backend's
    options and its defaults the backend defaults.  Every option with a path
    type that is set names an input file: it is resolved under the workspace,
    must exist and is pinned in the snapshot.  A schema whose path options
    are not all inputs, or that names an input in an option of another type,
    defines ``input_files(self) -> Mapping[str, Path]`` (option name to
    workspace-relative path) and that mapping is used instead.

    ``check`` is called with the resolved config while planning and raises
    ``ValueError`` for a configuration the backend cannot build inside a
    compile run.  ``citations`` returns true when a build with that config
    writes a citation map and can reuse the map of a dependency.
    ``limitations`` are plain statements of what the backend never measures
    or guarantees; they are recorded with every build.
    """

    name: str
    source_formats: tuple[str, ...]
    output_format: str
    config_schema: type
    build: Callable[[BuildContext], BackendResult]
    check: Callable[[Any], None] | None = None
    citations: Callable[[Any], bool] | None = None
    limitations: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or _BACKEND_NAME.fullmatch(self.name) is None:
            raise ValueError(
                f"backend name must be lowercase letters and digits joined by single hyphens: {self.name!r}"
            )
        formats = tuple(self.source_formats)
        if not formats:
            raise ValueError(f"backend {self.name!r} must accept at least one source format")
        for item in formats:
            if item not in SOURCE_FORMATS:
                raise ValueError(
                    f"backend {self.name!r}: unknown source format {item!r} (known: {', '.join(SOURCE_FORMATS)})"
                )
        object.__setattr__(self, "source_formats", formats)
        validate_id(self.output_format, label=f"output format of backend {self.name!r}")
        schema = self.config_schema
        if not (isinstance(schema, type) and dataclasses.is_dataclass(schema) and schema.__dataclass_params__.frozen):
            raise TypeError(f"backend {self.name!r}: config_schema must be a frozen dataclass type, got {schema!r}")
        if not callable(self.build):
            raise TypeError(f"backend {self.name!r}: build must be callable")
        limitations = tuple(self.limitations)
        if any(not isinstance(item, str) or not item.strip() for item in limitations):
            raise ValueError(f"backend {self.name!r}: limitations must be non-empty strings")
        object.__setattr__(self, "limitations", limitations)

    def option_names(self) -> tuple[str, ...]:
        return tuple(item.name for item in dataclasses.fields(self.config_schema) if item.init)


_BACKENDS: dict[str, Backend] = {}


def register_backend(backend: Backend) -> Backend:
    """Add *backend* to the registry and return it.

    A name that is already registered is refused, and so is a second backend
    for a ``(source format, output format)`` pair that already has one: the
    planner must never have to guess which backend a target means.
    """

    if not isinstance(backend, Backend):
        raise TypeError(f"register_backend expects a Backend, got {type(backend).__name__}")
    if backend.name in _BACKENDS:
        raise ValueError(f"duplicate backend registration: {backend.name}")
    for source_format in backend.source_formats:
        existing = backend_for(source_format, backend.output_format)
        if existing is not None:
            raise ValueError(
                f"backend {backend.name!r} cannot be registered: {existing.name!r} already builds "
                f"{backend.output_format} from {source_format}"
            )
    _BACKENDS[backend.name] = backend
    return backend


def unregister_backend(name: str) -> None:
    """Remove a registered backend; an unknown name raises ``KeyError``."""

    if name not in _BACKENDS:
        raise KeyError(f"no backend named {name!r} is registered")
    del _BACKENDS[name]


def get_backend(name: str) -> Backend:
    """Return the backend called *name*; raise ``KeyError`` listing the registered names otherwise."""

    try:
        return _BACKENDS[name]
    except KeyError:
        raise KeyError(f"no backend named {name!r} is registered (registered: {', '.join(sorted(_BACKENDS))})") from None


def registered_backends() -> tuple[Backend, ...]:
    """Every registered backend, sorted by name."""

    return tuple(_BACKENDS[name] for name in sorted(_BACKENDS))


def backend_for(source_format: str, output_format: str) -> Backend | None:
    """The backend that builds *output_format* from *source_format*, or ``None``."""

    for backend in _BACKENDS.values():
        if backend.output_format == output_format and source_format in backend.source_formats:
            return backend
    return None


def _register_builtin() -> None:
    # Imported here because the adapter module needs the classes above.
    from .legacy import MARKDOWN_DOCX, TEX_DOCX

    register_backend(MARKDOWN_DOCX)
    register_backend(TEX_DOCX)


_register_builtin()


__all__ = [
    "Backend", "BackendResult", "BuildContext",
    "backend_for", "get_backend", "register_backend", "registered_backends", "unregister_backend",
]
