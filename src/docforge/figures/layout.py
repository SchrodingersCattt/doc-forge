"""Saved panel geometry, independent of any output backend."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING

from .model import NATIVE_KINDS, FigureSpec, PanelSpec

if TYPE_CHECKING:
    from .resolve import ResolvedPanel


LEGEND_LINE = 13.0
_LEGEND_SWATCH = 12.0
_LEGEND_CHARACTER = 5.2
_MM = 72 / 25.4


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    width: float
    height: float

    def inset(self, horizontal: float, vertical: float) -> Box:
        return Box(
            self.x + self.width * horizontal,
            self.y + self.height * vertical,
            self.width * (1 - 2 * horizontal),
            self.height * (1 - 2 * vertical),
        )

    def contains(self, x: float, y: float) -> bool:
        return self.x <= x <= self.x + self.width and self.y <= y <= self.y + self.height


@dataclass(frozen=True)
class LegendEntry:
    label: str
    color: str


def figure_size(spec: FigureSpec) -> tuple[float, float]:
    return spec.width_mm * _MM, spec.height_mm * _MM


def body(box: Box, title: str) -> Box:
    top = min(box.height * 0.16, 15.0) if title else 0.0
    return Box(box.x, box.y + top, box.width, box.height - top)


def axis_bounds(box: Box) -> Box:
    return Box(box.x + box.width * 0.12, box.y + box.height * 0.08, box.width * 0.82, box.height * 0.77)


def plot_area(box: Box) -> Box:
    return axis_bounds(box).inset(0.025, 0.035)


def legend_lines(spec: FigureSpec, entries: Sequence[LegendEntry]) -> tuple[tuple[tuple[float, LegendEntry], ...], ...]:
    """Place legend entries on as few lines as the saved width allows."""

    margin = 6.0
    width = figure_size(spec)[0] - margin
    lines: list[list[tuple[float, LegendEntry]]] = [[]]
    x = margin
    for entry in entries:
        needed = _LEGEND_SWATCH + _LEGEND_CHARACTER * len(entry.label) + 10
        if needed > width - margin:
            raise ValueError(f"figure {spec.id}: legend label {entry.label!r} does not fit the figure width")
        if lines[-1] and x + needed > width:
            lines.append([])
            x = margin
        lines[-1].append((x, entry))
        x += needed
    return tuple(tuple(line) for line in lines if line)


def _shares(total: float, count: int, ratios: Sequence[float]) -> list[float]:
    ratios = ratios or [1.0] * count
    return [total * value / sum(ratios) for value in ratios]


def panel_boxes(spec: FigureSpec, entries: Sequence[LegendEntry] = ()) -> Mapping[str, Box]:
    """Every panel's box in points. Insets use fractions of their host's drawing area."""

    width, height = figure_size(spec)
    reserved = LEGEND_LINE * len(legend_lines(spec, entries))
    if reserved >= height:
        raise ValueError(f"figure {spec.id}: the legend leaves no room for panels")
    grid = [panel for panel in spec.panels if not panel.inset]
    widths = _shares(width, spec.columns, spec.column_widths)
    heights = _shares(height - reserved, spec.rows, spec.row_heights)
    top = reserved if spec.legend == "top" else 0.0
    boxes: dict[str, Box] = {}
    for index, panel in enumerate(grid):
        row, column = divmod(index, spec.columns)
        cell = Box(sum(widths[:column]), top + sum(heights[:row]), widths[column], heights[row])
        boxes[panel.id] = cell.inset(0.065, 0.065)
    hosts = {panel.id: panel for panel in grid}
    for panel in spec.panels:
        if panel.inset:
            host = hosts[panel.inset["panel"]]
            area = body(boxes[host.id], host.title)
            if host.kind in NATIVE_KINDS:
                area = axis_bounds(area)
            x, y, w, h = panel.inset["box"]
            boxes[panel.id] = Box(area.x + area.width * x, area.y + area.height * y, area.width * w, area.height * h)
    if spec.min_panel_mm:
        for panel in spec.panels:
            actual = boxes[panel.id].width / _MM, boxes[panel.id].height / _MM
            if any(size < limit for size, limit in zip(actual, spec.min_panel_mm)):
                raise ValueError(
                    f"figure {spec.id}: panel {panel.id} is {actual[0]:.1f} x {actual[1]:.1f} mm, below the declared "
                    f"minimum {spec.min_panel_mm[0]:g} x {spec.min_panel_mm[1]:g} mm"
                )
    return boxes


def normal(domain: tuple[Decimal, Decimal]) -> Callable[[Decimal], float]:
    low, high = domain
    if low == high:
        return lambda _: 0.5
    span = high - low
    return lambda value: float((value - low) / span)


def positions(panel: ResolvedPanel, area: Box) -> tuple[tuple[float, float], ...]:
    x, y = normal(panel.x_domain), normal(panel.y_domain)
    return tuple((area.x + area.width * x(point.x), area.y + area.height * (1 - y(point.y))) for point in panel.points)


def check_insets(spec: FigureSpec, panels: Sequence[ResolvedPanel], entries: Sequence[LegendEntry]) -> None:
    """Refuse an inset that would hide one of its host's plotted marks."""

    boxes = panel_boxes(spec, entries)
    by_id = {panel.spec.id: panel for panel in panels}
    for panel in spec.panels:
        if not panel.inset:
            continue
        host: PanelSpec = by_id[panel.inset["panel"]].spec
        resolved = by_id[host.id]
        if not resolved.points:
            continue
        radius = resolved.spec.style["marker_size"]
        cover = boxes[panel.id]
        cover = Box(cover.x - radius, cover.y - radius, cover.width + 2 * radius, cover.height + 2 * radius)
        area = plot_area(body(boxes[host.id], host.title))
        for point, position in zip(resolved.points, positions(resolved, area)):
            if cover.contains(*position):
                raise ValueError(f"figure {spec.id}: inset {panel.id} covers the plotted record {point.ref.selector} of {host.id}")
