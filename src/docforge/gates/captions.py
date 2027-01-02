"""Opt-in caption layout policy, measured on a rendered PDF.

Captions are located in the DOCX and then mapped, character for character, to
the text lines of the PDF a real renderer wrote from it. Nothing here
estimates a line count from character counts, and nothing changes the
document: no shrinking, truncation or page resizing.

A measurement that cannot be made is ``unverified``, never ``passed``.

``apply_caption_layout`` additionally writes a copy of the DOCX that uses
Word's own layout controls (keep with next, keep lines, unsplittable rows and,
only when the policy allows it, a smaller figure) and measures that copy.
"""

from __future__ import annotations

import re
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Mapping

from ..pipeline.models import ArtifactRef, Diagnostic, StageContext, StageResult, ValidationReport

VALIDATOR_KIND = "caption-policy"
STAGE_KIND = "caption-layout"

_EMU_PER_POINT = 12700
_LABEL = re.compile(
    r"^\s*(?:Supplementary\s+|Supporting\s+|Extended\s+Data\s+)?(Figure|Fig\.|Scheme|Chart|Table)"
    r"\s*[A-Z]?\d+(?:\.\d+)*\s*[.:|]",
    re.IGNORECASE,
)
# Style ids that template layout already treats as figure captions without
# "caption" in their name.
_CAPTION_STYLE_IDS = {"a4", "va_figure_caption"}
# Largest horizontal gap between two PDF text pieces of one visual line. It is
# below any usual column gutter.
_SAME_LINE_GAP = 14.0
# Largest vertical gap between a figure and its caption that counts as adjacent.
_ADJACENT_GAP = 48.0


@dataclass(frozen=True)
class CaptionPolicy:
    """A delivery profile's caption rules. A ``None`` budget is not checked."""

    figure_max_lines: int | None = None
    table_max_lines: int | None = None
    keep_with_figure: bool = True
    allow_caption_page_split: bool = False
    allow_font_shrink: bool = False
    min_figure_scale: float = 1.0
    near_empty_page_fraction: float | None = None

    def __post_init__(self) -> None:
        for name, value in (
            ("min_figure_scale", self.min_figure_scale), ("near_empty_page_fraction", self.near_empty_page_fraction),
        ):
            if value is None and name == "near_empty_page_fraction":
                continue
            if type(value) not in {int, float} or not 0 < value <= 1:
                raise ValueError(f"caption_policy.{name} must be a number above 0 and at most 1")
        for name in ("figure_max_lines", "table_max_lines"):
            value = getattr(self, name)
            if value is not None and (type(value) is not int or value < 1):
                raise ValueError(f"caption_policy.{name} must be a positive integer")
        for name in ("keep_with_figure", "allow_caption_page_split", "allow_font_shrink"):
            if type(getattr(self, name)) is not bool:
                raise ValueError(f"caption_policy.{name} must be true or false")
        if self.allow_font_shrink:
            raise ValueError("caption_policy.allow_font_shrink=true is not supported: docforge never shrinks fonts")

    @classmethod
    def from_mapping(cls, value: Mapping[str, Any]) -> "CaptionPolicy":
        if not isinstance(value, Mapping):
            raise ValueError("caption_policy must be a mapping")
        stray = set(value) - {item.name for item in fields(cls)}
        if stray:
            raise ValueError(f"caption_policy has unknown keys: {', '.join(sorted(map(str, stray)))}")
        return cls(**value)


@dataclass(frozen=True)
class _Drawing:
    width: float
    height: float


@dataclass(frozen=True)
class _Caption:
    index: int
    kind: str
    label: str
    text: str
    numbered_by_list: bool
    drawing: int | None = None
    rows: tuple[str, ...] = ()
    position: int = 0
    drawing_position: int | None = None
    table_position: int | None = None
    data_rows: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Section:
    height: float
    width: float
    top: float
    bottom: float
    left: float
    columns: int
    gap: float


@dataclass(frozen=True)
class _Line:
    page: int
    x0: float
    y0: float
    x1: float
    y1: float
    text: str


def _normal(text: str) -> str:
    # Renderers hyphenate and re-space text, so neither counts for matching.
    folded = unicodedata.normalize("NFKC", text)
    return "".join(c for c in folded if not c.isspace() and c not in "-\u00ad\u2010\u2011\u200b\u2060")


def _element_text(element: Any) -> str:
    from docx.oxml.ns import qn

    text_tags = {qn("w:t"), qn("m:t")}
    gap_tags = {qn("w:tab"), qn("w:br")}
    parts = []
    for node in element.iter():
        if node.tag in text_tags:
            parts.append(node.text or "")
        elif node.tag in gap_tags:
            parts.append(" ")
    return "".join(parts)


def _read_docx(path: Path) -> tuple[list[_Caption], list[_Drawing], int]:
    """Return the body captions, body drawings and data-table count of a DOCX."""

    from docx import Document
    from docx.oxml.ns import qn

    document = Document(path)
    styles = {style.style_id: style.name or "" for style in document.styles if style.style_id}
    blocks = [child for child in document.element.body if child.tag in {qn("w:p"), qn("w:tbl")}]
    drawings: list[_Drawing] = []
    owned: dict[int, list[int]] = {}
    for position, block in enumerate(blocks):
        for extent in block.iter(qn("wp:extent")):
            owned.setdefault(position, []).append(len(drawings))
            drawings.append(_Drawing(
                int(extent.get("cx", 0)) / _EMU_PER_POINT, int(extent.get("cy", 0)) / _EMU_PER_POINT,
            ))

    def neighbour(position: int, step: int) -> int | None:
        position += step
        while 0 <= position < len(blocks):
            block = blocks[position]
            if block.tag == qn("w:tbl") or position in owned or _element_text(block).strip():
                return position
            position += step
        return None

    def is_table(position: int | None) -> bool:
        return position is not None and blocks[position].tag == qn("w:tbl")

    captions: list[_Caption] = []
    for position, block in enumerate(blocks):
        if block.tag != qn("w:p"):
            continue
        text = _element_text(block).strip()
        if not text:
            continue
        properties = block.find(qn("w:pPr"))
        style = properties.find(qn("w:pStyle")) if properties is not None else None
        style_id = style.get(qn("w:val"), "") if style is not None else ""
        styled = style_id.casefold() in _CAPTION_STYLE_IDS or "caption" in f"{style_id} {styles.get(style_id, '')}".casefold()
        label = _LABEL.match(text)
        before, after = neighbour(position, -1), neighbour(position, 1)
        table_label = bool(label) and label[1].casefold() == "table"
        adjacent = is_table(after) if table_label else before in owned or position in owned
        if not styled and not (label and adjacent):
            continue
        table = table_label or "table" in f"{style_id} {styles.get(style_id, '')}".casefold() or (
            label is None and is_table(after) and before not in owned
        )
        drawing = None
        rows: tuple[str, ...] = ()
        data_rows: tuple[str, ...] = ()
        table_position = None
        if table:
            if is_table(after):
                table_position = after
                found, data = [], []
                for row in blocks[after].findall(qn("w:tr")):
                    cells = (_element_text(cell).strip() for cell in row.findall(qn("w:tc")))
                    first = next((cell for cell in cells if cell), "")
                    found.append(first)
                    if row.find(f"{qn('w:trPr')}/{qn('w:tblHeader')}") is None and first:
                        data.append(first)
                rows, data_rows = tuple(found[:2]), tuple(data)
        elif position in owned:
            drawing = owned[position][-1]
        elif before in owned:
            drawing = owned[before][-1]
        elif after in owned:
            drawing = owned[after][0]
        captions.append(_Caption(
            len(captions) + 1, "table" if table else "figure", label[0].strip().rstrip(".:|") if label else "",
            text, properties is not None and properties.find(qn("w:numPr")) is not None, drawing, rows,
            position, next((at for at, items in owned.items() if drawing in items), None), table_position, data_rows,
        ))
    tables = sum(1 for block in blocks if block.tag == qn("w:tbl"))
    return captions, drawings, tables


def _layout_facts(path: Path) -> tuple[list[_Section], list[int], list[str]]:
    """Sections, the section of each body block, and text that starts a forced page."""

    from docx import Document
    from docx.oxml.ns import qn

    body = Document(path).element.body
    sections: list[_Section] = []
    owner: list[int] = []
    forced: list[str] = []
    pending: list[int] = []
    break_next = False

    def read(properties: Any) -> _Section:
        def points(tag: str, name: str, default: int) -> float:
            node = None if properties is None else properties.find(qn(tag))
            return int(float((None if node is None else node.get(qn(name))) or default)) / 20

        left, right = points("w:pgMar", "w:left", 1440), points("w:pgMar", "w:right", 1440)
        top, bottom = points("w:pgMar", "w:top", 1440), points("w:pgMar", "w:bottom", 1440)
        cols = None if properties is None else properties.find(qn("w:cols"))
        columns = 1 if cols is None else max(1, int(cols.get(qn("w:num")) or 1))
        gap = 36.0 if cols is None else int(cols.get(qn("w:space")) or 720) / 20
        return _Section(
            points("w:pgSz", "w:h", 15840) - top - bottom, points("w:pgSz", "w:w", 12240) - left - right,
            top, bottom, left, columns, gap,
        )

    def close(properties: Any) -> None:
        for block in pending:
            owner[block] = len(sections)
        pending.clear()
        sections.append(read(properties))

    for block in body:
        if block.tag not in {qn("w:p"), qn("w:tbl")}:
            continue
        pending.append(len(owner))
        owner.append(0)
        if block.tag != qn("w:p"):
            continue
        text = _element_text(block).strip()
        page_break = any(node.get(qn("w:type")) == "page" for node in block.iter(qn("w:br")))
        properties = block.find(qn("w:pPr"))
        before = properties is not None and properties.find(qn("w:pageBreakBefore")) is not None
        if text and (break_next or page_break or before):
            forced.append(_normal(text))
            break_next = False
        elif page_break:
            break_next = True
        section = None if properties is None else properties.find(qn("w:sectPr"))
        if section is not None:
            close(section)
            break_next = True
    close(body.find(qn("w:sectPr")))
    return sections, owner, forced


def _one_row_continuation(lines: list[_Line], after: int, rows: tuple[str, ...], section: _Section, document: Any) -> bool | None:
    """Whether a table's last page holds a single data row; None if unmapped."""

    def body(line: _Line) -> bool:
        height = document[line.page - 1].rect.height
        return line.y1 > section.top and line.y0 < height - section.bottom

    pages: list[int] = []
    position = after + 1
    for row in rows:
        target = _normal(row)
        for index in range(position, len(lines)):
            text = _normal(lines[index].text)
            if body(lines[index]) and (text.startswith(target) or (len(text) >= min(8, len(target)) and target.startswith(text))):
                pages.append(lines[index].page)
                position = index + 1
                break
        else:
            return None
    return len(pages) > 1 and pages[-1] != pages[0] and pages.count(pages[-1]) == 1


def _near_empty_pages(
    document: Any, lines: list[_Line], section: _Section, forced: list[str], fraction: float,
) -> list[tuple[int, float]]:
    found = []
    for number, page in enumerate(document, 1):
        if number == 1:
            continue
        low, high = section.top - 2, page.rect.height - section.bottom + 2
        own = [line for line in lines if line.page == number and line.y0 >= low and line.y1 <= high]
        spans = [(line.y0, line.y1) for line in own]
        spans += [(info["bbox"][1], info["bbox"][3]) for info in page.get_image_info()]
        spans += [(item["rect"].y0, item["rect"].y1) for item in page.get_drawings()]
        used = (max(b for _, b in spans) - min(a for a, _ in spans)) / section.height if spans else 0.0
        first = _normal(own[0].text) if own else ""
        if used < fraction and not (first and any(text.startswith(first) for text in forced)):
            found.append((number, round(used, 3)))
    return found


def _pdf_lines(document: Any) -> list[_Line]:
    """Visual text lines in the PDF's reading order."""

    lines: list[_Line] = []
    for number, page in enumerate(document, 1):
        for block in page.get_text("dict")["blocks"]:
            for raw in block.get("lines", []):
                text = "".join(span["text"] for span in raw["spans"])
                if not text.strip():
                    continue
                line = _Line(number, *raw["bbox"], text)
                previous = lines[-1] if lines else None
                if previous is not None and previous.page == number and (
                    min(previous.y1, line.y1) - max(previous.y0, line.y0)
                    > 0.5 * min(previous.y1 - previous.y0, line.y1 - line.y0)
                ) and -2.0 <= line.x0 - previous.x1 <= _SAME_LINE_GAP:
                    lines[-1] = _Line(
                        number, previous.x0, min(previous.y0, line.y0), line.x1, max(previous.y1, line.y1),
                        previous.text + text,
                    )
                else:
                    lines.append(line)
    return lines


def _match_from(lines: list[_Line], start: int, target: str) -> list[int] | None:
    """Line indices that spell exactly *target* when read from line *start*."""

    used: list[int] = []
    remaining = target
    index = start
    while index < len(lines):
        text = _normal(lines[index].text)
        if text and remaining.startswith(text):
            used.append(index)
            remaining = remaining[len(text):]
            if not remaining:
                return used
            index += 1
            continue
        if not used:
            return None
        # Only a page or column break may put other text (footers, headers,
        # page numbers) between two lines of one caption.
        last = lines[used[-1]]
        for other in range(index, len(lines)):
            line = lines[other]
            if line.page > last.page + 1:
                return None
            text = _normal(line.text)
            broke = line.page == last.page + 1 or line.y0 < last.y0
            if broke and len(text) >= min(4, len(remaining)) and remaining.startswith(text):
                index = other
                break
        else:
            return None
    return None


def _figure_places(document: Any, drawing: int, drawings: list[_Drawing]) -> tuple[int, Any] | None:
    """Map a DOCX drawing to its PDF image by displayed size and document order."""

    def same(width: float, height: float, other: _Drawing) -> bool:
        return abs(width - other.width) <= max(2.0, 0.02 * other.width) and (
            abs(height - other.height) <= max(2.0, 0.02 * other.height)
        )

    wanted = drawings[drawing]
    peers = [i for i, item in enumerate(drawings) if same(item.width, item.height, wanted)]
    places: list[tuple[int, int, float, Any]] = []
    for number, page in enumerate(document, 1):
        middle = page.rect.width / 2
        for info in page.get_image_info():
            x0, y0, x1, y1 = info["bbox"]
            if same(x1 - x0, y1 - y0, wanted):
                places.append((number, int(x0 > middle), y0, (x0, y0, x1, y1)))
    if len(places) != len(peers):
        return None
    places.sort(key=lambda item: item[:3])
    page, _, _, box = places[peers.index(drawing)]
    return page, box


def _table_attached(lines: list[_Line], after: int, page: int, rows: tuple[str, ...]) -> bool | None:
    """Whether the first rows after line *after* start on *page*; None if unknown."""

    position = after + 1
    for row in rows:
        target = _normal(row)
        if not target:
            return None
        for index in range(position, len(lines)):
            text = _normal(lines[index].text)
            if text.startswith(target) or (len(text) >= min(8, len(target)) and target.startswith(text)):
                if lines[index].page != page:
                    return False
                position = index
                break
        else:
            return None
    return True if rows else None


def measure_captions(
    docx: Path, pdf: Path, policy: CaptionPolicy, *, renderer: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check *policy* against *pdf*, which a renderer wrote from *docx*."""

    import fitz

    captions, drawings, tables = _read_docx(Path(docx))
    sections, owner, forced = _layout_facts(Path(docx))
    findings: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    def add(status: str, code: str, message: str, record: Mapping[str, Any] | None = None) -> None:
        details = {key: record[key] for key in ("caption", "kind", "label", "lines", "pages")} if record else {}
        findings.append({"status": status, "code": f"caption.{code}", "message": message, "details": details})

    if not captions and (drawings or tables):
        add("unverified", "unidentified", "the document has figures or tables but no caption could be identified")
    with fitz.open(pdf) as document:
        lines = _pdf_lines(document)
        for caption in captions:
            record: dict[str, Any] = {
                "caption": caption.index, "kind": caption.kind, "label": caption.label, "mapping": "unmapped",
                "lines": None, "pages": [], "fragments": [], "figure_adjacent": None, "table_rows_attached": None,
            }
            records.append(record)
            name = caption.label or f"{caption.kind} caption {caption.index}"
            target = _normal(caption.text)
            matches = [match for start in range(len(lines)) if (match := _match_from(lines, start, target))]
            if caption.numbered_by_list:
                add("unverified", "mapping", f"{name}: list numbering generates a label that cannot be mapped", record)
                continue
            if len(matches) != 1:
                reason = "its text was not found" if not matches else "its text occurs more than once"
                record["mapping"] = "ambiguous" if matches else "unmapped"
                add("unverified", "mapping", f"{name}: cannot map to the rendered PDF, {reason}", record)
                continue
            found = [lines[index] for index in matches[0]]
            section = sections[owner[caption.position]]
            width = (section.width - section.gap * (section.columns - 1)) / section.columns
            extent = max(line.x1 for line in found) - min(line.x0 for line in found)
            start = min(line.x0 for line in found) - section.left
            span: Any = "single"
            if section.columns > 1:
                span = "full" if extent > width * 1.05 else min(section.columns, int((start + 2) // (width + section.gap)) + 1)
            record.update(
                columns=section.columns, column_span=span,
                mapping="exact-text", lines=len(found), pages=sorted({line.page for line in found}),
                fragments=[{
                    "page": line.page, "page_width": round(document[line.page - 1].rect.width, 1),
                    "bbox": [round(value, 1) for value in (line.x0, line.y0, line.x1, line.y1)],
                } for line in found],
            )
            budget = policy.figure_max_lines if caption.kind == "figure" else policy.table_max_lines
            if budget is not None and len(found) > budget:
                add("failed", "line_budget", f"{name}: {len(found)} rendered lines exceed the budget of {budget}", record)
            if len(record["pages"]) > 1 and not policy.allow_caption_page_split:
                add("failed", "page_split", f"{name}: caption is split across pages {record['pages']}", record)
            if caption.kind == "table":
                attached = _table_attached(lines, matches[0][-1], found[-1].page, caption.rows)
                record["table_rows_attached"] = attached
                if attached is False:
                    add("failed", "table_detached", f"{name}: caption is not on the page of the first table rows", record)
                elif attached is None:
                    add("unverified", "table_mapping", f"{name}: the first table rows could not be located", record)
                short = _one_row_continuation(lines, matches[0][-1], caption.data_rows, section, document)
                record["one_row_continuation"] = short
                if short:
                    add("failed", "one_row_continuation", f"{name}: the table continues with a single row", record)
                elif short is None and attached is not None:
                    add("unverified", "table_mapping", f"{name}: not every table row could be located", record)
            elif policy.keep_with_figure:
                place = _figure_places(document, caption.drawing, drawings) if caption.drawing is not None else None
                if place is None:
                    add("unverified", "figure_mapping", f"{name}: its figure could not be located in the PDF", record)
                    continue
                page, (x0, y0, x1, y1) = place
                adjacent = any(
                    line.page == page and min(x1, line.x1) > max(x0, line.x0)
                    and -2.0 <= max(line.y0 - y1, y0 - line.y1) <= _ADJACENT_GAP
                    for line in (found[0], found[-1])
                )
                record.update(figure_adjacent=adjacent, figure_page=page)
                if not adjacent:
                    add("failed", "figure_detached", f"{name}: caption is not next to its figure (page {page})", record)
        pages = len(document)
        if policy.near_empty_page_fraction is not None:
            for number, used in _near_empty_pages(
                document, lines, sections[-1], forced, policy.near_empty_page_fraction,
            ):
                add("failed", "near_empty_page", f"page {number} is nearly empty: {used:.0%} of the text height is used")
    states = {item["status"] for item in findings}
    return {
        "status": "failed" if "failed" in states else "unverified" if states else "passed",
        "renderer": dict(renderer) if renderer else None,
        "page_count": pages,
        "policy": asdict(policy),
        "captions": records,
        "findings": findings,
    }


def _unverified(policy: CaptionPolicy, code: str, message: str) -> dict[str, Any]:
    return {
        "status": "unverified", "renderer": None, "page_count": None, "policy": asdict(policy), "captions": [],
        "findings": [{"status": "unverified", "code": f"caption.{code}", "message": message, "details": {}}],
    }


def caption_gate(docx: Path, policy: CaptionPolicy, *, engine: str = "auto") -> dict[str, Any]:
    """Render *docx* with ``engine`` (auto, word, libreoffice) and check *policy*."""

    from ..docxmd.verify import render_pdf
    from ..workspace.pdf_engine import resolve_pdf_renderer

    try:
        import fitz  # noqa: F401
    except ImportError:
        return _unverified(policy, "measurement_unavailable", "PyMuPDF is not installed (docforge[pdf])")
    if engine not in {"auto", "word", "libreoffice"}:
        raise ValueError("engine must be auto, word, or libreoffice")
    try:
        renderer = resolve_pdf_renderer(engine)
    except ValueError as exc:
        return _unverified(policy, "renderer_unavailable", str(exc))
    with tempfile.TemporaryDirectory(prefix=".docforge-captions-") as scratch:
        try:
            pdf = render_pdf(Path(docx).resolve(), Path(scratch), renderer.engine)
            if not pdf.is_file():
                raise FileNotFoundError("no PDF")
        except Exception as exc:  # noqa: BLE001 - reported as unverified
            return _unverified(policy, "render_failed", f"{renderer.engine} render failed: {type(exc).__name__}")
        return measure_captions(docx, pdf, policy, renderer=renderer.to_dict())


def _apply_controls(source: Path, output: Path, policy: CaptionPolicy, scales: Mapping[int, float]) -> list[str]:
    """Write *output* with keep controls, and drawings scaled by DOCX drawing index."""

    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    captions, _, _ = _read_docx(source)
    document = Document(source)
    body = document.element.body
    blocks = [child for child in body if child.tag in {qn("w:p"), qn("w:tbl")}]
    actions: list[str] = []

    def keep(element: Any, *, lines: bool = False, following: bool = False) -> None:
        form = Paragraph(element, document._body).paragraph_format
        if lines:
            form.keep_together = True
        if following:
            form.keep_with_next = True

    for caption in captions:
        name = caption.label or f"{caption.kind} caption {caption.index}"
        paragraph = blocks[caption.position]
        if not policy.allow_caption_page_split:
            keep(paragraph, lines=True)
            actions.append(f"{name}: keep lines together")
        if caption.kind == "figure" and policy.keep_with_figure and caption.drawing_position is not None:
            first, last = sorted((caption.drawing_position, caption.position))
            for block in blocks[first:last]:
                if block.tag == qn("w:p"):
                    keep(block, following=True)
            if first != last:
                actions.append(f"{name}: keep figure and caption on one page")
        if caption.table_position is not None:
            keep(paragraph, following=True)
            rows = blocks[caption.table_position].findall(qn("w:tr"))
            for row in rows[:2]:
                properties = row.find(qn("w:trPr"))
                if properties is None:
                    properties = OxmlElement("w:trPr")
                    cell = row.find(qn("w:tc"))
                    cell.addprevious(properties)
                if properties.find(qn("w:cantSplit")) is None:
                    properties.append(OxmlElement("w:cantSplit"))
            # The first row stays with the second, and the last two rows stay
            # together; every other row may break, so long tables still flow.
            for row in [*rows[:1], *rows[-2:-1]]:
                for item in row.iter(qn("w:p")):
                    keep(item, following=True)
            actions.append(f"{name}: keep caption with the first table rows")
    extents = list(body.iter(qn("wp:extent")))
    for index, scale in scales.items():
        extent = extents[index]
        old = extent.get("cx"), extent.get("cy")
        new = tuple(str(int(int(value) * scale)) for value in old)
        container = extent.getparent()
        extent.set("cx", new[0])
        extent.set("cy", new[1])
        for inner in container.iter(qn("a:ext")):
            if (inner.get("cx"), inner.get("cy")) == old:
                inner.set("cx", new[0])
                inner.set("cy", new[1])
        actions.append(f"drawing {index + 1}: scaled to {scale:.0%}")
    document.save(output)
    return actions


def apply_caption_layout(docx: Path, output: Path, policy: CaptionPolicy, *, engine: str = "auto") -> dict[str, Any]:
    """Fix what Word's layout controls can fix, write *output*, and measure it.

    Text and fonts are never changed. A figure is made smaller only down to
    ``policy.min_figure_scale``, and only when it and its caption are taller
    than the text area. If that is not enough the report says ``cannot_fit``.
    """

    source, output = Path(docx), Path(output)
    if source.resolve() == output.resolve():
        raise ValueError("caption layout output must differ from its input")
    output.parent.mkdir(parents=True, exist_ok=True)
    actions = _apply_controls(source, output, policy, {})
    report = caption_gate(output, policy, engine=engine)
    captions, drawings, _ = _read_docx(source)
    sections, owner, _ = _layout_facts(source)
    scales: dict[int, float] = {}
    blocked: list[tuple[str, float]] = []
    for caption, record in zip(captions, report["captions"]):
        if caption.kind != "figure" or caption.drawing is None or not record.get("fragments"):
            continue
        height = sum(item["bbox"][3] - item["bbox"][1] for item in record["fragments"])
        room = sections[owner[caption.position]].height * 0.97 - height * 1.2 - 14
        tall = drawings[caption.drawing].height
        if tall <= room:
            continue
        scale = room / tall
        if scale >= policy.min_figure_scale:
            scales[caption.drawing] = scale
        else:
            blocked.append((caption.label or f"figure caption {caption.index}", scale))
    if scales:
        actions = _apply_controls(source, output, policy, scales)
        report = caption_gate(output, policy, engine=engine)
    for name, scale in blocked:
        report["findings"].append({
            "status": "failed", "code": "caption.cannot_fit", "details": {},
            "message": f"{name}: figure and caption do not fit on one page without scaling the figure to "
                       f"{max(scale, 0):.0%}, below min_figure_scale; edit the caption or the figure",
        })
        report["status"] = "failed"
    report["actions"] = actions
    return report


def _diagnostics(report: Mapping[str, Any], artifact_id: str, digest: str, strict: bool) -> list[Diagnostic]:
    identity = {"artifact_id": artifact_id}
    result = [Diagnostic("info", "caption.measured", f"caption layout {report['status']}: {artifact_id}", details={
        **identity, "artifact_sha256": digest, "renderer": report["renderer"], "policy": report["policy"],
        "page_count": report["page_count"], "captions": report["captions"], "actions": report.get("actions", []),
    })]
    for finding in report["findings"]:
        severity = "error" if finding["status"] == "failed" or strict else "warning"
        result.append(Diagnostic(severity, finding["code"], finding["message"], details={**identity, **finding["details"]}))
    return result


def run_caption_layout(context: StageContext) -> StageResult:
    """Pipeline stage of kind ``caption-layout``: fix one DOCX, then judge it.

    Consumes one DOCX artifact. Parameters: ``caption_policy``, ``output``,
    ``artifact_id`` and optionally ``role``, ``engine`` and ``required``
    (default true: an unverified result fails the stage).
    """

    parameters = context.parameters
    stray = set(parameters) - {"caption_policy", "output", "artifact_id", "role", "engine", "required"}
    if stray:
        raise ValueError(f"caption-layout has unknown parameters: {', '.join(sorted(stray))}")
    if len(context.inputs) != 1:
        raise ValueError("caption-layout consumes exactly one DOCX artifact")
    source = next(iter(context.inputs.values()))
    output = context.output_path(str(parameters["output"]))
    report = apply_caption_layout(
        context.output_path(source.path), output, CaptionPolicy.from_mapping(parameters["caption_policy"]),
        engine=str(parameters.get("engine", "auto")),
    )
    strict = bool(parameters.get("required", True)) or context.spec.release.warnings_as_errors
    artifact = ArtifactRef(str(parameters["artifact_id"]), str(parameters.get("role", "docx")), str(parameters["output"]))
    failed = report["status"] == "failed" or (report["status"] == "unverified" and strict)
    return StageResult(
        artifacts=(artifact,), status="fail" if failed else "pass",
        diagnostics=tuple(_diagnostics(report, artifact.id, source.sha256, strict)),
    )


def validate_caption_policy(context: StageContext) -> ValidationReport:
    """Pipeline gate or validator of kind ``caption-policy``.

    Parameters: ``artifact`` (id or role of a DOCX artifact), ``caption_policy``
    and optionally ``engine``. Measurements are recorded as ``info``
    diagnostics so they reach the manifest.
    """

    parameters = context.parameters
    stray = set(parameters) - {"artifact", "caption_policy", "engine"}
    if stray:
        raise ValueError(f"caption-policy has unknown parameters: {', '.join(sorted(stray))}")
    policy = CaptionPolicy.from_mapping(parameters["caption_policy"])
    key = str(parameters["artifact"])
    selected = [item for item in context.artifacts.values() if key in (item.id, item.role)]
    if not selected:
        raise ValueError(f"caption-policy artifact not found: {key}")
    strict = context.spec.release.warnings_as_errors
    diagnostics: list[Diagnostic] = []
    statuses: set[str] = set()
    for artifact in selected:
        report = caption_gate(
            context.output_path(artifact.path), policy, engine=str(parameters.get("engine", "auto")),
        )
        statuses.add(report["status"])
        diagnostics.extend(_diagnostics(report, artifact.id, artifact.sha256, strict))
    status = "fail" if "failed" in statuses else "unavailable" if "unverified" in statuses else "pass"
    return ValidationReport(status, tuple(diagnostics))


__all__ = [
    "STAGE_KIND", "VALIDATOR_KIND", "CaptionPolicy", "apply_caption_layout", "caption_gate", "measure_captions",
    "run_caption_layout", "validate_caption_policy",
]
