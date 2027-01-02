"""The shipped ``table-heatmap`` scene provider: one cell per record of a delimited table."""

from __future__ import annotations

import io
from decimal import Decimal

from PIL import Image, ImageDraw, ImageFont, __version__ as pillow_version

from ..contracts import Capability, CapabilityReport, digest_bytes
from ..data import DataArtifact, DataError, parse_payload
from .resolve import FigureProvider, ProviderContext, ProviderMark, ProviderRender


_LOW, _HIGH = (236, 243, 248), (23, 78, 110)
_INK, _EMPTY = "#26323c", "#ffffff"


def _shade(fraction: float) -> tuple[int, int, int]:
    return tuple(round(low + (high - low) * fraction) for low, high in zip(_LOW, _HIGH))  # type: ignore[return-value]


def render_heatmap(context: ProviderContext) -> ProviderRender:
    """Draw input ``table`` (UTF-8 CSV) with settings ``row``, ``column`` and ``value`` naming its columns."""

    if set(context.inputs) != {"table"}:
        raise ValueError(f"panel {context.panel_id}: table-heatmap reads exactly one input named 'table'")
    settings = dict(context.settings)
    if set(settings) != {"row", "column", "value"} or not all(isinstance(item, str) and item for item in settings.values()):
        raise ValueError(f"panel {context.panel_id}: table-heatmap needs the settings row, column and value")
    row, column, value = settings["row"], settings["column"], settings["value"]
    if len({row, column, value}) != 3:
        raise ValueError(f"panel {context.panel_id}: row, column and value must name different columns")
    try:
        table = parse_payload(DataArtifact("heatmap", "table.csv", "table", key=(row, column)), context.inputs["table"])
    except DataError as error:
        raise ValueError(f"panel {context.panel_id}: {error}") from error
    if value not in table.columns or not table.rows:
        raise ValueError(f"panel {context.panel_id}: the table has no column {value!r} or no records")
    cells: dict[tuple[str, str], Decimal] = {}
    for entry in map(table.record, table.rows):
        number = entry[value]
        if isinstance(number, bool) or not isinstance(number, (int, Decimal)):
            raise ValueError(f"panel {context.panel_id}: column {value!r} must be numeric in every record")
        cells[entry[row], entry[column]] = Decimal(number)
    rows = list(dict.fromkeys(key[0] for key in cells))
    columns = list(dict.fromkeys(key[1] for key in cells))
    width, height = context.size_px
    font = ImageFont.load_default()
    image = Image.new("RGB", (width, height), "white")
    draw = ImageDraw.Draw(image)

    def printable(text: str) -> str:
        return text.encode("latin-1", "replace").decode("latin-1")

    def size(text: str) -> tuple[float, float]:
        left, top, right, bottom = draw.textbbox((0, 0), printable(text), font=font)
        return right - left, bottom - top + 4

    left = min(width // 3, round(max(size(name)[0] for name in rows)) + 6)
    top = min(height // 3, round(size("Xg")[1]) + 4)
    if (width - left) < len(columns) * 2 or (height - top) < len(rows) * 2:
        raise ValueError(f"panel {context.panel_id}: {len(rows)} x {len(columns)} cells do not fit {width} x {height} pixels")
    xs = [left + (width - left) * index // len(columns) for index in range(len(columns) + 1)]
    ys = [top + (height - top) * index // len(rows) for index in range(len(rows) + 1)]
    low, high = min(cells.values()), max(cells.values())
    clipped = any(size(name)[0] > left - 4 for name in rows)
    for index, name in enumerate(rows):
        draw.text((2, (ys[index] + ys[index + 1]) / 2 - 6), printable(name), fill=_INK, font=font)
    draw.rectangle((left, 0, width, height), fill=_EMPTY)
    for index, name in enumerate(columns):
        if size(name)[0] <= xs[index + 1] - xs[index]:
            draw.text((xs[index] + 2, 2), printable(name), fill=_INK, font=font)
        else:
            clipped = True
    marks = []
    for (row_name, column_name), number in cells.items():
        across, down = columns.index(column_name), rows.index(row_name)
        x0, x1, y0, y1 = xs[across], xs[across + 1], ys[down], ys[down + 1]
        fraction = 0.5 if high == low else float((number - low) / (high - low))
        draw.rectangle((x0, y0, x1 - 2, y1 - 2), fill=_shade(fraction))
        text = str(number)
        text_width, text_height = size(text)
        if text_width <= x1 - x0 - 4 and text_height <= y1 - y0 - 2:
            draw.text((x0 + (x1 - x0 - text_width) / 2, y0 + (y1 - y0 - text_height) / 2), text,
                      fill="white" if fraction > 0.55 else _INK, font=font)
        else:
            clipped = True
        marks.append(ProviderMark(
            {row: row_name, column: column_name}, {row: row_name, column: column_name, value: text},
            (x0 / width, y0 / height, (x1 - x0) / width, (y1 - y0) / height),
        ))
    stream = io.BytesIO()
    image.save(stream, format="PNG")
    labels = not clipped and all(printable(name) == name for name in (*rows, *columns))
    return ProviderRender(stream.getvalue(), CapabilityReport("table-heatmap", (
        Capability("heatmap.cells", "supported", "one cell for each table record on a linear scale from minimum to maximum"),
        Capability("heatmap.labels", "supported" if labels else "degraded",
                   "every label and value is drawn" if labels else
                   "labels or values that do not fit, or are not Latin-1, are shortened, replaced or left out of the image"),
        Capability("heatmap.vector", "unsupported", "the panel is a raster capture"),
        Capability("heatmap.color-scale", "unsupported", "no color bar is drawn; the HTML table lists the exact values"),
    )), tuple(marks))


TABLE_HEATMAP = FigureProvider(
    "table-heatmap", digest_bytes(f"docforge.table-heatmap.v1:pillow-{pillow_version}".encode()), render_heatmap,
)


__all__ = ["TABLE_HEATMAP", "render_heatmap"]
