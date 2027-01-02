"""Prepare one scientific projection per target and verify the release inputs."""

from __future__ import annotations

from base64 import b64encode
from bisect import bisect_right
from dataclasses import dataclass, replace
from importlib.metadata import PackageNotFoundError, version
from io import BytesIO
from platform import python_version
from pathlib import Path, PurePosixPath
from posixpath import normpath
from typing import TYPE_CHECKING, Any, Callable, Collection, Mapping

from ..arguments import ArgumentGraph, annotate_document, check_arguments, load_graph, to_usage_records
from ..arguments.model import scientific_basis
from ..compile.config import MarkdownDocxConfig, TexDocxConfig
from ..compile.inputs import expand_confined_tex, implicit_files, materialized_inputs, tex_graphic_paths
from ..contracts import Digest, InputPin, ResourceRef, digest_bytes, digest_json, parse_ref, portable_path, read_receipt
from ..data import KEYED_FORMATS, DataError, DataRegistry, DataResolver, ResolvedDatum, load_lock, load_registry
from ..obligations import evaluate, gate_report
from ..pipeline.models import Diagnostic, GateSpec, PipelineSpec, StageContext, ValidationReport, confined_path
from ..pipeline.runner import Registry
from ..semantic import BlockNode, SemanticDocument, text_node
from .audit import MAPPING_MISMATCH, _workspace_audit
from .inputs import FilePin, WorkspaceInputs, registry_paths, verify_files
from .inspection import public_inspection
from .lineage import expand_lineage
from .markdown_sources import join_markdown_sources
from .policy import ScientificPolicy, TargetPolicy

if TYPE_CHECKING:
    from ..compile.planner import PlannedBuild
    from ..compile.request import BuildRequest
    from ..figures import FigureProvider

FIGURE_DIRECTORY = "docforge-figures"
VALIDATOR_KIND = "docforge.scientific.verify"


@dataclass(frozen=True)
class _StagedSourceResolver:
    """Use the staged resource root with the original read-only data resolver."""

    workspace: Path
    data: DataResolver

    def resolve(self, ref: ResourceRef) -> ResolvedDatum:
        return self.data.resolve(ref)

    @property
    def conversions(self):
        return self.data.conversions


@dataclass(frozen=True)
class Asset:
    path: str
    payload: bytes
    size: tuple[int, int] | None = None


@dataclass(frozen=True)
class FigureProjection:
    ref: str
    payload: bytes | None
    receipt: Mapping[str, Any]
    capabilities: Mapping[str, Any]
    usage: tuple[Mapping[str, Any], ...]
    fragment: str | bytes
    inspection: Mapping[str, Any]
    panels: frozenset[str]
    datasets: tuple[str, ...]
    size: tuple[int, int] | None = None

    def interactive(self, policy: TargetPolicy) -> bool:
        return self.payload is not None and all(policy.permits(parse_ref(ref)) for ref in self.datasets)


@dataclass(frozen=True)
class DocumentProjection:
    id: str
    source: str
    text: str
    revision: str
    document: SemanticDocument
    assets: tuple[Asset, ...]
    fragments: Mapping[str, str | bytes]
    inspection: Mapping[str, Any]
    figures: tuple[FigureProjection, ...]
    usage: tuple[Mapping[str, Any], ...]
    citation_format: str = "bracket"
    canonical_revision: str | None = None
    source_identity: tuple[tuple[str, str], ...] = ()
    citation_record: Mapping[str, Any] | None = None
    # Formatted entries for HTML whose citation numbers come from the DOCX build.
    reference_texts: Mapping[str, str] | None = None

    def figure_sizes(self, root: Path) -> dict[Path, tuple[int, int]]:
        return {confined_path(root, asset.path, allow_missing=False): asset.size
                for asset in self.assets if asset.size is not None}

    @property
    def digest(self) -> str:
        return digest_json({
            "source_revision": self.revision, "resolved_source": digest_bytes(self.text.encode("utf-8")),
            **({"canonical_source_revision": self.canonical_revision} if self.canonical_revision else {}),
            "document": self.document.semantic_hash(),
            "assets": {asset.path: {"sha256": digest_bytes(asset.payload), "size_emu": asset.size} for asset in self.assets},
            "figures": {figure.ref: figure.receipt.get("digest") for figure in self.figures},
            "fragments": {key: digest_bytes(value.encode("utf-8") if isinstance(value, str) else value)
                          for key, value in self.fragments.items()},
            "inspection": self.inspection, "usage": list(self.usage), "citation_format": self.citation_format,
            **({"source_identity": [{"path": path, "sha256": digest} for path, digest in self.source_identity]}
               if self.source_identity else {}),
        })


@dataclass(frozen=True)
class WorkspacePlan:
    files: tuple[FilePin, ...]
    targets: Mapping[str, DocumentProjection]
    diagnostics: tuple[Diagnostic, ...]
    audit: Mapping[str, Any]
    draft: bool
    policy_digest: str
    toolchain: Mapping[str, Any]
    protected_paths: tuple[str, ...]

    @property
    def pins(self) -> tuple[InputPin, ...]:
        return (
            InputPin("scientific-policy", "effective", self.policy_digest),
            InputPin("toolchain", "scientific", digest_json(self.toolchain)),
            *(item.snapshot_pin() for item in self.files),
            *(InputPin("scientific-projection", id, target.digest) for id, target in self.targets.items()),
        )

    def verify(self, root: Path) -> tuple[Diagnostic, ...]:
        return verify_files(root, self.files)

    def configure_pipeline(self, pipeline: PipelineSpec, builds: tuple[PlannedBuild, ...]) -> PipelineSpec:
        documents = {build.target: build for build in builds if build.output_format == "docx"}
        stages = {build.stage_id: build for build in builds if build.output_format in {"html", "pdf"}}
        ordered = []
        for stage in pipeline.stages:
            if stage.id in stages:
                build = stages[stage.id]
                target = build.target
                docx = documents.get(target)
                consumed = ""
                if build.output_format == "pdf":
                    if docx is None:
                        raise ValueError(f"scientific PDF target {target!r} also requires its DOCX output in this request")
                    consumed = docx.artifact_id
                    stage = replace(stage, parameters={
                        **stage.parameters, "pdf_renderer": self.toolchain["pdf_renderers"][target],
                    })
                elif any(ref.kind == "citation" for ref in self.targets[target].document.references):
                    if self.targets[target].citation_record is not None:
                        consumed = ""
                    elif docx is not None and docx.writes_citations:
                        consumed = docx.citations_artifact_id
                    elif not self.draft:
                        raise ValueError(f"scientific HTML citations for {target!r} need a template-backed Markdown DOCX in this request")
                if consumed and docx is not None:
                    stage = replace(stage, depends_on=(*stage.depends_on, docx.stage_id), consumes=(*stage.consumes, consumed))
            ordered.append(stage)
        if any(VALIDATOR_KIND in (item.id, item.kind) for item in (*pipeline.gates, *pipeline.validators)):
            raise ValueError(f"{VALIDATOR_KIND!r} is reserved for scientific publication verification")
        return replace(pipeline, stages=tuple(ordered), validators=(*pipeline.validators, GateSpec(VALIDATOR_KIND, VALIDATOR_KIND)))

    def register_validation(self, registry: Registry) -> None:
        def validate(context: StageContext) -> ValidationReport:
            diagnostics = (*self.diagnostics, *self.verify(context.source_root))
            status = "fail" if any(item.severity == "error" for item in diagnostics) else "warn" if diagnostics else "pass"
            return ValidationReport(status, diagnostics)

        registry.register_validator(VALIDATOR_KIND, validate)

    def materialize(self, target: str, root: Path) -> DocumentProjection:
        projection = self.targets[target]
        confined_path(root, projection.source, allow_missing=False).write_bytes(projection.text.encode("utf-8"))
        for asset in projection.assets:
            path = confined_path(root, asset.path)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(asset.payload)
        return projection

    def stage_provenance(self, target: str) -> dict[str, Any]:
        projection = self.targets[target]
        return {
            "source_revision": projection.revision,
            **({"canonical_source_revision": projection.canonical_revision} if projection.canonical_revision else {}),
            "resolved_source": digest_bytes(projection.text.encode("utf-8")),
            "figures": [{"ref": figure.ref, "png": digest_bytes(figure.payload) if figure.payload is not None else None,
                         "receipt": figure.receipt,
                         "capabilities": figure.capabilities} for figure in projection.figures],
            "usage": list(projection.usage),
            "audit": dict(self.audit),
            **({"sources": [{"path": path, "sha256": digest} for path, digest in projection.source_identity]}
               if projection.source_identity else {}),
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "targets": {id: self.stage_provenance(id) for id in self.targets},
            "toolchain": dict(self.toolchain),
            "diagnostics": [item.to_dict() for item in self.diagnostics],
        }


def _asset_path(source: str, id: str, *, tex: bool) -> tuple[str, ...]:
    parent = PurePosixPath(source).parent
    path = PurePosixPath(FIGURE_DIRECTORY, id + ".png")
    regular = (parent / path).as_posix()
    return (regular, (parent / "figures" / path).as_posix()) if tex else (regular,)


def _figure(
    inputs: WorkspaceInputs, id: str, path: str, lock: Any, providers: Mapping[str, FigureProvider] | None,
) -> FigureProjection:
    from ..figures import capture_files, inspect_figure, load_figure, render_figure, resolve_figure

    inputs.add(f"figure-spec.{id}", path)
    spec = load_figure(confined_path(inputs.root, path, allow_missing=False))
    for panel in spec.panels:
        if panel.dataset:
            inputs.data(parse_ref(panel.dataset).id)
        for name, relative in panel.input_files().items():
            identity = f"figure-asset.{id}.{panel.id}" if panel.kind == "asset" else f"figure-scene.{id}.{panel.id}.{name}"
            inputs.add(identity, relative)
        if panel.kind == "scene" and panel.provider not in (providers or {}):
            for name, relative in zip(("capture", "capture-receipt"), capture_files(spec.id, panel)):
                if confined_path(inputs.root, relative).is_file():
                    inputs.add(f"figure-scene.{id}.{panel.id}.{name}", relative)
    resolved = resolve_figure(spec, workspace=inputs.root, lock=lock, registry=inputs.registry, providers=providers)
    ref = parse_ref(resolved.ref)
    if ref.id != id:
        raise ValueError(f"declared figure {id!r} resolves to {ref.id!r}")
    usage = tuple(record.to_dict() for record in resolved.usage.records)
    datasets = tuple(panel.dataset for panel in spec.panels if panel.dataset)
    # Provider marks carry record values, so they need the same explicit grant
    # as a plotted dataset: ``figure:<id>/<panel>`` in public_evidence.
    datasets += tuple(str(resolved.panel_ref(panel.spec.id).unpinned()) for panel in resolved.panels if panel.marks)
    view = inspect_figure(resolved)
    rendered = render_figure(resolved, format="png")
    payload = rendered.payload
    if digest_bytes(payload) != rendered.digest:
        raise ValueError(f"figure {id!r} returned PNG bytes that do not match its render digest")
    panels = frozenset(
        selected.part for key in view.inspection.get("resources", {})
        if (selected := parse_ref(key)).kind == "figure" and selected.id == id and selected.part
    )
    versioned = str(ref.with_version(resolved.version))
    return FigureProjection(
        versioned, payload, {"kind": rendered.receipt.kind, "digest": rendered.receipt.digest},
        rendered.capabilities.to_dict(), usage, view.fragment, view.inspection, panels, datasets,
        (round(spec.width_mm * 36_000), round(spec.height_mm * 36_000)),
    )


def _merge_inspection(base: dict[str, Any], addition: Mapping[str, Any]) -> None:
    for name in ("resources", "occurrences", "relations"):
        base.setdefault(name, {}).update(addition.get(name, {}))


def _raster_fragment(payload: bytes) -> str:
    from PIL import Image

    with Image.open(BytesIO(payload)) as raster:
        width, height = raster.size
    uri = "data:image/png;base64," + b64encode(payload).decode("ascii")
    return (
        f'<svg viewBox="0 0 {width} {height}" role="img" aria-label="Saved figure">'
        f'<image width="{width}" height="{height}" href="{uri}"></image></svg>'
    )


def _annotate_figures(
    document: SemanticDocument, figures: Mapping[str, FigureProjection], policy: TargetPolicy,
    declared_paths: Mapping[str, str], authored_paths: Mapping[str, str], source: str,
) -> tuple[SemanticDocument, dict[str, Any], dict[str, str | bytes], tuple[FigureProjection, ...]]:
    metadata: dict[str, Any] = {"resources": {}}
    fragments = {}
    used = {}

    def visit(block: BlockNode) -> BlockNode:
        children = tuple(visit(child) for child in block.children)
        if block.kind != "figure":
            return replace(block, children=children) if children != block.children else block
        path = PurePosixPath((block.attr("path") or declared_paths.get(block.id, "")).replace("\\", "/"))
        parent = PurePosixPath(source).parent
        if path.parent.name != FIGURE_DIRECTORY:
            authored_path = block.attr("path")
            if not authored_path:
                return block
            relative = authored_paths.get(authored_path)
            if relative is None:
                relative = portable_path(normpath((parent / PurePosixPath(authored_path.replace("\\", "/"))).as_posix()))
            return replace(block, attrs=tuple({**dict(block.attrs), "path": relative}.items()))
        id = path.stem
        if id not in figures:
            raise ValueError(f"source refers to undeclared figure {id!r}")
        figure = figures[id]
        used[id] = figure
        if figure.payload is None:
            metadata["resources"][figure.ref] = {"state": "unavailable"}
            fragments[figure.ref] = "<p>Figure unavailable for the accepted data lock.</p>"
            attrs = {**dict(block.attrs), "df-ref": figure.ref, "df-state": "unavailable", "path": ""}
            return replace(block, attrs=tuple(attrs.items()))
        metadata["resources"][figure.ref] = {"state": "current", "version": parse_ref(figure.ref).version}
        raster_path = (parent / FIGURE_DIRECTORY / f"{id}.png").as_posix()
        if figure.interactive(policy):
            fragments[figure.ref] = figure.fragment
            _merge_inspection(metadata, figure.inspection)
        else:
            fragments[figure.ref] = _raster_fragment(figure.payload)
        return replace(block, attrs=tuple({**dict(block.attrs), "df-ref": figure.ref, "path": raster_path}.items()))

    projected = replace(document, blocks=tuple(visit(block) for block in document.blocks))
    return projected, metadata, fragments, tuple(used.values())


def _source(build: PlannedBuild) -> str:
    if build.source.format == "markdown":
        if not build.source.inputs:
            raise ValueError(f"scientific target {build.target!r} needs a Markdown source")
        # Several author files share this path as the staged projection. Their
        # own paths and digests stay on the projection identity.
        return build.source.inputs[0]
    if isinstance(build.config.value, TexDocxConfig) and build.config.value.target == "si":
        raise ValueError(f"scientific TeX target {build.target!r} must name its own primary file as source.main")
    assert build.source.main is not None
    return build.source.main


def _read_authored_asset(inputs: WorkspaceInputs, target: str, index: int, path: str) -> Asset:
    pin = inputs.add(f"source-asset.{target}.{index}", path)
    payload = confined_path(inputs.root, path, allow_missing=False).read_bytes()
    if digest_bytes(payload) != pin.digest:
        raise ValueError(f"authored image {path!r} changed after its bytes were pinned")
    return Asset(path, payload)


def _tex_assets(
    inputs: WorkspaceInputs, target: str, source: str, document: SemanticDocument,
) -> tuple[dict[str, str], tuple[Asset, ...]]:
    directory = (inputs.root / source).parent
    authored_paths: dict[str, str] = {}
    assets: dict[str, Asset] = {}
    for block in document.walk():
        name = block.attr("path")
        if block.kind != "figure" or not name or PurePosixPath(name.replace("\\", "/")).parent.name == FIGURE_DIRECTORY:
            continue
        for graphic in tex_graphic_paths(inputs.root, directory, directory, name):
            relative = graphic.relative_to(inputs.root).as_posix()
            authored_paths[name] = relative
            if relative not in assets:
                assets[relative] = _read_authored_asset(inputs, target, len(assets), relative)
    return authored_paths, tuple(assets.values())


def _stage_tex_includes(
    inputs: WorkspaceInputs, target: str, source: str, staged: Path, *, draft: bool,
) -> tuple[str | None, str | None, tuple[Diagnostic, ...], Callable[[int, int], tuple[str, Digest, int] | None] | None]:
    original = confined_path(inputs.root, source, allow_missing=False)
    primary = staged.read_bytes()
    canonical = digest_bytes(primary)
    files: dict[Path, tuple[str, Digest, tuple[int, ...]]] = {}
    fragments: dict[str, Digest] = {}
    spans: list[tuple[Path, int, int, int]] = []
    problems: set[str] = set()

    def read(path: Path) -> str:
        if path in files:
            return files[path][0]
        if path == original:
            payload, digest = primary, canonical
        else:
            relative = path.relative_to(inputs.root).as_posix()
            pin = inputs.add(f"tex-fragment.{target}.{len(fragments)}", relative)
            payload = confined_path(inputs.root, relative, allow_missing=False).read_bytes()
            digest = digest_bytes(payload)
            if digest != pin.digest:
                raise ValueError(f"TeX fragment {relative!r} changed after its bytes were pinned")
            fragments[relative] = digest
        text = payload.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        files[path] = text, digest, tuple(index for index, char in enumerate(text) if char == "\n")
        return text

    def record_span(path: Path, source_offset: int, expanded_start: int, expanded_end: int) -> None:
        spans.append((path, source_offset, expanded_start, expanded_end))

    expanded = expand_confined_tex(inputs.root, original, read, report=problems.add, record_span=record_span)
    messages = {
        "missing": "a TeX input file is missing; supply the referenced local .tex file",
        "cycle": "a cycle in the TeX inputs prevents expansion; remove the cyclic include",
        "unsupported": "use a literal \\input{file} or \\include{file} with a workspace-relative .tex path",
    }
    findings = tuple(
        Diagnostic("warning" if draft else "error", f"workspace.tex_include_{code}",
                   f"target {target}: {messages[code]}", details={"target": target})
        for code in sorted(problems)
    )
    if not (fragments or problems):
        return None, None, findings, None

    staged.write_bytes(expanded.encode("utf-8"))
    starts = [span[2] for span in spans]
    # The binding reader strips an initial UTF-8 BOM when decoding the stage.
    leading_bom = int(expanded.startswith("\ufeff"))

    def locate(start: int, end: int) -> tuple[str, Digest, int] | None:
        start += leading_bom
        end += leading_bom
        index = bisect_right(starts, start) - 1
        if index < 0:
            return None
        path, source_offset, expanded_start, expanded_end = spans[index]
        if end > expanded_end:
            return None  # The declaration crosses an include or generated text.
        _, digest, newlines = files[path]
        return path.name, digest, bisect_right(newlines, source_offset + start - expanded_start) + 1

    if not fragments:
        return None, None, findings, locate
    revision = digest_json({"source": canonical, "includes": fragments})
    return revision, canonical, findings, locate


def _prepare_document(
    inputs: WorkspaceInputs, build: PlannedBuild, policy: TargetPolicy, resolver: DataResolver,
    shared_figures: Mapping[str, FigureProjection], *, draft: bool,
) -> tuple[DocumentProjection, tuple[Diagnostic, ...]]:
    from ..bindings import read_bound_source

    source = _source(build)
    if isinstance(build.config.value, MarkdownDocxConfig) and build.config.value.keep_comments:
        raise ValueError(f"scientific target {build.target!r} requires keep_comments=false for clean publication")
    figures = {id: shared_figures[id] for id in policy.figures}
    staged = []
    for id, figure in figures.items():
        if figure.payload is None:
            continue
        for path in _asset_path(source, id, tex=build.source.format == "latex"):
            if confined_path(inputs.root, path).exists():
                raise ValueError(f"scientific figure {id!r} would replace an existing source asset")
            inputs.add(f"figure-slot.{build.target}.{id}.{len(staged)}", path)
            staged.append(Asset(path, figure.payload, figure.size))
    # Each requested backend has its own staged inputs. Copy the authored
    # rasters into the projection even when they were pinned by the DOCX plan.
    if build.source.format == "markdown":
        config = build.config.value if isinstance(build.config.value, MarkdownDocxConfig) else MarkdownDocxConfig()
        for index, path in enumerate(implicit_files(inputs.root, "markdown-docx", build.source, replace(config, skip_images=False))):
            staged.append(_read_authored_asset(inputs, build.target, index, path))

    def authorize(ref: ResourceRef) -> bool:
        allowed = policy.permits(ref)
        if allowed and ref.kind == "data":
            inputs.data(ref.id)
        return allowed

    exemptions = []
    for index, path in enumerate(policy.exemptions):
        inputs.add(f"binding-exemption.{build.target}.{index}", path)
        exemptions.append(read_receipt(inputs.root, path))
    declared_paths = {}
    tex_revision = canonical_revision = None
    source_location = None
    source_identity: tuple[tuple[str, str], ...] = ()
    include_findings = ()
    with materialized_inputs(inputs.root, build.pins) as scratch:
        for asset in staged:
            output = confined_path(scratch, asset.path)
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(asset.payload)
        staged_source = confined_path(scratch, source, allow_missing=False)
        if build.source.format == "latex":
            tex_revision, canonical_revision, include_findings, source_location = _stage_tex_includes(
                inputs, build.target, source, staged_source, draft=draft,
            )
        elif build.source.format == "markdown" and len(build.source.inputs) > 1:
            joined = join_markdown_sources(scratch, build.target, build.source.inputs)
            staged_source.write_text(joined.text, encoding="utf-8")
            tex_revision = joined.revision
            source_location = joined.locate
            source_identity = joined.identity
        result = read_bound_source(
            staged_source, document_id=build.target,
            resolver=_StagedSourceResolver(scratch, resolver), strict=resolver.mode == "pinned", required=policy.required,
            exemptions=exemptions, authorize=authorize, _source_revision=tex_revision,
            _source_location=source_location,
        )

        if build.source.format == "markdown" and any(figure.payload is None for figure in figures.values()):
            from ..markdown.launcher import parse_markdown

            parsed_images = [block.path for block in parse_markdown(staged_source) if block.kind == "image"]
            semantic_images = [block.id for block in result.document.walk() if block.kind == "figure"]
            if len(parsed_images) == len(semantic_images):
                declared_paths.update(zip(semantic_images, parsed_images))

    authored_paths = {}
    diagnostics = (*include_findings, *result.diagnostics)
    if build.source.format == "latex":
        from ..adapters.latex import MULTIPLE_FIGURE_GRAPHICS

        authored_paths, assets = _tex_assets(inputs, build.target, source, result.document)
        staged.extend(assets)
        diagnostics = tuple(
            replace(
                item, severity="warning" if draft else "error",
                message=(
                    f"target {build.target}: this TeX figure contains {item.details['graphics']} graphics. "
                    "Use one mixed-panel saved figure or put each graphic in a separate figure environment."
                ),
                details={**item.details, "target": build.target},
            ) if item.code == MULTIPLE_FIGURE_GRAPHICS else item
            for item in diagnostics
        )
    document, figure_metadata, fragments, used = _annotate_figures(
        result.document, figures, policy, declared_paths, authored_paths, source,
    )
    unavailable = {id + ".png" for id, item in figures.items() if item.payload is None}
    findings = tuple(
        item for item in diagnostics
        if item.code != "resource.missing" or item.details.get("name") not in unavailable
    )
    metadata: dict[str, Any] = {}
    _merge_inspection(metadata, result.inspection)
    _merge_inspection(metadata, figure_metadata)
    usage = (
        *result.usage,
        *(entry for figure in used if figure.interactive(policy) for entry in figure.usage),
    )
    return (
        DocumentProjection(build.target, source, result.resolved_source, result.source_revision, document,
                           tuple(staged), fragments, metadata, used, usage,
                           getattr(build.config.value, "citation_format", "bracket"), canonical_revision,
                           source_identity=source_identity),
        findings,
    )


def _arguments(
    inputs: WorkspaceInputs, targets: dict[str, DocumentProjection], path: str, resolver: DataResolver, strict: bool,
    settings: ScientificPolicy,
) -> tuple[Diagnostic, ...]:
    inputs.add("argument-graph", path)
    declared = load_graph(inputs.root, path)
    inputs.protected_paths.update(claim.review.path for claim in declared.claims if claim.review is not None)
    graph = _target_arguments(declared, targets.keys())
    figures = {parse_ref(figure.ref).id: figure for project in targets.values() for figure in project.figures}
    versions = {}
    for claim in graph.claims:
        if claim.review is not None:
            inputs.add(f"argument-review.{claim.id}", claim.review.path)
        for evidence in claim.evidence:
            ref = parse_ref(evidence.ref)
            if ref.kind == "data":
                inputs.data(ref.id)
                try:
                    artifact = inputs.registry.get(ref.id)
                    datum = resolver.resolve_table(ref) if artifact.format in KEYED_FORMATS and not ref.selector else resolver.resolve(ref)
                except DataError:
                    continue
                versions[evidence.ref] = datum.version
            if ref.kind == "figure" and not ref.selector and (figure := figures.get(ref.id)) is not None:
                if figure.payload is not None and (not ref.part or ref.part in figure.panels):
                    versions[evidence.ref] = parse_ref(figure.ref).version
    report = check_arguments(
        graph, documents={id: target.document for id, target in targets.items()}, evidence_versions=versions,
        receipts_root=inputs.root, strict=strict,
    )
    usage = tuple(to_usage_records(graph))
    for id, project in list(targets.items()):
        document, meta = annotate_document(
            project.document, id, graph, evidence_versions=versions, receipts_root=inputs.root,
        )
        visible = {f"claim:{claim.id}" for claim in graph.claims if any(anchor.document == id for anchor in claim.anchors)}
        visible.update(f"relation:{relation.id}" for relation in graph.relations
                       if relation.anchor is not None and relation.anchor.document == id)
        policy = settings.targets.get(id, TargetPolicy())
        metadata = {name: dict(items) for name, items in project.inspection.items()}
        resources = metadata.setdefault("resources", {})
        for ref in sorted(visible):
            entry = dict(meta["resources"][ref])
            if "anchors" in entry:
                entry["anchors"] = [anchor for anchor in entry["anchors"] if anchor["document"] == id]
            resources[ref] = entry
        visible_usage = ({**record, "uses": [ref for ref in record["uses"] if policy.permits(parse_ref(ref))]}
                         for record in usage if record["consumer"] in visible)
        targets[id] = replace(project, document=document, inspection=metadata,
                              usage=(*project.usage, *(record for record in visible_usage if record["uses"])))
    return report.diagnostics


def _target_arguments(graph: ArgumentGraph, documents: Collection[str]) -> ArgumentGraph:
    anchored_relations = {item.id for item in graph.relations if item.anchor and item.anchor.document in documents}
    roots = {item.id for item in graph.claims if any(anchor.document in documents for anchor in item.anchors)}
    roots.update(claim for item in graph.relations if item.id in anchored_relations
                 for claim in (item.source, item.target) if claim)
    claims = {claim.id for root in roots for claim in scientific_basis(graph, root)}
    return ArgumentGraph(
        tuple(item for item in graph.claims if item.id in claims),
        tuple(item for item in graph.relations if item.id in anchored_relations
              or (item.target in claims and item.carries_dependence)),
    )


def _markdown_table_headers(document: SemanticDocument) -> SemanticDocument:
    """Scope pipe-table header roles to the public rendering projection."""
    def visit(block: BlockNode) -> BlockNode:
        children = tuple(visit(child) for child in block.children)
        if block.kind == "table" and children and children[0].kind == "table_row":
            header = replace(children[0], attrs=tuple({**dict(children[0].attrs), "header": "true"}.items()))
            children = (header, *children[1:])
        return replace(block, children=children) if children != block.children else block

    return replace(document, blocks=tuple(visit(block) for block in document.blocks))


def _public_projection(projection: DocumentProjection, policy: TargetPolicy, *, markdown: bool) -> DocumentProjection:
    handles = {ref for ref in projection.inspection.get("resources", {}) if parse_ref(ref).kind in {"claim", "relation"}}
    handles.add(f"document:{projection.id}")
    for figure in projection.figures:
        handles.add(figure.ref)
        if figure.interactive(policy):
            handles.update(ref for ref in figure.inspection.get("resources", {}) if parse_ref(ref).kind == "figure")
            # A public plot dataset grants the exact rendered rows, including
            # their selectors. It does not grant dependencies of that dataset.
            handles.update(ref for entry in figure.usage for ref in entry["uses"])
    inspection = public_inspection(projection.inspection, policy=policy, document=projection.id, handles=handles)
    # Anchor validation uses the source's semantic attrs. Header roles are
    # applied afterward so the generated presentation does not change digests.
    document = _markdown_table_headers(projection.document) if markdown else projection.document
    return replace(projection, document=document, inspection=inspection)


def _audit_subject(details: Mapping[str, Any]) -> str:
    """Name the unmet obligation. Evidence values stay out of release reports."""

    if "obligation" not in details:
        return ""
    requirement = f" requirement {details['requirement']}" if "requirement" in details else ""
    return f" for obligation {details['obligation']}{requirement}"


def _audit(
    inputs: WorkspaceInputs, policy: ScientificPolicy, data: DataResolver, strict: bool,
) -> tuple[dict[str, Any], tuple[Diagnostic, ...]]:
    if policy.audit is None:
        return {"status": "undeclared"}, ()
    audit = _workspace_audit(inputs.root, policy, data=data, inputs=inputs)
    rules = audit.policy
    state = evaluate(rules, audit.resolver, audit.store)
    report = gate_report(rules, state, mode="strict" if strict else "draft")
    diagnostics = tuple(
        Diagnostic(item.severity, item.code,
                   "scientific audit evidence differs from the materialized data; update the artifact map and issue current evidence"
                   if MAPPING_MISMATCH in item.message else
                   f"scientific audit reported {item.code}{_audit_subject(item.details)}; run docforge obligations plan --spec <pipeline-spec> "
                   "to inspect the affected requirement and record current evidence",
                   details={key: item.details[key] for key in ("obligation", "requirement") if key in item.details})
        for item in report.diagnostics if item.severity in {"error", "warning"}
    )
    return {"status": report.status, "policy": rules.id, "policy_digest": rules.digest, "counts": state.counts()}, diagnostics


def _toolchain(builds: tuple[PlannedBuild, ...]) -> dict[str, Any]:
    from .pdf_engine import resolve_pdf_renderer

    packages: dict[str, Any] = {"python": python_version()}
    for name in ("docforge", "python-docx", "lxml", "Pillow", "matplotlib", "PyMuPDF"):
        try:
            packages[name] = version(name)
        except PackageNotFoundError:
            continue
    identities: dict[str, dict[str, str]] = {}
    targets = {}
    for build in builds:
        if build.backend == "scientific-pdf":
            requested = build.config.value.engine
            if requested not in identities:
                identities[requested] = resolve_pdf_renderer(requested).to_dict()
            targets[build.target] = identities[requested]
    if targets:
        packages["pdf_renderers"] = targets
    if any(build.backend == "scientific-html" for build in builds):
        from ..html.typeset import renderer_identity

        packages["math_renderer"] = renderer_identity()
    return packages


def prepare_workspace(
    root: Path, spec: PipelineSpec, builds: tuple[PlannedBuild, ...], request: BuildRequest,
    *, figure_providers: Mapping[str, FigureProvider] | None = None,
) -> WorkspacePlan:
    settings = ScientificPolicy.from_spec(spec)
    inputs = WorkspaceInputs(root, DataRegistry())
    inputs.add("data-registry", settings.registry)
    inputs.add("data-lock", settings.lock)
    inputs.registry = load_registry(root, settings.registry)
    inputs.protected_paths.update(registry_paths(inputs.registry))
    for target in settings.targets.values():
        inputs.protected_paths.update((*target.figures.values(), *target.exemptions))
    lock = load_lock(root, settings.lock)
    strict = spec.release.warnings_as_errors or request.strict
    draft = not strict and not request.publish
    resolver = DataResolver(root, inputs.registry, lock, mode="pinned" if strict else "draft")
    projections = {}
    chosen = {item.target: item for item in builds}
    chosen.update((item.target, item) for item in builds if item.output_format == "docx")
    diagnostics = []
    for item in builds:
        for pin in item.pins:
            if pin.path:
                inputs.add(f"compile-{pin.role}.{pin.id}", pin.path)
    figure_paths = {}
    for target in chosen:
        for id, path in settings.targets.get(target, TargetPolicy()).figures.items():
            if figure_paths.setdefault(id, path) != path:
                raise ValueError(f"figure {id!r} names two saved specs in one compilation")
    shared_figures = {}
    for id, path in figure_paths.items():
        try:
            shared_figures[id] = _figure(inputs, id, path, lock, figure_providers)
        except DataError as exc:
            if strict or request.publish:
                raise
            shared_figures[id] = FigureProjection(f"figure:{id}", None, {}, {}, (), "", {}, frozenset(), ())
            diagnostics.append(Diagnostic(
                "warning", "workspace.figure_unavailable",
                f"figure {id!r} could not resolve its locked data; the draft retains its caption",
                details={"figure": id, "reason": exc.code},
            ))
    for target, item in chosen.items():
        projection, findings = _prepare_document(
            inputs, item, settings.targets.get(target, TargetPolicy()), resolver, shared_figures, draft=draft,
        )
        projections[target] = projection
        diagnostics.extend(findings)
    if settings.arguments:
        diagnostics.extend(_arguments(inputs, projections, settings.arguments, resolver, strict, settings))
    for id, projection in projections.items():
        policy = settings.targets.get(id, TargetPolicy())
        if isinstance(projection.inspection, dict):
            expand_lineage(projection.inspection, resolver, policy.permits, authorize_operation=policy.permits_operation)
    projections = {
        id: _public_projection(
            projection, settings.targets.get(id, TargetPolicy()), markdown=chosen[id].source.format == "markdown",
        )
        for id, projection in projections.items()
    }
    from .backends import HtmlConfig
    from .citations import apply_html_citations, reference_texts

    docx_citation_owners = {
        item.target for item in builds if item.output_format == "docx" and item.writes_citations
    }
    for target in docx_citation_owners & projections.keys():
        sources = {item.output_format: item.config.value for item in builds if item.target == target}
        if isinstance(sources.get("html"), HtmlConfig):
            config = sources["html"] if sources["html"].bibliography is not None else sources["docx"]
            if config.bibliography is not None and Path(config.bibliography).suffix.lower() == ".json":
                projections[target] = replace(projections[target], reference_texts=reference_texts(
                    root, str(config.bibliography), config.bibliography_profile,
                ))
    citation_records: dict[str, Mapping[str, Any]] = {}

    for item in builds:
        if item.output_format != "html" or item.target in docx_citation_owners or item.target not in projections:
            continue
        config = item.config.value
        if not isinstance(config, HtmlConfig) or config.bibliography is None:
            continue
        parent = item.citations_from
        base = None
        if parent:
            parent_record = citation_records.get(parent)
            if parent_record is None:
                raise ValueError(
                    f"scientific target {item.target!r}: citation base {parent!r} has no HTML citation map"
                )
            base = {key: value for key, value in parent_record["citation_map"].items() if isinstance(value, int)}
        document, record, findings = apply_html_citations(
            projections[item.target].document, root=root, target=item.target, bibliography=str(config.bibliography),
            base=base, parent=parent, numbering=config.citation_numbering, inheritance=config.citation_inheritance,
            scope=config.bibliography_scope, citation_format=config.citation_format,
            profile=config.bibliography_profile, strict=strict, title=config.title,
            metadata=None if config.metadata is None else str(config.metadata),
        )
        citation_records[item.target] = record
        projections[item.target] = replace(projections[item.target], document=document, citation_record=record)
        diagnostics.extend(findings)
    for id, projection in list(projections.items()):
        messages = [
            item.message for item in diagnostics
            if item.code == "binding.required" and str(item.details.get("occurrence", "")).startswith(f"occurrence:{id}/")
        ]
        if not messages:
            continue
        note = BlockNode(
            f"{id}-required-gaps", "paragraph",
            inlines=(text_node("Missing required scientific data: " + " ".join(messages)),),
        )
        projections[id] = replace(projection, document=replace(projection.document, blocks=(*projection.document.blocks, note)))
    enforce_audit = strict or request.publish
    audit_data = DataResolver(root, inputs.registry, lock) if enforce_audit and not strict else resolver
    audit, findings = _audit(inputs, settings, audit_data, enforce_audit)
    diagnostics.extend(findings)
    diagnostics.extend(inputs.verify())
    return WorkspacePlan(
        tuple(inputs.files.values()), projections, tuple(diagnostics), audit, draft,
        digest_json(spec.policy["scientific"]), _toolchain(builds), tuple(sorted(inputs.protected_paths)),
    )
