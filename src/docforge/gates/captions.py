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

import os
import re
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Mapping

from ..pipeline.models import (
    ArtifactRef,
    Diagnostic,
    StageContext,
    StageResult,
    ValidationReport,
    sha256_file,
)

VALIDATOR_KIND = "caption-policy"
STAGE_KIND = "caption-layout"

_EMU_PER_POINT = 12700
_LABEL = re.compile(
    r"^\s*(?:(?:Supplementary\s+|Supporting\s+|Extended\s+Data\s+)?(Figure|Fig\.|Scheme|Chart|Table)"
    r"\s*[A-Z]?\d+(?:\.\d+)*\s*[.:|]"
    r"|([\u56fe\u8868])\s*[A-Z]?\d+(?:[.-]\d+)*(?:\s|[.:|\uff1a\u3001]|$))",
    re.IGNORECASE,
)
# Style ids that template layout already treats as figure captions without
# "caption" in their name.
_CAPTION_STYLE_IDS = {"a4", "va_figure_caption"}
# Anything that reads like a caption label. Paragraphs that match and are not
# checked are reported, so they cannot pass silently.
_LOOSE_LABEL = re.compile(
    r"^\s*(?:(?:Supplementary|Supporting|Extended\s+Data)\s+)?"
    r"(?:(?i:Figure|Fig\.?|Scheme|Chart|Table)\s*[A-Z]?\d+(?:\.\d+)*(?:\s*$|\s*[.:|\uff1a]|\s+(?=[A-Z(\u4e00-\u9fff]))"
    r"|[\u56fe\u8868]\s*[A-Z]?\d+(?:[.-]\d+)*(?:\s|[.:\uff1a\u3001]|$))"
)
_PANEL_LABEL = re.compile(r"^\(?[A-Za-z]\)?[.:]?$")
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
    position: int = 0
    drawings: tuple[tuple[int, int], ...] = ()  # (drawing index, body block)
    table_position: int | None = None
    rows: tuple[tuple[str, ...], ...] = ()
    headers: tuple[bool, ...] = ()
    follows: int | None = None  # caption this one continues
    stacked_math: bool = False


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
    norm: str = ""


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


def _open_docx(path: Path) -> Any:
    from docx import Document

    if not Path(path).is_file():
        raise FileNotFoundError(f"DOCX not found: {path}")
    try:
        return Document(path)
    except Exception as exc:
        raise ValueError(f"not a readable DOCX: {path}") from exc


def _cells(row: Any) -> list[Any]:
    """The cells of a table row, including cells wrapped in content controls."""

    from docx.oxml.ns import qn

    found: list[Any] = []
    for child in row:
        if child.tag == qn("w:tc"):
            found.append(child)
        elif child.tag == qn("w:sdt"):
            content = child.find(qn("w:sdtContent"))
            found.extend(_cells(content) if content is not None else [])
    return found


def _pair(tokens: list[tuple[str, Any]], default: str) -> dict[int, Any]:
    """Pair caption blocks with object groups.

    *tokens* holds ``("C", block)``, ``("O", group)`` and ``("T", None)``.
    A run that starts with a caption and ends with an object puts captions
    above; the reverse puts them below. Other runs follow the rest of the
    document, then *default*.
    """

    segments: list[list[tuple[str, Any]]] = [[]]
    for token in tokens:
        if token[0] == "T":
            segments.append([])
        else:
            segments[-1].append(token)

    def side(segment: list[tuple[str, Any]]) -> str | None:
        ends = (segment[0][0], segment[-1][0]) if segment else None
        return "above" if ends == ("C", "O") else "below" if ends == ("O", "C") else None

    sides = [value for value in map(side, segments) if value]
    usual = default if not sides or sides.count("above") == sides.count("below") else max(set(sides), key=sides.count)
    result: dict[int, Any] = {}
    for segment in segments:
        step = 1 if (side(segment) or usual) == "above" else -1
        used: set[int] = set()
        for direction in (step, -step):
            for at, (kind, value) in enumerate(segment):
                other = at + direction
                if kind == "C" and value not in result and 0 <= other < len(segment):
                    if segment[other][0] == "O" and other not in used:
                        result[value] = segment[other][1]
                        used.add(other)
    return result


def _read_docx(path: Path) -> tuple[list[_Caption], list[_Drawing], int, list[str]]:
    """Return body captions, drawings, table count and unchecked caption labels."""

    from docx.oxml.ns import qn

    document = _open_docx(path)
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
    texts = [_element_text(block).strip() if block.tag == qn("w:p") else "" for block in blocks]

    def style_of(element: Any) -> str:
        node = element.find(f"{qn('w:pPr')}/{qn('w:pStyle')}")
        style_id = "" if node is None else node.get(qn("w:val"), "")
        return f"{style_id} {styles.get(style_id, '')}".casefold()

    def styled(element: Any) -> bool:
        name = style_of(element)
        return "caption" in name or bool(name.split()) and name.split()[0] in _CAPTION_STYLE_IDS

    def data_table(position: int) -> bool:
        return blocks[position].tag == qn("w:tbl") and position not in owned

    def blank(position: int) -> bool:
        block = blocks[position]
        return block.tag == qn("w:p") and position not in owned and (
            not texts[position] or bool(_PANEL_LABEL.match(texts[position]))
        )

    def neighbour(position: int, step: int) -> int | None:
        position += step
        while 0 <= position < len(blocks):
            if not blank(position):
                return position
            position += step
        return None

    kinds: dict[int, str] = {}
    labels: dict[int, str] = {}
    for position, block in enumerate(blocks):
        text = texts[position]
        if not text:
            continue
        label = _LABEL.match(text)
        before, after = neighbour(position, -1), neighbour(position, 1)
        table_label = bool(label) and (label[1] or label[2]).casefold() in {"table", "\u8868"}
        beside = [at for at in (before, after) if at is not None]
        adjacent = any(data_table(at) for at in beside) if table_label else (
            position in owned or any(at in owned for at in beside)
        )
        if not styled(block) and not (label and adjacent):
            continue
        table = table_label or "table" in style_of(block) or (
            label is None and after is not None and data_table(after) and before not in owned
        )
        kinds[position] = "table" if table else "figure"
        labels[position] = label[0].strip().rstrip(".:|\uff1a\u3001") if label else ""

    follows = {
        position: neighbour(position, -1) for position in kinds
        if kinds.get(neighbour(position, -1)) == kinds[position] and position not in owned
    }
    paired: dict[str, dict[int, Any]] = {}
    for kind, default in (("figure", "below"), ("table", "above")):
        tokens: list[tuple[str, Any]] = []
        for position in range(len(blocks)):
            if position in follows and kinds[position] == kind:
                continue
            if kinds.get(position) == kind:
                tokens.append(("C", position))
            elif position not in kinds and (position in owned if kind == "figure" else data_table(position)):
                if kind == "figure" and tokens and tokens[-1][0] == "O":
                    tokens[-1][1].append(position)
                else:
                    tokens.append(("O", [position]))
            elif not blank(position):
                tokens.append(("T", None))
        paired[kind] = _pair(tokens, default)

    captions: list[_Caption] = []
    numbers: dict[int, int] = {}
    for position, kind in sorted(kinds.items()):
        group = paired[kind].get(position, [])
        if kind == "figure" and position in owned:
            group = [position]
        table_position = group[0] if kind == "table" and group else None
        rows, headers = [], []
        if table_position is not None:
            for row in blocks[table_position].findall(qn("w:tr")):
                cells = tuple(value for cell in _cells(row) if (value := _element_text(cell).strip()))
                if cells:
                    rows.append(cells)
                    headers.append(row.find(f"{qn('w:trPr')}/{qn('w:tblHeader')}") is not None)
        numbers[position] = len(captions) + 1
        captions.append(_Caption(
            len(captions) + 1, kind, labels[position], texts[position],
            blocks[position].find(f"{qn('w:pPr')}/{qn('w:numPr')}") is not None, position,
            tuple((index, at) for at in group for index in owned[at]) if kind == "figure" else (),
            table_position, tuple(rows), tuple(headers), numbers.get(follows.get(position, -1)),
            any(True for _ in blocks[position].iter(*(qn(f"m:{tag}") for tag in ("f", "m", "eqArr", "nary", "limLow", "limUpp")))),
        ))

    checked = {id(blocks[position]) for position in kinds}
    unchecked: list[str] = []
    for paragraph in document.element.body.iter(qn("w:p")):
        if id(paragraph) in checked:
            continue
        text = _element_text(paragraph).strip()
        name = style_of(paragraph)
        if not text or "toc" in name or "table of figures" in name:
            continue
        match = _LOOSE_LABEL.match(text)
        if match or styled(paragraph):
            unchecked.append(match[0].strip().rstrip(".:|") if match else "")
    tables = sum(1 for block in blocks if block.tag == qn("w:tbl"))
    return captions, drawings, tables, unchecked


def _layout_facts(path: Path) -> tuple[list[_Section], list[int], list[str]]:
    """Sections, the section of each body block, and text that starts a forced page."""

    from docx.oxml.ns import qn

    document = _open_docx(path)
    body = document.element.body
    styles = {style.style_id: style for style in document.styles if style.style_id}

    def style_breaks(properties: Any) -> bool:
        node = None if properties is None else properties.find(qn("w:pStyle"))
        style = styles.get(node.get(qn("w:val"))) if node is not None else None
        while style is not None:
            value = getattr(style, "paragraph_format", None) and style.paragraph_format.page_break_before
            if value is not None:
                return bool(value)
            style = style.base_style
        return False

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
            if break_next:
                first = next((value for node in block.iter(qn("w:p")) if (value := _element_text(node).strip())), "")
                if first:
                    # A PDF line may hold one cell or the whole first row.
                    row = next(block.iter(qn("w:tr")), None)
                    forced += [_normal(first)] + ([] if row is None else [_normal(_element_text(row))])
                    break_next = False
            continue
        text = _element_text(block).strip()
        properties = block.find(qn("w:pPr"))
        direct = None if properties is None else properties.find(qn("w:pageBreakBefore"))
        before = (
            direct.get(qn("w:val"), "true") not in {"0", "false", "off"} if direct is not None
            else style_breaks(properties)
        )
        seen = False
        trailing = False  # a break after the last text moves the next block
        leading = False  # a break before some text moves this paragraph
        for node in block.iter(qn("w:br"), qn("w:t")):
            if node.tag == qn("w:br") and node.get(qn("w:type")) == "page":
                trailing = True
                leading = leading or not seen
            elif node.tag == qn("w:t") and (node.text or "").strip():
                seen, trailing = True, False
        if text and (break_next or before or leading):
            forced.append(_normal(text))
            break_next = False
        if trailing:
            break_next = True
        section = None if properties is None else properties.find(qn("w:sectPr"))
        if section is not None:
            close(section)
            break_next = True
    close(body.find(qn("w:sectPr")))
    return sections, owner, forced


def _cell_end(lines: list[_Line], start: int, target: str) -> int | None:
    """Index of the last line if consecutive lines from *start* spell *target* exactly."""

    remaining = target
    for index in range(start, len(lines)):
        text = lines[index].norm
        if not text or not remaining.startswith(text):
            return None
        remaining = remaining[len(text):]
        if not remaining:
            return index
    return None


def _row_pages(
    body: list[_Line], at: int, rows: tuple[tuple[str, ...], ...], headers: tuple[bool, ...],
) -> tuple[list[int], int, int] | None:
    """Read one table starting exactly at piece *at*: row pages, and first and end index.

    Between two cells only a repeated header row and a few unrelated pieces may
    intervene, so a cell that cannot be read never matches a later table.
    """

    slack = 4 + 2 * sum(len(row) for row, header in zip(rows, headers) if header)
    start = at
    pages: list[int] = []
    for row in rows:
        first = None
        for cell in row:
            target = _normal(cell)
            if not target:
                continue
            for index in range(at, min(len(body), at + (1 if at == start and not pages and first is None else slack))):
                end = _cell_end(body, index, target)
                if end is not None:
                    first = body[index].page if first is None else first
                    at = end + 1
                    break
            else:
                return None
        if first is None:
            return None
        pages.append(first)
    return (pages, start, at) if pages else None


def _running_art(path: Path) -> list[tuple[float, float]]:
    """Sizes in points of the drawings placed in headers and footers."""

    from docx.oxml.ns import qn

    sizes: list[tuple[float, float]] = []
    for section in _open_docx(path).sections:
        for part in (
            section.header, section.footer, section.first_page_header, section.first_page_footer,
            section.even_page_header, section.even_page_footer,
        ):
            if not part.is_linked_to_previous:
                sizes += [
                    (int(e.get("cx", 0)) / _EMU_PER_POINT, int(e.get("cy", 0)) / _EMU_PER_POINT)
                    for e in part._element.iter(qn("wp:extent"))
                ]
    return sizes


def _near_empty_pages(
    document: Any, lines: list[_Line], section: _Section, forced: list[str], fraction: float,
    running: list[tuple[float, float]],
) -> list[tuple[int, float]]:
    found = []
    for number, page in enumerate(document, 1):
        if number == 1:
            continue
        low, high = section.top - 2, page.rect.height - section.bottom + 2
        own = [line for line in lines if line.page == number and line.y0 >= low and line.y1 <= high]
        spans = [(line.y0, line.y1) for line in own]
        # Only art inside the body area counts; body figures may repeat a size
        # and place from page to page, so only header and footer sizes are skipped.
        art = [tuple(info["bbox"]) for info in page.get_image_info()]
        art = [
            box for box in art
            if not any(abs(box[2] - box[0] - w) <= 2 and abs(box[3] - box[1] - h) <= 2 for w, h in running)
        ] + [tuple(item["rect"]) for item in page.get_drawings()]
        spans += [(box[1], box[3]) for box in art if box[1] >= low and box[3] <= high]
        used = (max(b for _, b in spans) - min(a for a, _ in spans)) / section.height if spans else 0.0
        first = own[0].norm if own else ""
        # A list number may precede the text of a paragraph after a break.
        intended = first and any(
            text.startswith(first) or (len(text) >= 4 and 0 <= first.find(text) <= 8) for text in forced
        )
        if used < fraction and not intended:
            found.append((number, round(used, 3)))
    return found


def _pdf_lines(document: Any, section: _Section | None = None, *, merge: bool = True) -> list[_Line]:
    """Text lines in the PDF's reading order, joined into visual lines if *merge*.

    Pieces on one baseline belong to one line however far apart (justified
    text, tabs), unless a column gutter of *section* lies between them.
    """

    gutters: list[float] = []
    if section is not None and section.columns > 1:
        width = (section.width - section.gap * (section.columns - 1)) / section.columns
        gutters = [section.left + (width + section.gap) * n - section.gap / 2 for n in range(1, section.columns)]
    lines: list[_Line] = []
    for number, page in enumerate(document, 1):
        for block in page.get_text("dict")["blocks"]:
            for raw in block.get("lines", []):
                text = "".join(span["text"] for span in raw["spans"])
                if not text.strip():
                    continue
                line = _Line(number, *raw["bbox"], text, _normal(text))
                previous = lines[-1] if lines else None
                if merge and previous is not None and previous.page == number and (
                    min(previous.y1, line.y1) - max(previous.y0, line.y0)
                    > 0.5 * min(previous.y1 - previous.y0, line.y1 - line.y0)
                ) and line.x0 - previous.x1 >= -2.0 and not any(
                    previous.x1 <= gutter <= line.x0 for gutter in gutters
                ):
                    lines[-1] = _Line(
                        number, previous.x0, min(previous.y0, line.y0), line.x1, max(previous.y1, line.y1),
                        previous.text + text, previous.norm + line.norm,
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
        text = lines[index].norm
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
            text = line.norm
            broke = line.page == last.page + 1 or line.y0 < last.y0
            if broke and len(text) >= min(4, len(remaining)) and remaining.startswith(text):
                index = other
                break
        else:
            return None
    return None


def _page_images(document: Any) -> list[tuple[int, tuple[float, float, float, float]]]:
    return [(number, tuple(info["bbox"])) for number, page in enumerate(document, 1) for info in page.get_image_info()]


def _columns(x0: float, x1: float, section: _Section) -> set[int]:
    width = (section.width - section.gap * (section.columns - 1)) / section.columns
    return {
        n for n in range(section.columns)
        if min(x1, section.left + n * (width + section.gap) + width) - max(x0, section.left + n * (width + section.gap))
        > min(2.0, (x1 - x0) / 2)
    }


def _figure_place(
    images: list[tuple[int, tuple[float, float, float, float]]], drawing: int, drawings: list[_Drawing],
    section: _Section,
) -> tuple[int, tuple[float, float, float, float]] | None:
    """Map a DOCX drawing to its PDF image by displayed size and reading order."""

    def same(width: float, height: float, other: _Drawing) -> bool:
        return abs(width - other.width) <= max(2.0, 0.02 * other.width) and (
            abs(height - other.height) <= max(2.0, 0.02 * other.height)
        )

    wanted = drawings[drawing]
    peers = [i for i, item in enumerate(drawings) if same(item.width, item.height, wanted)]
    places = [(page, box) for page, box in images if same(box[2] - box[0], box[3] - box[1], wanted)]
    if len(places) != len(peers):
        return None

    def order(place: tuple[int, tuple[float, float, float, float]]) -> tuple[int, int, int, float]:
        page, box = place
        column = min(_columns(box[0], box[2], section), default=0) if section.columns > 1 else 0
        return page, column, round(box[1] / 4), box[0]

    return sorted(places, key=order)[peers.index(drawing)]


def _check_table(
    caption: _Caption, found: list[_Line], pieces: list[_Line], section: _Section, document: Any,
    record: dict[str, Any], name: str, add: Any, *, chained: bool = False,
) -> None:
    """Keep a table caption with the rows next to it and flag one-row continuations."""

    above = caption.table_position is not None and caption.table_position < caption.position
    heights = [page.rect.height for page in document]
    body = [
        line for line in pieces
        if line.y1 > section.top and line.y0 < heights[line.page - 1] - section.bottom
    ]
    first, last = found[0], found[-1]
    pages = None
    if caption.rows and above:
        # Caption below: the table that ends nearest before the caption.
        limit = next((i for i, item in enumerate(body) if (item.page, item.y0) >= (first.page, first.y0 - 1)), len(body))
        for start in range(limit - 1, -1, -1):
            read = _row_pages(body, start, caption.rows, caption.headers)
            if read is not None and read[2] <= limit:
                pages = read[0]
                break
    elif caption.rows:
        start = next((i for i, item in enumerate(body) if (item.page, item.y0) > (last.page, last.y0 + 1)), len(body))
        for at in range(start, min(len(body), start + 4)):
            read = _row_pages(body, at, caption.rows, caption.headers)
            if read is not None:
                pages = read[0]
                break
    if pages is None:
        add("unverified", "table_mapping", f"{name}: not every table row could be located", record)
        return
    near = pages[-2:] if above else pages[:2]
    edge = found[0].page if above else found[-1].page
    attached = all(page == edge for page in near) and (not chained or first.page == last.page)
    data = [page for page, header in zip(pages, caption.headers) if not header]
    short = len(data) > 1 and data[-1] != data[0] and data.count(data[-1]) == 1
    record.update(table_rows_attached=attached, one_row_continuation=short)
    if not attached:
        add("failed", "table_detached", f"{name}: caption is not on the page of the adjacent table rows", record)
    if short:
        add("failed", "one_row_continuation", f"{name}: the table continues with a single row", record)


def measure_captions(
    docx: Path, pdf: Path, policy: CaptionPolicy, *, renderer: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Check *policy* against *pdf*, which a renderer wrote from *docx*."""

    import fitz

    captions, drawings, tables, unchecked = _read_docx(Path(docx))
    sections, owner, forced = _layout_facts(Path(docx))
    findings: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []

    def add(status: str, code: str, message: str, record: Mapping[str, Any] | None = None) -> None:
        details = {key: record[key] for key in ("caption", "kind", "label", "lines", "pages")} if record else {}
        findings.append({"status": status, "code": f"caption.{code}", "message": message, "details": details})

    if not captions and (drawings or tables):
        add("unverified", "unidentified", "the document has figures or tables but no caption could be identified")
    for label in unchecked:
        add("unverified", "unchecked", f"{label or 'a caption paragraph'}: looks like a caption but was not checked "
            "(inside a table or content control, or not next to a figure or table)")
    ends: dict[int, _Line] = {}
    starts: dict[int, _Line] = {}
    table_checks: list[tuple[_Caption, list[_Line], _Section, dict[str, Any], str]] = []
    with fitz.open(pdf) as document:
        lines = _pdf_lines(document, sections[-1])
        pieces = _pdf_lines(document, merge=False)
        images = _page_images(document)
        for caption in captions:
            record: dict[str, Any] = {
                "caption": caption.index, "kind": caption.kind, "label": caption.label, "mapping": "unmapped",
                "lines": None, "pages": [], "fragments": [], "figure_adjacent": None, "table_rows_attached": None,
            }
            records.append(record)
            name = caption.label or f"{caption.kind} caption {caption.index}"
            target = _normal(caption.text)
            matches = [match for start in range(len(lines)) if (match := _match_from(lines, start, target))]
            if caption.stacked_math:
                record["mapping"] = "stacked-math"
                add("unverified", "mapping", f"{name}: lines cannot be counted reliably with stacked math", record)
                continue
            if caption.numbered_by_list:
                add("unverified", "mapping", f"{name}: list numbering generates a label that cannot be mapped", record)
                continue
            if len(matches) != 1:
                reason = "its text was not found" if not matches else "its text occurs more than once"
                record["mapping"] = "ambiguous" if matches else "unmapped"
                add("unverified", "mapping", f"{name}: cannot map to the rendered PDF, {reason}", record)
                continue
            found = [lines[index] for index in matches[0]]
            starts[caption.index], ends[caption.index] = found[0], found[-1]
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
                if caption.follows is None:
                    table_checks.append((caption, found, section, record, name))
            elif policy.keep_with_figure and caption.follows is not None:
                last = ends.get(caption.follows)
                if last is None:
                    add("unverified", "figure_mapping", f"{name}: the caption it continues was not mapped", record)
                    continue
                adjacent = found[0].page == last.page and -2.0 <= found[0].y0 - last.y1 <= _ADJACENT_GAP
                record["figure_adjacent"] = adjacent
                if not adjacent:
                    add("failed", "figure_detached", f"{name}: caption is not next to the caption it continues", record)
            elif policy.keep_with_figure:
                places = [_figure_place(images, index, drawings, section) for index, _ in caption.drawings]
                if not places or any(place is None for place in places):
                    add("unverified", "figure_mapping", f"{name}: its figure could not be located in the PDF", record)
                    continue
                figure_pages = sorted({page for page, _ in places})
                x0, y0 = (min(box[i] for _, box in places) for i in (0, 1))
                x1, y1 = (max(box[i] for _, box in places) for i in (2, 3))
                adjacent = len(figure_pages) == 1 and any(
                    line.page == figure_pages[0]
                    and -2.0 <= max(line.y0 - y1, y0 - line.y1) <= _ADJACENT_GAP
                    and (section.columns == 1 or _columns(x0, x1, section) & _columns(line.x0, line.x1, section))
                    for line in (found[0], found[-1])
                )
                record.update(figure_adjacent=adjacent, figure_page=figure_pages[0], figure_pages=figure_pages)
                if not adjacent:
                    add("failed", "figure_detached",
                        f"{name}: caption is not next to its figure (pages {figure_pages})", record)
        for caption, found, section, record, name in table_checks:
            # Continuation paragraphs (a translation) belong to the caption.
            last, tail = caption.index, found
            for other in captions:
                if other.follows == last and other.index in ends:
                    last, tail = other.index, [found[0], ends[other.index]]
            _check_table(caption, tail, pieces, section, document, record, name, add, chained=last != caption.index)
        pages = len(document)
        if policy.near_empty_page_fraction is not None:
            for number, used in _near_empty_pages(
                document, lines, sections[-1], forced, policy.near_empty_page_fraction, _running_art(Path(docx)),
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
    _open_docx(docx)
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


def _scale_fallback(container: Any, scale: float) -> None:
    """Scale the VML fallback that accompanies a drawing in AlternateContent."""

    compatibility = "{http://schemas.openxmlformats.org/markup-compatibility/2006}"
    node = container
    while node is not None and node.tag != f"{compatibility}AlternateContent":
        node = node.getparent()
    if node is None:
        return
    for fallback in node.findall(f"{compatibility}Fallback"):
        for shape in fallback.iter("{urn:schemas-microsoft-com:vml}*"):
            if shape.get("style"):
                shape.set("style", re.sub(
                    r"(?<![\w-])(width|height):\s*([\d.]+)",
                    lambda match: f"{match[1]}:{float(match[2]) * scale:.2f}", shape.get("style"),
                ))


def _apply_controls(source: Path, output: Path, policy: CaptionPolicy, scales: Mapping[int, float]) -> list[str]:
    """Write *output* with keep controls, and drawings scaled by DOCX drawing index."""

    from docx import Document
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from docx.text.paragraph import Paragraph

    captions = _read_docx(source)[0]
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
        if caption.follows is not None and (policy.keep_with_figure or caption.kind == "table"):
            keep(blocks[captions[caption.follows - 1].position], following=True)
            if caption.kind == "table":
                after = next((b for b in blocks[caption.position + 1:] if b.tag == qn("w:tbl") or _element_text(b).strip()), None)
                if after is not None and after.tag == qn("w:tbl"):
                    keep(paragraph, following=True)
        if caption.kind == "figure" and policy.keep_with_figure and caption.drawings:
            positions = [caption.position, *(at for _, at in caption.drawings)]
            for block in blocks[min(positions):max(positions)]:
                for item in block.iter(qn("w:p")):
                    keep(item, following=True)
            if min(positions) != max(positions):
                actions.append(f"{name}: keep figure and caption on one page")
        if caption.table_position is not None and caption.table_position < caption.position:
            for row in blocks[caption.table_position].findall(qn("w:tr"))[-1:]:
                for item in row.iter(qn("w:p")):
                    keep(item, following=True)
            actions.append(f"{name}: keep the last table row with its caption")
        elif caption.table_position is not None:
            keep(paragraph, following=True)
            rows = blocks[caption.table_position].findall(qn("w:tr"))
            if not rows:
                continue
            for row in rows[:2]:
                properties = row.get_or_add_trPr()
                if properties.find(qn("w:cantSplit")) is None:
                    item = OxmlElement("w:cantSplit")
                    # Revision marks close CT_TrPr, so go in front of them.
                    mark = next((child for child in properties if child.tag in {
                        qn("w:ins"), qn("w:del"), qn("w:trPrChange")}), None)
                    properties.append(item) if mark is None else mark.addprevious(item)
            # The first row stays with the second, and the last two rows stay
            # together; every other row may break, so long tables still flow.
            for row in [*rows[:1], *rows[-2:-1]]:
                for item in row.iter(qn("w:p")):
                    keep(item, following=True)
            actions.append(f"{name}: keep caption with the first table rows")
    extents = [extent for block in blocks for extent in block.iter(qn("wp:extent"))]
    for index, scale in scales.items():
        extent = extents[index]
        old = extent.get("cx"), extent.get("cy")
        new = tuple(str(int(int(value) * scale)) for value in old)
        container = extent.getparent()
        extent.set("cx", new[0])
        extent.set("cy", new[1])
        for inner in container.iter(qn("a:ext")):
            if inner.get("cx") is None or not all(
                abs(int(inner.get(key)) - int(value)) <= max(2, int(value) // 100)
                for key, value in zip(("cx", "cy"), old)
            ):
                continue
            for key in ("cx", "cy"):
                inner.set(key, str(int(int(inner.get(key)) * scale)))
        _scale_fallback(container, scale)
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
    if source.resolve() == output.resolve() or (output.exists() and os.path.samefile(source, output)):
        raise ValueError("caption layout output must differ from its input")
    _open_docx(source)
    output.parent.mkdir(parents=True, exist_ok=True)
    actions = _apply_controls(source, output, policy, {})
    report = caption_gate(output, policy, engine=engine)
    captions, drawings, _, _ = _read_docx(source)
    sections, owner, _ = _layout_facts(source)
    scales: dict[int, float] = {}
    blocked: list[tuple[str, float]] = []
    # Only a figure the first render shows as detached or split is resized.
    broken = {
        item["details"].get("caption") for item in report["findings"]
        if item["code"] in {"caption.figure_detached", "caption.page_split"}
    } if policy.keep_with_figure else set()
    for caption, record in zip(captions, report["captions"]):
        if caption.index not in broken:
            continue
        if caption.kind != "figure" or not caption.drawings or not record.get("fragments"):
            continue
        height = sum(item["bbox"][3] - item["bbox"][1] for item in record["fragments"])
        room = sections[owner[caption.position]].height * 0.97 - height * 1.2 - 14
        # Panels in one paragraph sit side by side; paragraphs stack.
        stacked: dict[int, float] = {}
        for index, at in caption.drawings:
            stacked[at] = max(stacked.get(at, 0.0), drawings[index].height)
        tall = sum(stacked.values())
        if tall <= room:
            continue
        scale = room / tall
        if scale >= policy.min_figure_scale:
            scales.update({index: scale for index, _ in caption.drawings})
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
        diagnostics=tuple(_diagnostics(report, artifact.id, sha256_file(output), strict)),
        provenance={"input_sha256": source.sha256},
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
