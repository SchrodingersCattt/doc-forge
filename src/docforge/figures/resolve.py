"""Resolve locked plot records and explicit raster or scene providers."""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from types import MappingProxyType
from typing import Any

from PIL import Image

from ..contracts import Binding, CapabilityReport, InputPin, ResourceRef, Snapshot, digest_bytes, digest_json, parse_digest, validate_id
from ..data import DataLock, DataRegistry, DataResolver, UsageRecord, UsageSet, load_lock, read_registry, row_selector
from ..html.metadata import absolute_path_problems, is_path_text
from ..pipeline.models import confined_path
from .model import FigureSpec, PanelSpec


@dataclass(frozen=True)
class ProviderContext:
    """One saved scene, with the bytes of its declared inputs and its available pixel size."""

    figure_id: str
    panel_id: str
    inputs: Mapping[str, bytes]
    settings: Mapping[str, Any]
    size_px: tuple[int, int]


@dataclass(frozen=True)
class ProviderRender:
    payload: bytes
    capabilities: CapabilityReport
    interactive: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class FigureProvider:
    id: str
    version: str
    render: Callable[[ProviderContext], ProviderRender]

    def __post_init__(self) -> None:
        validate_id(self.id, label="provider id")
        parse_digest(self.version, label=f"provider {self.id} version")
        if not callable(self.render):
            raise ValueError(f"provider {self.id} render must be callable")


@dataclass(frozen=True)
class PlotPoint:
    ref: ResourceRef
    x: Decimal
    y: Decimal
    fields: tuple[tuple[str, str], ...]


@dataclass(frozen=True)
class ResolvedPanel:
    spec: PanelSpec
    points: tuple[PlotPoint, ...] = ()
    source: Binding | None = None
    units: tuple[tuple[str, str], ...] = ()
    upstream: tuple[str, ...] = ()
    operation: str = ""
    evidence: str = "unknown"
    raster: bytes = b""
    raster_size: tuple[int, int] = (0, 0)
    provider_report: CapabilityReport | None = None
    interactive: Mapping[str, Any] | None = None

    @property
    def table_fields(self) -> tuple[str, ...]:
        return tuple(key for key, _ in self.points[0].fields) if self.points else ()


@dataclass(frozen=True)
class ResolvedFigure:
    spec: FigureSpec
    ref: ResourceRef
    pins: tuple[InputPin, ...]
    panels: tuple[ResolvedPanel, ...]
    bindings: tuple[Binding, ...]
    usage: UsageSet

    @property
    def version(self) -> str:
        return self.ref.version

    def panel_ref(self, panel_id: str) -> ResourceRef:
        if panel_id not in {panel.spec.id for panel in self.panels}:
            raise ValueError(f"figure {self.spec.id} has no panel {panel_id!r}")
        return ResourceRef("figure", self.spec.id, part=panel_id, version=self.version)

    def series_ref(self, panel_id: str) -> ResourceRef:
        panel = self.panel_ref(panel_id)
        if not any(item.spec.id == panel_id and item.points for item in self.panels):
            raise ValueError(f"figure {self.spec.id} panel {panel_id!r} has no native series")
        return ResourceRef(panel.kind, panel.id, part=f"{panel.part}/series", version=panel.version)


def _decimal(value: Any, panel_id: str, column: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise ValueError(f"panel {panel_id}: column {column!r} must contain numeric values in every plotted row")
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError(f"panel {panel_id}: column {column!r} must contain finite values")
    return number


def _plot(panel: PanelSpec, resolver: DataResolver) -> ResolvedPanel:
    table = resolver.resolve_table(panel.dataset)
    missing = {panel.x, panel.y} - set(table.columns)
    if missing or not table.records:
        raise ValueError(f"panel {panel.id}: {'missing columns ' + ', '.join(sorted(missing)) if missing else 'table has no rows'}")
    fields = tuple(dict.fromkeys((*table.key, panel.x, panel.y)))
    points = []
    for key, row in table.records:
        public_fields = tuple((name, str(row[name])) for name in fields)
        if any(is_path_text(name) or is_path_text(value) for name, value in public_fields):
            raise ValueError(f"panel {panel.id}: a plotted key or field contains a machine path")
        ref = ResourceRef("data", table.artifact.id, version=table.version, selector=row_selector(key))
        points.append(PlotPoint(
            ref, _decimal(row[panel.x], panel.id, panel.x), _decimal(row[panel.y], panel.id, panel.y),
            public_fields,
        ))
    receipt = table.receipt
    return ResolvedPanel(
        panel, tuple(points), source=Binding("plot-data", str(table.ref), table.payload_digest),
        units=tuple((name, table.units[name]) for name in fields if name in table.units),
        upstream=() if receipt is None else tuple(dict.fromkeys(binding.ref for binding in receipt.inputs)),
        operation="" if receipt is None else receipt.kind, evidence=table.evidence,
    )


def _pixels(spec: FigureSpec) -> tuple[int, int]:
    size = (round(spec.width_mm * spec.dpi / 25.4), round(spec.height_mm * spec.dpi / 25.4))
    if min(size) < 1:
        raise ValueError("figure dimensions at this dpi must be at least one pixel")
    if Image.MAX_IMAGE_PIXELS is not None and size[0] * size[1] > Image.MAX_IMAGE_PIXELS:
        raise ValueError("figure dimensions exceed Pillow's image size limit")
    return size


def _asset_png(payload: bytes, panel_id: str) -> tuple[bytes, tuple[int, int]]:
    try:
        with Image.open(BytesIO(payload), formats=["PNG", "JPEG", "GIF"]) as image:
            image.verify()
        with Image.open(BytesIO(payload), formats=["PNG", "JPEG", "GIF"]) as image:
            if getattr(image, "n_frames", 1) != 1:
                raise ValueError(f"panel {panel_id} requires a single saved image")
            pixels = image.convert("RGBA")
            pixels.info.clear()
            output = BytesIO()
            pixels.save(output, format="PNG")
    except (OSError, SyntaxError, Image.DecompressionBombError) as error:
        raise ValueError(f"panel {panel_id} needs a decodable PNG, JPEG or GIF raster") from error
    return output.getvalue(), pixels.size


def _read(root: Path, name: str, description: str) -> bytes:
    try:
        return confined_path(root, name, allow_missing=False).read_bytes()
    except (OSError, ValueError) as error:
        raise ValueError(f"{description}: could not read the declared file {name!r}") from error


def resolve_figure(
    spec: FigureSpec,
    *,
    workspace: str | os.PathLike[str],
    lock: DataLock | str | os.PathLike[str] | None = None,
    providers: Mapping[str, FigureProvider] | None = None,
    registry: DataRegistry | str | os.PathLike[str] | None = None,
) -> ResolvedFigure:
    """Resolve materialized inputs, including a captured PNG from each explicit provider."""

    if not isinstance(spec, FigureSpec):
        raise TypeError("resolve_figure requires a FigureSpec")
    root = Path(workspace).resolve(strict=True)
    if not root.is_dir():
        raise ValueError("figure workspace must be a directory")
    width_px, height_px = _pixels(spec)
    rows = (len(spec.panels) + spec.columns - 1) // spec.columns
    resolver = None
    if any(panel.kind in {"scatter", "line"} for panel in spec.panels):
        config = registry if isinstance(registry, DataRegistry) else read_registry(root, registry or "docforge.data.json")
        accepted = lock if isinstance(lock, DataLock) else load_lock(root, lock or "docforge.data.lock.json")
        resolver = DataResolver(root, config, accepted)
    pins = [InputPin("figure-spec", spec.id, digest_json(spec.to_dict()))]
    bindings: list[Binding] = []
    panels = []
    for panel in spec.panels:
        if panel.kind in {"scatter", "line"}:
            assert resolver is not None
            rendered = _plot(panel, resolver)
            assert rendered.source is not None
            pins.append(InputPin("plot-data", panel.id, rendered.source.digest))
            pins.append(InputPin("plot-version", panel.id, ResourceRef.parse(rendered.source.ref).version))
            bindings.append(rendered.source)
        elif panel.kind == "asset":
            original = _read(root, panel.input_files()["asset"], f"panel {panel.id}")
            digest = digest_bytes(original)
            source = ResourceRef("figure", spec.id, part=f"{panel.id}/asset", version=digest)
            pins.append(InputPin("panel-asset", panel.id, digest))
            bindings.append(Binding("panel-asset", str(source), digest))
            raster, raster_size = _asset_png(original, panel.id)
            rendered = ResolvedPanel(panel, raster=raster, raster_size=raster_size)
        else:
            provider = (providers or {}).get(panel.provider)
            if not isinstance(provider, FigureProvider) or provider.id != panel.provider:
                raise ValueError(f"panel {panel.id} requires explicit provider {panel.provider!r}")
            inputs = {}
            for name, filepath in sorted(panel.input_files().items()):
                inputs[name] = _read(root, filepath, f"panel {panel.id} input {name}")
                digest = digest_bytes(inputs[name])
                source = ResourceRef("figure", spec.id, part=f"{panel.id}/{name}", version=digest)
                identity = digest_json([panel.id, name]).partition(":")[2]
                pins.append(InputPin("scene-input", f"input-{identity}", digest))
                bindings.append(Binding("scene-input", str(source), digest))
            pins.append(InputPin("scene-provider", panel.id, provider.version))
            capture = provider.render(ProviderContext(
                spec.id, panel.id, MappingProxyType(inputs), panel.settings,
                (max(1, width_px // spec.columns), max(1, height_px // rows)),
            ))
            if not isinstance(capture, ProviderRender) or not isinstance(capture.payload, bytes):
                raise ValueError(f"panel {panel.id}: provider must return ProviderRender with raster bytes")
            if not isinstance(capture.capabilities, CapabilityReport):
                raise ValueError(f"panel {panel.id}: provider must report its capabilities")
            if absolute_path_problems(capture.capabilities.to_dict()):
                raise ValueError(f"panel {panel.id}: provider capabilities contain a machine path")
            raster, raster_size = _asset_png(capture.payload, panel.id)
            digest = digest_bytes(raster)
            source = ResourceRef("figure", spec.id, part=f"{panel.id}/capture", version=digest)
            pins.append(InputPin("scene-capture", panel.id, digest))
            bindings.append(Binding("scene-capture", str(source), digest))
            if capture.interactive is not None:
                from .interactive import validate_panel

                validate_panel(capture.interactive)
                if capture.interactive["id"] != panel.id:
                    raise ValueError("interactive representation belongs to another panel")
                pins.append(InputPin("scene-interactive", panel.id, digest_json(capture.interactive)))
            rendered = ResolvedPanel(panel, raster=raster, raster_size=raster_size,
                                     provider_report=capture.capabilities, interactive=capture.interactive)
        panels.append(rendered)
    version = Snapshot(tuple(pins)).digest
    figure_ref = ResourceRef("figure", spec.id, version=version)
    usage = UsageSet(tuple(
        UsageRecord(str(ResourceRef("figure", spec.id, part=panel.spec.id, version=version)),
                    tuple(str(point.ref) for point in panel.points))
        for panel in panels if panel.points
    ))
    return ResolvedFigure(spec, figure_ref, tuple(pins), tuple(panels), tuple(dict.fromkeys(bindings)), usage)
