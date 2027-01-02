"""Resolve locked plot records and explicit raster or scene providers."""

from __future__ import annotations

import math
import os
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from decimal import Decimal
from io import BytesIO
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import Any

from lxml import etree
from PIL import Image

from ..contracts import Binding, CapabilityReport, InputPin, ResourceRef, Snapshot, digest_bytes, digest_json, parse_digest, validate_id
from ..data import DataLock, DataRegistry, DataResolver, UsageRecord, UsageSet, load_lock, read_registry, row_selector
from ..html.metadata import absolute_path_problems, is_path_text
from ..pipeline.models import confined_path
from .capture import load_capture
from .layout import LegendEntry, body, check_insets, legend_lines, panel_boxes
from .model import NATIVE_KINDS, FigureSpec, PanelSpec


# Distinguishable under common color-vision deficiencies. A longer list would not be.
SERIES_COLORS = ("#0072b2", "#d55e00", "#009e73", "#cc79a7", "#e69f00", "#56b4e9", "#000000")


def builtin_provider(name: str) -> FigureProvider | None:
    """A provider shipped with the package; an explicit provider with the same id takes precedence."""

    from .heatmap import TABLE_HEATMAP

    return TABLE_HEATMAP if name == TABLE_HEATMAP.id else None


@dataclass(frozen=True)
class ProviderContext:
    """One saved scene, with the bytes of its declared inputs and its available pixel size."""

    figure_id: str
    panel_id: str
    inputs: Mapping[str, bytes]
    settings: Mapping[str, Any]
    size_px: tuple[int, int]


@dataclass(frozen=True)
class ProviderMark:
    """One drawn record: its key, the values shown, and its box as fractions of the capture.

    ``box`` is ``(x, y, width, height)`` from the top left corner.
    """

    key: Mapping[str, str]
    fields: Mapping[str, str]
    box: tuple[float, float, float, float]

    def __post_init__(self) -> None:
        for name, values in (("key", self.key), ("fields", self.fields)):
            if not isinstance(values, Mapping) or not values or any(
                    not isinstance(item, str) for pair in values.items() for item in pair):
                raise ValueError(f"provider mark {name} must map text to text")
            object.__setattr__(self, name, MappingProxyType(dict(values)))
        box = tuple(self.box)
        if len(box) != 4 or any(isinstance(item, bool) or not isinstance(item, (int, float)) for item in box):
            raise ValueError("a provider mark box has four numbers")
        x, y, width, height = box
        # NaN fails every comparison. The tolerance covers accumulated float rounding only.
        if not (0 <= x <= 1 and 0 <= y <= 1 and width > 0 and height > 0 and x + width <= 1 + 1e-9 and y + height <= 1 + 1e-9):
            raise ValueError("a provider mark box must lie inside the capture")
        object.__setattr__(self, "box", box)

    @property
    def selector(self) -> str:
        return row_selector(self.key)


@dataclass(frozen=True)
class ProviderRender:
    """A capture. ``marks`` is optional: a provider lists only records it really drew."""

    payload: bytes
    capabilities: CapabilityReport
    marks: tuple[ProviderMark, ...] = ()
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
    series: str = ""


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
    marks: tuple[ProviderMark, ...] = ()
    interactive: Mapping[str, Any] | None = None
    vector: bytes = b""
    x_domain: tuple[Decimal, Decimal] = (Decimal(0), Decimal(0))
    y_domain: tuple[Decimal, Decimal] = (Decimal(0), Decimal(0))
    colors: tuple[tuple[str, str], ...] = ()

    def color(self, series: str) -> str:
        return dict(self.colors).get(series, str(self.spec.style["color"]))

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
    legend: tuple[LegendEntry, ...] = ()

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

    def mark_ref(self, panel_id: str, mark: ProviderMark) -> ResourceRef:
        """The record behind one provider mark, inside this figure version."""
        panel = self.panel_ref(panel_id)
        return ResourceRef(panel.kind, panel.id, part=f"{panel.part}/marks", version=panel.version, selector=mark.selector)


def _decimal(value: Any, panel_id: str, column: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (Decimal, int)):
        raise ValueError(f"panel {panel_id}: column {column!r} must contain numeric values in every plotted row")
    number = Decimal(value)
    if not number.is_finite():
        raise ValueError(f"panel {panel_id}: column {column!r} must contain finite values")
    return number


def _plot(panel: PanelSpec, resolver: DataResolver) -> ResolvedPanel:
    table = resolver.resolve_table(panel.dataset)
    missing = {panel.x, panel.y, *((panel.series,) if panel.series else ())} - set(table.columns)
    if missing or not table.records:
        raise ValueError(f"panel {panel.id}: {'missing columns ' + ', '.join(sorted(missing)) if missing else 'table has no rows'}")
    fields = tuple(dict.fromkeys((*table.key, *((panel.series,) if panel.series else ()), panel.x, panel.y)))
    points = []
    for key, row in table.records:
        public_fields = tuple((name, str(row[name])) for name in fields)
        if any(is_path_text(name) or is_path_text(value) for name, value in public_fields):
            raise ValueError(f"panel {panel.id}: a plotted key or field contains a machine path")
        ref = ResourceRef("data", table.artifact.id, version=table.version, selector=row_selector(key))
        points.append(PlotPoint(
            ref, _decimal(row[panel.x], panel.id, panel.x), _decimal(row[panel.y], panel.id, panel.y),
            public_fields, str(row[panel.series]) if panel.series else "",
        ))
    receipt = table.receipt
    return ResolvedPanel(
        panel, tuple(points), source=Binding("plot-data", str(table.ref), table.payload_digest),
        units=tuple((name, table.units[name]) for name in fields if name in table.units),
        upstream=() if receipt is None else tuple(dict.fromkeys(binding.ref for binding in receipt.inputs)),
        operation="" if receipt is None else receipt.kind, evidence=table.evidence,
        x_domain=_extent(point.x for point in points), y_domain=_extent(point.y for point in points),
    )


def _marks(capture: ProviderRender, panel_id: str) -> tuple[ProviderMark, ...]:
    marks = tuple(capture.marks)
    if not all(isinstance(mark, ProviderMark) for mark in marks):
        raise ValueError(f"panel {panel_id}: provider marks must be ProviderMark records")
    if len({mark.selector for mark in marks}) != len(marks):
        raise ValueError(f"panel {panel_id}: two provider marks name the same record")
    if len({tuple(mark.fields) for mark in marks}) > 1:
        raise ValueError(f"panel {panel_id}: provider marks must share one set of fields")
    if any(is_path_text(text) for mark in marks for values in (mark.key, mark.fields) for pair in values.items() for text in pair):
        raise ValueError(f"panel {panel_id}: a provider mark contains a machine path")
    return marks


def _extent(values: Iterable[Decimal]) -> tuple[Decimal, Decimal]:
    numbers = tuple(values)
    return min(numbers), max(numbers)


def _share(panels: list[ResolvedPanel], groups: tuple[tuple[str, ...], ...], axis: str) -> list[ResolvedPanel]:
    """Give every panel in a group the range of all its records, in one common unit."""

    by_id = {panel.spec.id: panel for panel in panels}
    for group in groups:
        members = [by_id[name] for name in group]
        units = {dict(panel.units).get(getattr(panel.spec, axis), "") for panel in members}
        if len(units) != 1:
            raise ValueError(f"panels {', '.join(group)} cannot share {axis}: their columns have different units")
        limits = _extent(value for panel in members for value in getattr(panel, f"{axis}_domain"))
        for panel in members:
            by_id[panel.spec.id] = replace(panel, **{f"{axis}_domain": limits})
    return [by_id[panel.spec.id] for panel in panels]


def _encode_series(spec: FigureSpec, panels: list[ResolvedPanel]) -> tuple[list[ResolvedPanel], tuple[LegendEntry, ...]]:
    """One color for each series label across the whole figure, in first-record order."""

    names = tuple(dict.fromkeys(point.series for panel in panels if panel.spec.series for point in panel.points))
    if len(names) > len(SERIES_COLORS):
        raise ValueError(f"figure {spec.id} has {len(names)} series; at most {len(SERIES_COLORS)} stay distinguishable")
    colors = dict(zip(names, SERIES_COLORS))
    encoded, entries = [], {}
    for panel in panels:
        if panel.points and panel.spec.series:
            present = dict.fromkeys(point.series for point in panel.points)
            panel = replace(panel, colors=tuple((name, colors[name]) for name in present))
            entries.update({name: colors[name] for name in present})
        elif panel.points:
            label = panel.spec.title or panel.spec.id
            color = str(panel.spec.style["color"])
            if spec.legend and entries.get(label, color) != color:
                raise ValueError(f"figure {spec.id}: legend label {label!r} would have two colors")
            entries[label] = color
        encoded.append(panel)
    if not spec.legend:
        return encoded, ()
    if len(set(entries.values())) != len(entries):
        raise ValueError(f"figure {spec.id}: two legend entries share a color; give their panels different colors")
    return encoded, tuple(LegendEntry(label, color) for label, color in entries.items())


_SVG_REFERENCE = re.compile(r"url\(\s*['\"]?(?!#)|@import", re.IGNORECASE)


# The raster renderer ignores these silently, so an asset that needs them is refused instead.
_SVG_UNDRAWN = frozenset({"lineargradient", "radialgradient", "pattern", "filter", "mask", "textpath"})
# Plotting programs commonly add this one harmless default for line joins and caps.
_SVG_LINE_STYLE = re.compile(r"\s*(?:\*\s*\{(?:\s*stroke-line(?:join|cap)\s*:\s*[a-z]+\s*;?)*\s*\}\s*)?")


def _asset_svg(payload: bytes, panel_id: str, size_px: tuple[int, int]) -> tuple[bytes, tuple[int, int], bytes]:
    """Check that an external SVG is self-contained and inert, then draw it for raster outputs.

    The third value is the asset prepared for nesting in a composed SVG. It is
    empty when a style sheet would also restyle the other panels; such an
    asset is embedded as its raster and the vector loss is reported.
    """

    try:
        root = etree.fromstring(payload, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    except etree.XMLSyntaxError as error:
        raise ValueError(f"panel {panel_id} needs a well-formed SVG asset") from error
    dtd = root.getroottree().docinfo.internalDTD
    if root.tag != "{http://www.w3.org/2000/svg}svg" or (dtd is not None and any(dtd.iterentities())):
        raise ValueError(f"panel {panel_id} needs an SVG root without entity declarations")
    for node in root.iter():
        if not isinstance(node.tag, str):
            if isinstance(node, etree._ProcessingInstruction):
                raise ValueError(f"panel {panel_id}: SVG processing instructions are not accepted")
            continue
        name = etree.QName(node).localname.lower()
        if name in {"script", "foreignobject", "iframe", "animate", "animatetransform", "animatemotion", "set"}:
            raise ValueError(f"panel {panel_id}: SVG element {name} is not accepted in a static asset")
        if name in _SVG_UNDRAWN:
            raise ValueError(f"panel {panel_id}: the SVG renderer cannot draw {name}; supply this asset as PNG")
        for key, value in node.attrib.items():
            attribute = etree.QName(key).localname.lower()
            if attribute.startswith("on"):
                raise ValueError(f"panel {panel_id}: SVG event handlers are not accepted")
            if attribute in {"href", "src"} and not value.strip().startswith(("#", "data:image/png", "data:image/jpeg")):
                raise ValueError(f"panel {panel_id}: an SVG asset must embed what it references")
            if _SVG_REFERENCE.search(value):
                raise ValueError(f"panel {panel_id}: an SVG style refers outside the asset")
        if name == "style" and not _SVG_LINE_STYLE.fullmatch("".join(node.itertext())):
            raise ValueError(f"panel {panel_id}: the SVG renderer cannot apply this style sheet; use presentation attributes")
    try:
        import pymupdf as fitz
    except ImportError as error:
        raise ValueError(f"panel {panel_id}: an SVG asset needs the optional PyMuPDF renderer (docforge[pdf])") from error
    try:
        with fitz.open(stream=payload, filetype="svg") as document:
            page = document[0]
            if not page.rect.width or not page.rect.height:
                raise ValueError(f"panel {panel_id}: the SVG asset has no size")
            scale = min(size_px[0] / page.rect.width, size_px[1] / page.rect.height)
            size = page.rect.width, page.rect.height
            drawn = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=True).tobytes("png")
    except RuntimeError as error:
        raise ValueError(f"panel {panel_id}: the SVG asset could not be drawn") from error
    styled = any(isinstance(node.tag, str) and etree.QName(node).localname.lower() == "style" for node in root.iter())
    return (*_asset_png(drawn, panel_id), b"" if styled else _nestable_svg(root, panel_id, size))


def _nestable_svg(root: etree._Element, panel_id: str, size: tuple[float, float]) -> bytes:
    """Scope the asset's ids to its panel and give it a view box."""

    names = {node.get("id") for node in root.iter() if isinstance(node.tag, str) and node.get("id")}

    def local(match: re.Match[str]) -> str:
        return match.group(1) + (f"{panel_id}--{match.group(2)}" if match.group(2) in names else match.group(2))

    for node in root.iter():
        if not isinstance(node.tag, str):
            continue
        for key, value in node.attrib.items():
            if key == "id":
                node.set(key, f"{panel_id}--{value}")
            elif etree.QName(key).localname == "href":
                node.set(key, re.sub(r"^(\s*#)(.+)$", local, value))
            elif "url(" in value:
                node.set(key, re.sub(r"(url\(\s*['\"]?#)([^'\")\s]+)", local, value))
    view = root.get("viewBox") or f"0 0 {size[0]:.8g} {size[1]:.8g}"
    try:
        numbers = [float(value) for value in view.replace(",", " ").split()]
    except ValueError:
        numbers = []
    if len(numbers) != 4 or not all(map(math.isfinite, numbers)) or min(numbers[2:]) <= 0:
        raise ValueError(f"panel {panel_id}: the SVG asset has an invalid view box")
    root.set("viewBox", view)
    etree.strip_tags(root, etree.Comment)
    return etree.tostring(root, encoding="utf-8")


def _pixels(spec: FigureSpec) -> tuple[int, int]:
    size = (round(spec.width_mm * spec.dpi / 25.4), round(spec.height_mm * spec.dpi / 25.4))
    if min(size) < 1:
        raise ValueError("figure dimensions at this dpi must be at least one pixel")
    if Image.MAX_IMAGE_PIXELS is not None and size[0] * size[1] > Image.MAX_IMAGE_PIXELS:
        raise ValueError("figure dimensions exceed Pillow's image size limit")
    return size


def provider_size(spec: FigureSpec, panel_id: str) -> tuple[int, int]:
    """A plain grid keeps its whole-cell hint. Other layouts use the panel's own box."""

    if not spec.column_widths and not spec.row_heights and all(not panel.inset for panel in spec.panels):
        figure_px = _pixels(spec)
        return max(1, figure_px[0] // spec.columns), max(1, figure_px[1] // spec.rows)
    box = panel_boxes(spec)[panel_id]
    return max(1, round(box.width * spec.dpi / 72)), max(1, round(box.height * spec.dpi / 72))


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
    _pixels(spec)
    boxes = panel_boxes(spec)
    dots = spec.dpi / 72
    resolver = None
    if any(panel.kind in NATIVE_KINDS for panel in spec.panels):
        config = registry if isinstance(registry, DataRegistry) else read_registry(root, registry or "docforge.data.json")
        accepted = lock if isinstance(lock, DataLock) else load_lock(root, lock or "docforge.data.lock.json")
        resolver = DataResolver(root, config, accepted)
    pins = [InputPin("figure-spec", spec.id, digest_json(spec.to_dict()))]
    bindings: list[Binding] = []
    panels = []
    for panel in spec.panels:
        if panel.kind in NATIVE_KINDS:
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
            vector = b""
            if PurePosixPath(panel.path).suffix.lower() == ".svg":
                box = body(boxes[panel.id], panel.title)
                raster, raster_size, vector = _asset_svg(
                    original, panel.id, (max(1, round(box.width * dots)), max(1, round(box.height * dots))),
                )
            else:
                raster, raster_size = _asset_png(original, panel.id)
            rendered = ResolvedPanel(panel, raster=raster, raster_size=raster_size, vector=vector)
        else:
            provider = (providers or {}).get(panel.provider) or builtin_provider(panel.provider)
            if provider is not None and (not isinstance(provider, FigureProvider) or provider.id != panel.provider):
                raise ValueError(f"panel {panel.id} requires explicit provider {panel.provider!r}")
            inputs = {}
            for name, filepath in sorted(panel.input_files().items()):
                inputs[name] = _read(root, filepath, f"panel {panel.id} input {name}")
                digest = digest_bytes(inputs[name])
                source = ResourceRef("figure", spec.id, part=f"{panel.id}/{name}", version=digest)
                identity = digest_json([panel.id, name]).partition(":")[2]
                pins.append(InputPin("scene-input", f"input-{identity}", digest))
                bindings.append(Binding("scene-input", str(source), digest))
            size_px = provider_size(spec, panel.id)
            if provider is None:
                saved = load_capture(root, spec, panel, {name: digest_bytes(data) for name, data in inputs.items()}, size_px)
                if saved is None:
                    raise ValueError(f"panel {panel.id} requires explicit provider {panel.provider!r} or its saved capture")
                provider_version, capture = saved.provider_version, ProviderRender(
                    saved.payload, saved.capabilities, interactive=saved.interactive,
                    marks=tuple(ProviderMark(mark["key"], mark["fields"], tuple(mark["box"])) for mark in saved.marks),
                )
            else:
                provider_version = provider.version
                capture = provider.render(ProviderContext(
                    spec.id, panel.id, MappingProxyType(inputs), panel.settings, size_px,
                ))
            pins.append(InputPin("scene-provider", panel.id, provider_version))
            if not isinstance(capture, ProviderRender) or not isinstance(capture.payload, bytes):
                raise ValueError(f"panel {panel.id}: provider must return ProviderRender with raster bytes")
            if not isinstance(capture.capabilities, CapabilityReport):
                raise ValueError(f"panel {panel.id}: provider must report its capabilities")
            if absolute_path_problems(capture.capabilities.to_dict()):
                raise ValueError(f"panel {panel.id}: provider capabilities contain a machine path")
            marks = _marks(capture, panel.id)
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
                                     provider_report=capture.capabilities, interactive=capture.interactive,
                                     marks=marks)
            if marks:
                pins.append(InputPin("scene-marks", panel.id, digest_json(
                    [[dict(mark.key), dict(mark.fields), list(mark.box)] for mark in marks])))
        panels.append(rendered)
    panels = _share(_share(panels, spec.shared_x, "x"), spec.shared_y, "y")
    panels, legend = _encode_series(spec, panels)
    legend_lines(spec, legend)
    check_insets(spec, panels, legend)
    version = Snapshot(tuple(pins)).digest
    figure_ref = ResourceRef("figure", spec.id, version=version)
    usage = UsageSet(tuple(
        UsageRecord(str(ResourceRef("figure", spec.id, part=panel.spec.id, version=version)),
                    tuple(str(point.ref) for point in panel.points))
        for panel in panels if panel.points
    ))
    return ResolvedFigure(spec, figure_ref, tuple(pins), tuple(panels), tuple(dict.fromkeys(bindings)), usage, legend)
