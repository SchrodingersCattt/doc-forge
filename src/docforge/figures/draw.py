"""Shared panel layout for SVG, local inspection and physical PNG export."""

from __future__ import annotations

import base64
from collections.abc import Iterator
from io import BytesIO

from lxml import etree
from PIL import Image, ImageDraw, ImageFont

from ..contracts.dom import CLASS_MARK, CLASS_PANEL, handle_attrs
from .layout import LEGEND_LINE, Box, LegendEntry, axis_bounds, body, figure_size, legend_lines, panel_boxes, plot_area, positions
from .resolve import ResolvedFigure, ResolvedPanel, _pixels


SVG_NS = "http://www.w3.org/2000/svg"
XHTML_NS = "http://www.w3.org/1999/xhtml"
_INK = "#243241"


def _placed(figure: ResolvedFigure) -> Iterator[tuple[ResolvedPanel, Box]]:
    """Grid panels first, then the insets that sit on top of them."""

    boxes = panel_boxes(figure.spec, figure.legend)
    for panel in sorted(figure.panels, key=lambda item: bool(item.spec.inset)):
        yield panel, boxes[panel.spec.id]


def _legend(figure: ResolvedFigure) -> Iterator[tuple[float, float, LegendEntry]]:
    lines = legend_lines(figure.spec, figure.legend)
    top = 0.0 if figure.spec.legend == "top" else figure_size(figure.spec)[1] - LEGEND_LINE * len(lines)
    for index, line in enumerate(lines):
        for x, entry in line:
            yield x, top + LEGEND_LINE * index, entry


def _runs(panel: ResolvedPanel, points: tuple[tuple[float, float], ...]) -> Iterator[tuple[str, list[tuple[float, float]]]]:
    """Connect only the records of one series."""

    for name in dict.fromkeys(point.series for point in panel.points):
        run = [position for point, position in zip(panel.points, points) if point.series == name]
        if len(run) > 1:
            yield panel.color(name), run


def _image_box(panel: ResolvedPanel, bounds: Box) -> Box:
    width, height = panel.raster_size
    scale = min(bounds.width / width, bounds.height / height)
    w, h = width * scale, height * scale
    return Box(bounds.x + (bounds.width - w) / 2, bounds.y + (bounds.height - h) / 2, w, h)


def _axis_label(panel: ResolvedPanel, column: str) -> str:
    unit = dict(panel.units).get(column)
    return f"{column} ({unit})" if unit else column


def _plot_ticks(panel: ResolvedPanel, plot: Box) -> tuple[tuple[str, float, float], ...]:
    area = plot.inset(0.025, 0.035)
    ticks = []
    for values, line in (
        (panel.x_domain, lambda f: (area.x + area.width * f, plot.y + plot.height + 8)),
        (panel.y_domain, lambda f: (plot.x - 15, area.y + area.height * (1 - f))),
    ):
        lower, upper = values
        if lower == upper:
            ticks.append((format(lower, ".5g"), *line(0.5)))
            continue
        labels = [format(value, ".5g") for value in (lower, upper)]
        if labels[0] == labels[1]:
            span = upper - lower
            precision = max(6, max(lower.adjusted(), upper.adjusted()) - span.adjusted() + 2)
            labels = [format(value, f".{precision}g") for value in (lower, upper)]
        ticks.extend((label, *line(fraction)) for label, fraction in zip(labels, (0.0, 1.0)))
    return tuple(ticks)


def _shown(number: float) -> str:
    return format(number, ".8g")


def _svg(parent: etree._Element, tag: str, **attrs: object) -> etree._Element:
    return etree.SubElement(parent, f"{{{SVG_NS}}}{tag}", {
        key.replace("_", "-"): _shown(value) if isinstance(value, float) else str(value)
        for key, value in attrs.items()
    })


def _svg_text(parent: etree._Element, text: str, x: float, y: float, *, size: float = 8) -> None:
    node = _svg(parent, "text", x=x, y=y, font_size=size, font_family="sans-serif", fill=_INK)
    node.text = text


def _nest_asset(group: etree._Element, panel: ResolvedPanel, image: Box) -> None:
    """Draw a vector asset inside its box. A clipped group renders more widely than a nested svg element."""

    asset = etree.fromstring(panel.vector, parser=etree.XMLParser(resolve_entities=False, no_network=True))
    left, top, width, height = (float(value) for value in asset.get("viewBox", "").replace(",", " ").split())
    scale = min(image.width / width, image.height / height)
    x = image.x + (image.width - width * scale) / 2
    y = image.y + (image.height - height * scale) / 2
    clip = _svg(group, "clipPath", id=f"{panel.spec.id}--clip")
    _svg(clip, "rect", x=x, y=y, width=width * scale, height=height * scale)
    outer = _svg(group, "g", clip_path=f"url(#{panel.spec.id}--clip)")
    inner = _svg(outer, "g", transform=f"translate({_shown(x - left * scale)} {_shown(y - top * scale)}) scale({_shown(scale)})")
    for name, value in asset.attrib.items():
        if name not in {"x", "y", "width", "height", "viewBox", "preserveAspectRatio", "version", "id"}:
            inner.set(name, value)
    inner.extend(list(asset))


def svg_tree(figure: ResolvedFigure, *, interactive: bool) -> etree._Element:
    """Compose the common panel layout as vector geometry with optional inspection handles."""

    width, height = figure_size(figure.spec)
    root = etree.Element(f"{{{SVG_NS}}}svg", nsmap={None: SVG_NS}, attrib={
        "viewBox": f"0 0 {_shown(width)} {_shown(height)}",
        "width": f"{_shown(figure.spec.width_mm)}mm",
        "height": f"{_shown(figure.spec.height_mm)}mm",
    })
    _svg(root, "rect", x=0, y=0, width=width, height=height, fill="#ffffff")
    for panel, bounds in _placed(figure):
        group = _svg(root, "g", id=panel.spec.id)
        if interactive:
            group.attrib.update(handle_attrs(figure.panel_ref(panel.spec.id), css_class=CLASS_PANEL, state="current"))
            group.set("aria-label", panel.spec.title or panel.spec.id)
        if panel.spec.inset:
            _svg(group, "rect", x=bounds.x, y=bounds.y, width=bounds.width, height=bounds.height,
                 fill="#ffffff", stroke=_INK, stroke_width=0.4)
        if panel.spec.title:
            _svg_text(group, panel.spec.title, bounds.x, bounds.y + min(bounds.height * 0.14, 11), size=9)
        area = body(bounds, panel.spec.title)
        if panel.raster:
            image = _image_box(panel, area)
            if panel.vector and not interactive:
                _nest_asset(group, panel, image)
                continue
            data = base64.b64encode(panel.raster).decode("ascii")
            _svg(group, "image", x=image.x, y=image.y, width=image.width, height=image.height,
                 href=f"data:image/png;base64,{data}", preserveAspectRatio="xMidYMid meet")
            for item in panel.marks if interactive else ():
                left, top, across, down = item.box
                # Transparent hit area over the record's own pixels.
                target = _svg(group, "rect", x=image.x + left * image.width, y=image.y + top * image.height,
                              width=across * image.width, height=down * image.height, fill="#ffffff", fill_opacity=0)
                target.attrib.update(handle_attrs(figure.mark_ref(panel.spec.id, item), css_class=CLASS_PANEL, state="current"))
                target.set("aria-label", "Data cell")
            continue
        plot = axis_bounds(area)
        bottom = plot.y + plot.height
        _svg(group, "path", d=f"M {_shown(plot.x)} {_shown(plot.y)} V {_shown(bottom)} H {_shown(plot.x + plot.width)}",
             stroke=_INK, stroke_width=0.7, fill="none")
        _svg_text(group, _axis_label(panel, panel.spec.x), plot.x + plot.width * 0.30, bottom + max(13, area.height * 0.12))
        for tick, x, y in _plot_ticks(panel, plot):
            _svg_text(group, tick, x, y, size=7)
        _svg_text(group, _axis_label(panel, panel.spec.y), area.x, area.y + 7)
        placed = positions(panel, plot_area(area))
        series = group
        if interactive:
            series = _svg(group, "g")
            series.attrib.update(handle_attrs(figure.series_ref(panel.spec.id), css_class=CLASS_PANEL, state="current"))
            series.set("aria-label", "Plotted series")
        for color, run in _runs(panel, placed) if panel.spec.kind == "line" else ():
            _svg(series, "polyline", points=" ".join(f"{_shown(x)},{_shown(y)}" for x, y in run),
                 stroke=color, stroke_width=panel.spec.style["line_width"], fill="none")
        for point, (x, y) in zip(panel.points, placed):
            mark = _svg(series, "circle", cx=x, cy=y, r=panel.spec.style["marker_size"], fill=panel.color(point.series))
            if interactive:
                mark.attrib.update(handle_attrs(point.ref, css_class=CLASS_MARK, state="current"))
                mark.set("aria-label", "Data point")
    for x, y, entry in _legend(figure):
        _svg(root, "rect", x=x, y=y + 3, width=7, height=7, fill=entry.color)
        _svg_text(root, entry.label, x + 10, y + 10)
    return root


def html_fragment(figure: ResolvedFigure) -> str:
    """The figure and its plotted data table, both usable without a live service."""

    root = etree.Element(f"{{{XHTML_NS}}}div", nsmap={None: XHTML_NS})
    root.append(svg_tree(figure, interactive=True))
    for panel in figure.panels:
        records = [(point.ref, [value for _, value in point.fields]) for point in panel.points]
        records += [(figure.mark_ref(panel.spec.id, mark), list(mark.fields.values())) for mark in panel.marks]
        if not records:
            continue
        table = etree.SubElement(root, f"{{{XHTML_NS}}}table")
        caption = etree.SubElement(table, f"{{{XHTML_NS}}}caption")
        caption.text = f"Plotted data for {panel.spec.title or panel.spec.id}"
        head = etree.SubElement(table, f"{{{XHTML_NS}}}thead")
        header = etree.SubElement(head, f"{{{XHTML_NS}}}tr")
        for column in panel.table_fields or tuple(panel.marks[0].fields):
            cell = etree.SubElement(header, f"{{{XHTML_NS}}}th", scope="col")
            cell.text = _axis_label(panel, column)
        body = etree.SubElement(table, f"{{{XHTML_NS}}}tbody")
        for ref, values in records:
            row = etree.SubElement(body, f"{{{XHTML_NS}}}tr", attrib=handle_attrs(ref, state="current"))
            for value in values:
                cell = etree.SubElement(row, f"{{{XHTML_NS}}}td")
                cell.text = value
    return etree.tostring(root, encoding="unicode")


def raster_tree(figure: ResolvedFigure) -> Image.Image:
    width, height = _pixels(figure.spec)
    logical_width, logical_height = figure_size(figure.spec)
    sx, sy = width / logical_width, height / logical_height
    canvas = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(canvas)
    scale = min(sx, sy)
    font = ImageFont.load_default()

    def xy(x: float, y: float) -> tuple[int, int]:
        return round(x * sx), round(y * sy)

    def label(text: str, x: float, y: float) -> None:
        try:
            draw.text(xy(x, y), text, fill=_INK, font=font)
        except UnicodeEncodeError:
            draw.text(xy(x, y), text.encode("latin-1", "replace").decode("latin-1"), fill=_INK, font=font)

    for panel, bounds in _placed(figure):
        if panel.spec.inset:
            draw.rectangle((xy(bounds.x, bounds.y), xy(bounds.x + bounds.width, bounds.y + bounds.height)),
                           fill="white", outline=_INK)
        if panel.spec.title:
            label(panel.spec.title, bounds.x, bounds.y)
        area = body(bounds, panel.spec.title)
        if panel.raster:
            image = _image_box(panel, area)
            point = xy(image.x, image.y)
            size = max(1, round(image.width * sx)), max(1, round(image.height * sy))
            with Image.open(BytesIO(panel.raster)) as original:
                fitted = original.resize(size, getattr(Image, 'Resampling', Image).LANCZOS)
                canvas.paste(fitted, point, fitted)
            continue
        plot = axis_bounds(area)
        bottom = plot.y + plot.height
        draw.line((xy(plot.x, plot.y), xy(plot.x, bottom), xy(plot.x + plot.width, bottom)), fill=_INK)
        label(_axis_label(panel, panel.spec.x), plot.x + plot.width * 0.30, bottom + max(9, area.height * 0.08))
        for tick, x, y in _plot_ticks(panel, plot):
            label(tick, x, y - 6)
        label(_axis_label(panel, panel.spec.y), area.x, area.y)
        points = positions(panel, plot_area(area))
        for color, run in _runs(panel, points) if panel.spec.kind == "line" else ():
            draw.line([xy(x, y) for x, y in run], fill=color, width=max(1, round(panel.spec.style["line_width"] * scale)))
        radius = panel.spec.style["marker_size"]
        for point, (x, y) in zip(panel.points, points):
            draw.ellipse((xy(x - radius, y - radius), xy(x + radius, y + radius)), fill=panel.color(point.series))
    for x, y, entry in _legend(figure):
        draw.rectangle((xy(x, y + 3), xy(x + 7, y + 10)), fill=entry.color)
        label(entry.label, x + 10, y)
    return canvas
