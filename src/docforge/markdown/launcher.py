"""Project-agnostic Markdown block parser and DOCX renderer."""

from __future__ import annotations

import copy
import re
import tempfile
import time
import warnings
import zipfile
from io import BytesIO
from pathlib import Path
from typing import Iterable

from docx import Document
from docx.document import Document as DocumentType
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Inches, Pt, RGBColor

import lxml.etree as etree

from .blocks import Block, SectionSource
from .inline import is_caption, is_filename_alt, key as inline_key, render as render_inline
from .table_layout import grouping_is_auto, layout_directive, split_caption_markers, with_layout_options
from .table_notes import (
    LEGACY_BRACKET_NOTE_RE,
    TABLE_NOTE_DIAGNOSTIC_POLICIES,
    TABLE_NOTE_DIRECTIVE_RE,
    TABLE_NOTE_ESCAPE_RE,
    TABLE_NOTE_MODES,
    apply_table_note_diagnostics,
    associate_table_notes,
    diagnose_table_notes,
    extract_note_label,
)
from ..tex.tokenize import tokenize_tex
from ..word_graphics import FigureSizes, fit_figure_size

__all__ = [
    "Block",
    "SectionSource",
    "parse_markdown",
    "add_block",
    "add_heading",
    "add_body_paragraph",
    "add_list_paragraph",
    "add_code_block",
    "add_equation",
    "add_table_caption",
    "add_quote",
    "add_image",
    "add_separator",
    "add_table",
    "add_table_foot",
    "setup_styles",
    "make_empty_doc",
    "override_document_fonts",
]

TABLE_SEPARATOR_RE = re.compile(r"^\s*:?-{3,}:?\s*$")
ORDERED_RE = re.compile(r"^(\s*)(\d+)\.\s+(.*)$")
BULLET_RE = re.compile(r"^(\s*)[-*+]\s+(.*)$")
HEADING_RE = re.compile(r"^(#{1,6})\s+(.*)$")
REFERENCE_RE = re.compile(r"^\[(\d+)\]\s+(.*)$")
TABLE_CAPTION_RE = re.compile(r"^Table\s*:\s*(.+)$", re.IGNORECASE)
NUMBERED_TABLE_CAPTION_RE = re.compile(
    r"^(?P<label>Table\s+[A-Za-z]*\d+)(?P<punct>[.:])(?P<gap>\s*)(?P<body>.*)$",
    re.IGNORECASE,
)
LEADING_TABLE_NUMBER_RE = re.compile(
    r"^(?P<label>Table\s+[A-Za-z]*\d+)\b",
    re.IGNORECASE,
)
IMAGE_RE = re.compile(r"^!\[(?P<caption>[^\]]*)\]\((?P<path>[^)]+)\)$")
TABLE_LAYOUT_ESCAPE_RE = re.compile(r"(?i)^\\table\s+(?:span|grouping|widths)\s*:")
COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
BANG_COMMENT_RE = re.compile(r"^[!！](?:\s+|$)")
XML_SPACE = "{http://www.w3.org/XML/1998/namespace}space"
MATH = "{http://schemas.openxmlformats.org/officeDocument/2006/math}"

# Unicode script ⇄ plain-text maps used when transferring Word runs.
UNICODE_SUBSCRIPT_MAP = str.maketrans(
    "₀₁₂₃₄₅₆₇₈₉₊₋₌₍₎ₐₑₕᵢⱼₖₗₘₙₒₚᵣₛₜₓₔ",
    "0123456789+-=()aehijklmnoprstxə",
)
UNICODE_SUPERSCRIPT_MAP = str.maketrans(
    "⁰¹²³⁴⁵⁶⁷⁸⁹⁺⁻⁼⁽⁾ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖʳˢᵗᵘᵛʷˣʸᶻᴬᴮᴰᴱᴳᴴᴵᴶᴷᴸᴹᴺᴼᴾᴿᵀᵁⱽᵂ",
    "0123456789+-=()abcdefghijklmnoprstuvwxyzABDEGHIJKLMNOPRTUVW",
)
# Word chemical formulae use the en dash for a superscript negative charge.
UNICODE_SUPERSCRIPT_MAP[ord("⁻")] = ord("–")
UNICODE_SCRIPT_CHARS = frozenset(
    chr(codepoint) for codepoint in (*UNICODE_SUBSCRIPT_MAP.keys(), *UNICODE_SUPERSCRIPT_MAP.keys())
)
EN_DASH_ENTITY_RE = re.compile(r"&(?:ndash|#8211|#x0*2013);", re.IGNORECASE)
BOND_HYPHEN_RE = re.compile(r"(?<![A-Za-z])([A-Z][a-z]?)-([A-Z][a-z]?)(?=(?:[0-9]|[\s,.;:)\]/]|$))")


# ── parsing ────────────────────────────────────────────────────────────────


def normalize_text(value: str) -> str:
    return inline_key(value).rstrip("：:")


# A figure or table reference that follows a closing parenthesis joins that
# group: "($\\eta^2 = 0.12$) (Figure 2b)" -> one pair. Other following
# groups, such as "(PDF)", stay separate.
_ADJACENT_PARENTHETICAL_RE = re.compile(
    r"\(([^()\n]+)\)[ \t]+\(((?:Figures?|Figs?\.|Tables?)[^()\n]*)\)"
)


def _merge_adjacent_parentheticals(value: str) -> str:
    """Fold a parenthetical into the one that immediately precedes it.

    Formula groups such as ``(H2dabco)(NH4)`` have no space and stay separate.
    Groups with anything between them, including a period, also stay separate.
    """

    previous = None
    while previous != value:
        previous = value
        value = _ADJACENT_PARENTHETICAL_RE.sub(r"(\1, \2)", value)
    return value


def normalize_typography(value: str) -> str:
    """Normalize dash entities and convert em dashes to en dashes."""
    value = EN_DASH_ENTITY_RE.sub("\u2013", value)
    value = value.replace("\u2014", "\u2013")
    value = BOND_HYPHEN_RE.sub(r"\1–\2", value)
    return _merge_adjacent_parentheticals(value)


def _sub_mapped(text: str, origins: list[int], pattern: re.Pattern[str], repl) -> tuple[str, list[int]]:
    """Replace matches and keep each surviving character's index in the original text."""

    pieces: list[str] = []
    mapped: list[int] = []
    cursor = 0
    for match in pattern.finditer(text):
        pieces.append(text[cursor:match.start()])
        mapped.extend(origins[cursor:match.start()])
        replaced = repl(match) if callable(repl) else repl
        anchor = origins[match.start()] if match.start() < len(origins) else 0
        pieces.append(replaced)
        mapped.extend([anchor] * len(replaced))
        cursor = match.end()
    pieces.append(text[cursor:])
    mapped.extend(origins[cursor:])
    return "".join(pieces), mapped


def _normalize_typography_mapped(text: str, origins: list[int]) -> tuple[str, list[int]]:
    text, origins = _sub_mapped(text, origins, EN_DASH_ENTITY_RE, lambda _match: "\u2013")
    mapped_chars = ["\u2013" if char == "\u2014" else char for char in text]
    text = "".join(mapped_chars)
    text, origins = _sub_mapped(
        text, origins, BOND_HYPHEN_RE, lambda match: f"{match.group(1)}\u2013{match.group(2)}",
    )
    while True:
        updated, updated_origins = _sub_mapped(
            text, origins, _ADJACENT_PARENTHETICAL_RE, lambda match: f"({match.group(1)}, {match.group(2)})",
        )
        if updated == text:
            return text, origins
        text, origins = updated, updated_origins


def clean_markdown_mapped(text: str, strip_comments: bool) -> tuple[str, list[int]]:
    """Return ``clean_markdown`` text and each cleaned character's original index.

    Comment removal and newline normalization change line numbers. Callers that
    rewrite the author file use this map instead of a line number in the
    cleaned text.
    """

    origins = list(range(len(text)))
    if strip_comments:
        text, origins = _sub_mapped(text, origins, COMMENT_RE, "")
    text, origins = _sub_mapped(text, origins, re.compile(r"\r\n"), "\n")
    text, origins = _sub_mapped(text, origins, re.compile(r"\r"), "\n")
    return _normalize_typography_mapped(text, origins)


def clean_markdown(text: str, strip_comments: bool) -> str:
    text, _origins = clean_markdown_mapped(text, strip_comments)
    return text


def split_table_row(line: str) -> tuple[str, ...]:
    """Split one pipe-table row while respecting inline code and math.

    A plain ``str.split("|")`` changes the table shape when a cell contains a
    literal pipe in a code span (``| `` `a|b` `` |``) or an inline formula
    (``| $p(x|y)$ `` |).  Markdown also permits an escaped ``\\|`` outside
    those spans.  Scan the row once and only treat an unescaped pipe outside
    a delimited span as a column separator.
    """
    value = line.strip()
    # A leading/trailing pipe is table framing, rather than an empty cell.
    start = 1 if value.startswith("|") else 0
    end = len(value) - 1 if value.endswith("|") and len(value) > start else len(value)

    cells: list[str] = []
    current: list[str] = []
    code_delimiter: str | None = None
    math_delimiter: str | None = None
    index = start
    while index < end:
        character = value[index]
        # A pipe/backtick/dollar preceded by an odd number of backslashes
        # is literal.  Keep the source spelling for the renderer.
        backslashes = 0
        probe = index - 1
        while probe >= start and value[probe] == "\\":
            backslashes += 1
            probe -= 1
        escaped = backslashes % 2 == 1

        if character == "`" and not escaped and math_delimiter is None:
            run_end = index + 1
            while run_end < end and value[run_end] == "`":
                run_end += 1
            delimiter = value[index:run_end]
            if code_delimiter is None:
                code_delimiter = delimiter
            elif delimiter == code_delimiter:
                code_delimiter = None
            current.append(delimiter)
            index = run_end
            continue

        if character == "$" and not escaped and code_delimiter is None:
            run_end = index + 1
            while run_end < end and value[run_end] == "$":
                run_end += 1
            delimiter = value[index:run_end]
            if math_delimiter is None:
                math_delimiter = delimiter
            elif delimiter == math_delimiter:
                math_delimiter = None
            current.append(delimiter)
            index = run_end
            continue

        if character == "|" and code_delimiter is None and math_delimiter is None:
            if escaped:
                # The backslash protects a literal pipe from changing the
                # table shape.  It is Markdown syntax, not cell content, so
                # remove it before the cell reaches the DOCX renderer.
                if current and current[-1] == "\\":
                    current.pop()
                current.append("|")
            else:
                cells.append("".join(current).strip())
                current = []
        else:
            current.append(character)
        index += 1
    cells.append("".join(current).strip())
    return tuple(cells)


def is_table_start(lines: list[str], index: int) -> bool:
    if index + 1 >= len(lines):
        return False
    first = lines[index].strip()
    second = lines[index + 1].strip()
    if not (first.startswith("|") and first.endswith("|") and second.startswith("|") and second.endswith("|")):
        return False
    return all(TABLE_SEPARATOR_RE.match(cell) for cell in split_table_row(second))


def _table_alignments(separator: tuple[str, ...]) -> tuple[str, ...]:
    """Translate explicit pipe-table delimiters into column alignment names."""
    result = []
    for cell in separator:
        cell = cell.strip()
        if cell.startswith(":") and cell.endswith(":"):
            result.append("center")
        elif cell.startswith(":"):
            result.append("left")
        elif cell.endswith(":"):
            result.append("right")
        else:
            result.append("")
    return tuple(result)


def _explicit_table_label(block: Block) -> str:
    return dict(block.options).get("caption_label", "") if block.kind == "table_caption" else ""


def _table_label_key(label: str) -> str:
    return " ".join(label.split()).casefold()


def _reserved_table_labels(blocks: Iterable[Block]) -> set[str]:
    labels = [_table_label_key(_explicit_table_label(block)) for block in blocks if _explicit_table_label(block)]
    if len(labels) != len(set(labels)):
        raise ValueError("Duplicate authored table caption label")
    return set(labels)


def _next_table_number(number: int, prefix: str, reserved: set[str]) -> int:
    """Skip labels already supplied by the author in this document.

    A skipped label is a collision between an authored caption and the next
    automatic number. The generated caption moves forward and the collision
    is reported; the caller-supplied prefix is used as written.
    """
    start = number
    while _table_label_key(f"Table {prefix}{number}") in reserved:
        number += 1
    if number != start:
        skipped = ", ".join(f"Table {prefix}{value}" for value in range(start, number))
        warnings.warn(
            "table.number_collision: automatic table caption skipped "
            f"{skipped} because that label is authored",
            UserWarning,
            stacklevel=2,
        )
    return number


def _split_authored_table_caption(visible: str) -> tuple[str, str] | None:
    """Return an authored table label and the remaining caption text."""
    numbered = NUMBERED_TABLE_CAPTION_RE.match(visible)
    if numbered is not None:
        label = " ".join(numbered.group("label").split())
        return label, numbered.group("body").strip()
    leading = LEADING_TABLE_NUMBER_RE.match(visible)
    if leading is None:
        return None
    label = " ".join(leading.group("label").split())
    return label, visible[leading.end():].lstrip(" .:").strip()


def _reject_ambiguous_table_directive(path: Path, line_number: int, body: str) -> None:
    """Fail when ``Table:`` would print a second number in front of an authored one.

    ``Table: Measurements.`` stays automatic. ``Table 5. Measurements.``
    immediately before a table is the explicit authored form. Combining them
    as ``Table: Table 5. ...`` is ambiguous and is rejected instead of
    emitting both numbers.
    """
    split = _split_authored_table_caption(inline_key(body))
    if split is None:
        return
    label, rest = split
    authored = f"{label}. {rest}".rstrip()
    if rest:
        automatic = f"or write 'Table: {rest}' for automatic numbering."
    else:
        automatic = "or remove the authored number and write the caption text after 'Table:'."
    raise ValueError(
        "table.caption_ambiguous: "
        f"{path}:{line_number}: 'Table:' would add an automatic number in front of {label!r}. "
        f"Write {authored!r} immediately before the table to keep that authored number and caption role, "
        f"{automatic}"
    )


def _image_visible_caption(image: Block, following: Block | None) -> tuple[str, bool]:
    """Choose the visible image caption and whether ``following`` was consumed.

    A following caption paragraph is the visible caption. Otherwise a
    descriptive alt text is used. An empty alt, or an alt that is only a
    media filename, is not promoted to a caption.
    """
    if image.kind != "image":
        raise ValueError("image caption resolution requires an image block")
    if following is not None and following.kind in {"paragraph", "toc_text"} and is_caption(following.text):
        return following.text.strip(), True
    alt = image.text.strip()
    if alt and not is_filename_alt(alt):
        return alt, False
    return "", False


def _drawing_description(alt: str, caption: str) -> str:
    """Accessibility text stored on the drawing.

    Authored alt text is preserved when present. An empty alt falls back to
    the visible caption so an image that has a caption still has a description.
    """
    text = alt.strip() or caption.strip()
    return text[:255]


def _set_drawing_description(element, description: str) -> None:
    """Record ``description`` on Word drawing properties when those nodes exist."""
    for name in ("wp:docPr", "pic:cNvPr"):
        for node in element.iter(qn(name)):
            node.set("descr", description)


def _looks_like_table_row(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("|") and stripped.endswith("|") and stripped.count("|") >= 2


def _has_unescaped_display_delimiter(line: str) -> bool:
    """Return whether ``line`` contains ``$$`` outside code or escapes."""
    index = 0
    code_fence: str | None = None
    while index < len(line):
        if code_fence is not None:
            if line.startswith(code_fence, index):
                index += len(code_fence)
                code_fence = None
            else:
                index += 1
            continue
        char = line[index]
        if char == "\\":
            # Backslash protects the next dollar (and any other literal).
            index += 2
            continue
        if char == "`":
            end = index
            while end < len(line) and line[end] == "`":
                end += 1
            code_fence = line[index:end]
            index = end
            continue
        if line.startswith("$$", index):
            return True
        index += 1
    return False


def parse_markdown(
    path: Path,
    strip_comments: bool = True,
    *,
    table_notes: str = "legacy",
    table_note_diagnostics: str = "warn",
    text: str | None = None,
    check_placeholders: bool = True,
) -> list[Block]:
    """Parse a Markdown file into the block model (see ``Block``).

    ``text`` replaces the file content (resolved structured captions); image
    paths still resolve beside ``path``.

    ``table_notes`` selects note recognition:

    * ``legacy`` (default): ``Table note:`` / ``Table foot:`` and post-table
      ``[a]`` lines become ``table_foot`` blocks (historical behavior).
    * ``explicit``: only declared ``Table note:`` / ``Table foot:`` lines inside
      an open table association window become notes.  Ordinary ``[a]`` prose
      stays a paragraph.  Prefix a directive with ``\\`` to keep it literal.

    ``Table span:``, ``Table grouping:``, and ``Table widths:`` lines, and the
    same ``key=value`` markers on a table caption, are stored on the caption
    and the following table.  They must be followed by a table.
    """
    if table_notes not in TABLE_NOTE_MODES:
        raise ValueError("table_notes must be one of: legacy, explicit")
    if table_note_diagnostics not in TABLE_NOTE_DIAGNOSTIC_POLICIES:
        raise ValueError("table_note_diagnostics must be one of: warn, error, ignore")
    original = path.read_text(encoding="utf-8-sig") if text is None else text
    if check_placeholders:
        from ..captions import reject_leftover_directives

        # ``path`` may be a confined stand-in that has no ``name``.
        reject_leftover_directives(Path(str(path)).name, original)
    text, origins = clean_markdown_mapped(original, strip_comments)
    lines = text.splitlines()
    line_starts = [0]
    for index, char in enumerate(text):
        if char == "\n":
            line_starts.append(index + 1)
    blocks: list[Block] = []
    paragraph_lines: list[str] = []
    # Association window: a table opens it; consecutive notes keep it open;
    # any other emitted block closes it.  Blank lines do not close it.
    note_window_open = False
    # Layout directives apply to the following caption and table.  Blank lines
    # do not consume them; any other block does.
    pending_layout: dict[str, str] = {}
    pending_layout_line = 0

    def remember_layout(key: str, value: str, line_number: int) -> None:
        nonlocal pending_layout_line
        current = pending_layout.get(key)
        if current is not None and current != value:
            raise ValueError(f"Conflicting table {key} markers in {path}:{line_number}")
        pending_layout[key] = value
        pending_layout_line = line_number

    def ensure_layout_consumed() -> None:
        if pending_layout:
            raise ValueError(
                f"Table layout directive is not followed by a table in {path}:{pending_layout_line}"
            )

    def caption_layout_options(extra: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
        mapping = dict(extra)
        mapping.update(pending_layout)
        return tuple(sorted(mapping.items()))

    def flush_paragraph() -> None:
        nonlocal paragraph_lines, note_window_open
        if paragraph_lines:
            joined = " ".join(line.strip() for line in paragraph_lines if line.strip()).strip()
            if joined:
                ensure_layout_consumed()
                blocks.append(Block("paragraph", joined))
                note_window_open = False
            paragraph_lines = []

    def emit(block: Block) -> None:
        nonlocal note_window_open
        if block.kind not in {"table", "table_caption"}:
            ensure_layout_consumed()
        blocks.append(block)
        if block.kind in {"table", "table_foot"}:
            note_window_open = True
        else:
            note_window_open = False

    i = 0
    while i < len(lines):
        line = lines[i]
        stripped = line.strip()
        if not stripped:
            flush_paragraph()
            i += 1
            continue
        if BANG_COMMENT_RE.match(stripped) and not stripped.startswith("!["):
            flush_paragraph()
            if not strip_comments:
                emit(Block("paragraph", f"[TODO: {stripped[1:].strip()}]"))
            i += 1
            continue
        heading = HEADING_RE.match(stripped)
        if heading:
            flush_paragraph()
            emit(Block("heading", heading.group(2).strip(), level=len(heading.group(1))))
            i += 1
            continue
        image = IMAGE_RE.match(stripped)
        if image:
            flush_paragraph()
            image_path = (path.parent / image.group("path").strip()).resolve()
            raw_caption = image.group("caption").strip()
            caption_parts = [part.strip() for part in raw_caption.split("|")]
            options: list[tuple[str, str]] = []
            if len(caption_parts) > 1:
                kept = [caption_parts[0]]
                for part in caption_parts[1:]:
                    if "=" not in part:
                        kept.append(part)
                        continue
                    key, value = (piece.strip() for piece in part.split("=", 1))
                    options.append((key.lower(), value.lower()))
                raw_caption = " | ".join(kept)
            marker = "](" + image.group("path") + ")"
            lead = len(line) - len(line.lstrip())
            local = stripped.find(marker)
            source_span = None
            if local >= 0 and i < len(line_starts):
                cleaned_at = line_starts[i] + lead + local
                last = cleaned_at + len(marker) - 1
                if 0 <= cleaned_at <= last < len(origins):
                    start, end = origins[cleaned_at], origins[last] + 1
                    if original[start:end] == marker:
                        source_span = (start, end)
            image_block = Block(
                "image", text=raw_caption, path=str(image_path), options=tuple(options), source_span=source_span,
            )
            emit(image_block)
            i += 1
            continue
        if stripped.startswith("```"):
            flush_paragraph()
            language = stripped[3:].strip()
            code: list[str] = []
            i += 1
            while i < len(lines) and not lines[i].strip().startswith("```"):
                code.append(lines[i])
                i += 1
            i += 1 if i < len(lines) else 0
            if language.lower() in {"math", "tex", "latex"}:
                emit(Block("equation", " ".join(part.strip() for part in code)))
            elif language.lower() in {"algorithm", "pseudocode"}:
                emit(Block("algorithm", "\n".join(code), language=language))
            else:
                emit(Block("code", "\n".join(code), language=language))
            continue
        if stripped == "$$":
            flush_paragraph()
            equation: list[str] = []
            opening_line = i + 1
            i += 1
            while i < len(lines) and lines[i].strip() != "$$":
                equation.append(lines[i])
                i += 1
            if i >= len(lines):
                raise ValueError(f"Unclosed display equation in {path}:{opening_line}")
            if not any(line.strip() for line in equation):
                raise ValueError(f"Empty display equation in {path}:{opening_line}")
            i += 1
            emit(Block("equation", "\n".join(equation).strip()))
            continue
        if is_table_start(lines, i):
            flush_paragraph()
            header = split_table_row(lines[i])
            separator = split_table_row(lines[i + 1])
            if len(separator) != len(header):
                raise ValueError(
                    f"Malformed Markdown table in {path}:{i + 2}; "
                    f"separator has {len(separator)} cells, expected {len(header)}"
                )
            rows = [header]
            i += 2
            while i < len(lines):
                row = lines[i].strip()
                if not (row.startswith("|") and row.endswith("|")):
                    break
                parsed = split_table_row(row)
                if len(parsed) != len(header):
                    raise ValueError(
                        f"Malformed Markdown table in {path}:{i + 1}; "
                        f"row has {len(parsed)} cells, expected {len(header)}"
                    )
                rows.append(parsed)
                i += 1
            table = with_layout_options(
                Block("table", rows=tuple(rows), alignments=_table_alignments(separator)),
                pending_layout,
            )
            pending_layout.clear()
            emit(table)
            continue
        if _looks_like_table_row(line) and i + 1 < len(lines) and _looks_like_table_row(lines[i + 1]):
            raise ValueError(f"Malformed Markdown table in {path}:{i + 1}; separator row must use at least three hyphens per cell")
        ordered = ORDERED_RE.match(line)
        if ordered:
            flush_paragraph()
            emit(
                Block("ordered", f"{ordered.group(2)}. {ordered.group(3)}", level=len(ordered.group(1)) // 2)
            )
            i += 1
            continue
        bullet = BULLET_RE.match(line)
        if bullet:
            flush_paragraph()
            emit(Block("bullet", bullet.group(2), level=len(bullet.group(1)) // 2))
            i += 1
            continue
        if stripped.startswith(">"):
            flush_paragraph()
            emit(Block("quote", stripped.lstrip("> ")))
            i += 1
            continue
        if stripped in {"---", "***", "___"}:
            flush_paragraph()
            emit(Block("separator"))
            i += 1
            continue
        if REFERENCE_RE.match(stripped):
            flush_paragraph()
            emit(Block("reference", stripped))
            i += 1
            continue
        if re.match(r"(?i)^keywords\s*:", stripped):
            flush_paragraph()
            emit(Block("keywords", stripped))
            i += 1
            continue
        escape = TABLE_NOTE_ESCAPE_RE.match(stripped)
        if escape is not None:
            flush_paragraph()
            # Keep the directive text without the escape backslash.
            emit(Block("paragraph", stripped[1:]))
            i += 1
            continue
        directive = TABLE_NOTE_DIRECTIVE_RE.match(stripped)
        if directive is not None:
            flush_paragraph()
            body = directive.group(1).strip()
            label, _ = extract_note_label(body)
            if table_notes == "explicit" and not note_window_open:
                # Orphan declarations stay ordinary prose so they cannot attach
                # to an unrelated earlier table.
                emit(Block("paragraph", stripped, options=(("table_note_orphan", "true"), ("label", label))))
            else:
                emit(
                    Block(
                        "table_foot",
                        body,
                        options=(
                            ("source", "directive"),
                            ("label", label),
                            ("orphan", "false" if note_window_open else "true"),
                        ),
                    )
                )
            i += 1
            continue
        legacy = LEGACY_BRACKET_NOTE_RE.match(stripped)
        if (
            table_notes == "legacy"
            and legacy is not None
            and note_window_open
            and re.match(r"^\[[a-z]\]\s+", stripped)
        ):
            flush_paragraph()
            emit(
                Block(
                    "table_foot",
                    stripped,
                    options=(("source", "legacy-bracket"), ("label", legacy.group(1))),
                )
            )
            i += 1
            continue
        # A numbered label is a caption only when it directly precedes a
        # table, so prose beginning with "Table 2." stays ordinary prose.
        if TABLE_LAYOUT_ESCAPE_RE.match(stripped):
            flush_paragraph()
            emit(Block("paragraph", stripped[1:]))
            i += 1
            continue
        try:
            layout = layout_directive(stripped)
        except ValueError as exc:
            raise ValueError(f"{exc} in {path}:{i + 1}") from exc
        if layout is not None:
            flush_paragraph()
            remember_layout(layout[0], layout[1], i + 1)
            i += 1
            continue
        numbered_caption = NUMBERED_TABLE_CAPTION_RE.match(stripped)
        if numbered_caption:
            following = i + 1
            while following < len(lines) and not lines[following].strip():
                following += 1
            if is_table_start(lines, following):
                flush_paragraph()
                try:
                    body, markers = split_caption_markers(numbered_caption.group("body").strip())
                except ValueError as exc:
                    raise ValueError(f"{exc} in {path}:{i + 1}") from exc
                for key, value in markers.items():
                    remember_layout(key, value, i + 1)
                options = caption_layout_options((
                    ("caption_label", numbered_caption.group("label")),
                    ("caption_punctuation", numbered_caption.group("punct")),
                    ("caption_gap", numbered_caption.group("gap")),
                ))
                blocks.append(Block("table_caption", body, options=options))
                i += 1
                continue
        table_caption = TABLE_CAPTION_RE.match(stripped)
        if table_caption:
            flush_paragraph()
            try:
                body, markers = split_caption_markers(table_caption.group(1).strip())
            except ValueError as exc:
                raise ValueError(f"{exc} in {path}:{i + 1}") from exc
            _reject_ambiguous_table_directive(path, i + 1, body)
            for key, value in markers.items():
                remember_layout(key, value, i + 1)
            emit(Block("table_caption", body, options=caption_layout_options(())))
            i += 1
            continue
        if _has_unescaped_display_delimiter(line):
            # Display delimiters are structural blocks in this parser.  A
            # doubled delimiter embedded in prose is almost always a damaged
            # display equation; treating its second ``$`` as an inline opener
            # silently eats spaces and produces misleading DOCX text.
            raise ValueError(
                f"Display equation delimiter must occupy its own line in {path}:{i + 1}"
            )
        paragraph_lines.append(line)
        i += 1
    flush_paragraph()
    ensure_layout_consumed()
    associated = associate_table_notes(blocks)
    findings = apply_table_note_diagnostics(
        diagnose_table_notes(associated),
        policy=table_note_diagnostics,
    )
    if findings:
        import warnings

        for item in findings:
            warnings.warn(f"{item.code}: {item.message}", UserWarning, stacklevel=2)
    return associated


def make_empty_doc(*, configure_normal: bool = True) -> DocumentType:
    """A blank A4 document with the Heading/Table Grid styles configured."""
    doc = Document()
    section = doc.sections[0]
    section.page_width = Cm(21.0)
    section.page_height = Cm(29.7)
    section.top_margin = Cm(2.54)
    section.bottom_margin = Cm(2.54)
    section.left_margin = Cm(3.17)
    section.right_margin = Cm(3.17)
    setup_styles(doc, configure_normal=configure_normal)
    return doc


# ── inline rendering ───────────────────────────────────────────────────────


def set_run_vertical_align(run, mode: str) -> None:
    """Set baseline, subscript, or superscript without relying on property absence.

    Word treats a missing ``w:vertAlign`` as inheriting the previous run's
    script position when that run is a single formula delimiter.
    """
    if mode not in {"baseline", "subscript", "superscript"}:
        raise ValueError(f"unsupported vertical align: {mode}")
    r_pr = run._element.get_or_add_rPr()
    align = r_pr.find(qn("w:vertAlign"))
    if align is None:
        align = OxmlElement("w:vertAlign")
        r_pr.append(align)
    align.set(qn("w:val"), mode)


def set_run_font(run, *, chinese: str = "Times New Roman", latin: str = "Times New Roman", size: float = 12.0) -> None:
    run.font.name = latin
    run.font.size = Pt(size)
    run.font.color.rgb = RGBColor(0x00, 0x00, 0x00)
    run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), chinese)


def override_document_fonts(
    doc: DocumentType,
    *,
    latin: str | None = None,
    east_asia: str | None = None,
) -> None:
    """Override fonts without changing run-level semantic formatting."""
    if not latin and not east_asia:
        return
    for paragraph in doc.paragraphs:
        for run in paragraph.runs:
            if run.font.name == "Consolas":
                continue
            r_fonts = run._element.get_or_add_rPr().get_or_add_rFonts()
            if latin:
                run.font.name = latin
                r_fonts.set(qn("w:ascii"), latin)
                r_fonts.set(qn("w:hAnsi"), latin)
                r_fonts.set(qn("w:cs"), latin)
            if east_asia:
                r_fonts.set(qn("w:eastAsia"), east_asia)
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                for paragraph in cell.paragraphs:
                    for run in paragraph.runs:
                        if run.font.name == "Consolas":
                            continue
                        r_fonts = run._element.get_or_add_rPr().get_or_add_rFonts()
                        if latin:
                            run.font.name = latin
                            r_fonts.set(qn("w:ascii"), latin)
                            r_fonts.set(qn("w:hAnsi"), latin)
                            r_fonts.set(qn("w:cs"), latin)
                        if east_asia:
                            r_fonts.set(qn("w:eastAsia"), east_asia)


def set_paragraph_spacing(
    paragraph, *, before: float = 0, after: float = 0, line: float = 1.5
) -> None:
    paragraph.paragraph_format.space_before = Pt(before)
    paragraph.paragraph_format.space_after = Pt(after)
    paragraph.paragraph_format.line_spacing = line


def apply_east_asian_line_break_rules(paragraph) -> None:
    """Keep Chinese closing punctuation off the start of wrapped lines."""
    p_pr = paragraph._p.get_or_add_pPr()
    for tag, value in (("kinsoku", "1"), ("overflowPunct", "1")):
        node = p_pr.find(qn(f"w:{tag}"))
        if node is None:
            node = OxmlElement(f"w:{tag}")
            p_pr.append(node)
        node.set(qn("w:val"), value)


def apply_base_format(paragraph, *, size: float = 12.0, first_indent: bool = False) -> None:
    paragraph.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
    set_paragraph_spacing(paragraph, after=3, line=1.5)
    apply_east_asian_line_break_rules(paragraph)
    if first_indent:
        paragraph.paragraph_format.first_line_indent = Pt(size * 2)
    for run in paragraph.runs:
        if run.font.name != "Consolas":
            set_run_font(run, size=size)


def set_highlight(run, fill: str = "FFF2CC") -> None:
    rpr = run._element.get_or_add_rPr()
    shading = rpr.find(qn("w:shd"))
    if shading is None:
        shading = OxmlElement("w:shd")
        rpr.append(shading)
    shading.set(qn("w:fill"), fill)


def append_inline_omml(
    paragraph, expression: str, *, bold_default: bool = False, size: float = 11.0
) -> None:
    """Append real inline Office Math using the strict math compiler."""
    from ..math.pandoc import latex_to_omml

    compiled = latex_to_omml(expression)
    for math in compiled.findall(MATH + "oMath"):
        paragraph._p.append(copy.deepcopy(math))


def append_inline_math(
    paragraph, expression: str, *, bold_default: bool = False, size: float = 11.0
) -> None:
    r"""Render inline TeX as ordinary Word runs with true script formatting.

    Inline formulae are intentionally not OMML objects.  Variables retain the
    normal italic convention, ``\mathrm`` text and numerals remain upright,
    and ``^``/``_`` become Word ``w:vertAlign`` run properties.  Standalone
    display formulae use :func:`add_equation` and native OMML instead.
    Non-script runs set ``w:vertAlign`` to baseline so a following delimiter
    does not keep the previous subscript position.
    """
    spans = tokenize_tex(f"${expression}$")
    binary_operators = {"+", "–", "=", "<", ">", "≤", "≥", "≠", "≈", "∼", "±", "∓", "→", "⟶", "←", "⟵"}
    normalized_text = [span.text for span in spans]
    for index, span in enumerate(spans):
        if span.superscript or span.subscript:
            continue
        stripped = span.text.strip()
        if stripped not in binary_operators or index == 0 or index + 1 >= len(spans):
            continue
        normalized_text[index - 1] = normalized_text[index - 1].rstrip()
        normalized_text[index] = f" {stripped} "
        normalized_text[index + 1] = normalized_text[index + 1].lstrip()
    for index, span in enumerate(spans):
        text = normalized_text[index]
        if not span.superscript and not span.subscript:
            text = re.sub(r"\s*(→|⟶|←|⟵|≤|≥|≠|≈|∼|±|∓|=|<|>)\s*", r" \1 ", text)
            text = re.sub(r"(?<=[A-Za-z0-9)])\s*([+–])\s*(?=[A-Za-z])", r" \1 ", text)
        run = paragraph.add_run(text)
        run.bold = bold_default or span.bold
        run.italic = span.italic
        set_run_font(run, size=size)
        # Explicit baseline is required. Omitting vertAlign lets Word keep the
        # previous subscript position on a following delimiter such as ")" or "]".
        if span.subscript:
            set_run_vertical_align(run, "subscript")
        elif span.superscript:
            set_run_vertical_align(run, "superscript")
        else:
            set_run_vertical_align(run, "baseline")
        if span.color:
            try:
                run.font.color.rgb = RGBColor.from_string(span.color)
            except ValueError:
                pass


def _render_inline(
    paragraph, text: str, *, bold_default: bool = False, size: float = 11.0
) -> None:
    """Render one inline value with the canonical lossless inline codec."""
    render_inline(
        paragraph,
        normalize_typography(text),
        bold_default=bold_default,
        size=size,
        math_renderer=append_inline_math,
    )


# ── block rendering ────────────────────────────────────────────────────────


def add_heading(doc: DocumentType, text: str, level: int):
    paragraph = doc.add_paragraph()
    word_level = min(level + 1, 9)
    paragraph.style = doc.styles[f"Heading {word_level}"]
    p_pr = paragraph._p.get_or_add_pPr()
    p_style = p_pr.find(qn("w:pStyle"))
    if p_style is None:
        p_style = OxmlElement("w:pStyle")
        p_pr.insert(0, p_style)
    p_style.set(qn("w:val"), doc.styles[f"Heading {word_level}"].style_id)
    outline_level = p_pr.find(qn("w:outlineLvl"))
    if outline_level is None:
        outline_level = OxmlElement("w:outlineLvl")
        p_pr.append(outline_level)
    outline_level.set(qn("w:val"), str(word_level - 1))
    paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    paragraph.paragraph_format.keep_with_next = True
    if level == 1:
        size, before, after = 14.0, 12, 5
    elif level == 2:
        size, before, after = 13.0, 9, 3
    elif level == 3:
        size, before, after = 12.0, 6, 2
    else:
        size, before, after = 11.0, 4, 1
    set_paragraph_spacing(paragraph, before=before, after=after, line=1.2)
    _render_inline(paragraph, text, bold_default=True, size=size)
    for run in paragraph.runs:
        run.bold = True
        run.font.color.rgb = RGBColor(0x00, 0x00, 0x00)
        if run.font.name == "Consolas":
            continue
        if level == 1:
            set_run_font(run, chinese="楷体", latin="Times New Roman", size=size)
        else:
            set_run_font(run, chinese="黑体", latin="Arial", size=size)
    return paragraph


def add_body_paragraph(doc: DocumentType, text: str, *, indent: bool = False):
    paragraph = doc.add_paragraph()
    _render_inline(paragraph, text)
    apply_base_format(paragraph, first_indent=indent)
    if not indent:
        paragraph.paragraph_format.space_after = Pt(6)
    return paragraph


def add_list_paragraph(doc: DocumentType, text: str, level: int, ordered: bool):
    paragraph = doc.add_paragraph()
    prefix = "" if ordered else "• "
    _render_inline(paragraph, prefix + text)
    apply_base_format(paragraph, first_indent=False)
    paragraph.paragraph_format.left_indent = Cm(0.74 + 0.6 * level)
    paragraph.paragraph_format.first_line_indent = Cm(-0.37 if not ordered else 0)
    return paragraph


def add_code_block(doc: DocumentType, text: str) -> None:
    paragraph = doc.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    set_paragraph_spacing(paragraph, before=3, after=3, line=1.0)
    paragraph.paragraph_format.left_indent = Cm(0.5)
    run = paragraph.add_run(text)
    set_run_font(run, chinese="等线", latin="Consolas", size=9)
    set_highlight(run, "F2F2F2")


def add_equation(
    doc: DocumentType,
    text: str,
    *,
    number: int | None = None,
    number_prefix: str = "",
) -> None:
    from ..math import latex_to_omml

    if number is None:
        paragraph = doc.add_paragraph()
    else:
        table = doc.add_table(rows=1, cols=3)
        table.autofit = False
        table.alignment = WD_TABLE_ALIGNMENT.CENTER
        widths = (Inches(0.75), Inches(5), Inches(0.75))
        for column, cell, width in zip(table.columns, table.rows[0].cells, widths):
            column.width = width
            cell.width = width
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
        properties = table._tbl.tblPr
        borders = OxmlElement("w:tblBorders")
        for side in ("top", "bottom", "left", "right", "insideH", "insideV"):
            border = OxmlElement(f"w:{side}")
            border.set(qn("w:val"), "nil")
            borders.append(border)
        properties.append(borders)
        cell_margins = OxmlElement("w:tblCellMar")
        for side in ("top", "bottom", "left", "right"):
            margin = OxmlElement(f"w:{side}")
            margin.set(qn("w:w"), "0")
            margin.set(qn("w:type"), "dxa")
            cell_margins.append(margin)
        properties.append(cell_margins)
        paragraph = table.cell(0, 1).paragraphs[0]
        marker = table.cell(0, 2).paragraphs[0]
        marker.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        marker.paragraph_format.first_line_indent = 0
        set_paragraph_spacing(marker, before=5, after=5, line=1.0)
        run = marker.add_run(f"({number_prefix}{number})")
        set_run_font(run, size=11.0)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    paragraph.paragraph_format.first_line_indent = 0
    set_paragraph_spacing(paragraph, before=5, after=5, line=1.0)
    paragraph._p.append(latex_to_omml(text))


def add_table_caption(
    doc: DocumentType,
    text: str,
    *,
    number: int | None = None,
    number_prefix: str = "",
    authored_label: str = "",
    punctuation: str = ".",
    gap: str = " ",
) -> None:
    paragraph = doc.add_paragraph()
    paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
    set_paragraph_spacing(paragraph, before=3, after=2, line=1.0)
    if authored_label:
        label = authored_label + punctuation + (gap if text else "")
    else:
        label = f"Table {number_prefix}{number}. " if number is not None else "Table. "
    _render_inline(paragraph, label + text, bold_default=False, size=10.0)
    for run in paragraph.runs:
        if run.font.name != "Consolas":
            set_run_font(run, size=10.0)


def add_quote(doc: DocumentType, text: str) -> None:
    paragraph = doc.add_paragraph()
    _render_inline(paragraph, text)
    apply_base_format(paragraph, first_indent=False)
    paragraph.paragraph_format.left_indent = Cm(0.74)
    paragraph.paragraph_format.right_indent = Cm(0.74)
    for run in paragraph.runs:
        run.italic = True


def add_image(
    doc: DocumentType, path: str, caption: str, *, alt: str | None = None, size: tuple[int, int] | None = None,
) -> None:
    """Insert an image and an optional visible caption.

    ``alt`` is the authored accessibility text. When it is omitted, the
    visible caption is also the description, which preserves callers that
    passed only the historical caption argument. An explicit empty alt does
    not invent a description unless ``caption`` is non-empty.
    """
    image_path = Path(path)
    if not image_path.exists():
        raise FileNotFoundError(f"Markdown image does not exist: {image_path}")
    figure = doc.add_paragraph()
    figure.alignment = WD_ALIGN_PARAGRAPH.CENTER
    figure.paragraph_format.keep_with_next = True
    set_paragraph_spacing(figure, before=5, after=2, line=1.0)
    width, height = Cm(14.5), None
    if size is not None:
        section = doc.sections[-1]
        width, height = fit_figure_size(
            size, width=section.page_width - section.left_margin - section.right_margin,
            height=section.page_height - section.top_margin - section.bottom_margin,
        )
    figure.add_run().add_picture(str(image_path), width=width, height=height)
    authored_alt = caption if alt is None else alt
    _set_drawing_description(figure._p, _drawing_description(authored_alt, caption))
    if caption:
        paragraph = doc.add_paragraph()
        paragraph.alignment = WD_ALIGN_PARAGRAPH.CENTER
        paragraph.paragraph_format.keep_with_next = False
        set_paragraph_spacing(paragraph, before=0, after=5, line=1.0)
        _render_inline(paragraph, caption, size=10.0)
        for run in paragraph.runs:
            if run.font.name != "Consolas":
                set_run_font(run, size=10.0)


def add_separator(doc: DocumentType) -> None:
    paragraph = doc.add_paragraph()
    paragraph.paragraph_format.space_before = Pt(2)
    paragraph.paragraph_format.space_after = Pt(2)
    p_pr = paragraph._p.get_or_add_pPr()
    p_bdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "4")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "BFBFBF")
    p_bdr.append(bottom)
    p_pr.append(p_bdr)


def set_cell_text(cell, text: str, bold: bool = False) -> None:
    cell.text = ""
    paragraph = cell.paragraphs[0]
    _render_inline(paragraph, text, bold_default=bold)


def set_cell_margins(cell, top: int = 80, start: int = 80, bottom: int = 80, end: int = 80) -> None:
    tc = cell._tc
    tc_pr = tc.get_or_add_tcPr()
    tc_mar = tc_pr.first_child_found_in("w:tcMar")
    if tc_mar is None:
        tc_mar = OxmlElement("w:tcMar")
        tc_pr.append(tc_mar)
    for margin, value in (("top", top), ("start", start), ("bottom", bottom), ("end", end)):
        node = tc_mar.find(qn(f"w:{margin}"))
        if node is None:
            node = OxmlElement(f"w:{margin}")
            tc_mar.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def set_cell_shading(cell, fill: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shading = tc_pr.find(qn("w:shd"))
    if shading is None:
        shading = OxmlElement("w:shd")
        tc_pr.append(shading)
    shading.set(qn("w:fill"), fill)


def set_table_three_line_borders(table) -> None:
    """Apply a journal-style three-line table with no fill or vertical rules."""
    table_properties = table._tbl.tblPr
    borders = table_properties.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        table_properties.append(borders)
    for side in ("top", "bottom", "left", "right", "insideH", "insideV"):
        node = borders.find(qn(f"w:{side}"))
        if node is None:
            node = OxmlElement(f"w:{side}")
            borders.append(node)
        if side in {"top", "bottom"}:
            node.set(qn("w:val"), "single")
            node.set(qn("w:sz"), "10")
            node.set(qn("w:space"), "0")
            node.set(qn("w:color"), "000000")
        else:
            node.set(qn("w:val"), "nil")
            for attribute in ("sz", "space", "color"):
                node.attrib.pop(qn(f"w:{attribute}"), None)
    if not table.rows:
        return
    for cell in table.rows[0].cells:
        cell_properties = cell._tc.get_or_add_tcPr()
        cell_borders = cell_properties.find(qn("w:tcBorders"))
        if cell_borders is None:
            cell_borders = OxmlElement("w:tcBorders")
            cell_properties.append(cell_borders)
        bottom = cell_borders.find(qn("w:bottom"))
        if bottom is None:
            bottom = OxmlElement("w:bottom")
            cell_borders.append(bottom)
        bottom.set(qn("w:val"), "single")
        bottom.set(qn("w:sz"), "6")
        bottom.set(qn("w:space"), "0")
        bottom.set(qn("w:color"), "000000")


def set_repeat_table_header(row) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    header = OxmlElement("w:tblHeader")
    header.set(qn("w:val"), "true")
    tr_pr.append(header)


def _merge_repeated_table_cells(table, rows: tuple[tuple[str, ...], ...]) -> None:
    """Merge repeated labels only in semantically named grouping columns.

    Pipe tables cannot express row spans. Repeated measurements in data
    columns must therefore stay visible in each source row.
    """
    if len(rows) < 3:
        return
    width = max(len(row) for row in rows)
    from ..tables import is_grouping_column

    for col in range(width):
        if not is_grouping_column(rows[0][col] if col < len(rows[0]) else ""):
            continue
        start = 1  # header row is never merged
        while start < len(rows):
            value = rows[start][col] if col < len(rows[start]) else ""
            if not value:
                start += 1
                continue
            end = start + 1
            while end < len(rows):
                candidate = rows[end][col] if col < len(rows[end]) else ""
                if candidate != value:
                    break
                end += 1
            if end - start > 1:
                top = table.cell(start, col)
                top_pr = top._tc.get_or_add_tcPr()
                marker = top_pr.find(qn("w:vMerge"))
                if marker is None:
                    marker = OxmlElement("w:vMerge")
                    top_pr.append(marker)
                marker.set(qn("w:val"), "restart")
                for row_index in range(start + 1, end):
                    cell = table.cell(row_index, col)
                    cell.text = ""
                    cell_pr = cell._tc.get_or_add_tcPr()
                    marker = cell_pr.find(qn("w:vMerge"))
                    if marker is None:
                        marker = OxmlElement("w:vMerge")
                        cell_pr.append(marker)
                    marker.set(qn("w:val"), "continue")
            start = end


def add_table(
    doc: DocumentType,
    rows: tuple[tuple[str, ...], ...],
    *,
    alignments: tuple[str, ...] = (),
    trailing_blank: bool = True,
    keep_with_next: bool = False,
    grouping: bool = True,
) -> None:
    if not rows:
        return
    width = max(len(row) for row in rows)
    table = doc.add_table(rows=len(rows), cols=width)
    table.style = "Table Grid"
    table.autofit = True
    for row_index, row_data in enumerate(rows):
        row = table.rows[row_index]
        for col_index in range(width):
            value = row_data[col_index] if col_index < len(row_data) else ""
            set_cell_text(row.cells[col_index], value, bold=row_index == 0)
            set_cell_margins(row.cells[col_index])
            for paragraph in row.cells[col_index].paragraphs:
                explicit = alignments[col_index] if col_index < len(alignments) else ""
                paragraph.alignment = {
                    "": WD_ALIGN_PARAGRAPH.LEFT,
                    "left": WD_ALIGN_PARAGRAPH.LEFT,
                    "center": WD_ALIGN_PARAGRAPH.CENTER,
                    "right": WD_ALIGN_PARAGRAPH.RIGHT,
                }[explicit]
                set_paragraph_spacing(paragraph, after=0, line=1.05)
                for run in paragraph.runs:
                    if run.font.name != "Consolas":
                        set_run_font(run, size=9.5)
        if row_index == 0:
            set_repeat_table_header(row)
    if grouping:
        _merge_repeated_table_cells(table, rows)
    set_table_three_line_borders(table)
    if keep_with_next and table.rows:
        for paragraph in table.rows[-1].cells[0].paragraphs:
            paragraph.paragraph_format.keep_with_next = True
    if trailing_blank:
        doc.add_paragraph()


def add_table_foot(doc: DocumentType, text: str, *, keep_with_next: bool = False):
    """Render one table note with the standalone TableFoot style."""
    paragraph = doc.add_paragraph()
    style_names = {style.name for style in doc.styles}
    if "TableFoot" in style_names:
        paragraph.style = doc.styles["TableFoot"]
    _render_inline(paragraph, text, size=9.0)
    paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
    paragraph.paragraph_format.space_before = Pt(0)
    paragraph.paragraph_format.space_after = Pt(2)
    paragraph.paragraph_format.left_indent = Cm(0.25)
    paragraph.paragraph_format.first_line_indent = Cm(0)
    if keep_with_next:
        paragraph.paragraph_format.keep_with_next = True
    return paragraph


def add_block(
    doc: DocumentType,
    block: Block,
    *,
    equation_number: int | None = None,
    table_number: int | None = None,
    number_prefix: str = "",
    trailing_blank: bool = True,
    keep_with_next: bool = False,
    table_grouping: str = "auto",
    visible_caption: str | None = None,
    figure_size: tuple[int, int] | None = None,
) -> None:
    if block.kind == "heading":
        add_heading(doc, block.text, block.level)
    elif block.kind in {"paragraph", "keywords"}:
        add_body_paragraph(doc, block.text)
    elif block.kind == "table_foot":
        add_table_foot(doc, block.text, keep_with_next=keep_with_next)
    elif block.kind == "ordered":
        add_list_paragraph(doc, block.text, block.level, ordered=True)
    elif block.kind == "bullet":
        add_list_paragraph(doc, block.text, block.level, ordered=False)
    elif block.kind == "reference":
        add_body_paragraph(doc, block.text, indent=False)
    elif block.kind in {"code", "algorithm"}:
        add_code_block(doc, block.text)
    elif block.kind == "equation":
        add_equation(doc, block.text, number=equation_number, number_prefix=number_prefix)
    elif block.kind == "table_caption":
        options = dict(block.options)
        add_table_caption(
            doc, block.text, number=table_number, number_prefix=number_prefix,
            authored_label=options.get("caption_label", ""),
            punctuation=options.get("caption_punctuation", "."),
            gap=options.get("caption_gap", " "),
        )
    elif block.kind == "table":
        add_table(
            doc,
            block.rows,
            alignments=block.alignments,
            trailing_blank=trailing_blank,
            keep_with_next=keep_with_next,
            grouping=grouping_is_auto(block.options, table_grouping),
        )
    elif block.kind == "quote":
        add_quote(doc, block.text)
    elif block.kind == "image":
        # ``visible_caption=None`` keeps the historical direct-call behavior:
        # the image alt text is the visible caption. Renderers that resolved a
        # following caption pass that string, including an empty string when
        # the alt must not be printed.
        caption = block.text if visible_caption is None else visible_caption
        add_image(doc, block.path, caption, alt=block.text, size=figure_size)
    elif block.kind == "separator":
        add_separator(doc)
    else:
        raise ValueError(f"Unsupported block kind: {block.kind}")


# ── styles ─────────────────────────────────────────────────────────────────


def setup_styles(doc: DocumentType, *, configure_normal: bool = True) -> None:
    normal = doc.styles["Normal"]
    if configure_normal:
        normal.font.name = "Times New Roman"
        normal._element.rPr.rFonts.set(qn("w:eastAsia"), "Times New Roman")
        normal._element.rPr.rFonts.set(qn("w:cs"), "Times New Roman")
        normal.font.size = Pt(12)
        normal.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY
        normal.paragraph_format.line_spacing = 1.5
        normal.paragraph_format.space_after = Pt(3)
    for level in range(1, 10):
        name = f"Heading {level}"
        try:
            style = doc.styles[name]
        except KeyError:
            style = doc.styles.add_style(name, WD_STYLE_TYPE.PARAGRAPH)
            style.base_style = normal
        style.hidden = False
        style.quick_style = True
        style.priority = level
        style.font.color.rgb = RGBColor(0x00, 0x00, 0x00)
        p_pr = style._element.get_or_add_pPr()
        outline_level = p_pr.find(qn("w:outlineLvl"))
        if outline_level is None:
            outline_level = OxmlElement("w:outlineLvl")
            p_pr.append(outline_level)
        outline_level.set(qn("w:val"), str(level - 1))
    if "Table Grid" not in [style.name for style in doc.styles]:
        doc.styles.add_style("Table Grid", WD_STYLE_TYPE.TABLE)
    if "TableFoot" not in [style.name for style in doc.styles]:
        foot = doc.styles.add_style("TableFoot", WD_STYLE_TYPE.PARAGRAPH)
        foot.base_style = normal
        foot.font.name = "Times New Roman"
        foot.font.size = Pt(9)
        foot.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.LEFT
        foot.paragraph_format.space_before = Pt(0)
        foot.paragraph_format.space_after = Pt(2)
        foot.paragraph_format.left_indent = Cm(0.25)


# ── verification helpers (shared by CLI and tests) ─────────────────────────


def verify_navigation_headings(path: Path) -> None:
    """Require every Heading paragraph to retain a valid outline level."""
    document = Document(str(path))
    failures: list[str] = []
    for paragraph in document.paragraphs:
        if not paragraph.style.name.startswith("Heading"):
            continue
        p_pr = paragraph._p.pPr
        revision_properties = p_pr.find(qn("w:rPr")) if p_pr is not None else None
        if revision_properties is not None and revision_properties.find(qn("w:del")) is not None:
            # A deleted heading remains in the all-markup XML as an empty
            # paragraph carrying its former Heading style.  It is absent from
            # the accepted navigation tree and therefore has no outline-level
            # requirement in the final document.
            continue
        match = re.search(r"(\d+)$", paragraph.style.name)
        if match is None:
            failures.append(f"{paragraph.text!r}: unrecognized style {paragraph.style.name!r}")
            continue
        expected = int(match.group(1)) - 1
        outline = p_pr.find(qn("w:outlineLvl")) if p_pr is not None else None
        actual = int(outline.get(qn("w:val"))) if outline is not None else None
        if actual != expected:
            failures.append(
                f"{paragraph.text!r}: {paragraph.style.name} has outline level {actual}; expected {expected}"
            )
    if failures:
        raise RuntimeError("DOCX navigation heading validation failed:\n" + "\n".join(failures[:20]))


def _script_chunks(text: str) -> list[tuple[str, str]]:
    """Return consecutive normal/subscript/superscript chunks with baseline text."""
    chunks: list[tuple[str, str]] = []
    for character in text:
        codepoint = ord(character)
        if codepoint in UNICODE_SUBSCRIPT_MAP:
            mode, value = "subscript", chr(UNICODE_SUBSCRIPT_MAP[codepoint])
        elif codepoint in UNICODE_SUPERSCRIPT_MAP:
            mode, value = "superscript", chr(UNICODE_SUPERSCRIPT_MAP[codepoint])
        else:
            mode, value = "normal", character
        if chunks and chunks[-1][0] == mode:
            chunks[-1] = (mode, chunks[-1][1] + value)
        else:
            chunks.append((mode, value))
    return chunks


def _run_with_child(run_properties, child, mode: str):
    run = etree.Element(qn("w:r"))
    if run_properties is not None:
        properties = copy.deepcopy(run_properties)
        if mode != "normal":
            for marker in properties.findall(qn("w:vertAlign")):
                properties.remove(marker)
            marker = etree.SubElement(properties, qn("w:vertAlign"))
            marker.set(qn("w:val"), mode)
        run.append(properties)
    elif mode != "normal":
        properties = etree.SubElement(run, qn("w:rPr"))
        marker = etree.SubElement(properties, qn("w:vertAlign"))
        marker.set(qn("w:val"), mode)
    run.append(child)
    return run


def convert_unicode_scripts_in_docx(path: Path) -> dict[str, int]:
    """Convert Unicode script glyphs throughout a DOCX package atomically."""
    totals = {"subscript": 0, "superscript": 0}
    with zipfile.ZipFile(path) as source:
        entries = [(info, source.read(info.filename)) for info in source.infolist()]
    temporary_name = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=f".{path.stem}-scripts-",
            suffix=".docx",
            dir=path.parent,
            delete=False,
        ) as temporary:
            temporary_name = Path(temporary.name)
        with zipfile.ZipFile(temporary_name, "w") as target:
            for info, payload in entries:
                if info.filename.startswith("word/") and info.filename.endswith(".xml"):
                    root = etree.fromstring(payload)
                    converted = _convert_unicode_scripts_in_xml(root)
                    for mode in totals:
                        totals[mode] += converted[mode]
                    payload = etree.tostring(
                        root, xml_declaration=True, encoding="UTF-8", standalone=True
                    )
                target.writestr(info, payload)
        for attempt in range(10):
            try:
                temporary_name.replace(path)
                break
            except PermissionError:
                if attempt == 9:
                    raise
                time.sleep(0.5)
    except PermissionError as exc:
        raise PermissionError(
            f"Cannot update script formatting because the DOCX is open or locked: {path}"
        ) from exc
    finally:
        if temporary_name is not None and temporary_name.exists():
            temporary_name.unlink()
    return totals


def _convert_unicode_scripts_in_xml(root) -> dict[str, int]:
    """Replace Unicode script glyphs in Word runs with true run formatting."""
    counts = {"subscript": 0, "superscript": 0}
    text_tags = {qn("w:t"), qn("w:delText")}
    for run in list(root.iter(qn("w:r"))):
        text_nodes = [child for child in run if child.tag in text_tags]
        if not any(any(character in UNICODE_SCRIPT_CHARS for character in (node.text or "")) for node in text_nodes):
            continue
        parent = run.getparent()
        if parent is None:
            continue
        run_properties = run.find(qn("w:rPr"))
        replacements = []
        for child in run:
            if child.tag == qn("w:rPr"):
                continue
            if child.tag not in text_tags:
                replacements.append(_run_with_child(run_properties, copy.deepcopy(child), "normal"))
                continue
            original = child.text or ""
            for mode, value in _script_chunks(original):
                text_node = copy.deepcopy(child)
                text_node.text = value
                if value[:1].isspace() or value[-1:].isspace():
                    text_node.set(XML_SPACE, "preserve")
                replacements.append(_run_with_child(run_properties, text_node, mode))
                if mode != "normal":
                    counts[mode] += len(value)
        position = parent.index(run)
        parent.remove(run)
        for replacement in replacements:
            parent.insert(position, replacement)
            position += 1
    # Reviewed baselines may already contain superscript ASCII hyphens from an
    # earlier conversion.  Normalize those runs across both final and redline text.
    for run in root.iter(qn("w:r")):
        properties = run.find(qn("w:rPr"))
        marker = properties.find(qn("w:vertAlign")) if properties is not None else None
        if marker is None or marker.get(qn("w:val")) != "superscript":
            continue
        for child in run:
            if child.tag in text_tags and child.text:
                child.text = child.text.replace("-", "–")
    return counts


def document_contains_em_dash(doc: DocumentType) -> bool:
    for part in doc.part.package.parts:
        element = getattr(part, "_element", None)
        if element is None:
            continue
        for tag in ("w:t", "m:t"):
            if any("\u2014" in (node.text or "") for node in element.iter(qn(tag))):
                return True
    return False


def document_contains_hyphenated_numeric_range(doc: DocumentType) -> bool:
    pattern = re.compile(r"\[[0-9]+-[0-9]+(?:,[0-9]+)?\]|\b(?:19|20)[0-9]{2}-(?:19|20)[0-9]{2}(?=年)")
    for part in doc.part.package.parts:
        element = getattr(part, "_element", None)
        if element is None:
            continue
        for tag in ("w:t", "m:t"):
            if any(pattern.search(node.text or "") for node in element.iter(qn(tag))):
                return True
    return False


def verify_image_relationships(path: Path) -> None:
    """Require every image relationship in the saved package to resolve."""
    check = Document(str(path))
    for blip in check._element.iter(qn("a:blip")):
        rid = blip.get(qn("r:embed"))
        relationship = check.part.rels.get(rid) if rid else None
        if relationship is None or relationship.reltype != RT.IMAGE:
            raise RuntimeError(f"Generated DOCX contains an unresolved image relationship: {rid}")


def verify_hyperlink_relationships(path: Path) -> None:
    """Require every external hyperlink in the saved package to resolve."""
    check = Document(str(path))
    for link in check._element.iter(qn("w:hyperlink")):
        rid = link.get(qn("r:id"))
        if not rid:
            continue
        relationship = check.part.rels.get(rid)
        if relationship is None or relationship.reltype != RT.HYPERLINK:
            raise RuntimeError(f"Generated DOCX contains an unresolved hyperlink relationship: {rid}")


def render_blocks_to_doc(
    blocks: Iterable[Block],
    *,
    title: str = "",
    equation_start: int = 1,
    number_prefix: str = "",
    heading_before: float | None = None,
    font_family: str | None = None,
    east_asia_font: str | None = None,
    standalone_style: str = "legacy",
    table_grouping: str = "auto",
    figure_sizes: FigureSizes | None = None,
) -> DocumentType:
    """Render parsed blocks into a fresh styled document (standalone usage)."""
    if standalone_style not in {"legacy", "manuscript"}:
        raise ValueError("standalone_style must be legacy or manuscript")
    if table_grouping not in {"auto", "off"}:
        raise ValueError("table_grouping must be one of: auto, off")
    blocks = tuple(blocks)
    reserved = _reserved_table_labels(blocks)
    doc = make_empty_doc()
    if title:
        title_paragraph = add_heading(doc, title, 1)
        if standalone_style == "manuscript":
            title_style = doc.styles["Title"]
            title_style.font.color.rgb = RGBColor(0, 0, 0)
            title_style.font.size = Pt(16)
            title_properties = title_style._element.get_or_add_pPr()
            border = title_properties.find(qn("w:pBdr"))
            if border is not None:
                title_properties.remove(border)
            title_paragraph.style = title_style
            outline = title_paragraph._p.pPr.find(qn("w:outlineLvl"))
            if outline is not None:
                title_paragraph._p.pPr.remove(outline)
            for run in title_paragraph.runs:
                run.font.size = Pt(16)
    equation_number = equation_start
    table_number = 1
    block_list = list(blocks)
    index = 0
    while index < len(block_list):
        block = block_list[index]
        step = 1
        visible_caption = None
        if block.kind == "image":
            nxt = block_list[index + 1] if index + 1 < len(block_list) else None
            visible_caption, consumed = _image_visible_caption(block, nxt)
            if consumed:
                step = 2
        if block.kind == "table_caption" and not _explicit_table_label(block):
            table_number = _next_table_number(table_number, number_prefix, reserved)
        following = block_list[index + step] if index + step < len(block_list) else None
        next_is_note = following is not None and following.kind == "table_foot"
        add_block(
            doc,
            block,
            equation_number=equation_number if block.kind == "equation" else None,
            table_number=table_number if block.kind == "table_caption" else None,
            number_prefix=number_prefix,
            trailing_blank=not (block.kind == "table" and next_is_note),
            keep_with_next=(
                (block.kind == "table" and next_is_note)
                or (block.kind == "table_foot" and next_is_note)
            ),
            table_grouping=table_grouping,
            visible_caption=visible_caption,
            figure_size=figure_sizes.get(Path(block.path)) if figure_sizes and block.kind == "image" else None,
        )
        if standalone_style == "manuscript" and block.kind == "heading" and doc.paragraphs:
            paragraph = doc.paragraphs[-1]
            level = max(1, min(block.level, 9))
            paragraph.style = doc.styles[f"Heading {level}"]
            paragraph._p.pPr.find(qn("w:outlineLvl")).set(qn("w:val"), str(level - 1))
            for run in paragraph.runs:
                run.font.size = Pt(14 if level == 1 else 12 if level == 2 else 11)
                run.font.color.rgb = RGBColor(0, 0, 0)
        elif standalone_style == "manuscript" and block.kind in {"paragraph", "keywords", "table_foot", "ordered", "bullet", "reference"} and doc.paragraphs:
            paragraph = doc.paragraphs[-1]
            paragraph.alignment = WD_ALIGN_PARAGRAPH.LEFT
            paragraph.paragraph_format.space_before = Pt(0)
            paragraph.paragraph_format.space_after = Pt(6)
            paragraph.paragraph_format.line_spacing = 1.2
            for run in paragraph.runs:
                if run.font.name != "Consolas":
                    run.font.size = Pt(11)
                    run.font.color.rgb = RGBColor(0, 0, 0)
        if block.kind == "heading" and heading_before is not None and doc.paragraphs:
            doc.paragraphs[-1].paragraph_format.space_before = Pt(max(0, heading_before))
        if block.kind == "equation":
            equation_number += 1
        if block.kind == "table_caption" and not _explicit_table_label(block):
            reserved.add(_table_label_key(f"Table {number_prefix}{table_number}"))
            table_number += 1
        index += step
    latin = font_family or "Times New Roman"
    east_asia = east_asia_font or latin
    normal = doc.styles["Normal"]
    if standalone_style == "manuscript":
        normal.font.size = Pt(11)
        normal.font.color.rgb = RGBColor(0, 0, 0)
        normal.paragraph_format.alignment = WD_ALIGN_PARAGRAPH.LEFT
        normal.paragraph_format.line_spacing = 1.2
        normal.paragraph_format.space_before = Pt(0)
        normal.paragraph_format.space_after = Pt(6)
    normal.font.name = latin
    normal._element.rPr.rFonts.set(qn("w:eastAsia"), east_asia)
    normal._element.rPr.rFonts.set(qn("w:cs"), latin)
    override_document_fonts(doc, latin=latin, east_asia=east_asia)
    return doc


# ── template preservation helpers ──────────────────────────────────────────
#
# These helpers are kept here because they are useful to template workflows
# because any template-driven Markdown→DOCX job needs them: locate a marker
# paragraph, remove a body range, splice in generated content while remapping
# image relationships and heading style IDs, and normalize typography across
# the whole package (including headers/footers).


def replace_paragraph_text_preserve_format(paragraph, text: str) -> None:
    """Replace text while preserving the template paragraph and first-run formatting."""
    runs = paragraph.runs
    if runs:
        runs[0].text = text
        for run in runs[1:]:
            run.text = ""
    else:
        paragraph.add_run(text)


def copy_run_format(source, target) -> None:
    """Copy only direct run formatting from a template run."""
    source_rpr = source._r.rPr
    if source_rpr is not None:
        target._r.insert(0, copy.deepcopy(source_rpr))


def replace_cell_text_preserve_format(cell, text: str) -> None:
    """Fill a retained template cell without rebuilding its paragraph formatting."""
    paragraph = next((p for p in cell.paragraphs if p.runs), cell.paragraphs[0])
    replace_paragraph_text_preserve_format(paragraph, text)
    for extra in cell.paragraphs:
        # python-docx may return a new Paragraph wrapper for the same XML node.
        # Comparing wrapper identity clears the paragraph we just populated.
        if extra._p is paragraph._p:
            continue
        for run in extra.runs:
            run.text = ""


def set_cell_run_font_only(cell, font_name: str) -> None:
    """Set every run font slot in a cell while preserving size and other formatting."""
    for run in cell._tc.iter(qn("w:r")):
        properties = run.find(qn("w:rPr"))
        if properties is None:
            properties = OxmlElement("w:rPr")
            run.insert(0, properties)
        fonts = properties.find(qn("w:rFonts"))
        if fonts is None:
            fonts = OxmlElement("w:rFonts")
            properties.insert(0, fonts)
        for attribute in ("ascii", "hAnsi", "eastAsia", "cs"):
            fonts.set(qn(f"w:{attribute}"), font_name)
        for attribute in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
            fonts.attrib.pop(qn(f"w:{attribute}"), None)


def find_body_index(body, text: str) -> int:
    target = normalize_text(text)
    for index, child in enumerate(body.iterchildren()):
        if child.tag == qn("w:p") and normalize_text(paragraph_text(child)) == target:
            return index
    raise ValueError(f"Could not find template paragraph: {text}")


def paragraph_text(element) -> str:
    return "".join(node.text or "" for node in element.iter(qn("w:t"))).strip()


def find_body_index_after(body, start: int, candidates: tuple[str, ...]) -> int:
    """Find the first retained-section marker after the report body starts."""
    targets = {normalize_text(value) for value in candidates}
    children = list(body.iterchildren())
    for index, child in enumerate(children[start + 1 :], start=start + 1):
        if child.tag == qn("w:p") and normalize_text(paragraph_text(child)) in targets:
            return index
    raise ValueError(f"Could not find a retained-section marker after body index {start}: {candidates}")


def remove_range(body, start: int, end: int) -> None:
    children = list(body.iterchildren())
    for child in children[start:end]:
        body.remove(child)


def remap_image_relationships(element, source: DocumentType, target: DocumentType) -> None:
    """Copy image parts referenced by cloned XML into the target DOCX package."""
    for blip in element.iter(qn("a:blip")):
        old_rid = blip.get(qn("r:embed"))
        if not old_rid:
            continue
        source_rel = source.part.rels.get(old_rid)
        if source_rel is None or source_rel.reltype != RT.IMAGE:
            raise ValueError(f"Generated image has an invalid relationship: {old_rid}")
        new_rid, _ = target.part.get_or_add_image(BytesIO(source_rel.target_part.blob))
        blip.set(qn("r:embed"), new_rid)


def remap_hyperlink_relationships(element, source: DocumentType, target: DocumentType) -> None:
    """Point cloned hyperlinks at the target package's own relationships.

    Inline Markdown is first rendered into a scratch document whose
    relationships do not exist in the assembled package, so each external link
    is re-created against the target part.
    """
    for link in element.iter(qn("w:hyperlink")):
        old_rid = link.get(qn("r:id"))
        if not old_rid:
            continue
        source_rel = source.part.rels.get(old_rid)
        if source_rel is None or source_rel.reltype != RT.HYPERLINK or not source_rel.is_external:
            continue
        link.set(qn("r:id"), target.part.relate_to(source_rel.target_ref, RT.HYPERLINK, is_external=True))


def remap_heading_style_ids(element, target: DocumentType) -> None:
    """Map temporary-document heading IDs onto the reviewed template styles."""
    for paragraph in element.iter(qn("w:p")):
        p_pr = paragraph.find(qn("w:pPr"))
        if p_pr is None:
            continue
        p_style = p_pr.find(qn("w:pStyle"))
        if p_style is None:
            continue
        source_id = p_style.get(qn("w:val"), "")
        match = re.fullmatch(r"Heading(\d+)", source_id)
        if match is None:
            continue
        level = int(match.group(1))
        p_style.set(qn("w:val"), target.styles[f"Heading {level}"].style_id)
        outline = p_pr.find(qn("w:outlineLvl"))
        if outline is None:
            outline = OxmlElement("w:outlineLvl")
            p_pr.append(outline)
        outline.set(qn("w:val"), str(level - 1))


def replace_report_and_resume(
    template: DocumentType,
    generated: DocumentType,
    *,
    start_marker: str,
    end_markers: tuple[str, ...],
) -> None:
    """Splice generated body blocks between marker paragraphs in the template.

    The template body from the paragraph whose text equals ``start_marker``
    up to, but not including, the first later paragraph matching one of
    ``end_markers`` is replaced by the generated body. Both markers are
    required: the template's section labels belong to the caller.
    """
    if not start_marker.strip():
        raise ValueError("start_marker must be a non-empty paragraph text")
    if isinstance(end_markers, str):
        raise TypeError("end_markers must be a sequence of paragraph texts, not a string")
    end_markers = tuple(end_markers)
    if not end_markers:
        raise ValueError("end_markers must contain at least one paragraph text")
    # An empty marker would match ordinary blank paragraphs and truncate the
    # template at the first one, so every marker must be non-empty.
    if not all(isinstance(marker, str) and marker.strip() for marker in end_markers):
        raise ValueError("every end_markers entry must be a non-empty paragraph text")
    body = template._element.body
    start = find_body_index(body, start_marker)
    end = find_body_index_after(body, start, end_markers)
    preserved_end = list(body.iterchildren())[end]
    remove_range(body, start, end)

    insert_index = list(body.iterchildren()).index(preserved_end)
    generated_children = list(generated._element.body.iterchildren())
    for child in generated_children:
        if child.tag == qn("w:sectPr"):
            continue
        clone = copy.deepcopy(child)
        remap_image_relationships(clone, generated, template)
        remap_hyperlink_relationships(clone, generated, template)
        remap_heading_style_ids(clone, template)
        body.insert(insert_index, clone)
        insert_index += 1


def normalize_document_typography(doc: DocumentType) -> None:
    """Normalize generated and preserved template text, including headers/footers."""
    seen: set[int] = set()
    for part in doc.part.package.parts:
        element = getattr(part, "_element", None)
        if element is None or id(element) in seen:
            continue
        seen.add(id(element))
        for tag in ("w:t", "m:t"):
            for node in element.iter(qn(tag)):
                if node.text:
                    node.text = normalize_typography(node.text)


def accept_docx_revisions(path: Path) -> None:
    """Materialize the reviewed document's final view before clean generation."""
    with zipfile.ZipFile(path, "r") as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    discard = {"del", "moveFrom"}
    retain = {"ins", "moveTo"}
    change_history = {
        "rPrChange",
        "pPrChange",
        "sectPrChange",
        "tblPrChange",
        "tblGridChange",
        "trPrChange",
        "tcPrChange",
    }
    property_parents = {"rPr", "pPr", "sectPr", "tblPr", "trPr", "tcPr"}
    for name, payload in list(files.items()):
        if not (name.startswith("word/") and name.endswith(".xml")):
            continue
        try:
            root = etree.fromstring(payload)
        except etree.XMLSyntaxError:
            continue
        changed = False
        for node in list(root.iter()):
            local = etree.QName(node).localname
            parent = node.getparent()
            if parent is None or local not in discard:
                continue
            parent.remove(node)
            changed = True
        for node in list(root.iter()):
            local = etree.QName(node).localname
            parent = node.getparent()
            if parent is None or local not in retain:
                continue
            if etree.QName(parent).localname in property_parents:
                parent.remove(node)
            else:
                position = parent.index(node)
                for child in list(node):
                    node.remove(child)
                    parent.insert(position, child)
                    position += 1
                parent.remove(node)
            changed = True
        for node in list(root.iter()):
            if etree.QName(node).localname not in change_history or node.getparent() is None:
                continue
            node.getparent().remove(node)
            changed = True
        if name == "word/settings.xml":
            for marker in list(root.xpath("//*[local-name()='trackRevisions' or local-name()='revisionView']")):
                if marker.getparent() is not None:
                    marker.getparent().remove(marker)
                    changed = True
        if changed:
            files[name] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)


def remove_docx_comments(path: Path) -> None:
    """Remove review metadata from the clean DOCX package.

    A reviewed baseline can carry modern comment metadata and the setting that
    enables revision tracking.  The clean output must start from the same
    reviewed layout while opening as an ordinary, comment-free document.
    """
    review_parts = {
        "word/comments.xml",
        "word/commentsExtended.xml",
        "word/commentsExtensible.xml",
        "word/commentsIds.xml",
        "word/people.xml",
    }
    comment_tags = {qn("w:commentRangeStart"), qn("w:commentRangeEnd"), qn("w:commentReference")}
    with zipfile.ZipFile(path, "r") as archive:
        files = {name: archive.read(name) for name in archive.namelist() if name not in review_parts}
    for name, payload in list(files.items()):
        if not name.endswith(".xml") and not name.endswith(".rels"):
            continue
        try:
            root = etree.fromstring(payload)
        except etree.XMLSyntaxError:
            continue
        changed = False
        for node in list(root.iter()):
            if node.tag in comment_tags and node.getparent() is not None:
                node.getparent().remove(node)
                changed = True
        for relationship in list(root.xpath("//*[local-name()='Relationship']")):
            rel_type = relationship.get("Type", "").lower()
            target = relationship.get("Target", "").lower()
            if (
                ("comment" in rel_type or rel_type.endswith("/people") or "people.xml" in target)
                and relationship.getparent() is not None
            ):
                relationship.getparent().remove(relationship)
                changed = True
        if name == "[Content_Types].xml":
            for override in list(root.xpath("//*[local-name()='Override']")):
                part_name = override.get("PartName", "").lower()
                if ("comment" in part_name or part_name.endswith("/people.xml")) and override.getparent() is not None:
                    override.getparent().remove(override)
                    changed = True
        if name == "word/settings.xml":
            for marker in list(root.xpath("//*[local-name()='trackRevisions' or local-name()='revisionView']")):
                if marker.getparent() is not None:
                    marker.getparent().remove(marker)
                    changed = True
        if changed:
            files[name] = etree.tostring(root, xml_declaration=True, encoding="UTF-8", standalone=True)
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)


def verify_clean_review_state(path: Path) -> None:
    """Require a clean package with accepted revisions and removed comments."""
    review_parts = {
        "word/comments.xml",
        "word/commentsExtended.xml",
        "word/commentsExtensible.xml",
        "word/commentsIds.xml",
        "word/people.xml",
    }
    revision_names = {
        "ins",
        "del",
        "moveFrom",
        "moveTo",
        "moveFromRangeStart",
        "moveFromRangeEnd",
        "moveToRangeStart",
        "moveToRangeEnd",
        "rPrChange",
        "pPrChange",
        "sectPrChange",
        "tblPrChange",
        "tblGridChange",
        "trPrChange",
        "tcPrChange",
        "cellIns",
        "cellDel",
        "cellMerge",
        "numberingChange",
    }
    review_markers = {"commentRangeStart", "commentRangeEnd", "commentReference", "trackRevisions", "revisionView"}
    with zipfile.ZipFile(path) as archive:
        names = set(archive.namelist())
        retained_parts = sorted(review_parts & names)
        if retained_parts:
            raise RuntimeError(f"Clean DOCX retained review parts: {retained_parts}")
        retained_nodes: list[tuple[str, str]] = []
        for name in names:
            if not (name.startswith("word/") and name.endswith(".xml")):
                continue
            root = etree.fromstring(archive.read(name))
            for node in root.iter():
                local = etree.QName(node).localname
                if local in revision_names or local in review_markers:
                    retained_nodes.append((name, local))
        if retained_nodes:
            raise RuntimeError(f"Clean DOCX retained review nodes: {retained_nodes[:20]}")
