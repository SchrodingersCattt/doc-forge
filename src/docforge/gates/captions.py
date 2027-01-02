"""Opt-in caption layout policy, measured on a rendered PDF.

Captions are located in the DOCX and then mapped, character for character, to
the text lines of the PDF a real renderer wrote from it. Nothing here
estimates a line count from character counts, and nothing changes the
document: no shrinking, truncation or page resizing.

A measurement that cannot be made is ``unverified``, never ``passed``.
"""

from __future__ import annotations

import re
import tempfile
import unicodedata
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any, Mapping

from ..pipeline.models import Diagnostic, StageContext, ValidationReport

VALIDATOR_KIND = "caption-policy"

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

    def __post_init__(self) -> None:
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
        if table:
            if is_table(after):
                found = []
                for row in blocks[after].findall(qn("w:tr"))[:2]:
                    cells = (_element_text(cell).strip() for cell in row.findall(qn("w:tc")))
                    found.append(next((cell for cell in cells if cell), ""))
                rows = tuple(found)
        elif position in owned:
            drawing = owned[position][-1]
        elif before in owned:
            drawing = owned[before][-1]
        elif after in owned:
            drawing = owned[after][0]
        captions.append(_Caption(
            len(captions) + 1, "table" if table else "figure", label[0].strip().rstrip(".:|") if label else "",
            text, properties is not None and properties.find(qn("w:numPr")) is not None, drawing, rows,
        ))
    tables = sum(1 for block in blocks if block.tag == qn("w:tbl"))
    return captions, drawings, tables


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
            record.update(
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
        identity = {"artifact_id": artifact.id}
        diagnostics.append(Diagnostic("info", "caption.measured", f"caption layout {report['status']}: {artifact.id}", details={
            **identity, "artifact_sha256": artifact.sha256, "renderer": report["renderer"], "policy": report["policy"],
            "page_count": report["page_count"], "captions": report["captions"],
        }))
        for finding in report["findings"]:
            severity = "error" if finding["status"] == "failed" or strict else "warning"
            diagnostics.append(Diagnostic(
                severity, finding["code"], finding["message"], details={**identity, **finding["details"]},
            ))
    status = "fail" if "failed" in statuses else "unavailable" if "unverified" in statuses else "pass"
    return ValidationReport(status, tuple(diagnostics))


__all__ = ["VALIDATOR_KIND", "CaptionPolicy", "caption_gate", "measure_captions", "validate_caption_policy"]
