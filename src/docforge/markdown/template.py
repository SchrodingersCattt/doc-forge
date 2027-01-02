"""Template-aware Markdown to DOCX assembly.

This module is project agnostic. A caller supplies Markdown paths, a DOCX
template, optional metadata, and an ordered JSON bibliography.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import shutil
import sys
import tempfile
import uuid
import warnings
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from typing import Callable, Iterable, Mapping, Sequence

from docx import Document
from docx.document import Document as DocumentType
from docx.enum.style import WD_STYLE_TYPE
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.text.paragraph import Paragraph
from lxml import etree
from PIL import Image

from ..bibliography import BibliographyEntry, CitationResolver, format_entry, load_json
from .inline import is_caption, key as inline_key, render as render_inline
from .blocks import Block
from .prototypes import has_clean_direct_bold_run, numbered_bold_prototypes
from ..latex_syntax import CITATION_COMMANDS, split_citation_keys, unsupported_citation_commands
from ..latex_syntax import CITATION_RE as _COMMAND_CITATION_RE
from .citations import (
    CITATION_RE,
    CitationStyle,
    format_citation_labels as _format_citation_labels,
    materialize_citations,
    replace_block_citations as _replace_block_citations,
)
from ..output import _detect_format, validate_output_path
from ..word_graphics import FigureSizes, fit_figure_size
from .table_layout import resolved_table_option
from .launcher import (
    accept_docx_revisions,
    _drawing_description,
    _explicit_table_label,
    _image_visible_caption,
    _next_table_number,
    _reserved_table_labels,
    _set_drawing_description,
    _table_label_key,
    append_inline_math,
    convert_unicode_scripts_in_docx,
    normalize_document_typography,
    parse_markdown,
    remap_hyperlink_relationships,
    remap_image_relationships,
    remove_docx_comments,
    render_blocks_to_doc,
    verify_clean_review_state,
    verify_hyperlink_relationships,
    verify_image_relationships,
    verify_navigation_headings,
)

__all__ = [
    "AssemblyResult",
    "ManuscriptMetadata",
    "assemble_markdown_template",
    "discover_template_styles",
    "_format_bibliography_record",
    "load_bibliography",
    "parse_metadata",
    "checksum_recorded_name",
    "refresh_assembly_sidecars",
    "resolve_recorded_docx",
    "sha256_file",
    "verify_assembly_checksum",
    "verify_template_output",
    "write_assembly_sidecars",
    "CitationResolver",
]

HEADING_RE = re.compile(r"^#\s+(.+?)\s*$")
FORBIDDEN_TOKENS = (
    "[placeholder text]",
    "[title]",
    "[authors]",
    "[abstract]",
    "[section]",
    "[subsection]",
    "[subsubsection]",
    "[citation field]",
    "[acknowledgment]",
)
REL_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"


@dataclass(frozen=True)
class ManuscriptMetadata:
    title: str = ""
    authors: str = ""
    affiliations: str = ""
    contacts: tuple[str, ...] = ()
    acknowledgement: str = ""
    author_contributions: str = ""
    code_availability: str = ""
    data_software_availability: str = ""
    supporting_information: str = ""


@dataclass(frozen=True)
class AssemblyResult:
    output: Path
    title: str
    citation_map: Mapping[str, str | int]
    used_citations: tuple[str, ...]
    reference_keys: tuple[str, ...]
    style_map: Mapping[str, str]
    template_sections_before: int
    template_sections_after: int
    section_geometry: tuple[tuple[int, int, int, int, int, int], ...]
    body_columns_before: int
    body_columns_after: int
    column_layout: str
    figure_span: str
    verification: Mapping[str, object]
    font_family: str | None = None
    east_asia_font: str | None = None
    style_profile: str = "template"
    preserve_metadata_prototypes: bool = False
    preserve_caption_prototypes: bool = False
    line_numbers: str = "template"
    contacts: tuple[str, ...] = ()
    include_title: bool = True
    strip_level_one_headings: bool = False
    heading_before: float | None = None
    section_sources: tuple[int, ...] = ()
    figures: tuple[Mapping[str, object], ...] = ()
    tables: tuple[Mapping[str, object], ...] = ()
    numbering_prefix: str = ""
    bibliography_scope: str = "auto"
    citation_numbering: str = "first-citation"
    bibliography_profile: str = "markdown"
    include_metadata_back_matter: bool = True
    native_toc: bool = False
    end_matter_placement: str = "source"
    inline_math: str = "runs"
    table_notes: str = "legacy"
    table_note_diagnostics: str = "warn"
    table_span: str = "column"
    table_grouping: str = "auto"
    restart_heading_numbering: bool = False
    body_first_line_chars: float | None = None
    page_break_before_h1: bool = False
    body_font_size: float | None = None
    abstract_font_size: float | None = None
    caption_font_size: float | None = None
    reference_font_size: float | None = None
    metadata_style_conflicts: tuple[Mapping[str, object], ...] = ()
    caption_prototype_roles: tuple[str, ...] = ()
    require_author_info: bool = False
    captions: Mapping[str, object] | None = None
    caption_inputs: tuple[Path, tuple[Path, ...], tuple[Path, ...]] | None = None


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _metadata_key(label: str) -> str | None:
    label = re.sub(r"[\s:_-]+", " ", label.strip().lower()).strip()
    return {
        "title": "title",
        "author": "authors",
        "authors": "authors",
        "affiliation": "affiliations",
        "affiliations": "affiliations",
        "acknowledgement": "acknowledgement",
        "acknowledgment": "acknowledgement",
        "acknowledgements": "acknowledgement",
        "acknowledgments": "acknowledgement",
        "author contribution": "author_contributions",
        "author contributions": "author_contributions",
        "author contributions statement": "author_contributions",
        "email": "contacts",
        "emails": "contacts",
        "e mail": "contacts",
        "corresponding email": "contacts",
        "corresponding emails": "contacts",
        "code availability": "code_availability",
        "data and software availability": "data_software_availability",
        "supporting information": "supporting_information",
    }.get(label)


def _join_metadata_prose(lines: list[str]) -> str:
    """Join wrapped lines, and keep a blank line as a paragraph break."""
    paragraphs: list[str] = []
    current: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped:
            current.append(stripped)
        elif current:
            paragraphs.append(" ".join(current))
            current = []
    if current:
        paragraphs.append(" ".join(current))
    return "\n\n".join(paragraphs)


def parse_metadata(path: Path) -> ManuscriptMetadata:
    sections: dict[str, list[str]] = {}
    current: str | None = None
    for line in path.read_text(encoding="utf-8-sig").replace("\r\n", "\n").splitlines():
        match = HEADING_RE.match(line.strip())
        if match:
            current = _metadata_key(match.group(1))
            continue
        if current is not None:
            sections.setdefault(current, []).append(line.strip())
    raw_values = {
        key: [part for part in parts if part]
        for key, parts in sections.items()
    }
    author_lines = raw_values.get("authors", [])
    contact_lines = list(raw_values.get("contacts", []))
    retained_authors = []
    for line in author_lines:
        if "@" in line and line.lstrip("*").strip():
            contact_lines.append(line)
        else:
            retained_authors.append(line)
    if len(contact_lines) > 2:
        raise ValueError("Metadata supports at most two contact email lines")
    return ManuscriptMetadata(
        title=" ".join(raw_values.get("title", [])).strip(),
        authors=" ".join(retained_authors).strip(),
        affiliations=" ".join(raw_values.get("affiliations", [])).strip(),
        contacts=tuple(contact_lines),
        acknowledgement=_join_metadata_prose(sections.get("acknowledgement", [])),
        author_contributions=_join_metadata_prose(sections.get("author_contributions", [])),
        code_availability=_join_metadata_prose(sections.get("code_availability", [])),
        data_software_availability=_join_metadata_prose(sections.get("data_software_availability", [])),
        supporting_information=_join_metadata_prose(sections.get("supporting_information", [])),
    )


def _is_filled_metadata(value: str) -> bool:
    """Treat unresolved optional metadata markers as absent during assembly."""
    return value.strip().upper() not in {"", "TODO", "TBD", "TBA"}


def _append_metadata_paragraphs(nodes: list, template, style_id: str, text: str, *, prototype=None) -> None:
    for paragraph in text.split("\n\n"):
        if paragraph.strip():
            nodes.append(_new_paragraph(template, style_id, paragraph.strip(), prototype=prototype))


def _format_bibliography_record(record: Mapping[str, object], key: str) -> str:
    entry = BibliographyEntry.from_mapping(key, record, source_format="json")
    return format_entry(entry, profile="markdown", label=key)


def load_bibliography(path: Path) -> dict[str, str]:
    return {key: format_entry(entry, profile="markdown", label=key) for key, entry in load_json(path).items()}


def _block_texts(block: Block) -> Iterable[str]:
    if block.text:
        yield block.text
    for row in block.rows:
        yield from row


def _citation_keys(blocks: Iterable[Block]) -> tuple[str, ...]:
    found: list[str] = []
    seen: set[str] = set()
    for block in blocks:
        for text in _block_texts(block):
            for match in CITATION_RE.finditer(text):
                for raw_key in match.group(1).split(","):
                    key = raw_key.strip()
                    if key and key not in seen:
                        seen.add(key)
                        found.append(key)
    return tuple(found)


def _load_citation_base(path: Path) -> dict[str, int]:
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict) or not isinstance(payload.get("citation_map"), dict):
        raise ValueError(f"Citation base must be a docforge manifest with citation_map: {path}")
    result: dict[str, int] = {}
    for key, value in payload["citation_map"].items():
        if not isinstance(key, str) or not isinstance(value, int) or value < 1:
            raise ValueError(f"Citation base contains an invalid mapping: {key!r} -> {value!r}")
        result[key] = value
    return result


_INLINE_CODE_RE = re.compile(r"`[^`]*`")


def _citation_uses(blocks: Iterable[Block]) -> tuple[tuple[str, bool], ...]:
    """``(key, inherited)`` for every citation, in source order, once per pair.

    ``inherited`` is the command's flag in
    :data:`docforge.latex_syntax.CITATION_COMMANDS`: ``True`` for
    ``\\mainref``, ``False`` for ``\\cite`` and ``\\citep``.
    """

    found: dict[tuple[str, bool], None] = {}
    for block in blocks:
        for text in _block_texts(block):
            for match in _COMMAND_CITATION_RE.finditer(text):
                inherited = CITATION_COMMANDS[match.group("command")].inherited
                for key in split_citation_keys(match.group("keys")):
                    found.setdefault((key, inherited), None)
    return tuple(found)


def _reject_unsupported_citations(blocks: Iterable[Block]) -> None:
    """Refuse citation-like commands that template assembly cannot number.

    ``\\citet``, ``\\citep[p.~5]{k}`` and similar would otherwise be
    printed as literal text in the assembled DOCX. Code spans and code or
    equation blocks are literal by intent and are not checked.
    """

    found: dict[str, None] = {}
    for block in blocks:
        if block.kind in {"code", "equation", "opaque"}:
            continue
        for text in _block_texts(block):
            for command in unsupported_citation_commands(_INLINE_CODE_RE.sub("", text)):
                found.setdefault(command, None)
    if found:
        commands = ", ".join("\\" + command for command in found)
        raise ValueError(
            f"Unsupported citation command(s): {commands}; "
            "use \\cite, \\citep, or \\mainref with a braced key list"
        )


def _citation_plan(
    cited: Sequence[tuple[str, bool]], bibliography: Mapping[str, str | BibliographyEntry],
    base: Mapping[str, int] | None, *, numbering: str = "first-citation"
) -> tuple[tuple[str, ...], dict[str, str | int], dict[str, int]]:
    """Reuse main numbers by key and assign independent S labels to new keys."""
    from ..bibliography.resolver import plan_citation_keys

    return plan_citation_keys(
        cited,
        bibliography, base, numbering=numbering,
    )


def _extract_abstract(blocks: Iterable[Block]) -> tuple[str, tuple[Block, ...]]:
    abstract: list[str] = []
    body: list[Block] = []
    collecting = False
    found = False
    for block in blocks:
        is_abstract = (
            block.kind == "heading"
            and block.level == 1
            and block.text.strip().lower() == "abstract"
        )
        if is_abstract and not found:
            collecting = True
            found = True
            continue
        if collecting and block.kind == "heading" and block.level == 1:
            collecting = False
        if block.kind == "keywords":
            body.append(block)
            continue
        if collecting:
            if block.text:
                abstract.append(block.text)
            elif block.rows:
                abstract.extend(" ".join(row) for row in block.rows)
        else:
            body.append(block)
    return " ".join(part.strip() for part in abstract if part.strip()), tuple(body)


def _norm_style(value: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", value.lower())


def _find_style(
    document: DocumentType,
    candidates: Sequence[str],
    *,
    role: str | None = None,
    fallback: str | None = None,
) -> str:
    """Resolve a style name or ID from a template.

    Semantic roles must be explicit.  Falling back to ``Normal`` makes a
    malformed template look valid while silently applying body formatting to
    metadata, captions, or references.  Callers that genuinely need a
    fallback (for example the optional TOC heading) can opt into one.
    """
    # These roles always attach to paragraphs.  Word templates may reuse a
    # candidate name or ID for a list, character, or table style; treating
    # one of those as a paragraph style both changes formatting and makes
    # typography inspection fail (e.g. numbering styles have no font).
    styles = [style for style in document.styles if style.type == WD_STYLE_TYPE.PARAGRAPH]
    by_id = {style.style_id: style for style in styles}
    by_name = {style.name: style for style in styles}
    by_norm = {_norm_style(style.name): style for style in styles}
    for candidate in candidates:
        if candidate in by_id:
            return by_id[candidate].style_id
        if candidate in by_name:
            return by_name[candidate].style_id
        style = by_norm.get(_norm_style(candidate))
        if style is not None:
            return style.style_id
    if fallback is not None:
        if fallback in by_id:
            return by_id[fallback].style_id
        if fallback in by_name:
            return by_name[fallback].style_id
        style = by_norm.get(_norm_style(fallback))
        if style is not None:
            return style.style_id
    tried = ", ".join(candidates)
    label = f" for role '{role}'" if role else ""
    raise ValueError(f"Template is missing a semantic style{label}; tried style IDs/names: {tried}")


def discover_template_styles(
    document: DocumentType,
    *,
    strict: bool = True,
) -> dict[str, str]:
    """Discover the template's semantic paragraph styles.

    The aliases cover the legacy house style names as well as descriptive
    names used by newer templates.  Body, caption, and bibliography roles
    must be present explicitly; silently mapping those roles to ``Normal``
    makes a malformed template appear valid.  Front-matter roles retain the
    historical ``Normal`` fallback for minimal templates.
    """
    candidates = {
        "title": (
            "BBAuthorName", "BB_Author_Name", "BATitle", "BA_Title",
            "Title1", "Title",
        ),
        "authors": ("BBAuthorName", "BB_Author_Name", "Authors", "Author"),
        "affiliations": (
            "FACorrespondingAuthorFootnote",
            "FA_Corresponding_Author_Footnote",
            "Adress", "Address", "BCAuthorAddress", "BC_Author_Address",
        ),
        "abstract_title": ("BDAbstractTitle", "BD_Abstract_Title", "Heading 1", "H1", "1"),
        "abstract": ("BDAbstract", "BD_Abstract", "Abstract"),
        "body": (
            "TAMainText1", "TAMainText", "TA_Main_Text", "P1",
            "MainText", "Main Text", "P1_without_Indendation",
        ),
        "heading_1": ("Heading 1", "H1", "1"),
        "heading_2": ("Heading 2", "H2", "2", "H1"),
        "heading_3": ("Heading 3", "H3", "3", "H1"),
        "caption": ("a4", "FigureCaption", "Caption", "VA_Figure_Caption", "SchemeCaption"),
        "references_heading": (
            "TFReferencesSection", "TF_References_Section",
            "EndNoteBibliographyTitle", "Heading 1", "H1",
        ),
        "reference": (
            "EndNoteBibliography", "EndNote Bibliography", "References",
        ),
    }
    # Metadata can still use Normal for the intentionally minimal templates
    # accepted by the public API.  Content roles remain strict in both modes
    # when a style profile has not supplied an explicit replacement.
    fallback_roles = {"title", "authors", "affiliations", "abstract_title"}
    # Some real templates have no named Heading styles and encode all section
    # levels as numbered bold Normal paragraphs.  Let strict preflight reach
    # the prototype fallback in that case instead of rejecting the template
    # before assembly can inspect its paragraph semantics.
    if numbered_bold_prototypes(document.paragraphs):
        fallback_roles.update({"heading_1", "heading_2", "heading_3", "references_heading"})
    fallback = "Normal"
    resolved = {
        role: _find_style(
            document, options, role=role,
            fallback=fallback if (not strict or role in fallback_roles) else None,
        )
        for role, options in candidates.items()
    }
    optional = {
        "table_caption": (("TableCaption", "Table Caption"), "caption"),
        "table_head": (("TableHead", "Table Head", "Table Header"), "body"),
        "table_body": (("TableBody", "Table Body"), "body"),
        "table_foot": (("TableFoot", "Table Foot", "Table Note"), "body"),
        "keywords": (("Keywords", "Keyword"), "body"),
        "back_matter_heading": (("BackMatterHeading", "Back Matter Heading", "HAcknowledgements"), "heading_1"),
        "back_matter_body": (("BackMatter", "Back Matter", "Acknowledgements", "Acknowledgments"), "body"),
        "toc_text": (("TableOfContentText", "Graphical Abstract", "TOC Text"), "body"),
        "algorithm": (("Algorithm", "Pseudocode"), "body"),
    }
    for role, (aliases, fallback_role) in optional.items():
        resolved[role] = _find_style(document, aliases, fallback=resolved[fallback_role])
    return resolved


def _resolve_style_profile(
    document: DocumentType, styles: Mapping[str, str], profile: str
) -> dict[str, str]:
    """Resolve an optional JSON semantic-style override against the template."""
    if profile == "template":
        return dict(styles)
    path = Path(profile)
    if not path.is_file():
        raise FileNotFoundError(f"Style profile JSON does not exist: {path}")
    payload = json.loads(path.read_text(encoding="utf-8-sig"))
    if not isinstance(payload, dict):
        raise ValueError(f"Style profile must be a JSON object: {path}")
    result = dict(styles)
    known = set(result)
    unknown = sorted(str(key) for key in payload if key not in known)
    if unknown:
        raise ValueError(f"Style profile contains unknown roles: {', '.join(unknown)}")
    paragraph_styles = [style for style in document.styles if style.type == WD_STYLE_TYPE.PARAGRAPH]
    paragraph_by_id = {style.style_id: style for style in paragraph_styles}
    paragraph_by_name = {style.name: style for style in paragraph_styles}
    available = set(paragraph_by_id) | set(paragraph_by_name)
    for role, value in payload.items():
        if not isinstance(value, str) or value not in available:
            raise ValueError(f"Style profile names an unavailable style: {role}={value!r}")
        result[role] = (paragraph_by_name.get(value) or paragraph_by_id[value]).style_id
    return result


def _style_points(document: DocumentType, style_id: str) -> float:
    style = _style(document, style_id)
    seen = set()
    while style is not None and style.style_id not in seen:
        seen.add(style.style_id)
        if style.font.size is not None:
            return style.font.size.pt
        style = style.base_style
    return 11.0


def _style(document: DocumentType, style_id: str):
    for style in document.styles:
        if style.style_id == style_id:
            return style
    raise ValueError(f"Template style is unavailable: {style_id}")


def _apply_style_to_paragraph(element, document: DocumentType, style_id: str, *, preserve_alignment: bool = False) -> None:
    """Attach a semantic style and remove competing direct alignment."""
    properties = element.find(qn("w:pPr"))
    if properties is None:
        properties = OxmlElement("w:pPr")
        element.insert(0, properties)
    style = properties.find(qn("w:pStyle"))
    if style is None:
        style = OxmlElement("w:pStyle")
        properties.insert(0, style)
    style.set(qn("w:val"), style_id)
    # Alignment belongs to the named style and its base-style chain.  Direct
    # w:jc values from the temporary renderer or a prototype would compete
    # with that semantic style, so discard them after grafting the paragraph.
    alignment = properties.find(qn("w:jc"))
    if alignment is not None and style_id != "Normal" and not preserve_alignment:
        properties.remove(alignment)


def _strip_fonts(element) -> None:
    for properties in element.iter(qn("w:rPr")):
        for tag in (qn("w:rFonts"), qn("w:sz"), qn("w:szCs"), qn("w:kern")):
            for child in list(properties.findall(tag)):
                if tag == qn("w:rFonts") and child.get(qn("w:ascii")) == "Consolas":
                    continue
                properties.remove(child)


@dataclass(frozen=True)
class _TemplateRegion:
    index: int
    nodes: tuple
    section: object
    figure: bool = False
    image_node: object | None = None
    caption_node: object | None = None


@dataclass(frozen=True)
class _TemplatePrototypes:
    paragraphs: Mapping[str, object]
    figure_regions: tuple[_TemplateRegion, ...]


def _text_of(element) -> str:
    return "".join(node.text or "" for node in element.iter(qn("w:t")))


def _is_section_break(element) -> bool:
    return element.tag == qn("w:p") and element.find(".//" + qn("w:sectPr")) is not None


def _clean_paragraph_prototype(element, *, keep_alignment: bool = False):
    """Keep a prototype's paragraph properties but remove example content."""
    result = copy.deepcopy(element)
    properties = result.find(qn("w:pPr"))
    if properties is not None:
        # A paragraph-level rPr controls the mark, not the generated text, and
        # in the reference file contains example-only highlighting.
        mark = properties.find(qn("w:rPr"))
        if mark is not None:
            properties.remove(mark)
        for child in list(properties):
            # Direct alignment belongs to the sample paragraph, not the
            # semantic role.  Let the named style define it for generated
            # paragraphs.
            if child.tag in {qn("w:sectPr"), qn("w:numPr")} or (
                child.tag == qn("w:jc") and not keep_alignment
            ):
                properties.remove(child)
    for child in list(result):
        if child.tag != qn("w:pPr"):
            result.remove(child)
    return result


def _run_prototype(element, *, prefer_long: bool = False):
    runs = [run for run in element.findall(".//" + qn("w:r")) if _text_of(run).strip()]
    if not runs:
        runs = list(element.findall(".//" + qn("w:r")))
    if not runs:
        return None
    if prefer_long:
        # Prototypes often begin with a bold label (for example ``LABEL: ``)
        # followed by the ordinary body sample.  Prefer the longest neutral
        # run when one exists so marker styling is not copied to every
        # generated paragraph; heading/caption prototypes that are entirely
        # marked still retain their longest styled run.
        marker_tags = {qn("w:b"), qn("w:bCs"), qn("w:i"), qn("w:iCs"), qn("w:u"), qn("w:vertAlign")}
        neutral = [
            run for run in runs
            if not any(child.tag in marker_tags for child in run.findall("./" + qn("w:rPr") + "/*"))
        ]
        candidates = neutral or runs
        return copy.deepcopy(max(candidates, key=lambda run: len(_text_of(run))))
    return copy.deepcopy(runs[0])


def _numbered_bold_prototypes(paragraphs) -> dict[int, object]:
    """Find the first usable numbered bold paragraph at each list level."""
    return numbered_bold_prototypes(paragraphs, copy_nodes=True)


def _sanitize_run_properties(run_properties, *, keep_bold: bool | None = None):
    if run_properties is None:
        return None
    result = copy.deepcopy(run_properties)
    for tag in (qn("w:highlight"), qn("w:shd"), qn("w:rStyle"), qn("w:rPrChange"), qn("w:rFonts"), qn("w:sz"), qn("w:szCs"), qn("w:color")):
        for child in list(result.findall(tag)):
            result.remove(child)
    if keep_bold is False:
        for child in list(result.findall(qn("w:b"))) + list(result.findall(qn("w:bCs"))):
            result.remove(child)
    return result


def _copy_positive_markers(source_rpr, target_rpr):
    """Carry Markdown emphasis while retaining template font metrics."""
    if source_rpr is None:
        return target_rpr
    if target_rpr is None:
        target_rpr = OxmlElement("w:rPr")
    code_fonts = source_rpr.find(qn("w:rFonts"))
    if code_fonts is not None and code_fonts.get(qn("w:ascii")) == "Consolas":
        existing = target_rpr.find(qn("w:rFonts"))
        if existing is not None:
            target_rpr.remove(existing)
        target_rpr.insert(0, copy.deepcopy(code_fonts))
    for tag in ("b", "bCs", "i", "iCs", "u", "strike", "vertAlign"):
        for marker in source_rpr.findall(qn("w:" + tag)):
            value = marker.get(qn("w:val"))
            if value is None or value.lower() not in {"0", "false", "off", "none"}:
                existing = target_rpr.find(qn("w:" + tag))
                if existing is not None:
                    target_rpr.remove(existing)
                target_rpr.append(copy.deepcopy(marker))
    return target_rpr


def _override_run_fonts(element, font_family: str | None, east_asia_font: str | None) -> None:
    """Override generated text fonts only when the caller explicitly requests it."""
    if not font_family and not east_asia_font:
        return
    latin = font_family or east_asia_font
    east_asia = east_asia_font or font_family
    for run in element.iter(qn("w:r")):
        properties = run.find(qn("w:rPr"))
        fonts = properties.find(qn("w:rFonts")) if properties is not None else None
        if fonts is not None and fonts.get(qn("w:ascii")) == "Consolas":
            continue
        if properties is None:
            properties = OxmlElement("w:rPr")
            run.insert(0, properties)
        if fonts is None:
            fonts = OxmlElement("w:rFonts")
            properties.insert(0, fonts)
        for slot in ("ascii", "hAnsi", "cs"):
            if latin:
                fonts.set(qn(f"w:{slot}"), latin)
        # A Latin face in w:eastAsia makes Word draw spaces as interpuncts.
        if east_asia and east_asia.casefold() != (latin or "").casefold():
            fonts.set(qn("w:eastAsia"), east_asia)
        elif fonts.get(qn("w:eastAsia"), "").casefold() == (latin or "").casefold():
            fonts.attrib.pop(qn("w:eastAsia"), None)
        for slot in ("asciiTheme", "hAnsiTheme", "eastAsiaTheme", "cstheme"):
            fonts.attrib.pop(qn(f"w:{slot}"), None)


def _set_paragraph_flag(element, tag: str) -> None:
    properties = element.find(qn("w:pPr"))
    if properties is None:
        properties = OxmlElement("w:pPr")
        element.insert(0, properties)
    if properties.find(qn(tag)) is None:
        properties.append(OxmlElement(tag))


def _override_run_size(element, points: float) -> None:
    value = str(round(points * 2))
    for run in element.iter(qn("w:r")):
        properties = run.find(qn("w:rPr"))
        if properties is None:
            properties = OxmlElement("w:rPr")
            run.insert(0, properties)
        for tag in ("sz", "szCs"):
            node = properties.find(qn("w:" + tag))
            if node is None:
                node = OxmlElement("w:" + tag)
                properties.append(node)
            node.set(qn("w:val"), value)


def _remove_run_emphasis(element, *, preserve_math: bool = False) -> None:
    for properties in element.iter(qn("w:rPr")):
        if preserve_math and properties.find(qn("w:vertAlign")) is not None:
            continue
        tags = ("b", "bCs") if preserve_math else ("b", "bCs", "i", "iCs")
        for tag in tags:
            for node in list(properties.findall(qn("w:" + tag))):
                properties.remove(node)


def _format_caption_runs(element, points: float | None = None, *, preserve_prototype: bool = False) -> None:
    """Format the caption and make the leading label bold.

    Font metrics inherit from the template unless the caller requests a size.
    """
    if not preserve_prototype:
        _remove_run_emphasis(element, preserve_math=True)
    if points is not None:
        _override_run_size(element, points)
    first = next(
        (
            run for run in element.iter(qn("w:r"))
            if "".join(node.text or "" for node in run.iter(qn("w:t"))).strip()
        ),
        None,
    )
    if first is None:
        return
    properties = first.find(qn("w:rPr"))
    if properties is None:
        properties = OxmlElement("w:rPr")
        first.insert(0, properties)
    for tag in ("b", "bCs"):
        marker = OxmlElement("w:" + tag)
        properties.append(marker)


def _override_heading_before(element, style_ids: set[str], points: float | None) -> None:
    """Set explicit spacing before generated headings when requested."""
    if points is None:
        return
    before = str(max(0, round(points * 20)))
    for paragraph in element.iter(qn("w:p")):
        properties = paragraph.find(qn("w:pPr"))
        style = properties.find(qn("w:pStyle")) if properties is not None else None
        if style is None or style.get(qn("w:val")) not in style_ids:
            continue
        spacing = properties.find(qn("w:spacing"))
        if spacing is None:
            spacing = OxmlElement("w:spacing")
            properties.append(spacing)
        spacing.set(qn("w:before"), before)


def _new_paragraph(
    document: DocumentType,
    style_id: str,
    text: str,
    *,
    prototype=None,
    bold_default: bool = False,
    uppercase: bool = False,
    font_family: str | None = None,
    east_asia_font: str | None = None,
    preserve_prototype: bool = False,
):
    """Render text with a template paragraph and run-format prototype."""
    temporary = Document()
    paragraph = temporary.add_paragraph()
    rendered_text = text.upper() if uppercase else text
    renderer = append_inline_math
    if getattr(document.part, "_docforge_inline_math", "runs") == "omml":
        from .launcher import append_inline_omml
        renderer = append_inline_omml
    render_inline(paragraph, rendered_text, bold_default=bold_default, math_renderer=renderer)
    element = copy.deepcopy(paragraph._p)
    _strip_fonts(element)
    for color in list(element.iter(qn("w:color"))):
        color.getparent().remove(color)
    if prototype is not None:
        original_properties = prototype.find(qn("w:pPr"))
        properties = element.find(qn("w:pPr"))
        if properties is not None:
            element.remove(properties)
        if original_properties is not None:
            element.insert(0, _clean_paragraph_prototype(prototype, keep_alignment=preserve_prototype or style_id == "Normal").find(qn("w:pPr")))
    properties = element.find(qn("w:pPr"))
    if properties is None:
        properties = OxmlElement("w:pPr")
        element.insert(0, properties)
    style = properties.find(qn("w:pStyle"))
    if style is None:
        style = OxmlElement("w:pStyle")
        properties.insert(0, style)
    style.set(qn("w:val"), style_id)
    _apply_style_to_paragraph(element, document, style_id, preserve_alignment=preserve_prototype)
    # A generated heading must expose the same outline level as its prototype.
    heading_match = re.fullmatch(r"(?:Heading ?)?([1-9])", style_id)
    if heading_match is not None:
        heading_level = int(heading_match.group(1))
        outline = properties.find(qn("w:outlineLvl"))
        if outline is None:
            outline = OxmlElement("w:outlineLvl")
            properties.append(outline)
        outline.set(qn("w:val"), str(heading_level - 1))

    # A Normal fallback has no role-specific sample metrics.  In particular,
    # do not leak a direct font size from an unrelated sample paragraph into a
    # title that is intentionally inherited from Normal.
    base_run = (
        _run_prototype(prototype, prefer_long=True)
        if prototype is not None
        and (preserve_prototype or style_id != "Normal" or has_clean_direct_bold_run(prototype))
        else None
    )
    prototype_rpr = base_run.find(qn("w:rPr")) if base_run is not None else None
    if preserve_prototype and prototype_rpr is not None:
        base_rpr = copy.deepcopy(prototype_rpr)
        for tag in ("highlight", "shd", "rStyle", "rPrChange"):
            for child in list(base_rpr.findall(qn("w:" + tag))):
                base_rpr.remove(child)
    else:
        base_rpr = _sanitize_run_properties(prototype_rpr, keep_bold=None)
    for run in element.findall(".//" + qn("w:r")):
        source_rpr = run.find(qn("w:rPr"))
        if source_rpr is None and base_rpr is None:
            continue
        if run.find(qn("w:rPr")) is not None:
            run.remove(run.find(qn("w:rPr")))
        if base_rpr is not None:
            run.insert(0, copy.deepcopy(base_rpr))
        target_rpr = run.find(qn("w:rPr"))
        merged_rpr = _copy_positive_markers(source_rpr, target_rpr)
        if target_rpr is None and merged_rpr is not None and len(merged_rpr):
            run.insert(0, merged_rpr)
    if not preserve_prototype and style_id == getattr(document.part, "_docforge_roles", {}).get("reference"):
        for tag in ("ind", "spacing", "tabs"):
            for direct in list(properties.findall(qn("w:" + tag))):
                properties.remove(direct)
    _override_run_fonts(element, font_family, east_asia_font)
    remap_hyperlink_relationships(element, temporary, document)
    return element


def _add_template_inline(paragraph, text: str, *, bold_default: bool = False, size: float = 11.0) -> None:
    """Render template text through the canonical lossless inline codec."""
    render_inline(paragraph, text, bold_default=bold_default, size=size, math_renderer=append_inline_math)


def _new_metadata_paragraph(
    document: DocumentType, style_id: str, text: str, *, prototype=None,
    preserve_prototype: bool = False,
):
    """Render metadata literally so correspondence asterisks cannot become emphasis."""
    temporary = Document()
    paragraph = temporary.add_paragraph()
    paragraph.add_run(text)
    element = copy.deepcopy(paragraph._p)
    if prototype is not None:
        properties = element.find(qn("w:pPr"))
        if properties is not None:
            element.remove(properties)
        original_properties = _clean_paragraph_prototype(
            prototype, keep_alignment=preserve_prototype,
        ).find(qn("w:pPr"))
        if original_properties is not None:
            element.insert(0, original_properties)
    properties = element.find(qn("w:pPr"))
    if properties is None:
        properties = OxmlElement("w:pPr")
        element.insert(0, properties)
    style = properties.find(qn("w:pStyle"))
    if style is None:
        style = OxmlElement("w:pStyle")
        properties.insert(0, style)
    # Named semantic styles remain authoritative by default.  Prototype mode
    # is explicit: it reuses the role sample's actual style and direct layout.
    if preserve_prototype and prototype is not None:
        source_properties = prototype.find(qn("w:pPr"))
        source_style = source_properties.find(qn("w:pStyle")) if source_properties is not None else None
        actual_style = source_style.get(qn("w:val")) if source_style is not None else document.styles.default(WD_STYLE_TYPE.PARAGRAPH).style_id
        style.set(qn("w:val"), actual_style)
    else:
        style.set(qn("w:val"), style_id)
        _apply_style_to_paragraph(element, document, style_id)
    if prototype is not None and preserve_prototype:
        runs = [run for run in prototype.findall(".//" + qn("w:r")) if _text_of(run).strip()]
        base_run = max(runs, key=lambda run: len(_text_of(run))) if runs else None
    elif prototype is not None and style_id != "Normal":
        base_run = _run_prototype(prototype, prefer_long=True)
    else:
        base_run = None
    prototype_rpr = base_run.find(qn("w:rPr")) if base_run is not None else None
    if preserve_prototype and prototype_rpr is not None:
        base_rpr = copy.deepcopy(prototype_rpr)
        for tag in ("highlight", "shd", "rStyle", "rPrChange"):
            for child in list(base_rpr.findall(qn("w:" + tag))):
                base_rpr.remove(child)
    else:
        base_rpr = _sanitize_run_properties(prototype_rpr)
    for run in element.findall(".//" + qn("w:r")):
        existing = run.find(qn("w:rPr"))
        if existing is not None:
            run.remove(existing)
        if base_rpr is not None:
            run.insert(0, copy.deepcopy(base_rpr))
    return element


def _native_toc_nodes(document: DocumentType, heading_style_id: str, entries: Sequence[str] = ()) -> list:
    """Create a native Word TOC field covering Heading 1 through Heading 3."""
    toc_style_id = _find_style(document, ("TOC Heading", "TOCHeading"), fallback="Normal")
    heading = _new_paragraph(document, toc_style_id or heading_style_id, "CONTENTS", uppercase=False)
    _flush_left_heading(heading)
    _set_paragraph_flag(heading, "w:keepNext")
    paragraph = OxmlElement("w:p")
    run_begin = OxmlElement("w:r")
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    begin.set(qn("w:dirty"), "true")
    run_begin.append(begin)
    paragraph.append(run_begin)
    run_instruction = OxmlElement("w:r")
    instruction = OxmlElement("w:instrText")
    instruction.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    instruction.text = ' TOC \\o "1-3" \\h \\z \\u '
    run_instruction.append(instruction)
    paragraph.append(run_instruction)
    run_separate = OxmlElement("w:r")
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    run_separate.append(separate)
    paragraph.append(run_separate)
    placeholder = OxmlElement("w:r")
    text = OxmlElement("w:t")
    text.text = "\n".join(entries) or "Contents"
    placeholder.append(text)
    if entries:
        text.text = entries[0]
        for entry in entries[1:]:
            placeholder.append(OxmlElement("w:br"))
            line = OxmlElement("w:t")
            line.text = entry
            placeholder.append(line)
    paragraph.append(placeholder)
    run_end = OxmlElement("w:r")
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run_end.append(end)
    paragraph.append(run_end)
    page_break = OxmlElement("w:p")
    page_run = OxmlElement("w:r")
    break_node = OxmlElement("w:br")
    break_node.set(qn("w:type"), "page")
    page_run.append(break_node)
    page_break.append(page_run)
    return [heading, paragraph, page_break]


def _flush_left_heading(element) -> None:
    properties = element.find(qn("w:pPr"))
    if properties is None:
        properties = OxmlElement("w:pPr")
        element.insert(0, properties)
    for node in list(properties.findall(qn("w:ind"))) + list(properties.findall(qn("w:tabs"))):
        properties.remove(node)
    indentation = OxmlElement("w:ind")
    indentation.set(qn("w:left"), "0")
    indentation.set(qn("w:firstLine"), "0")
    indentation.set(qn("w:hanging"), "0")
    properties.append(indentation)


def _set_heading_outline(element, level: int) -> None:
    properties = element.find(qn("w:pPr"))
    if properties is None:
        properties = OxmlElement("w:pPr")
        element.insert(0, properties)
    outline = properties.find(qn("w:outlineLvl"))
    if outline is None:
        outline = OxmlElement("w:outlineLvl")
        properties.append(outline)
    outline.set(qn("w:val"), str(max(0, level - 1)))


def _set_page_break_before(element) -> None:
    properties = element.find(qn("w:pPr"))
    if properties is None:
        properties = OxmlElement("w:pPr")
        element.insert(0, properties)
    node = properties.find(qn("w:pageBreakBefore"))
    if node is None:
        node = OxmlElement("w:pageBreakBefore")
        properties.append(node)
    node.set(qn("w:val"), "true")


def _remove_paragraph_numbering(element) -> None:
    """Remove inherited list numbering without changing document line numbers."""
    properties = element.find(qn("w:pPr"))
    if properties is None:
        return
    numbering = properties.find(qn("w:numPr"))
    if numbering is not None:
        properties.remove(numbering)


def _terminal_heading(
    document: DocumentType,
    style_id: str,
    text: str,
    *,
    prototype=None,
    page_break_before: bool = False,
):
    """Create one visible, unnumbered terminal Heading 1 paragraph."""
    heading = _new_paragraph(
        document,
        style_id,
        text,
        prototype=prototype,
        uppercase=False,
    )
    _flush_left_heading(heading)
    _set_heading_outline(heading, 1)
    _set_paragraph_flag(heading, "w:keepNext")
    _remove_paragraph_numbering(heading)
    if page_break_before:
        _set_page_break_before(heading)
    return heading


def _suppress_heading_list(element, style) -> None:
    """Keep H2 numbering opt-in even when a base style defines a list."""
    _remove_paragraph_numbering(element)
    seen = set()
    while style is not None and style.style_id not in seen:
        seen.add(style.style_id)
        if style.element.find("./" + qn("w:pPr") + "/" + qn("w:numPr")) is not None:
            element.get_or_add_pPr().get_or_add_numPr().get_or_add_numId().val = 0
            return
        style = style.base_style


def _number_heading(element, number: int) -> None:
    paragraph = next(iter(element.iter(qn("w:p"))), None)
    if paragraph is None:
        return
    _flush_left_heading(paragraph)
    first_run = next(iter(paragraph.findall(qn("w:r"))), None)
    if first_run is None:
        first_run = OxmlElement("w:r")
        paragraph.append(first_run)
    text_node = first_run.find(qn("w:t"))
    if text_node is None:
        text_node = OxmlElement("w:t")
        first_run.append(text_node)
    text_node.text = f"{number}. " + (text_node.text or "")


def _set_body_first_line_indent(element, characters: float | None) -> None:
    if characters is None:
        return
    properties = element.find(qn("w:pPr"))
    if properties is None:
        properties = OxmlElement("w:pPr")
        element.insert(0, properties)
    indentation = properties.find(qn("w:ind"))
    if indentation is None:
        indentation = OxmlElement("w:ind")
        properties.append(indentation)
    indentation.attrib.pop(qn("w:firstLine"), None)
    indentation.attrib.pop(qn("w:hanging"), None)
    indentation.set(qn("w:firstLineChars"), str(max(0, round(characters * 100))))


def _is_post_equation_continuation(block: Block, previous: Block | None) -> bool:
    """Return whether prose grammatically continues the preceding equation."""
    return (
        previous is not None
        and previous.kind == "equation"
        and re.match(r"^\s*(?:where|with)\b", block.text, re.IGNORECASE) is not None
    )


def _remap_styles(element, source: DocumentType, target: DocumentType) -> None:
    source_styles = {style.style_id: style for style in source.styles}
    target_styles = {style.name: style for style in target.styles}
    for tag in (qn("w:pStyle"), qn("w:rStyle"), qn("w:tblStyle")):
        for node in element.iter(tag):
            source_style = source_styles.get(node.get(qn("w:val"), ""))
            target_style = target_styles.get(source_style.name) if source_style else None
            if target_style is not None:
                node.set(qn("w:val"), target_style.style_id)


def _add_body_style(element, body_style_id: str) -> None:
    for paragraph in element.iter(qn("w:p")):
        properties = paragraph.find(qn("w:pPr"))
        if properties is None:
            properties = OxmlElement("w:pPr")
            paragraph.insert(0, properties)
        if properties.find(qn("w:pStyle")) is None:
            style = OxmlElement("w:pStyle")
            style.set(qn("w:val"), body_style_id)
            properties.insert(0, style)


def _body_column_width_twips(document: DocumentType) -> int:
    """Return the usable width of the section receiving generated body nodes."""
    section = document.sections[1] if len(document.sections) > 1 else document.sections[0]
    page = int(section.page_width / 635)
    margins = int((section.left_margin + section.right_margin) / 635)
    columns = section._sectPr.find(qn("w:cols"))
    count = int(columns.get(qn("w:num"), "1")) if columns is not None else 1
    gap = int(columns.get(qn("w:space"), "0")) if columns is not None else 0
    return max(1, (page - margins - gap * max(count - 1, 0)) // max(count, 1))


def _fit_tables(element, width_twips: int, *, widths: str = "fixed") -> None:
    """Scale generated table grids to the receiving section width.

    ``fixed`` keeps the generated grid's relative column sizes and writes
    them as fixed twips. ``proportional`` weights each column by its longest
    rendered cell, then writes those shares as fixed twips of the same target
    width. Both modes fill ``width_twips``; neither changes the section.
    """

    if widths not in {"fixed", "proportional"}:
        raise ValueError("Table widths must be fixed or proportional")
    for table in element.iter(qn("w:tbl")):
        grid = table.find(qn("w:tblGrid"))
        if grid is None:
            continue
        columns = grid.findall(qn("w:gridCol"))
        if widths == "proportional":
            old = []
            for col_index, _column in enumerate(columns):
                longest = 1
                for row in table.findall(qn("w:tr")):
                    cells = row.findall(qn("w:tc"))
                    if col_index >= len(cells):
                        continue
                    text = "".join(cells[col_index].itertext()).strip()
                    longest = max(longest, len(text))
                old.append(max(1, longest))
        else:
            old = [max(1, int(column.get(qn("w:w"), "1"))) for column in columns]
        if not old:
            continue
        total = sum(old)
        scaled = [max(240, round(width_twips * value / total)) for value in old]
        scaled[-1] += width_twips - sum(scaled)
        for column, value in zip(columns, scaled):
            column.set(qn("w:w"), str(value))

        properties = table.find(qn("w:tblPr"))
        if properties is None:
            properties = OxmlElement("w:tblPr")
            table.insert(0, properties)
        table_width = properties.find(qn("w:tblW"))
        if table_width is None:
            table_width = OxmlElement("w:tblW")
            properties.insert(0, table_width)
        table_width.set(qn("w:w"), str(width_twips))
        table_width.set(qn("w:type"), "dxa")
        layout = properties.find(qn("w:tblLayout"))
        if layout is None:
            layout = OxmlElement("w:tblLayout")
            properties.append(layout)
        layout.set(qn("w:type"), "fixed")
        rows = table.findall(qn("w:tr"))
        for row_index, row in enumerate(rows):
            row_properties = row.find(qn("w:trPr"))
            if row_properties is None:
                row_properties = OxmlElement("w:trPr")
                row.insert(0, row_properties)
            cant_split = row_properties.find(qn("w:cantSplit"))
            if cant_split is None:
                cant_split = OxmlElement("w:cantSplit")
                row_properties.append(cant_split)
            cells = row.findall(qn("w:tc"))
            for cell, value in zip(cells, scaled):
                cell_properties = cell.find(qn("w:tcPr"))
                if cell_properties is None:
                    cell_properties = OxmlElement("w:tcPr")
                    cell.insert(0, cell_properties)
                cell_width = cell_properties.find(qn("w:tcW"))
                if cell_width is None:
                    cell_width = OxmlElement("w:tcW")
                    cell_properties.insert(0, cell_width)
                cell_width.set(qn("w:w"), str(value))
                cell_width.set(qn("w:type"), "dxa")
                if row_index == 0:
                    for paragraph in cell.findall(qn("w:p")):
                        ppr = paragraph.find(qn("w:pPr"))
                        if ppr is None:
                            ppr = OxmlElement("w:pPr")
                            paragraph.insert(0, ppr)
                        if ppr.find(qn("w:keepNext")) is None:
                            ppr.append(OxmlElement("w:keepNext"))
        # Small audit tables are easier to read as a unit.  Keeping their
        # rows together prevents a continuation page without its header;
        # larger tables are deliberately allowed to flow across pages.
        if len(rows) <= 7:
            for row in rows[:-1]:
                for paragraph in row.iter(qn("w:p")):
                    ppr = paragraph.find(qn("w:pPr"))
                    if ppr is None:
                        ppr = OxmlElement("w:pPr")
                        paragraph.insert(0, ppr)
                    if ppr.find(qn("w:keepNext")) is None:
                        ppr.append(OxmlElement("w:keepNext"))


def _clone_body(blocks: Iterable[Block], target: DocumentType, styles: Mapping[str, str]) -> list:
    source = render_blocks_to_doc(blocks)
    result: list = []
    body_width = _body_column_width_twips(target)
    for child in source._element.body.iterchildren():
        if child.tag == qn("w:sectPr"):
            continue
        clone = copy.deepcopy(child)
        remap_image_relationships(clone, source, target)
        remap_hyperlink_relationships(clone, source, target)
        _remap_styles(clone, source, target)
        _add_body_style(clone, styles["body"])
        _fit_tables(clone, body_width)
        result.append(clone)
    return result


def _template_regions(document: DocumentType) -> tuple[_TemplateRegion, ...]:
    body = document._element.body
    regions: list[_TemplateRegion] = []
    pending: list = []
    index = 0
    for child in list(body):
        if child.tag == qn("w:sectPr"):
            regions.append(_TemplateRegion(index, tuple(pending), copy.deepcopy(child)))
            pending = []
            index += 1
            continue
        if _is_section_break(child):
            properties = child.find(qn("w:pPr"))
            section = properties.find(qn("w:sectPr")) if properties is not None else None
            if section is None:
                pending.append(copy.deepcopy(child))
                continue
            nodes = tuple(pending)
            regions.append(_TemplateRegion(index, nodes, copy.deepcopy(section)))
            pending = []
            index += 1
            continue
        pending.append(copy.deepcopy(child))
    if pending:
        terminal = body.sectPr
        if terminal is None:
            raise ValueError("Template has no section properties")
        regions.append(_TemplateRegion(index, tuple(pending), copy.deepcopy(terminal)))
    if not regions:
        raise ValueError("Template has no section properties")

    marked: list[_TemplateRegion] = []
    for region in regions:
        drawing = next((node for node in region.nodes if next(node.iter(qn("w:drawing")), None) is not None), None)
        caption = next(
            (
                node
                for node in region.nodes
                if node.tag == qn("w:p")
                and _is_figure_caption_text(_text_of(node))
            ),
            None,
        )
        non_caption_text = [
            _text_of(node).strip()
            for node in region.nodes
            if node.tag == qn("w:p") and _text_of(node).strip() and node is not caption
        ]
        is_figure = drawing is not None and caption is not None and not non_caption_text
        marked.append(
            _TemplateRegion(region.index, region.nodes, region.section, is_figure, drawing, caption)
        )
    return tuple(marked)


def _template_inline_figure_slots(regions) -> tuple[_TemplateRegion, ...]:
    """Find every image/caption pair, including pairs inside mixed regions.

    Some SI templates keep sample prose, figures, and captions in one section.
    A section-level figure test would miss those slots because the prose is not
    part of the figure itself.  Pairing the drawing paragraph with the next
    non-empty caption paragraph keeps the template's own section geometry while
    making every explicit figure slot reusable.
    """
    slots: list[_TemplateRegion] = []
    for region in regions:
        for index, node in enumerate(region.nodes):
            if node.tag != qn("w:p") or next(node.iter(qn("w:drawing")), None) is None:
                continue
            for following in region.nodes[index + 1:]:
                if following.tag != qn("w:p"):
                    continue
                text = _text_of(following).strip()
                if not text:
                    continue
                if _is_figure_caption_text(text):
                    slots.append(
                        _TemplateRegion(
                            region.index,
                            (node, following),
                            region.section,
                            True,
                            node,
                            following,
                        )
                    )
                break
    return tuple(slots)


def _caption_sample_prototypes(document: DocumentType) -> dict[str, tuple[str, object]]:
    """Identify explicit caption examples without treating prose as a sample."""
    patterns = {
        "caption": re.compile(r"^\s*(?:Supplementary\s+Fig\.|Figure|Scheme|Chart)\s+[A-Za-z0-9]+\s*[.:]", re.IGNORECASE),
        "table_caption": re.compile(r"^\s*(?:Supplementary\s+)?Table\s+[A-Za-z0-9]+\s*[.:]", re.IGNORECASE),
    }
    samples = {}
    for paragraph in document.paragraphs:
        text = inline_key(paragraph.text)
        for role, pattern in patterns.items():
            if role not in samples and pattern.match(text):
                samples[role] = (paragraph.style.style_id, copy.deepcopy(paragraph._p))
    return samples


def _template_prototypes(document: DocumentType, styles: Mapping[str, str], regions):
    paragraphs = list(document.paragraphs)
    by_style: dict[str, list] = {}
    for paragraph in paragraphs:
        by_style.setdefault(paragraph.style.style_id, []).append(paragraph._p)

    def choose(role: str, *, long: bool = False, text_match: str | None = None):
        values = by_style.get(styles[role], [])
        if text_match:
            values = [node for node in values if text_match in _text_of(node).lower()] or values
        values = [node for node in values if _text_of(node).strip()] or values
        if not values:
            return None
        return copy.deepcopy(max(values, key=lambda node: len(_text_of(node)))) if long else copy.deepcopy(values[0])

    # Prefer semantic Heading styles.  Some reviewed templates encode their
    # headings as numbered bold paragraphs under Normal; use the first sample
    # at the matching numbering level in that case.
    numbered_headings = _numbered_bold_prototypes(paragraphs)
    def choose_heading(role: str, level: int):
        # ``Normal`` is only the preflight fallback for a template whose
        # headings are represented by numbered bold paragraphs.  Do not let a
        # body sample under Normal shadow that semantic fallback.
        selected = None if styles[role] == "Normal" else choose(role)
        return selected if selected is not None else numbered_headings.get(level - 1)

    heading_1 = choose_heading("heading_1", 1)
    heading_2 = choose_heading("heading_2", 2)
    heading_3 = choose_heading("heading_3", 3)
    body_candidates = [
        (index, node)
        for index, node in enumerate(paragraphs)
        if node.style.style_id in {styles["body"], "a"}
        and _text_of(node._p).strip()
        and "<w:drawing" not in node._p.xml
    ]
    # A custom semantic role must not borrow direct formatting from an
    # unrelated Normal sample.  Minimal templates whose body role genuinely
    # resolves to Normal keep the historical prototype selection.
    if not body_candidates and styles["body"] == "Normal":
        body_candidates = [
            (index, node)
            for index, node in enumerate(paragraphs)
            if node.style.style_id == "Normal"
            and _text_of(node._p).strip()
            and "<w:drawing" not in node._p.xml
        ]
    heading_style_ids = {
        styles["heading_1"],
        styles["heading_2"],
        styles["heading_3"],
    }
    first_heading = next(
        (
            index
            for index, node in enumerate(paragraphs)
            if node.style.style_id in heading_style_ids and _text_of(node._p).strip()
        ),
        -1,
    )
    post_front = [
        node
        for index, node in body_candidates
        if index > first_heading
    ]
    # One-section templates often have no Heading 1 prototype.  Avoid copying
    # a title or placeholder sample paragraph as the generated body style.
    def usable_body(node) -> bool:
        text = _text_of(node._p).strip().lower()
        return not any(token in text for token in FORBIDDEN_TOKENS)

    body_pool = post_front or [node for _, node in body_candidates]
    # A named body style is more authoritative than the default style's
    # incidental fragments, even when the named samples are placeholders.
    styled_body = [node for node in body_pool if node.style.style_id == styles["body"]]
    if styled_body:
        body_pool = styled_body
    usable_pool = [node for node in body_pool if usable_body(node)] or body_pool
    body = copy.deepcopy(max(usable_pool, key=lambda node: len(_text_of(node._p)))._p) if usable_pool else choose("body")
    caption = choose("caption", long=True)
    references = choose("reference", long=True)
    references_heading = next((copy.deepcopy(paragraph._p) for paragraph in paragraphs if paragraph.text.strip().lower() in {"references", "bibliography"}), None)
    supporting_information = next(
        (copy.deepcopy(paragraph._p) for paragraph in paragraphs if paragraph.text.strip().lower() == "supporting information"),
        None,
    )
    si_title = None
    si_authors = None
    si_affiliations = None
    si_contacts = None
    if supporting_information is not None:
        front = [paragraph for paragraph in paragraphs[:first_heading] if paragraph.text.strip()]
        if len(front) >= 5:
            _, si_title, si_authors, si_affiliations, si_contacts = [copy.deepcopy(paragraph._p) for paragraph in front[:5]]
    front_note = next(
        (
            copy.deepcopy(paragraph._p)
            for paragraph in paragraphs
            if paragraph.text.strip().casefold() == "supplementary information for"
        ),
        None,
    )
    authors = si_authors if si_authors is not None else choose("authors")
    if styles["authors"] == styles["title"]:
        same_style = by_style.get(styles["authors"], [])
        authors = copy.deepcopy(same_style[1]) if len(same_style) > 1 else None
    paragraphs_map = {
        "supporting_information": supporting_information,
        "title": si_title if si_title is not None else choose("title"),
        "authors": authors,
        "affiliations": si_affiliations if si_affiliations is not None else choose("affiliations"),
        "contacts": si_contacts if si_contacts is not None else choose("affiliations"),
        "abstract": choose("abstract", long=True),
        "body": body,
        "heading_1": heading_1,
        "heading_2": heading_2,
        "heading_3": heading_3,
        "caption": caption,
        "reference": references,
        "references_heading": references_heading if references_heading is not None else choose("references_heading", text_match="references"),
        "front_note": front_note,
    }
    for role in ("table_caption", "table_head", "table_body", "table_foot", "keywords",
                 "back_matter_heading", "back_matter_body", "toc_text", "algorithm"):
        paragraphs_map[role] = choose(role)
    # If a template has no separate table paragraph style, its first body
    # paragraph can be a specially formatted title or lead-in.  Use the
    # template's own table cells as prototypes instead of borrowing that
    # unrelated paragraph's direct formatting for every generated cell.
    for role, row_index in (("table_head", 0), ("table_body", 1)):
        if styles[role] != styles["body"]:
            continue
        sample = next(
            (
                paragraph._p
                for table in document.tables
                if len(table.rows) > row_index
                for cell in table.rows[row_index].cells
                for paragraph in cell.paragraphs
                if paragraph.text.strip()
            ),
            None,
        )
        paragraphs_map[role] = copy.deepcopy(sample) if sample is not None else body
    figure_regions = _template_inline_figure_slots(regions)
    if not figure_regions:
        figure_regions = tuple(region for region in regions if region.figure)
    return _TemplatePrototypes(paragraphs_map, figure_regions)


def _template_uses_superscript_citations(document: DocumentType) -> bool:
    """Detect an explicit standalone superscript citation sample.

    A template often contains superscript numerals for formulae, units, or
    author affiliations.  Treating every numeric ``w:vertAlign`` run as a
    citation style marker changes those documents to superscript references
    accidentally.  Keep the legacy convenience for a deliberately isolated
    numeric sample (the common ``1–3`` citation marker), while requiring that
    the run be standalone in its paragraph so formula-context digits are
    never used to infer citation formatting.
    """
    for paragraph in document.paragraphs:
        runs = paragraph.runs
        for index, run in enumerate(runs):
            value = run.text.strip()
            marker = run._r.find(".//" + qn("w:vertAlign"))
            if marker is None or marker.get(qn("w:val")) != "superscript":
                continue
            if not re.fullmatch(r"[0-9]+(?:[,–-][0-9]+)*", value):
                continue
            # Adjacent baseline runs are prose/formula context rather than a
            # standalone citation specimen.  Empty runs are ignored because
            # Word may emit them for formatting boundaries.
            previous = next((item.text.strip() for item in reversed(runs[:index]) if item.text.strip()), "")
            following = next((item.text.strip() for item in runs[index + 1 :] if item.text.strip()), "")
            if previous or following:
                continue
            return True
    return False


FIGURE_CAPTION_RE = re.compile(
    r"\s*(?:Supplementary\s+Fig\.|Figure|Scheme|Chart)\s+[A-Za-z0-9]+[.:|]?",
    re.IGNORECASE,
)
FIGURE_CAPTION_SLOT_RE = re.compile(
    r"\s*\[(?:Figure|Scheme|Chart)\s+Caption\]", re.IGNORECASE
)
CAPTION_LABEL_RE = re.compile(
    r"^\s*(?:\*{1,3}|_{1,3})?\s*(Supplementary\s+Fig\.|Figure|Scheme|Chart)\s+[A-Za-z]*\d+\s*[.:]?\s*(?:\*{1,3}|_{1,3})?\s*",
    re.IGNORECASE,
)


DUAL_CAPTION_LABEL_RE = re.compile(
    r"^\s*(?P<emphasis>\*{1,3}|_{1,3})?(?P<kind>Figure|Scheme|Chart)\s+"
    r"(?P<original>[A-Za-z]*\d+)\s*\|\s*(?P<prefix>[A-Za-z]+)\d*\."
    r"(?(emphasis)(?P=emphasis))\s*",
    re.IGNORECASE,
)


def _caption_kind(caption: str) -> str:
    """Return the caption series: Figure, Scheme, Chart or Supplementary Fig.

    A caption without a recognized label, including an empty caption, belongs
    to the Figure series.
    """
    dual = DUAL_CAPTION_LABEL_RE.match(caption)
    if dual:
        return dual["kind"].capitalize()
    match = CAPTION_LABEL_RE.match(caption)
    raw_kind = match.group(1) if match else "Figure"
    return "Supplementary Fig." if raw_kind.lower().startswith("supplementary") else raw_kind.capitalize()


def _numbered_caption(caption: str, number: int, prefix: str) -> tuple[str, str]:
    dual = DUAL_CAPTION_LABEL_RE.match(caption)
    if dual:
        label = (
            f"{dual['kind'].capitalize()} {dual['original']} | "
            f"{dual['prefix']}{number}"
        )
        return label, f"{label}. {caption[dual.end():]}".rstrip()
    match = CAPTION_LABEL_RE.match(caption)
    kind = _caption_kind(caption)
    body = caption[match.end():].strip() if match else caption.strip()
    label = f"{kind} {prefix}{number}"
    return label, f"{label}. {body}".rstrip()


def _next_caption_number(caption: str, counters: dict[tuple[str, str], int]) -> int:
    """Advance the caption's series and return the number its label shows.

    Figure, Scheme, Chart and Supplementary Fig. captions keep independent
    series. A dual caption such as ``Scheme 2 | R.`` still advances its kind
    series, but the number it shows comes from a sequence keyed by the dual
    letter prefix (``R``) and shared across caption kinds, so two kinds never
    print the same ``R`` number.
    """
    kind_key = ("kind", _caption_kind(caption))
    counters[kind_key] = counters.get(kind_key, 0) + 1
    dual = DUAL_CAPTION_LABEL_RE.match(caption)
    if not dual:
        return counters[kind_key]
    dual_key = ("dual", dual["prefix"].upper())
    counters[dual_key] = counters.get(dual_key, 0) + 1
    return counters[dual_key]


def _is_figure_caption_text(text: str) -> bool:
    """Recognize rendered captions and ACS-style placeholder caption slots."""
    normalized = inline_key(text)
    return is_caption(text) or bool(FIGURE_CAPTION_RE.match(normalized) or FIGURE_CAPTION_SLOT_RE.match(normalized))


def _figure_groups(blocks: Sequence[Block]) -> tuple[tuple[tuple[Block, ...], Block | None, str], ...]:
    """Split Markdown into text runs and image/caption pairs.

    A caption immediately following an image is the visible caption. A
    descriptive image alt text remains a usable fallback; an empty alt or a
    media filename is not promoted to a generated caption. The authored alt
    stays on the image block for accessibility metadata.
    """
    groups: list[tuple[tuple[Block, ...], Block | None, str]] = []
    text: list[Block] = []
    index = 0
    while index < len(blocks):
        block = blocks[index]
        if block.kind != "image":
            text.append(block)
            index += 1
            continue
        following = blocks[index + 1] if index + 1 < len(blocks) else None
        caption, consumed = _image_visible_caption(block, following)
        groups.append((tuple(text), block, caption))
        text = []
        index += 2 if consumed else 1
    groups.append((tuple(text), None, ""))
    return tuple(groups)


def _table_audit(
    block: Block,
    *,
    label: str,
    number: int,
    numbering: str,
    span: str,
) -> dict[str, object]:
    """Assembly-manifest record for one table caption."""
    return {
        "number": number,
        "label": label,
        "caption": block.text,
        "role": "table_caption",
        "numbering": numbering,
        "span": span,
    }


def _section_break_node(section) -> object:
    paragraph = OxmlElement("w:p")
    properties = OxmlElement("w:pPr")
    properties.append(copy.deepcopy(section))
    paragraph.append(properties)
    return paragraph


def _page_break_node() -> object:
    paragraph = OxmlElement("w:p")
    run = OxmlElement("w:r")
    node = OxmlElement("w:br")
    node.set(qn("w:type"), "page")
    run.append(node)
    paragraph.append(run)
    return paragraph


def _section_column_count(section) -> int:
    columns = section.find(qn("w:cols"))
    if columns is None:
        return 1
    return max(1, int(columns.get(qn("w:num"), "1")))


def _page_span_last_index(blocks: Sequence[Block], index: int, section, table_span: str) -> int | None:
    """Return the last block of a page-span table group, if one starts here.

    The group is the caption (when present), the table, and the table notes
    that follow it. A one-column section is already full width, so it does
    not need extra section breaks. Span is never inferred from column count.
    """

    if _section_column_count(section) <= 1:
        return None
    block = blocks[index]
    if block.kind == "table_caption":
        if index + 1 >= len(blocks) or blocks[index + 1].kind != "table":
            return None
        caption, table = block, blocks[index + 1]
        last = index + 1
    elif block.kind == "table":
        if index > 0 and blocks[index - 1].kind == "table_caption":
            return None
        caption, table = None, block
        last = index
    else:
        return None
    if resolved_table_option(table, caption, "span", table_span) != "page":
        return None
    while last + 1 < len(blocks) and blocks[last + 1].kind == "table_foot":
        last += 1
    return last


def _table_widths_mode(blocks: Sequence[Block], index: int) -> str:
    block = blocks[index]
    if block.kind != "table":
        return "fixed"
    caption = blocks[index - 1] if index and blocks[index - 1].kind == "table_caption" else None
    return resolved_table_option(block, caption, "widths", "fixed")


def _section_orientation(section) -> str:
    page = section.find(qn("w:pgSz"))
    if page is None:
        return "portrait"
    width = int(page.get(qn("w:w"), "12240"))
    height = int(page.get(qn("w:h"), "15840"))
    return "landscape" if width > height else "portrait"


def _section_geometry(section) -> tuple[int, int, int, int, int, int]:
    """Return page and margin geometry from a ``w:sectPr`` XML element."""
    page = section.find(qn("w:pgSz"))
    margins = section.find(qn("w:pgMar"))
    if page is None:
        page_width, page_height = 12240, 15840
    else:
        page_width = int(page.get(qn("w:w"), "12240"))
        page_height = int(page.get(qn("w:h"), "15840"))
    if margins is None:
        return tuple(value * 635 for value in (page_width, page_height, 1440, 1440, 1440, 1440))
    return tuple(
        value * 635
        for value in (
            page_width,
            page_height,
            int(margins.get(qn("w:top"), "1440")),
            int(margins.get(qn("w:bottom"), "1440")),
            int(margins.get(qn("w:left"), "1440")),
            int(margins.get(qn("w:right"), "1440")),
        )
    )


def _section_text_height_twips(section) -> int:
    size = section.find(qn("w:pgSz"))
    margins = section.find(qn("w:pgMar"))
    height = int(size.get(qn("w:h"), "15840")) if size is not None else 15840
    top = int(margins.get(qn("w:top"), "1440")) if margins is not None else 1440
    bottom = int(margins.get(qn("w:bottom"), "1440")) if margins is not None else 1440
    return max(1, height - top - bottom)


def _section_width_twips(section) -> int:
    page = section.find(qn("w:pgSz"))
    margins = section.find(qn("w:pgMar"))
    if page is None or margins is None:
        return 7200
    width = int(page.get(qn("w:w"), "12240"))
    left = int(margins.get(qn("w:left"), "0"))
    right = int(margins.get(qn("w:right"), "0"))
    columns = section.find(qn("w:cols"))
    count = _section_column_count(section)
    gap = int(columns.get(qn("w:space"), "0")) if columns is not None else 0
    return max(1, (width - left - right - gap * max(count - 1, 0)) // count)


def _with_column_layout(section, layout: str):
    if layout not in {"one", "two"}:
        raise ValueError("image columns must be one or two")
    section = copy.deepcopy(section)
    columns = section.find(qn("w:cols"))
    if columns is None:
        columns = OxmlElement("w:cols")
        section.append(columns)
    if layout == "one":
        columns.attrib.pop(qn("w:num"), None)
        columns.attrib.pop(qn("w:space"), None)
    else:
        columns.set(qn("w:num"), "2")
        columns.set(qn("w:space"), columns.get(qn("w:space"), "475"))
    return section


def _with_page_orientation(section, orientation: str):
    if orientation not in {"portrait", "landscape"}:
        raise ValueError("image orientation must be portrait or landscape")
    section = copy.deepcopy(section)
    page = section.find(qn("w:pgSz"))
    if page is None:
        page = OxmlElement("w:pgSz")
        section.insert(0, page)
    width = int(page.get(qn("w:w"), "12240"))
    height = int(page.get(qn("w:h"), "15840"))
    if orientation == "portrait" and width > height:
        width, height = height, width
    elif orientation == "landscape" and width < height:
        width, height = height, width
    page.set(qn("w:w"), str(width))
    page.set(qn("w:h"), str(height))
    if orientation == "landscape":
        page.set(qn("w:orient"), "landscape")
    else:
        page.attrib.pop(qn("w:orient"), None)
    return section


def _with_continuous_section(section):
    """Return a section whose transition is explicitly continuous."""
    section = copy.deepcopy(section)
    section_type = section.find(qn("w:type"))
    if section_type is None:
        section_type = OxmlElement("w:type")
        section.insert(0, section_type)
    section_type.set(qn("w:val"), "continuous")
    return section


def _apply_template_run_formatting(element, prototype) -> None:
    _strip_fonts(element)
    for color in list(element.iter(qn("w:color"))):
        color.getparent().remove(color)
    if prototype is None:
        return
    base = _run_prototype(prototype, prefer_long=True)
    base_rpr = _sanitize_run_properties(base.find(qn("w:rPr")) if base is not None else None)
    for run in element.findall(".//" + qn("w:r")):
        source = run.find(qn("w:rPr"))
        if source is not None:
            run.remove(source)
        if base_rpr is not None:
            run.insert(0, copy.deepcopy(base_rpr))
        target_rpr = run.find(qn("w:rPr"))
        merged_rpr = _copy_positive_markers(source, target_rpr)
        if target_rpr is None and merged_rpr is not None and len(merged_rpr):
            run.insert(0, merged_rpr)


def _clone_rendered_block(
    block: Block,
    target: DocumentType,
    styles: Mapping[str, str],
    prototypes: _TemplatePrototypes,
    *,
    equation_number: int | None = None,
    table_number: int | None = None,
    number_prefix: str = "",
    body_font_size: float | None = None,
    caption_font_size: float | None = None,
    keep_with_next: bool = False,
    table_grouping: str = "auto",
) -> list:
    """Render one block and graft the template's paragraph prototype."""
    p = prototypes.paragraphs
    if block.kind == "table_caption":
        options = dict(block.options)
        authored_label = options.get("caption_label", "")
        supplementary = re.match(r"(?i)supplementary\s+table\b", block.text or "")
        if authored_label:
            label = authored_label + options.get("caption_punctuation", ".")
        elif table_number is None:
            label = "Supplementary Table." if supplementary else "Table."
        elif supplementary:
            label = f"Supplementary Table {number_prefix}{table_number}."
        else:
            label = f"Table {number_prefix}{table_number}."
        body = block.text or ""
        if supplementary:
            body = re.sub(r"(?i)^supplementary\s+table\s*\d*\s*[.:]?\s*", "", body).strip()
        gap = options.get("caption_gap", " ") if authored_label else " "
        preserve = "table_caption" in getattr(target.part, "_docforge_preserve_caption_roles", ())
        paragraph = _new_paragraph(
            target,
            styles["table_caption"],
            f"**{label}**{gap if body else ''}{body}".strip(),
            prototype=p.get("table_caption"),
            preserve_prototype=preserve,
        )
        _format_caption_runs(paragraph, caption_font_size, preserve_prototype=preserve)
        _set_paragraph_flag(paragraph, "w:keepNext")
        return [paragraph]
    if block.kind in {"keywords", "table_foot", "back_matter_heading", "back_matter_body", "toc_text"}:
        paragraph = _new_paragraph(target, styles[block.kind], block.text, prototype=p.get(block.kind))
        if block.kind == "back_matter_heading":
            _set_paragraph_flag(paragraph, "w:keepNext")
            _set_heading_outline(paragraph, 1)
        if block.kind == "table_foot" and keep_with_next:
            _set_paragraph_flag(paragraph, "w:keepNext")
        return [paragraph]
    if block.kind == "algorithm":
        from docx.shared import Pt
        result = []
        for line in block.text.split("\n"):
            normalized = line.replace("\u00a0", " ").expandtabs(4)
            lead = len(normalized) - len(normalized.lstrip(" "))
            node = _new_paragraph(target, styles["algorithm"], normalized.lstrip(" "), prototype=p.get("algorithm"))
            paragraph = Paragraph(node, target._body)
            base = _style(target, styles["algorithm"]).paragraph_format.left_indent
            paragraph.paragraph_format.left_indent = Pt((base.pt if base else 0) + lead * _style_points(target, styles["algorithm"]) / 2)
            paragraph.paragraph_format.keep_together = True
            if styles["algorithm"] == styles["body"]:
                paragraph.alignment = 0
                for run in paragraph.runs:
                    run.font.name = "Consolas"
            result.append(node)
        return result
    if block.kind in {"paragraph", "reference"}:
        role = "reference" if block.kind == "reference" else "body"
        paragraph = _new_paragraph(target, styles[role], block.text, prototype=p.get(role))
        if block.kind == "paragraph":
            if body_font_size is not None:
                _override_run_size(paragraph, body_font_size)
        return [paragraph]
    if block.kind == "heading":
        level = min(max(block.level, 1), 3)
        role = f"heading_{level}"
        # Markdown heading text is authored content.  Preserve its case even
        # when a template uses an uppercase Heading 1 style; style formatting
        # must not rewrite the source text.
        heading = _new_paragraph(target, styles[role], block.text, prototype=p.get(role), bold_default=False)
        if level == 2:
            _suppress_heading_list(heading, Paragraph(heading, target._body).style)
        _set_paragraph_flag(heading, "w:keepNext")
        return [heading]
    if block.kind in {"paragraph", "reference", "quote", "ordered", "bullet", "code", "equation", "table", "separator"}:
        generated = render_blocks_to_doc(
            [block],
            equation_start=equation_number or 1,
            number_prefix=number_prefix,
            table_grouping=table_grouping,
        )
        result: list = []
        width = _body_column_width_twips(target)
        for child in generated._element.body.iterchildren():
            if child.tag == qn("w:sectPr"):
                continue
            clone = copy.deepcopy(child)
            remap_image_relationships(clone, generated, target)
            _remap_styles(clone, generated, target)
            _fit_tables(clone, width)
            if block.kind == "equation":
                _add_body_style(clone, styles["body"])
                _strip_fonts(clone)
            if block.kind in {"paragraph", "reference", "quote", "ordered", "bullet"}:
                properties = clone.find(qn("w:pPr"))
                if properties is None:
                    properties = OxmlElement("w:pPr")
                    clone.insert(0, properties)
                old_properties = properties
                source_properties = (
                    _clean_paragraph_prototype(p.get("body"), keep_alignment=styles["body"] == "Normal")
                    if p.get("body") is not None else None
                )
                # Keep list indentation and quote offsets from the generated
                # paragraph while importing the template's font/spacing.
                keep = {qn("w:ind"), qn("w:numPr"), qn("w:tabs")}
                if styles["body"] == "Normal":
                    keep.add(qn("w:jc"))
                for child_prop in list(old_properties):
                    if child_prop.tag not in keep and child_prop.tag != qn("w:pStyle"):
                        old_properties.remove(child_prop)
                if source_properties is not None:
                    source_ppr = source_properties.find(qn("w:pPr"))
                    if source_ppr is not None:
                        for child_prop in source_ppr:
                            if child_prop.tag not in {qn("w:pStyle"), qn("w:ind"), qn("w:numPr")} and old_properties.find(child_prop.tag) is None:
                                old_properties.append(copy.deepcopy(child_prop))
                _apply_style_to_paragraph(clone, target, styles["body"])
                _apply_template_run_formatting(clone, p.get("body"))
            if block.kind == "table":
                # Rebuild cell text through the template inline codec so cell
                # roles and optional native math apply consistently.
                for row_index, row in enumerate(clone.findall(qn("w:tr"))):
                    role = "table_head" if row_index == 0 else "table_body"
                    for column_index, cell in enumerate(row.findall(qn("w:tc"))):
                        for paragraph in list(cell.findall(qn("w:p"))):
                            merge = cell.find(qn("w:tcPr") + "/" + qn("w:vMerge"))
                            content = "" if merge is not None and merge.get(qn("w:val")) != "restart" else block.rows[row_index][column_index]
                            replacement = _new_paragraph(target, styles[role], content, prototype=p.get(role))
                            cell.replace(paragraph, replacement)
                    for paragraph in row.iter(qn("w:p")):
                        _apply_style_to_paragraph(paragraph, target, styles[role])
                        for tag in ("spacing", "ind"):
                            for node in list(paragraph.findall(qn("w:pPr") + "/" + qn("w:" + tag))):
                                node.getparent().remove(node)
                    # Apply explicit Markdown alignment after the template
                    # role, which deliberately removes competing direct jc.
                    for column_index, cell in enumerate(row.findall(qn("w:tc"))):
                        explicit = block.alignments[column_index] if column_index < len(block.alignments) else ""
                        if explicit:
                            alignment = {
                                "left": WD_ALIGN_PARAGRAPH.LEFT,
                                "center": WD_ALIGN_PARAGRAPH.CENTER,
                                "right": WD_ALIGN_PARAGRAPH.RIGHT,
                            }[explicit]
                            for paragraph in cell.findall(qn("w:p")):
                                Paragraph(paragraph, target._body).alignment = alignment
                if keep_with_next:
                    rows = clone.findall(qn("w:tr"))
                    if rows:
                        for paragraph in rows[-1].iter(qn("w:p")):
                            _set_paragraph_flag(paragraph, "w:keepNext")
            result.append(clone)
        # Drop the standalone trailing blank that follows a table when notes
        # keep with that table; notes should sit immediately underneath.
        if block.kind == "table" and keep_with_next:
            while result and result[-1].tag == qn("w:p") and not "".join(result[-1].itertext()).strip():
                result.pop()
        return result
    return []


_DRAWING_ID_BASE = 1000


def _drawing_id_allocator(document: DocumentType) -> Callable[[], int]:
    """Return a callable that hands out ``wp:docPr`` ids unused in the package.

    Word requires every drawing id to be unique across the main document,
    headers, footers, notes and comments. All XML parts are scanned once, so a
    retained template drawing such as a header logo keeps its id and generated
    drawings never repeat it. The ids are independent of caption numbers,
    which repeat across the Figure, Scheme, Chart and dual sequences.
    """
    used: set[int] = set()
    parser = etree.XMLParser(resolve_entities=False, no_network=True)
    for part in document.part.package.iter_parts():
        element = getattr(part, "_element", None)
        if element is None:
            blob = getattr(part, "blob", None) or b""
            if b"docPr" not in blob:
                continue
            try:
                element = etree.fromstring(blob, parser)
            except etree.XMLSyntaxError:
                continue
        for node in element.iter(qn("wp:docPr")):
            value = (node.get("id") or "").strip()
            if value.isdigit():
                used.add(int(value))
    candidate = _DRAWING_ID_BASE

    def allocate() -> int:
        nonlocal candidate
        candidate += 1
        while candidate in used:
            candidate += 1
        used.add(candidate)
        return candidate

    return allocate


def _clone_figure(
    target: DocumentType,
    image: Block,
    caption: str,
    prototype: _TemplateRegion | None,
    caption_prototype,
    caption_style_id: str,
    caption_number: int,
    section_width_twips: int | None = None,
    section_height_twips: int | None = None,
    number_prefix: str = "",
    caption_font_size: float | None = None,
    *,
    drawing_id: int,
    size: tuple[int, int] | None = None,
) -> list:
    """Clone one image and its caption.

    ``caption_number`` is the number printed in the caption label;
    ``drawing_id`` is the package-unique ``wp:docPr`` id. They are separate
    because caption numbers repeat across caption sequences.
    """
    image_path = Path(image.path)
    if not image_path.is_file():
        raise FileNotFoundError(f"Markdown image does not exist: {image_path}")
    image_bytes = (image_path.read_bytes() if size is not None and image_path.suffix.casefold() == ".png"
                   else _word_compatible_image_bytes(image_path))
    height_twips = section_height_twips or _section_text_height_twips(target.sections[-1]._sectPr)
    points = caption_font_size or _style_points(target, caption_style_id)
    width_twips = section_width_twips or _body_column_width_twips(target)
    chars_per_line = max(1, width_twips / (points * 10))
    lines = max(1, int(len(caption) / chars_per_line) + 1) if caption.strip() else 0
    allowance = (lines * points * 1.3 + 24) * 20
    limit = max(1, int((height_twips - allowance) * 635))
    fitted = fit_figure_size(size, width=width_twips * 635, height=limit) if size is not None else None
    if prototype is not None and prototype.image_node is not None:
        paragraph = copy.deepcopy(prototype.image_node)
        properties = paragraph.find(qn("w:pPr"))
        if properties is None:
            properties = OxmlElement("w:pPr")
            paragraph.insert(0, properties)
        for child in list(paragraph):
            if child.tag != qn("w:pPr"):
                paragraph.remove(child)
        old_run = next(iter(prototype.image_node.findall(".//" + qn("w:r"))), None)
        run = OxmlElement("w:r")
        if old_run is not None and old_run.find(qn("w:rPr")) is not None:
            run.append(copy.deepcopy(old_run.find(qn("w:rPr"))))
        drawing = next(iter(prototype.image_node.findall(".//" + qn("w:drawing"))), None)
        if drawing is None:
            raise ValueError("Figure prototype has no drawing")
        drawing = copy.deepcopy(drawing)
        relation_id, _ = target.part.get_or_add_image(BytesIO(image_bytes))
        for blip in drawing.iter(qn("a:blip")):
            blip.set(qn("r:embed"), relation_id)
        # Keep the template drawing style, but replace template-specific crop
        # metadata and size the new asset to the available section width.
        for source_rect in list(drawing.iter(qn("a:srcRect"))):
            source_rect.attrib.clear()
        extent = next(iter(drawing.iter(qn("wp:extent"))), None)
        source_extent = next(iter(prototype.image_node.iter(qn("wp:extent"))), None)
        if extent is not None and source_extent is not None:
            width = (
                section_width_twips * 635
                if section_width_twips is not None
                else int(source_extent.get("cx", "1"))
            )
            image_width, image_height = _image_dimensions(image_path, image_bytes)
            ratio = image_height / max(1, image_width)
            height = max(1, round(width * ratio))
            if fitted is not None:
                width, height = fitted
            extent.set("cx", str(width))
            extent.set("cy", str(height))
            for xfrm in drawing.iter(qn("a:xfrm")):
                ext = next(iter(xfrm.iter(qn("a:ext"))), None)
                if ext is not None:
                    ext.set("cx", str(width))
                    ext.set("cy", str(height))
        for doc_pr in drawing.iter(qn("wp:docPr")):
            doc_pr.set("id", str(drawing_id))
            doc_pr.set("name", image_path.stem)
        run.append(drawing)
        paragraph.append(run)
        _set_paragraph_flag(paragraph, "w:keepNext")
    else:
        # Templates without explicit figure slots still receive a real inline
        # drawing, constrained to the current section column.
        temporary = Document()
        picture = temporary.add_paragraph()
        available = section_width_twips * 635 if section_width_twips is not None else _body_column_width_twips(target) * 635
        width = min(914400 * 6.5, max(914400, available))
        height = None
        if fitted is not None:
            width, height = fitted
        picture.add_run().add_picture(BytesIO(image_bytes), width=width, height=height)
        paragraph = copy.deepcopy(picture._p)
        _set_paragraph_flag(paragraph, "w:keepNext")
        relation_id, _ = target.part.get_or_add_image(BytesIO(image_bytes))
        for blip in paragraph.iter(qn("a:blip")):
            blip.set(qn("r:embed"), relation_id)
        # The scratch document numbers its drawing from 1; take a
        # package-unique id instead.
        for doc_pr in paragraph.iter(qn("wp:docPr")):
            doc_pr.set("id", str(drawing_id))
    _set_drawing_description(paragraph, _drawing_description(image.text, caption))
    for extent in paragraph.iter(qn("wp:extent")):
        cx, cy = int(extent.get("cx")), int(extent.get("cy"))
        if cy > limit:
            new_width = max(1, round(cx * limit / cy))
            extent.set("cx", str(new_width))
            extent.set("cy", str(limit))
            for other in paragraph.iter(qn("a:ext")):
                if other.get("cx") == str(cx) and other.get("cy") == str(cy):
                    other.set("cx", str(new_width))
                    other.set("cy", str(limit))
    if not caption.strip():
        return [paragraph]
    label, caption_text = _numbered_caption(caption, caption_number, number_prefix)
    if not image.text.strip():
        _set_drawing_description(paragraph, _drawing_description("", caption_text))
    caption_text = f"**{label}.**{caption_text[len(label) + 1:]}"
    preserve = "caption" in getattr(target.part, "_docforge_preserve_caption_roles", ())
    cap = _new_paragraph(target, caption_style_id, caption_text, prototype=caption_prototype,
                         preserve_prototype=preserve)
    _set_paragraph_flag(cap, "w:keepLines")
    _format_caption_runs(cap, caption_font_size, preserve_prototype=preserve)
    return [paragraph, cap]


def _rasterize_figure(path: Path):
    """Load a figure into a Pillow image, rasterizing the first PDF page."""
    if path.suffix.lower() != ".pdf":
        return Image.open(path)
    try:
        import fitz  # type: ignore[import-not-found]
    except ImportError as exc:
        raise ValueError("PDF figures require the optional PyMuPDF dependency") from exc
    document = fitz.open(path)
    try:
        if document.page_count < 1:
            raise ValueError(f"PDF figure has no pages: {path}")
        page = document.load_page(0)
        pixmap = page.get_pixmap(alpha=False)
        return Image.open(BytesIO(pixmap.tobytes("png")))
    finally:
        document.close()


def _image_dimensions(path: Path, payload: bytes | None = None) -> tuple[int, int]:
    if payload is not None:
        with Image.open(BytesIO(payload)) as image:
            return image.size
    with _rasterize_figure(path) as image:
        return image.size


def _word_compatible_image_bytes(image_path: Path, *, max_dimension: int = 4096) -> bytes:
    """Return a white-flattened RGB PNG payload for reliable Word rendering."""
    with _rasterize_figure(image_path) as source:
        if source.mode in {"RGBA", "LA"} or "transparency" in source.info:
            rgba = source.convert("RGBA")
            background = Image.new("RGBA", rgba.size, (255, 255, 255, 255))
            background.alpha_composite(rgba)
            image = background.convert("RGB")
        else:
            image = source.convert("RGB")
        if max(image.size) > max_dimension:
            scale = max_dimension / max(image.size)
            image = image.resize(
                (max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                Image.Resampling.LANCZOS,
            )
        payload = BytesIO()
        image.save(payload, format="PNG", optimize=False)
        return payload.getvalue()


def _section_columns(document: DocumentType, index: int = 1) -> int:
    section = document.sections[min(index, len(document.sections) - 1)]
    columns = section._sectPr.find(qn("w:cols"))
    if columns is None:
        return 1
    return max(1, int(columns.get(qn("w:num"), "1")))


def _set_body_columns(
    section_breaks: Sequence,
    layout: str,
    document: DocumentType,
) -> None:
    """Apply an explicit one/two-column choice to the generated body section."""
    if layout == "template":
        return
    if layout not in {"one", "two"}:
        raise ValueError("columns must be one of: template, one, two")
    if len(section_breaks) >= 2:
        properties = section_breaks[1].find(qn("w:pPr"))
        section = properties.find(qn("w:sectPr"))
    else:
        section = document._element.body.sectPr
    columns = section.find(qn("w:cols"))
    if columns is None:
        columns = OxmlElement("w:cols")
        section.append(columns)
    if layout == "one":
        columns.attrib.pop(qn("w:num"), None)
        columns.attrib.pop(qn("w:space"), None)
    else:
        columns.set(qn("w:num"), "2")
        columns.set(qn("w:space"), columns.get(qn("w:space"), "475"))


def _insert_before(body, anchor, nodes: Iterable) -> None:
    index = list(body).index(anchor)
    for node in nodes:
        body.insert(index, node)
        index += 1


def _load_template_document(path: Path) -> DocumentType:
    """Load a clean view of a DOCX or DOTX template.

    Reviewed templates may hide the role prototypes in ``w:ins`` nodes, which
    python-docx does not expose.  Work on a temporary copy, accept revisions,
    and then normalize DOTX's main-part content type before opening it.  The
    caller's source package is never modified and the returned document is an
    ordinary in-memory python-docx document.
    """
    with tempfile.TemporaryDirectory(prefix="docforge-template-") as directory:
        accepted = Path(directory) / path.name
        shutil.copyfile(path, accepted)
        accept_docx_revisions(accepted)
        try:
            return Document(accepted)
        except ValueError as error:
            template_type = b"application/vnd.openxmlformats-officedocument.wordprocessingml.template.main+xml"
            document_type = b"application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"
            try:
                with zipfile.ZipFile(accepted) as source:
                    content_types = source.read("[Content_Types].xml")
                    if template_type not in content_types:
                        raise error
                    normalized = Path(directory) / "template.docx"
                    with zipfile.ZipFile(normalized, "w", zipfile.ZIP_DEFLATED) as target:
                        for info in source.infolist():
                            payload = source.read(info.filename)
                            if info.filename == "[Content_Types].xml":
                                payload = payload.replace(template_type, document_type)
                            target.writestr(info, payload)
                    return Document(normalized)
            except (KeyError, OSError, zipfile.BadZipFile):
                raise error


def _geometry(document: DocumentType) -> tuple[tuple[int, int, int, int, int, int], ...]:
    return tuple(
        (
            section.page_width,
            section.page_height,
            section.top_margin,
            section.bottom_margin,
            section.left_margin,
            section.right_margin,
        )
        for section in document.sections
    )


def _update_fields(document: DocumentType, *, enabled: bool = False) -> None:
    """Request field refresh when a native TOC was explicitly requested."""
    settings = document.settings.element
    node = settings.find(qn("w:updateFields"))
    if node is not None:
        settings.remove(node)
    if enabled:
        node = OxmlElement("w:updateFields")
        node.set(qn("w:val"), "true")
        settings.append(node)


def _source_part(rels_name: str) -> str | None:
    path = PurePosixPath(rels_name)
    if path.parent.name != "_rels" or not path.name.endswith(".rels"):
        return None
    return str(path.parent.parent / path.name[:-5])


def _target(source: str, value: str) -> str:
    if value.startswith("/"):
        return value[1:]
    return str(PurePosixPath(source).parent / value)


def _used_rel_ids(payload: bytes) -> set[str]:
    root = etree.fromstring(payload)
    return {
        value
        for element in root.iter()
        for attribute, value in element.attrib.items()
        if attribute.startswith("{" + REL_NS + "}") and value
    }


def _prune_images(path: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    targets: set[str] = set()
    for rels_name, payload in list(files.items()):
        source = _source_part(rels_name)
        if source is None or source not in files:
            continue
        root = etree.fromstring(payload)
        used = _used_rel_ids(files[source])
        changed = False
        for relationship in list(root):
            if not relationship.get("Type", "").endswith("/image"):
                continue
            relation_id = relationship.get("Id", "")
            if relation_id not in used:
                root.remove(relationship)
                changed = True
            else:
                targets.add(_target(source, relationship.get("Target", "")))
        if changed:
            files[rels_name] = etree.tostring(
                root, xml_declaration=True, encoding="UTF-8", standalone=True
            )
    for name in list(files):
        if name.startswith("word/media/") and name not in targets:
            del files[name]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, payload in files.items():
            archive.writestr(name, payload)


def _verify_images(path: Path) -> None:
    with zipfile.ZipFile(path) as archive:
        files = {name: archive.read(name) for name in archive.namelist()}
    targets: set[str] = set()
    for rels_name, payload in files.items():
        source = _source_part(rels_name)
        if source is None or source not in files:
            continue
        root = etree.fromstring(payload)
        used = _used_rel_ids(files[source])
        for relationship in root:
            if not relationship.get("Type", "").endswith("/image"):
                continue
            relation_id = relationship.get("Id", "")
            if relation_id not in used:
                raise RuntimeError(f"Unused image relationship: {rels_name}#{relation_id}")
            target = _target(source, relationship.get("Target", ""))
            if target not in files:
                raise RuntimeError(f"Missing image target: {target}")
            targets.add(target)
    leftovers = [name for name in files if name.startswith("word/media/") and name not in targets]
    if leftovers:
        raise RuntimeError(f"Unreferenced image parts remain: {leftovers[:10]}")


def _package_text(path: Path) -> str:
    fragments: list[str] = []
    with zipfile.ZipFile(path) as archive:
        for name in archive.namelist():
            if not name.startswith("word/") or not name.endswith(".xml"):
                continue
            try:
                root = etree.fromstring(archive.read(name))
            except etree.XMLSyntaxError:
                continue
            fragments.extend(node.text or "" for node in root.iter(qn("w:t")))
            fragments.extend(node.text or "" for node in root.iter(qn("w:instrText")))
    return "\n".join(fragments)


def verify_template_output(
    path: Path,
    *,
    expected_sections: int | None = None,
    expected_geometry: Sequence[tuple[int, int, int, int, int, int]] | None = None,
    expected_body_columns: int | None = None,
    body_section_index: int = 1,
    expected_reference_labels: Sequence[str] | None = None,
) -> dict[str, object]:
    verify_navigation_headings(path)
    verify_image_relationships(path)
    verify_hyperlink_relationships(path)
    verify_clean_review_state(path)
    _verify_images(path)
    with zipfile.ZipFile(path) as archive:
        settings = etree.fromstring(archive.read("word/settings.xml"))
        update_fields = settings.find(qn("w:updateFields"))
        if update_fields is not None and update_fields.get(qn("w:val"), "true").lower() in {"true", "1", "on"}:
            main = etree.fromstring(archive.read("word/document.xml"))
            if not any(re.match(r"\s*TOC\b", node.text or "") for node in main.iter(qn("w:instrText"))):
                raise RuntimeError("Generated DOCX enables automatic field updates without a native TOC")
        unsafe = re.compile(r"\b(?:INCLUDETEXT|INCLUDEPICTURE|DDE(?:AUTO)?|LINK)\b", re.IGNORECASE)
        for name in archive.namelist():
            if not name.startswith("word/") or not name.endswith(".xml"):
                continue
            root = etree.fromstring(archive.read(name))
            field_codes = " ".join(node.text or "" for node in root.iter(qn("w:instrText")))
            if unsafe.search(field_codes):
                raise RuntimeError(f"Unsafe external-file field remains in generated DOCX: {name}")
    document = Document(path)
    geometry = _geometry(document)
    if expected_sections is not None and len(document.sections) != expected_sections:
        raise RuntimeError(
            f"Template section count changed: expected {expected_sections}, found {len(document.sections)}"
        )
    if expected_geometry is not None and tuple(expected_geometry) != geometry:
        raise RuntimeError("Template page geometry changed during assembly")
    body_columns = _section_columns(document, body_section_index)
    if expected_body_columns is not None and body_columns != expected_body_columns:
        raise RuntimeError(
            f"Template body column count changed: expected {expected_body_columns}, found {body_columns}"
        )
    text = _package_text(path)
    lower = text.lower()
    retained = [token for token in FORBIDDEN_TOKENS if token in lower]
    if retained:
        raise RuntimeError(f"Template placeholder text remains: {retained}")
    if CITATION_RE.search(text):
        raise RuntimeError("Raw Markdown citation token remains in generated DOCX")
    if "\ue000" in text or "\ue001" in text:
        raise RuntimeError("Unmaterialized citation marker remains in generated DOCX")
    if expected_reference_labels is not None:
        paragraphs = [paragraph.text for paragraph in document.paragraphs]
        if expected_reference_labels and "REFERENCES" not in paragraphs:
            raise RuntimeError("Generated DOCX is missing the REFERENCES heading")
        for label in expected_reference_labels:
            prefix = f"{label}.\t"
            if sum(paragraph.startswith(prefix) for paragraph in paragraphs) != 1:
                raise RuntimeError(
                    f"Generated DOCX must contain exactly one bibliography entry labeled {label}"
                )
    return {
        "clean_review_state": True,
        "image_relationships": "resolved",
        "placeholder_tokens": [],
        "raw_citation_tokens": 0,
        "automatic_field_updates": update_fields is not None,
        "sections": len(document.sections),
        "body_columns": body_columns,
        "section_geometry": [list(value) for value in geometry],
    }


def _explicit_style_roles(profile: str) -> set[str]:
    """Return roles whose paragraph style the caller set explicitly.

    A font-only overlay does not choose a paragraph style, so it does not
    count. A legacy role-to-style map assigns every key.
    """
    if profile == "template":
        return set()
    path = Path(profile)
    if not path.is_file():
        return set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8-sig"))
    except json.JSONDecodeError:
        return set()
    if not isinstance(payload, dict):
        return set()
    if any(key in payload for key in ("schema", "roles", "policy")):
        roles = payload.get("roles", {})
        if not isinstance(roles, dict):
            return set()
        return {
            str(name)
            for name, spec in roles.items()
            if isinstance(spec, dict) and spec.get("word_style")
        }
    return {str(key) for key in payload}


def _prototype_style_id(element) -> str:
    properties = element.find(qn("w:pPr"))
    style = properties.find(qn("w:pStyle")) if properties is not None else None
    return style.get(qn("w:val")) if style is not None and style.get(qn("w:val")) else "Normal"


def _style_used_by_text(document: DocumentType, style_id: str) -> bool:
    return any(
        paragraph.text.strip() and paragraph.style is not None and paragraph.style.style_id == style_id
        for paragraph in document.paragraphs
    )


def _prototype_has_direct_cover_formatting(element) -> bool:
    """Return whether a cover sample carries alignment or run formatting.

    Named-style generation drops these when the sample's paragraph style is
    not the style selected for that role.
    """
    properties = element.find(qn("w:pPr"))
    if properties is not None and properties.find(qn("w:jc")) is not None:
        return True
    run = _run_prototype(element, prefer_long=True)
    if run is None:
        return False
    run_properties = run.find(qn("w:rPr"))
    if run_properties is None:
        return False
    for tag in ("sz", "b", "bCs", "i", "iCs", "color"):
        node = run_properties.find(qn("w:" + tag))
        if node is None:
            continue
        value = (node.get(qn("w:val")) or "").lower()
        if value in {"0", "false", "off", "none", "auto"}:
            continue
        return True
    return False


def _cover_style_conflicts(
    document: DocumentType,
    styles: Mapping[str, str],
    prototypes: _TemplatePrototypes,
    *,
    preserve: bool,
    explicit_roles: set[str],
    include_title: bool,
    include_authors: bool,
    include_affiliations: bool,
    include_contacts: bool,
) -> list[dict[str, object]]:
    """Report cover samples that a different named style would replace.

    Samples that already use the selected style stay under named-style
    authority and are not conflicts. Prototype preservation and an explicit
    role mapping are the two documented ways to choose otherwise.
    """
    if preserve:
        return []
    emitted: list[tuple[str, str]] = []
    if prototypes.paragraphs.get("supporting_information") is not None:
        emitted.append(("supporting_information", "body"))
    if include_title:
        emitted.append(("title", "title"))
    if include_authors:
        emitted.append(("authors", "authors"))
    if include_affiliations:
        emitted.append(("affiliations", "affiliations"))
    if include_contacts:
        emitted.append(("contacts", "affiliations"))
    conflicts: list[dict[str, object]] = []
    for prototype_role, style_role in emitted:
        if style_role in explicit_roles:
            continue
        prototype = prototypes.paragraphs.get(prototype_role)
        if prototype is None:
            continue
        selected = styles[style_role]
        prototype_style = _prototype_style_id(prototype)
        if prototype_style == selected:
            continue
        unused = not _style_used_by_text(document, selected)
        if not unused and not _prototype_has_direct_cover_formatting(prototype):
            continue
        conflicts.append({
            "role": prototype_role,
            "selected_style": selected,
            "prototype_style": prototype_style,
            "selected_style_unused": unused,
            "override": "--preserve-metadata-prototypes",
        })
    return conflicts


def assemble_markdown_template(
    inputs: Sequence[Path],
    *,
    template_path: Path,
    output: Path,
    metadata_path: Path | None = None,
    bibliography_path: Path | None = None,
    citation_base_path: Path | None = None,
    citation_format: str = "template",
    title: str = "",
    keep_comments: bool = False,
    skip_images: bool = False,
    columns: str = "template",
    figure_span: str = "column",
    font_family: str | None = None,
    east_asia_font: str | None = None,
    style_profile: str = "template",
    require_author_info: bool = False,
    preserve_metadata_prototypes: bool = False,
    preserve_caption_prototypes: bool = False,
    line_numbers: str = "template",
    include_title: bool = True,
    strip_level_one_headings: bool = False,
    heading_before: float | None = None,
    numbering_prefix: str = "",
    bibliography_scope: str = "auto",
    citation_numbering: str = "first-citation",
    bibliography_profile: str = "markdown",
    include_metadata_back_matter: bool = True,
    native_toc: bool = False,
    end_matter_placement: str = "source",
    inline_math: str = "runs",
    table_notes: str = "legacy",
    table_note_diagnostics: str = "warn",
    table_span: str = "column",
    table_grouping: str = "auto",
    restart_heading_numbering: bool = False,
    body_first_line_chars: float | None = None,
    page_break_before_h1: bool = False,
    body_font_size: float | None = None,
    abstract_font_size: float | None = None,
    caption_font_size: float | None = None,
    reference_font_size: float | None = None,
    force: bool = False,
    style_authority: object | None = None,
    figure_sizes: FigureSizes | None = None,
    clean_core_comments: bool = False,
    captions_path: Path | None = None,
    caption_figures: Sequence[Path] = (),
    caption_companions: Sequence[Path] = (),
    companion_prefix: str = "",
    companion_end_matter_placement: str = "source",
) -> AssemblyResult:
    requested_style_profile = style_profile
    validate_output_path(output)
    if output.exists() and not force:
        raise FileExistsError(f"Output exists; pass --force to overwrite: {output}")
    if not inputs:
        raise ValueError("Provide at least one Markdown input")
    if not template_path.is_file():
        raise FileNotFoundError(f"Template DOCX does not exist: {template_path}")
    _detect_format(template_path)
    if metadata_path is not None and not metadata_path.is_file():
        raise FileNotFoundError(f"Metadata Markdown does not exist: {metadata_path}")
    if bibliography_path is not None and not bibliography_path.is_file():
        raise FileNotFoundError(f"Bibliography JSON does not exist: {bibliography_path}")
    if citation_base_path is not None and not citation_base_path.is_file():
        raise FileNotFoundError(f"Citation base manifest does not exist: {citation_base_path}")
    if line_numbers not in {"template", "on", "off"}:
        raise ValueError("line_numbers must be one of: template, on, off")
    if columns not in {"template", "one", "two"}:
        raise ValueError("columns must be one of: template, one, two")
    if figure_span not in {"column", "page"}:
        raise ValueError("figure_span must be one of: column, page")
    if table_span not in {"column", "page"}:
        raise ValueError("table_span must be one of: column, page")
    if table_grouping not in {"auto", "off"}:
        raise ValueError("table_grouping must be one of: auto, off")
    if heading_before is not None and heading_before < 0:
        raise ValueError("heading_before must be nonnegative")
    if body_first_line_chars is not None and body_first_line_chars < 0:
        raise ValueError("body_first_line_chars must be nonnegative")
    for name, value in {
        "body_font_size": body_font_size,
        "abstract_font_size": abstract_font_size,
        "caption_font_size": caption_font_size,
        "reference_font_size": reference_font_size,
    }.items():
        if value is not None and value <= 0:
            raise ValueError(f"{name} must be positive")
    if not re.fullmatch(r"[A-Za-z]*", numbering_prefix):
        raise ValueError("numbering_prefix must contain only ASCII letters")
    if bibliography_scope not in {"auto", "all", "new-only"}:
        raise ValueError("bibliography_scope must be one of: auto, all, new-only")
    if citation_numbering not in {"first-citation", "source-order"}:
        raise ValueError("citation_numbering must be one of: first-citation, source-order")
    if bibliography_profile not in {"markdown", "plain"}:
        raise ValueError("bibliography_profile must be one of: markdown, plain")
    resolved_bibliography_scope = (
        "new-only" if bibliography_scope == "auto" and citation_base_path else
        "all" if bibliography_scope == "auto" else
        bibliography_scope
    )
    if resolved_bibliography_scope == "new-only" and citation_base_path is None:
        raise ValueError("bibliography_scope='new-only' requires citation_base_path")

    if end_matter_placement not in {"source", "end"}:
        raise ValueError("end_matter_placement must be source or end")
    if inline_math not in {"runs", "omml"}:
        raise ValueError("inline_math must be runs or omml")
    if table_notes not in {"legacy", "explicit"}:
        raise ValueError("table_notes must be one of: legacy, explicit")
    if table_note_diagnostics not in {"warn", "error", "ignore"}:
        raise ValueError("table_note_diagnostics must be one of: warn, error, ignore")
    template = _load_template_document(template_path)
    template.part._docforge_inline_math = inline_math
    if style_profile != "template":
        from ..style.profile import load_profile
        profile_path = Path(style_profile)
        raw = profile_path.read_text(encoding="utf-8-sig")
        payload = json.loads(raw) if raw.lstrip().startswith("{") else None
        if isinstance(payload, dict) and any(key in payload for key in ("schema", "roles", "policy")):
            if style_authority is not None:
                raise ValueError("Provide either --style v1 profile or style_authority")
            style_authority = load_profile(profile_path)
            style_profile = "template"
    if citation_format == "template":
        citation_style = (
            CitationStyle.SUPERSCRIPT
            if _template_uses_superscript_citations(template)
            else CitationStyle.BRACKETED
        )
    else:
        citation_style = CitationStyle.by_name(citation_format)
    caption_texts: list[str | None] = [None] * len(inputs)
    caption_record = None
    if captions_path is not None:
        from ..captions import expand_captions, reject_leftover_directives

        if metadata_path is not None:
            reject_leftover_directives(metadata_path.name, metadata_path.read_text(encoding="utf-8-sig"))
        caption_texts, caption_record = expand_captions(
            inputs, captions_path, numbering_prefix=numbering_prefix, figures=caption_figures,
            companions=caption_companions, companion_prefix=companion_prefix,
            end_matter_placement=end_matter_placement,
            companion_end_matter_placement=companion_end_matter_placement,
        )
    elif metadata_path is not None:
        from ..captions import reject_leftover_directives

        reject_leftover_directives(metadata_path.name, metadata_path.read_text(encoding="utf-8-sig"))
    blocks = tuple(
        block
        for path, caption_text in zip(inputs, caption_texts)
        for block in parse_markdown(
            path,
            text=caption_text,
            strip_comments=not keep_comments,
            table_notes=table_notes,
            table_note_diagnostics=table_note_diagnostics,
        )
    )
    if skip_images:
        blocks = tuple(block for block in blocks if block.kind != "image")
    bibliography_entries = load_json(bibliography_path) if bibliography_path else {}
    bibliography = {
        key: format_entry(entry, profile=bibliography_profile, label=key)
        for key, entry in bibliography_entries.items()
    }
    cited = _citation_keys(blocks)
    missing = sorted(set(cited) - set(bibliography))
    if missing:
        raise ValueError(f"Unknown citation key(s): {', '.join(missing)}")
    _reject_unsupported_citations(blocks)
    citation_base = _load_citation_base(citation_base_path) if citation_base_path else None
    used, mapping, inherited_citations = _citation_plan(
        _citation_uses(blocks), bibliography_entries, citation_base, numbering=citation_numbering
    )
    rendered = _replace_block_citations(blocks, mapping, citation_style, inherited=inherited_citations)
    if citation_base is not None:
        # From here on ``citation_base`` holds only the keys that keep their
        # inherited number and are not numbered locally. The reference list
        # and role checks below list every other used key as a local entry.
        citation_base = {
            key: number for key, number in inherited_citations.items() if mapping[key] == number
        }
    abstract, body_blocks = _extract_abstract(rendered)
    keywords = tuple(block for block in body_blocks if block.kind == "keywords")
    body_blocks = tuple(block for block in body_blocks if block.kind != "keywords")
    deferred: list[Block] = []
    retained: list[Block] = []
    in_end_matter = False
    in_back_matter = False
    for block in body_blocks:
        if block.kind == "heading" and block.level == 1:
            label = block.text.strip().rstrip(":：").casefold()
            in_end_matter = label in {"table of contents", "graphical abstract", "toc"}
            in_back_matter = label in {
                "acknowledgments", "acknowledgements", "conflict of interest",
                "author contributions", "data availability", "code availability",
                "data and software availability", "supporting information",
            }
            if in_back_matter:
                block = Block("back_matter_heading", block.text, level=block.level)
        elif block.kind == "paragraph":
            if in_end_matter:
                block = Block("toc_text", block.text)
            elif in_back_matter:
                block = Block("back_matter_body", block.text)
        if in_end_matter and end_matter_placement == "end":
            deferred.append(block)
        else:
            retained.append(block)
    body_blocks = tuple(retained)
    # Supplementary-information templates carry an italic lead-in immediately
    # before the title.  Treat that source Markdown paragraph as front matter
    # so it is emitted with the template's original run metrics and does not
    # get duplicated in the generated body.
    front_note = None
    retained_blocks = []
    for block in body_blocks:
        plain = re.sub(r"[*_]+", "", block.text).strip().casefold() if block.kind == "paragraph" else ""
        if front_note is None and plain == "supplementary information for":
            front_note = block
            continue
        retained_blocks.append(block)
    body_blocks = tuple(retained_blocks)
    if strip_level_one_headings:
        body_blocks = tuple(
            block for block in body_blocks
            if not (block.kind == "heading" and block.level == 1)
        )

    metadata = parse_metadata(metadata_path) if metadata_path else ManuscriptMetadata()
    if require_author_info:
        missing = [
            field for field, value in (
                ("authors", metadata.authors),
                ("affiliations", metadata.affiliations),
            ) if not _is_filled_metadata(value)
        ]
        if not metadata.contacts or not all(map(_is_filled_metadata, metadata.contacts)):
            missing.append("contacts")
        if missing:
            raise ValueError("Missing required author information: " + ", ".join(missing))
    resolved_title = title.strip() or metadata.title
    if not resolved_title:
        raise ValueError("Template assembly requires --title or a TITLE metadata value")

    sections_before = len(template.sections)
    geometry = _geometry(template)
    # Resolve semantic roles before applying an optional profile.  Discovery is
    # intentionally non-strict here so minimal, built-in Word templates keep
    # their historical Normal fallback.  A template carrying custom semantic
    # styles must provide every role that the requested document uses; a JSON
    # profile may satisfy a missing role explicitly.
    explicit_style_roles = _explicit_style_roles(requested_style_profile)
    discovered = discover_template_styles(template, strict=False)
    styles = _resolve_style_profile(template, discovered, style_profile)
    if style_authority is not None:
        from ..style.profile import load_profile
        authority = load_profile(style_authority)
        for role_name, role_spec in authority.roles.items():
            if role_name in styles and role_spec.word_style:
                styles[role_name] = _find_style(template, (role_spec.word_style,), role=role_name)
                explicit_style_roles.add(role_name)
    caption_samples = _caption_sample_prototypes(template) if preserve_caption_prototypes else {}
    # An explicitly supplied semantic profile remains authoritative. With the
    # template profile, an authored caption example is stronger evidence of
    # the intended style than an unused built-in Word Caption style.
    if preserve_caption_prototypes and requested_style_profile == "template" and style_authority is None:
        for role, (sample_style, _) in caption_samples.items():
            styles[role] = sample_style
    preserved_caption_roles = {
        role for role, (sample_style, _) in caption_samples.items()
        if styles[role] == sample_style
    }
    template.part._docforge_preserve_caption_roles = preserved_caption_roles
    template.part._docforge_roles = styles
    custom_template = any(
        getattr(style, "builtin", False) is False
        and style.type == WD_STYLE_TYPE.PARAGRAPH
        for style in template.styles
    )
    required_roles: set[str] = set()
    if include_title:
        required_roles.add("title")
    if body_blocks:
        required_roles.add("body")
    if abstract:
        required_roles.add("abstract")
    if metadata.authors:
        required_roles.add("authors")
    if metadata.affiliations or metadata.contacts:
        required_roles.add("affiliations")
    if any(block.kind == "image" for block in (*body_blocks, *deferred)):
        required_roles.add("caption")
    if any(block.kind == "table_caption" for block in (*body_blocks, *deferred)):
        required_roles.add("table_caption")
    if any(block.kind == "reference" for block in body_blocks) or (
        used
        and (
            resolved_bibliography_scope == "all"
            or citation_base is None
            or any(key not in citation_base for key in used)
        )
    ):
        required_roles.add("reference")
    if custom_template:
        missing = [
            role for role in sorted(required_roles)
            if discovered.get(role) == "Normal" and styles.get(role) == "Normal"
        ]
        if missing:
            raise ValueError(
                "Template semantic role(s) fall back to Normal: "
                + ", ".join(missing)
            )

    regions = _template_regions(template)
    prototypes = _template_prototypes(template, styles, regions)
    if preserved_caption_roles:
        paragraph_prototypes = dict(prototypes.paragraphs)
        for role in preserved_caption_roles:
            paragraph_prototypes[role] = caption_samples[role][1]
        prototypes = _TemplatePrototypes(paragraph_prototypes, prototypes.figure_regions)
    metadata_style_conflicts = tuple(
        _cover_style_conflicts(
            template,
            styles,
            prototypes,
            preserve=preserve_metadata_prototypes,
            explicit_roles=explicit_style_roles,
            include_title=include_title,
            include_authors=bool(metadata.authors),
            include_affiliations=bool(metadata.affiliations),
            include_contacts=bool(metadata.contacts),
        )
    )
    if metadata_style_conflicts:
        summary = ", ".join(
            f"{item['role']} -> {item['selected_style']}" for item in metadata_style_conflicts
        )
        warnings.warn(
            "Cover sample formatting conflicts with the selected named styles "
            f"({summary}). Named styles stay authoritative. Pass "
            "--preserve-metadata-prototypes to keep the visible cover samples, "
            "or map those roles with --style.",
            UserWarning,
            stacklevel=2,
        )
    caption_prototype_roles = tuple(sorted(preserved_caption_roles))
    body_regions = [region for region in regions if not region.figure]
    if len(body_regions) > 1 and body_regions[0].index == 0:
        front_region = body_regions.pop(0)
    else:
        front_region = None
    if not body_regions:
        body_regions = [front_region] if front_region is not None else [regions[0]]
    body_columns_before = _section_column_count(body_regions[0].section)

    def adjusted(section, *, apply_columns: bool = True):
        section = copy.deepcopy(section)
        line_numbers_node = section.find(qn("w:lnNumType"))
        if line_numbers == "off":
            if line_numbers_node is not None:
                section.remove(line_numbers_node)
        elif line_numbers == "on":
            if line_numbers_node is None:
                line_numbers_node = OxmlElement("w:lnNumType")
                section.append(line_numbers_node)
            line_numbers_node.set(qn("w:countBy"), "1")
            line_numbers_node.set(qn("w:distance"), "120")
            line_numbers_node.set(qn("w:restart"), "newPage")
        elif line_numbers_node is not None:
            # The reference omits a distance value.  LibreOffice then lets
            # three-digit labels touch the column text; the explicit gutter
            # keeps the inherited line-number contract without changing page
            # dimensions or margins.
            line_numbers_node.set(qn("w:distance"), "120")
        if apply_columns and columns in {"one", "two"}:
            col = section.find(qn("w:cols"))
            if col is None:
                col = OxmlElement("w:cols")
                section.append(col)
            if columns == "one":
                col.attrib.pop(qn("w:num"), None)
                col.attrib.pop(qn("w:space"), None)
            else:
                col.set(qn("w:num"), "2")
                col.set(qn("w:space"), col.get(qn("w:space"), "475"))
        return section

    body_columns_after = _section_column_count(adjusted(body_regions[0].section))
    front = []
    if prototypes.paragraphs.get("supporting_information") is not None:
        front.append(_new_metadata_paragraph(template, styles["body"], "Supporting Information", prototype=prototypes.paragraphs.get("supporting_information"), preserve_prototype=preserve_metadata_prototypes))
    if front_note is not None and prototypes.paragraphs.get("front_note") is not None:
        note_prototype = prototypes.paragraphs["front_note"]
        note_properties = note_prototype.find(qn("w:pPr"))
        note_style = note_properties.find(qn("w:pStyle")) if note_properties is not None else None
        note_style_id = note_style.get(qn("w:val")) if note_style is not None else styles["body"]
        front.append(_new_paragraph(template, note_style_id, front_note.text, prototype=note_prototype, bold_default=False))
    if include_title:
        front.append(_new_metadata_paragraph(template, styles["title"], resolved_title, prototype=prototypes.paragraphs.get("title"), preserve_prototype=preserve_metadata_prototypes))
    if metadata.authors:
        front.append(_new_metadata_paragraph(template, styles["authors"], metadata.authors, prototype=prototypes.paragraphs.get("authors"), preserve_prototype=preserve_metadata_prototypes))
    if metadata.affiliations:
        front.append(_new_metadata_paragraph(template, styles["affiliations"], metadata.affiliations, prototype=prototypes.paragraphs.get("affiliations"), preserve_prototype=preserve_metadata_prototypes))
    for contact in metadata.contacts:
        front.append(_new_metadata_paragraph(template, styles["affiliations"], contact, prototype=prototypes.paragraphs.get("contacts"), preserve_prototype=preserve_metadata_prototypes))
    if abstract:
        abstract_prototype = prototypes.paragraphs.get("abstract")
        # Some templates carry the label and the abstract in one styled paragraph.
        abstract_paragraph = _new_paragraph(template, styles["abstract"], f"**ABSTRACT:** {abstract}", prototype=abstract_prototype)
        if abstract_font_size is not None:
            _override_run_size(abstract_paragraph, abstract_font_size)
        front.append(abstract_paragraph)
    for block in keywords:
        front.append(_new_paragraph(template, styles["keywords"], block.text))
    native_end = []
    if native_toc:
        entries = [block.text for block in rendered if block.kind == "heading" and 1 <= block.level <= 3 and block.text.strip().casefold() not in {"abstract", "table of contents", "toc"}]
        native_nodes = _native_toc_nodes(template, styles["heading_1"], entries)
        if end_matter_placement == "end":
            native_end = native_nodes[:-1]
        else:
            front.extend(native_nodes)

    # Build a fresh body while reusing the template's section properties.  The
    # sample text and sample images are discarded; their section geometry,
    # numbering, headers/footers and line-number settings are retained.
    output_nodes: list = []
    section_sources: list[int] = []
    section_geometries: list[tuple[int, int, int, int, int, int]] = []
    if front_region is not None:
        output_nodes.extend(front)
        front_section = adjusted(front_region.section)
        output_nodes.append(_section_break_node(front_section))
        section_sources.append(front_region.index)
        section_geometries.append(_section_geometry(front_section))
    else:
        output_nodes.extend(front)

    page_table_opened = False

    def begin_page_table(host_section, region_index):
        """End the current columns and open a continuous full-width section."""
        nonlocal page_table_opened
        page_table_opened = True
        table_section = _with_column_layout(host_section, "one")
        table_section = adjusted(table_section, apply_columns=False)
        table_section = _with_continuous_section(table_section)
        body_break = _with_continuous_section(host_section)
        output_nodes.append(_section_break_node(body_break))
        section_sources.append(region_index)
        section_geometries.append(_section_geometry(body_break))
        return table_section

    def finish_page_table(table_section, region_index) -> None:
        """End the full-width table section so the following text restores columns."""
        output_nodes.append(_section_break_node(table_section))
        section_sources.append(region_index)
        section_geometries.append(_section_geometry(table_section))

    groups = _figure_groups(body_blocks)
    figures: list[dict[str, object]] = []
    tables: list[dict[str, object]] = []
    body_index = 0
    figure_index = 0
    figure_counters: dict[tuple[str, str], int] = {}
    next_drawing_id = _drawing_id_allocator(template)
    equation_index = 1
    table_index = 1
    reserved_table_labels = _reserved_table_labels((*body_blocks, *deferred))
    heading_counters = {2: 0, 3: 0}
    for text_blocks, image, caption in groups:
        selected_body = body_regions[min(body_index, len(body_regions) - 1)]
        section = adjusted(selected_body.section)
        # _clone_rendered_block computes table widths from the document's
        # active section; the selected section is normally the same geometry,
        # and the explicit fit below handles differing templates. A page-span
        # table temporarily switches the fit target to a one-column section.
        previous_block: Block | None = None
        fit_section = section
        span_restore_after: int | None = None
        page_table_section = None
        for index, block in enumerate(text_blocks):
            if span_restore_after is None:
                group_last = _page_span_last_index(text_blocks, index, section, table_span)
                if group_last is not None:
                    page_table_section = begin_page_table(section, selected_body.index)
                    fit_section = page_table_section
                    span_restore_after = group_last
            if block.kind == "table_caption" and not _explicit_table_label(block):
                table_index = _next_table_number(table_index, numbering_prefix, reserved_table_labels)
            if block.kind == "heading" and block.level == 1:
                heading_counters = {2: 0, 3: 0}
            following = text_blocks[index + 1] if index + 1 < len(text_blocks) else None
            next_is_note = following is not None and following.kind == "table_foot"
            nodes = _clone_rendered_block(
                block,
                template,
                styles,
                prototypes,
                equation_number=equation_index if block.kind == "equation" else None,
                table_number=table_index if block.kind == "table_caption" else None,
                number_prefix=numbering_prefix,
                body_font_size=body_font_size,
                caption_font_size=caption_font_size,
                keep_with_next=(
                    (block.kind == "table" and next_is_note)
                    or (block.kind == "table_foot" and next_is_note)
                ),
                table_grouping=table_grouping,
            )
            if block.kind == "heading":
                for node in nodes:
                    _flush_left_heading(node)
                    _set_heading_outline(node, min(max(block.level, 1), 3))
                    if page_break_before_h1 and block.level == 1:
                        _set_page_break_before(node)
                if restart_heading_numbering and block.level == 2:
                    heading_counters[block.level] += 1
                    heading_counters[3] = 0
                    for node in nodes:
                        _number_heading(node, heading_counters[block.level])
            elif block.kind == "paragraph":
                indent = 0 if _is_post_equation_continuation(block, previous_block) else body_first_line_chars
                for node in nodes:
                    _set_body_first_line_indent(node, indent)
            for node in nodes:
                _fit_tables(
                    node,
                    _section_width_twips(fit_section),
                    widths=_table_widths_mode(text_blocks, index),
                )
            output_nodes.extend(nodes)
            if block.kind == "equation":
                equation_index += 1
            if block.kind == "table_caption":
                authored_label = _explicit_table_label(block)
                label = authored_label or f"Table {numbering_prefix}{table_index}"
                number = int(re.search(r"\d+$", authored_label).group()) if authored_label else table_index
                caption_span = resolved_table_option(
                    following if following is not None and following.kind == "table" else None,
                    block,
                    "span",
                    table_span,
                )
                tables.append(_table_audit(
                    block,
                    label=label,
                    number=number,
                    numbering="authored" if authored_label else "generated",
                    span=caption_span,
                ))
                if not authored_label:
                    reserved_table_labels.add(_table_label_key(label))
                    table_index += 1
            previous_block = block
            if span_restore_after is not None and index == span_restore_after:
                finish_page_table(page_table_section, selected_body.index)
                fit_section = section
                span_restore_after = None
                page_table_section = None
        if image is None:
            break
        image_options = dict(image.options)
        requested_orientation = image_options.get("orientation", "portrait")
        if requested_orientation not in {"portrait", "landscape"}:
            raise ValueError("Image orientation marker must be portrait or landscape")
        requested_span = image_options.get("span")
        requested_columns = image_options.get("columns")
        if requested_span is not None and requested_columns is not None:
            raise ValueError("Image span and columns markers cannot be combined")
        if requested_span is not None:
            if requested_span not in {"column", "page"}:
                raise ValueError("Image span marker must be column or page")
            resolved_span = requested_span
        elif requested_columns is not None:
            if requested_columns in {"single", "one"}:
                resolved_span = "page"
            elif requested_columns in {"double", "two"}:
                resolved_span = "column"
            else:
                raise ValueError("Image columns marker must be one, two, single, or double")
        else:
            resolved_span = figure_span
        if requested_orientation == "landscape" and resolved_span != "page":
            raise ValueError("Landscape images require span=page")

        figure_region = None
        if prototypes.figure_regions:
            portrait_regions = [
                region for region in prototypes.figure_regions
                if int(region.section.find(qn("w:pgSz")).get(qn("w:w"), "0"))
                <= int(region.section.find(qn("w:pgSz")).get(qn("w:h"), "0"))
            ]
            landscape_regions = [region for region in prototypes.figure_regions if region not in portrait_regions]
            candidates = landscape_regions if requested_orientation == "landscape" else portrait_regions
            figure_region = candidates[min(figure_index, len(candidates) - 1)] if candidates else prototypes.figure_regions[0]

        # A page-span figure can stay in the active section when that section
        # already has one column and the requested page orientation.  Extra
        # section breaks in that case only add empty continuous sections and
        # can change page balancing in Word.
        page_span_requires_breaks = (
            _section_column_count(section) != 1
            or _section_orientation(section) != requested_orientation
        )
        if resolved_span == "page" and page_span_requires_breaks:
            base_figure_section = (
                figure_region.section
                if requested_orientation == "landscape" and figure_region is not None
                else section
            )
            figure_section = _with_column_layout(base_figure_section, "one")
            figure_section = _with_page_orientation(figure_section, requested_orientation)
            figure_section = adjusted(figure_section, apply_columns=False)
            if requested_orientation == "portrait":
                figure_section = _with_continuous_section(figure_section)
                body_break_section = _with_continuous_section(section)
            else:
                body_break_section = section
            output_nodes.append(_section_break_node(body_break_section))
            section_sources.append(selected_body.index)
            section_geometries.append(_section_geometry(body_break_section))
            render_section = figure_section
        else:
            render_section = section

        figure_number = _next_caption_number(caption, figure_counters)
        output_nodes.extend(
            _clone_figure(
                template,
                image,
                caption,
                figure_region,
                prototypes.paragraphs.get("caption"),
                styles["caption"],
                figure_number,
                section_width_twips=_section_width_twips(render_section),
                section_height_twips=_section_text_height_twips(render_section),
                number_prefix=numbering_prefix,
                caption_font_size=caption_font_size,
                drawing_id=next_drawing_id(),
                size=figure_sizes.get(Path(image.path)) if figure_sizes else None,
            )
        )
        if resolved_span == "page" and page_span_requires_breaks:
            output_nodes.append(_section_break_node(figure_section))
            section_sources.append(
                figure_region.index
                if requested_orientation == "landscape" and figure_region is not None
                else selected_body.index
            )
            section_geometries.append(_section_geometry(figure_section))
        figures.append(
            {
                "index": figure_index + 1,
                "kind": _caption_kind(caption),
                "number": figure_number,
                "label": _numbered_caption(caption, figure_number, numbering_prefix)[0] if caption else "",
                "path": str(Path(image.path).resolve()),
                "sha256": sha256_file(Path(image.path)),
                "alt": image.text.strip(),
                "caption": caption,
                "template_region": figure_region.index if figure_region is not None else None,
                "placement_after_body_region": selected_body.index,
                "span": resolved_span,
                "columns": _section_column_count(render_section),
                "orientation": requested_orientation,
            }
        )
        figure_index += 1
        body_index += 1

    reference_keys = tuple(
        key for key in used
        if resolved_bibliography_scope == "all" or key not in citation_base
    ) if citation_base is not None else tuple(used)
    if include_metadata_back_matter and _is_filled_metadata(metadata.supporting_information):
        output_nodes.append(_terminal_heading(template, styles["back_matter_heading"], "SUPPORTING INFORMATION", prototype=prototypes.paragraphs.get("back_matter_heading")))
        _append_metadata_paragraphs(output_nodes, template, styles["back_matter_body"], metadata.supporting_information, prototype=prototypes.paragraphs.get("back_matter_body"))
    if include_metadata_back_matter and _is_filled_metadata(metadata.acknowledgement):
        output_nodes.append(_terminal_heading(template, styles["back_matter_heading"], "ACKNOWLEDGMENTS", prototype=prototypes.paragraphs.get("back_matter_heading")))
        _append_metadata_paragraphs(output_nodes, template, styles["back_matter_body"], metadata.acknowledgement, prototype=prototypes.paragraphs.get("back_matter_body"))
    if include_metadata_back_matter and _is_filled_metadata(metadata.author_contributions):
        output_nodes.append(_terminal_heading(template, styles["back_matter_heading"], "AUTHOR CONTRIBUTIONS", prototype=prototypes.paragraphs.get("back_matter_heading")))
        _append_metadata_paragraphs(output_nodes, template, styles["back_matter_body"], metadata.author_contributions, prototype=prototypes.paragraphs.get("back_matter_body"))
    if include_metadata_back_matter and _is_filled_metadata(metadata.code_availability):
        output_nodes.append(_terminal_heading(template, styles["back_matter_heading"], "CODE AVAILABILITY", prototype=prototypes.paragraphs.get("back_matter_heading")))
        _append_metadata_paragraphs(output_nodes, template, styles["back_matter_body"], metadata.code_availability, prototype=prototypes.paragraphs.get("back_matter_body"))
    if include_metadata_back_matter and _is_filled_metadata(metadata.data_software_availability):
        output_nodes.append(_terminal_heading(template, styles["back_matter_heading"], "DATA AND SOFTWARE AVAILABILITY", prototype=prototypes.paragraphs.get("back_matter_heading")))
        _append_metadata_paragraphs(output_nodes, template, styles["back_matter_body"], metadata.data_software_availability, prototype=prototypes.paragraphs.get("back_matter_body"))
    if reference_keys:
        reference_heading = _terminal_heading(
            template,
            styles["heading_1"],
            "REFERENCES",
            prototype=prototypes.paragraphs.get("heading_1"),
            page_break_before=page_break_before_h1,
        )
        output_nodes.append(reference_heading)
        for key in reference_keys:
            reference = _new_paragraph(template, styles["reference"], f"{mapping[key]}.\t{bibliography[key]}", prototype=prototypes.paragraphs.get("reference"))
            if reference_font_size is not None:
                _override_run_size(reference, reference_font_size)
            output_nodes.append(reference)
    final_region = body_regions[min(body_index, len(body_regions) - 1)]
    end_section = adjusted(final_region.section)
    if native_end:
        output_nodes.append(_page_break_node())
        output_nodes.extend(native_end)
    if deferred:
        # Deferred content starts with its level-one heading. A separate
        # break paragraph can occupy a blank page at a page boundary.
        first_deferred_paragraph = True
        for preceding, image, caption in _figure_groups(deferred):
            fit_section = end_section
            span_restore_after: int | None = None
            page_table_section = None
            preceding_blocks = tuple(preceding)
            for index, block in enumerate(preceding_blocks):
                if span_restore_after is None:
                    group_last = _page_span_last_index(preceding_blocks, index, end_section, table_span)
                    if group_last is not None:
                        page_table_section = begin_page_table(end_section, final_region.index)
                        fit_section = page_table_section
                        span_restore_after = group_last
                if block.kind == "table_caption" and not _explicit_table_label(block):
                    table_index = _next_table_number(table_index, numbering_prefix, reserved_table_labels)
                following = preceding_blocks[index + 1] if index + 1 < len(preceding_blocks) else None
                nodes = _clone_rendered_block(
                    block, template, styles, prototypes,
                    equation_number=equation_index, table_number=table_index,
                    number_prefix=numbering_prefix, body_font_size=body_font_size,
                    caption_font_size=caption_font_size,
                    table_grouping=table_grouping,
                )
                for node in nodes:
                    _fit_tables(
                        node,
                        _section_width_twips(fit_section),
                        widths=_table_widths_mode(preceding_blocks, index),
                    )
                if first_deferred_paragraph and nodes:
                    _set_page_break_before(nodes[0])
                    first_deferred_paragraph = False
                output_nodes.extend(nodes)
                if block.kind == "equation":
                    equation_index += 1
                if block.kind == "table_caption":
                    authored_label = _explicit_table_label(block)
                    label = authored_label or f"Table {numbering_prefix}{table_index}"
                    number = int(re.search(r"\d+$", authored_label).group()) if authored_label else table_index
                    caption_span = resolved_table_option(
                        following if following is not None and following.kind == "table" else None,
                        block,
                        "span",
                        table_span,
                    )
                    tables.append(_table_audit(
                        block,
                        label=label,
                        number=number,
                        numbering="authored" if authored_label else "generated",
                        span=caption_span,
                    ))
                    if not authored_label:
                        reserved_table_labels.add(_table_label_key(label))
                        table_index += 1
                if span_restore_after is not None and index == span_restore_after:
                    finish_page_table(page_table_section, final_region.index)
                    fit_section = end_section
                    span_restore_after = None
                    page_table_section = None
            if image is None:
                continue
            options = dict(image.options)
            orientation = options.get("orientation", "portrait")
            if orientation not in {"portrait", "landscape"}:
                raise ValueError("Image orientation marker must be portrait or landscape")
            span = options.get("span", figure_span)
            if "columns" in options:
                if "span" in options:
                    raise ValueError("Image span and columns markers cannot be combined")
                if options["columns"] not in {"single", "one", "double", "two"}:
                    raise ValueError("Image columns marker must be one, two, single, or double")
                span = "page" if options["columns"] in {"single", "one"} else "column"
            if span not in {"column", "page"}:
                raise ValueError("Image span marker must be column or page")
            if orientation == "landscape" and span != "page":
                raise ValueError("Landscape images require span=page")
            figure_section = end_section
            breaks = span == "page" and (
                _section_column_count(end_section) != 1
                or _section_orientation(end_section) != orientation
            )
            if breaks:
                figure_section = _with_page_orientation(_with_column_layout(end_section, "one"), orientation)
                figure_section = _with_continuous_section(figure_section)
                output_nodes.append(_section_break_node(_with_continuous_section(end_section)))
                section_sources.append(final_region.index)
                section_geometries.append(_section_geometry(end_section))
            figure_number = _next_caption_number(caption, figure_counters)
            output_nodes.extend(_clone_figure(
                template, image, caption, None, prototypes.paragraphs.get("caption"),
                styles["caption"], figure_number,
                section_width_twips=_section_width_twips(figure_section),
                section_height_twips=_section_text_height_twips(figure_section),
                number_prefix=numbering_prefix, caption_font_size=caption_font_size,
                drawing_id=next_drawing_id(),
                size=figure_sizes.get(Path(image.path)) if figure_sizes else None,
            ))
            if breaks:
                output_nodes.append(_section_break_node(figure_section))
                section_sources.append(final_region.index)
                section_geometries.append(_section_geometry(figure_section))
            figures.append({
                "index": figure_index + 1,
                "kind": _caption_kind(caption),
                "number": figure_number,
                "label": _numbered_caption(caption, figure_number, numbering_prefix)[0] if caption else "",
                "path": str(Path(image.path).resolve()), "sha256": sha256_file(Path(image.path)),
                "alt": image.text.strip(),
                "caption": caption, "template_region": None,
                "placement_after_body_region": final_region.index, "span": span,
                "columns": _section_column_count(figure_section), "orientation": orientation,
            })
            figure_index += 1
    # The final section belongs to the document body.  A body-level sectPr is
    # required for Word/LibreOffice to balance the last two-column region.
    # After a page-span table the restored columns continue on the same page.
    final_section = adjusted(final_region.section)
    if page_table_opened:
        final_section = _with_continuous_section(final_section)
    output_nodes.append(final_section)
    section_sources.append(final_region.index)
    section_geometries.append(_section_geometry(final_section))

    heading_style_ids = {
        styles["heading_1"], styles["heading_2"], styles["heading_3"],
        styles["references_heading"], styles["back_matter_heading"],
    }
    if native_toc:
        cached_entries = []
        for node in output_nodes:
            properties = node.find(qn("w:pPr"))
            outline = properties.find(qn("w:outlineLvl")) if properties is not None else None
            if outline is not None and int(outline.get(qn("w:val"), "9")) < 3:
                label = _text_of(node).strip()
                if label:
                    cached_entries.append(label)
        for node in output_nodes:
            if not any(re.match(r"\s*TOC\b", item.text or "") for item in node.iter(qn("w:instrText"))):
                continue
            result_run = next((run for run in node.findall(qn("w:r")) if run.find(qn("w:t")) is not None), None)
            if result_run is not None:
                for child in list(result_run):
                    result_run.remove(child)
                for index, entry in enumerate(cached_entries):
                    if index:
                        result_run.append(OxmlElement("w:br"))
                    text = OxmlElement("w:t")
                    text.text = entry
                    result_run.append(text)
    for node in output_nodes:
        _override_heading_before(node, heading_style_ids, heading_before)
        _override_run_fonts(node, font_family, east_asia_font)
    body_element = template._element.body
    for child in list(body_element):
        body_element.remove(child)
    for node in output_nodes:
        body_element.append(node)
    template.core_properties.title = resolved_title
    template.core_properties.author = metadata.authors
    if clean_core_comments:
        template.core_properties.comments = ""
    _update_fields(template, enabled=native_toc)
    citation_converted = materialize_citations(template, citation_style)
    normalize_document_typography(template)
    # ``section_sources`` records which template region supplied each section
    # for auditability. A page-span figure may intentionally change columns
    # or orientation, so verification uses the adjusted section XML emitted
    # above instead of blindly reusing the source region geometry.
    selected_geometry = tuple(section_geometries)

    def verify_staged(path: Path) -> dict[str, object]:
        return verify_template_output(
            path,
            expected_sections=len(section_sources),
            expected_geometry=selected_geometry,
            expected_body_columns=body_columns_after,
            body_section_index=section_sources.index(body_regions[0].index),
            expected_reference_labels=tuple(str(mapping[key]) for key in reference_keys),
        )

    # Save, post-process, and verify in a staging directory beside the
    # destination. The destination is replaced only after verification
    # passes, so a failed check never leaves an unverified DOCX at ``output``
    # and a previous output stays intact. Sidecars are written afterwards by
    # ``write_assembly_sidecars`` and hash the published bytes.
    from ..publish import publish_file

    output.parent.mkdir(parents=True, exist_ok=True)
    stage_dir = Path(tempfile.mkdtemp(prefix=".docforge-assembly-", dir=output.parent))
    try:
        staged = stage_dir / output.name
        template.save(staged)
        accept_docx_revisions(staged)
        remove_docx_comments(staged)
        _prune_images(staged)
        convert_unicode_scripts_in_docx(staged)
        if style_authority is not None:
            from ..style.engine import restyle_docx

            restyled = stage_dir / f"{output.stem}.restyled{output.suffix}"
            restyle_docx(staged, restyled, style_authority, force=True, preserve_content=True)
            staged = restyled
        verification = publish_file(staged, output, verify=verify_staged, overwrite=force)
    finally:
        shutil.rmtree(stage_dir, ignore_errors=True)
    verification["citation_format"] = citation_style.name
    verification["citation_count"] = citation_converted
    verification["metadata_style_conflicts"] = [dict(item) for item in metadata_style_conflicts]
    verification["caption_prototype_roles"] = list(caption_prototype_roles)
    return AssemblyResult(
        captions=caption_record,
        caption_inputs=(
            (Path(captions_path), tuple(map(Path, caption_figures)), tuple(map(Path, caption_companions)))
            if captions_path is not None else None
        ),
        output=output,
        title=resolved_title,
        citation_map=mapping,
        used_citations=used,
        reference_keys=reference_keys,
        style_map=styles,
        template_sections_before=sections_before,
        template_sections_after=len(Document(output).sections),
        section_geometry=selected_geometry,
        body_columns_before=body_columns_before,
        body_columns_after=body_columns_after,
        column_layout=columns,
        figure_span=figure_span,
        verification=verification,
        font_family=font_family,
        east_asia_font=east_asia_font,
        style_profile=requested_style_profile,
        preserve_metadata_prototypes=preserve_metadata_prototypes,
        preserve_caption_prototypes=preserve_caption_prototypes,
        line_numbers=line_numbers,
        require_author_info=require_author_info,
        contacts=metadata.contacts,
        include_title=include_title,
        strip_level_one_headings=strip_level_one_headings,
        heading_before=heading_before,
        section_sources=tuple(section_sources),
        figures=tuple(figures),
        tables=tuple(tables),
        numbering_prefix=numbering_prefix,
        bibliography_scope=resolved_bibliography_scope,
        citation_numbering=citation_numbering,
        bibliography_profile=bibliography_profile,
        include_metadata_back_matter=include_metadata_back_matter,
        native_toc=native_toc,
        end_matter_placement=end_matter_placement,
        inline_math=inline_math,
        table_notes=table_notes,
        table_note_diagnostics=table_note_diagnostics,
        table_span=table_span,
        table_grouping=table_grouping,
        restart_heading_numbering=restart_heading_numbering,
        body_first_line_chars=body_first_line_chars,
        page_break_before_h1=page_break_before_h1,
        body_font_size=body_font_size,
        abstract_font_size=abstract_font_size,
        caption_font_size=caption_font_size,
        reference_font_size=reference_font_size,
        metadata_style_conflicts=metadata_style_conflicts,
        caption_prototype_roles=caption_prototype_roles,
    )


def _descriptor(path: Path) -> dict[str, object]:
    return {"path": str(path.resolve()), "sha256": sha256_file(path), "size_bytes": path.stat().st_size}


def _finished_docx_digest(path: Path) -> tuple[str, int]:
    """Hash the DOCX bytes on disk and return ``(digest, size)``.

    The size is the number of bytes hashed. A file that changes during the
    read is rejected so a sidecar cannot describe a mix of two versions.
    """

    if not path.is_file():
        raise FileNotFoundError(f"DOCX does not exist: {path}")
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
            size += len(chunk)
    if path.stat().st_size != size:
        raise RuntimeError(f"DOCX changed while hashing: {path}")
    return digest.hexdigest(), size


def _anchors_match(left: PurePath, right: PurePath) -> bool:
    if isinstance(left, PureWindowsPath) or isinstance(right, PureWindowsPath):
        return left.anchor.casefold() == right.anchor.casefold()
    return left.anchor == right.anchor


def _normalized_absolute(path: PurePath) -> None:
    if not path.is_absolute() or "." in path.parts or ".." in path.parts:
        raise ValueError(f"checksum path recording requires a normalized absolute path: {path}")


def checksum_recorded_name(docx: PurePath, checksum: PurePath) -> str:
    """Return the DOCX name stored in a checksum sidecar.

    A sidecar beside the DOCX records the filename. Any other location records
    a ``/``-separated path relative to the checksum file, or a ``/``-separated
    absolute path when the files have different Windows drives or UNC shares.
    Both arguments must be normalized absolute paths of the same flavor.
    """

    if type(docx) is not type(checksum):
        raise TypeError("docx and checksum paths must use the same path flavor")
    _normalized_absolute(docx)
    _normalized_absolute(checksum)
    if docx == checksum:
        raise ValueError("checksum path must differ from the DOCX path")
    if docx.parent == checksum.parent:
        return docx.name
    if not _anchors_match(docx, checksum):
        return docx.as_posix()
    common = 0
    limit = min(len(checksum.parent.parts), len(docx.parts))
    flavor = type(docx)
    for index in range(limit):
        origin = flavor(*checksum.parent.parts[: index + 1])
        target = flavor(*docx.parts[: index + 1])
        if origin != target:
            break
        common = index + 1
    if common == 0:
        return docx.as_posix()
    upward = len(checksum.parent.parts) - common
    relative = flavor(*((("..",) * upward) + docx.parts[common:]))
    return relative.as_posix()


def _recorded_checksum_name(docx: Path, checksum: Path) -> str:
    """Record ``docx`` as located from ``checksum`` on this host."""

    flavor = PureWindowsPath if os.name == "nt" else PurePosixPath
    return checksum_recorded_name(flavor(docx.resolve()), flavor(checksum.resolve()))


_WINDOWS_DRIVE = re.compile(r"^[A-Za-z]:(?:/|$)")


def resolve_recorded_docx(checksum: Path, recorded: str) -> Path:
    """Resolve the DOCX named by a checksum sidecar line.

    Relative names are resolved from the checksum file's directory. Separators
    in the sidecar are ``/``. A Windows drive path is accepted only on Windows.
    """

    if recorded == "" or recorded.startswith(" ") or "\\" in recorded or "\n" in recorded or "\r" in recorded:
        raise ValueError(f"checksum recorded path is not usable: {recorded!r}")
    if recorded.startswith("/"):
        return Path(recorded)
    if _WINDOWS_DRIVE.match(recorded):
        if os.name != "nt":
            raise ValueError(
                "checksum records a Windows absolute path that cannot be resolved on this platform: "
                + recorded
            )
        return Path(recorded)
    return (checksum.resolve().parent / recorded).resolve()


def _format_checksum_line(digest: str, recorded_name: str) -> str:
    """Return one GNU ``sha256sum`` text-mode line."""

    if not re.fullmatch(r"[0-9a-f]{64}", digest):
        raise ValueError("checksum digest must be a lowercase SHA-256 hex string")
    if recorded_name == "" or recorded_name.startswith(" ") or "\n" in recorded_name or "\r" in recorded_name:
        raise ValueError("checksum recorded path must be a single non-empty line")
    return f"{digest}  {recorded_name}\n"


def _parse_checksum_line(payload: str) -> tuple[str, str]:
    """Return ``(digest, recorded_name)`` from one checksum sidecar."""

    if payload.endswith("\r\n"):
        payload = payload[:-2]
    elif payload.endswith("\n") or payload.endswith("\r"):
        payload = payload[:-1]
    if "\n" in payload or "\r" in payload:
        raise ValueError("checksum sidecar must be a single line")
    digest, separator, recorded = payload.partition("  ")
    if separator != "  " or not re.fullmatch(r"[0-9a-f]{64}", digest) or recorded == "":
        raise ValueError("checksum sidecar must be one line of '<sha256><two spaces><path>'")
    return digest, recorded


def verify_assembly_checksum(checksum: Path, *, output: Path | None = None) -> str:
    """Return the digest when the sidecar matches the finished DOCX.

    With ``output``, the recorded path must resolve to that file and the digest
    must match its bytes. Without it, the recorded path is hashed.
    """

    if not checksum.is_file():
        raise FileNotFoundError(f"checksum sidecar does not exist: {checksum}")
    digest, recorded = _parse_checksum_line(checksum.read_text(encoding="utf-8"))
    resolved = resolve_recorded_docx(checksum, recorded)
    target = output.resolve() if output is not None else resolved
    if output is not None and target != resolved:
        raise ValueError(f"checksum records {recorded}, which resolves to {resolved}, not {target}")
    actual, _size = _finished_docx_digest(target)
    if actual != digest:
        raise ValueError(f"checksum does not match {target}")
    return digest


def _reject_sidecar_destination(path: Path, output: Path, *, label: str) -> None:
    if not path.name or path.name in {".", ".."}:
        raise ValueError(f"{label} destination must be a file path: {path}")
    if path.resolve() == output.resolve():
        raise ValueError(f"{label} destination must differ from the DOCX: {path}")
    if path.exists() and not path.is_file():
        raise ValueError(f"{label} destination is not a file: {path}")
    parent = path.parent
    if str(parent) not in {"", "."} and parent.exists() and not parent.is_dir():
        raise ValueError(f"{label} destination parent is not a directory: {parent}")


_DEFAULT_ASSEMBLY_SIDECAR_DIR = "_manifests"


def _assembly_sidecar_destinations(
    output: Path,
    *,
    manifest_dir: Path | None = None,
    sidecar_dir: Path | None = None,
    checksum_path: Path | None = None,
) -> tuple[Path, Path]:
    """Return ``(manifest, checksum)`` paths for one finished DOCX.

    Without destination overrides, both files go in ``output.parent / "_manifests"``.
    ``sidecar_dir`` supplies a shared directory. A single-file override replaces
    that file's destination and leaves the other file beside the DOCX when no
    shared directory was specified.
    """

    manifest_name = output.with_suffix(".manifest.json").name
    checksum_name = output.with_suffix(".sha256").name
    if sidecar_dir is None and manifest_dir is None and checksum_path is None:
        sidecar_dir = output.parent / _DEFAULT_ASSEMBLY_SIDECAR_DIR
    if sidecar_dir is not None:
        manifest = Path(sidecar_dir) / manifest_name
        checksum = Path(sidecar_dir) / checksum_name
    else:
        manifest = output.with_suffix(".manifest.json")
        checksum = output.with_suffix(".sha256")
    if manifest_dir is not None:
        manifest = Path(manifest_dir) / manifest_name
    if checksum_path is not None:
        checksum = Path(checksum_path)
    _reject_sidecar_destination(manifest, output, label="manifest")
    _reject_sidecar_destination(checksum, output, label="checksum")
    if manifest.resolve() == checksum.resolve():
        raise ValueError("manifest and checksum destinations must differ")
    return manifest, checksum


def _publish_bytes(files: Sequence[tuple[Path, bytes]]) -> None:
    """Publish files as one set.

    Existing destinations are replaced only after every payload is on disk.
    A failure restores the previous files, or removes a destination that did
    not exist. The two sidecars therefore stay a pair: both previous, or both
    new.
    """

    if not files:
        return
    resolved = [path.resolve() for path, _payload in files]
    if len(resolved) != len(set(resolved)):
        raise ValueError("sidecar destinations must be distinct")
    temps: list[tuple[Path, Path]] = []
    backups: list[tuple[Path, Path | None]] = []
    installed: list[Path] = []
    mutated = False
    try:
        for path, payload in files:
            path.parent.mkdir(parents=True, exist_ok=True)
            if path.exists() and not path.is_file():
                raise ValueError(f"sidecar destination is not a file: {path}")
            temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
            temporary.write_bytes(payload)
            temps.append((path, temporary))
        for path, temporary in temps:
            backup: Path | None = None
            if path.exists():
                backup = path.parent / f".{path.name}.{uuid.uuid4().hex}.bak"
                os.replace(path, backup)
                mutated = True
            backups.append((path, backup))
            os.replace(temporary, path)
            mutated = True
            installed.append(path)
    except Exception as error:
        if not mutated:
            raise
        rollback_errors: list[str] = []
        for destination in reversed(installed):
            try:
                destination.unlink(missing_ok=True)
            except OSError as rollback_error:
                rollback_errors.append(f"remove {destination}: {rollback_error}")
        for destination, backup in reversed(backups):
            if backup is None:
                continue
            try:
                os.replace(backup, destination)
            except OSError as rollback_error:
                rollback_errors.append(f"restore {destination}: {rollback_error}")
        if rollback_errors:
            raise RuntimeError(
                "Assembly sidecar publication failed and rollback was incomplete: "
                + "; ".join(rollback_errors)
            ) from error
        raise RuntimeError(
            "Assembly sidecar publication failed; the previous sidecar pair was left unchanged"
        ) from error
    else:
        for _path, backup in backups:
            if backup is not None:
                backup.unlink(missing_ok=True)
    finally:
        for _path, temporary in temps:
            try:
                temporary.unlink(missing_ok=True)
            except OSError:
                pass


def _manifest_bytes(payload: Mapping[str, object]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def refresh_assembly_sidecars(
    output: Path,
    *,
    manifest_path: Path | None = None,
    checksum_path: Path | None = None,
) -> tuple[Path, Path]:
    """Rehash a finished DOCX and publish the manifest digest and checksum together.

    Call this after any program other than the assembly build rewrites the
    DOCX. ``generated_at_utc`` stays at the original assembly time. Only
    ``output.path``, ``output.sha256``, and ``output.size_bytes`` change.
    With no paths specified, look in the default sidecar directory first,
    then beside the DOCX for an older assembly manifest.
    A failed publication leaves the previous sidecar pair in place.
    """

    if not output.is_file():
        raise FileNotFoundError(f"DOCX does not exist: {output}")
    adjacent_manifest = output.with_suffix(".manifest.json")
    default_manifest = output.parent / _DEFAULT_ASSEMBLY_SIDECAR_DIR / adjacent_manifest.name
    if manifest_path is not None:
        manifest = Path(manifest_path)
    elif not default_manifest.is_file() and adjacent_manifest.is_file():
        manifest = adjacent_manifest
    else:
        manifest = default_manifest
    checksum = output.with_suffix(".sha256")
    if checksum_path is not None:
        checksum = Path(checksum_path)
    elif manifest.resolve() == default_manifest.resolve():
        checksum = default_manifest.parent / checksum.name
    _reject_sidecar_destination(manifest, output, label="manifest")
    _reject_sidecar_destination(checksum, output, label="checksum")
    if manifest.resolve() == checksum.resolve():
        raise ValueError("manifest and checksum destinations must differ")
    if not manifest.is_file():
        raise FileNotFoundError(f"assembly manifest does not exist: {manifest}")
    payload = json.loads(manifest.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not isinstance(payload.get("output"), dict):
        raise ValueError(f"assembly manifest is missing an output descriptor: {manifest}")
    digest, size = _finished_docx_digest(output)
    descriptor = payload["output"]
    descriptor["path"] = str(output.resolve())
    descriptor["sha256"] = digest
    descriptor["size_bytes"] = size
    recorded = _recorded_checksum_name(output, checksum)
    _publish_bytes([
        (manifest, _manifest_bytes(payload)),
        (checksum, _format_checksum_line(digest, recorded).encode("utf-8")),
    ])
    return manifest, checksum


def write_assembly_sidecars(
    result: AssemblyResult,
    *,
    inputs: Sequence[Path],
    template_path: Path,
    metadata_path: Path | None,
    bibliography_path: Path | None,
    command: Sequence[str],
    citation_base_path: Path | None = None,
    manifest_dir: Path | None = None,
    sidecar_dir: Path | None = None,
    checksum_path: Path | None = None,
) -> tuple[Path, Path]:
    """Write the assembly manifest and the SHA-256 sidecar for a finished DOCX.

    Both files are published together. The checksum is the hash of
    ``result.output`` as it exists on disk at publication time. Both files
    default to ``_manifests/`` under the DOCX's parent directory. An explicit
    single-file destination keeps its counterpart beside the DOCX unless a
    shared ``sidecar_dir`` is also provided. After an external
    tool rewrites the DOCX, call :func:`refresh_assembly_sidecars` so the
    manifest digest and the checksum stay paired.
    """

    import docx
    import lxml
    import PIL

    descriptors: dict[str, object] = {
        "markdown_inputs": [_descriptor(path) for path in inputs],
        "template": _descriptor(template_path),
    }
    if result.style_profile != "template" and Path(result.style_profile).is_file():
        descriptors["style_profile"] = _descriptor(Path(result.style_profile))
    if metadata_path is not None:
        descriptors["metadata"] = _descriptor(metadata_path)
    if bibliography_path is not None:
        descriptors["bibliography"] = _descriptor(bibliography_path)
    if citation_base_path is not None:
        descriptors["citation_base"] = _descriptor(citation_base_path)
    if result.caption_inputs is not None:
        sidecar, figures, companions = result.caption_inputs
        descriptors["captions"] = _descriptor(sidecar)
        descriptors["caption_figures"] = [_descriptor(path) for path in figures]
        descriptors["caption_companions"] = [_descriptor(path) for path in companions]
    manifest_path, checksum_file = _assembly_sidecar_destinations(
        result.output,
        manifest_dir=manifest_dir,
        sidecar_dir=sidecar_dir,
        checksum_path=checksum_path,
    )
    digest, size = _finished_docx_digest(result.output)
    output = {"path": str(result.output.resolve()), "sha256": digest, "size_bytes": size}
    recorded = _recorded_checksum_name(result.output, checksum_file)
    manifest = {
        "schema": "docforge.md2docx.template-manifest.v1",
        "generated_at_utc": datetime.now(timezone.utc).isoformat(),
        "command": list(command),
        "inputs": descriptors,
        "output": output,
        "title": result.title,
        "metadata_fields": {
            "require_author_info": result.require_author_info,
            "contacts": list(result.contacts),
            "include_back_matter": result.include_metadata_back_matter,
        },
        "rendering": {
            "font_family": result.font_family,
            "east_asia_font": result.east_asia_font,
            "style_profile": result.style_profile,
            "preserve_metadata_prototypes": result.preserve_metadata_prototypes,
            "metadata_style_conflicts": [dict(item) for item in result.metadata_style_conflicts],
            "preserve_caption_prototypes": result.preserve_caption_prototypes,
            "caption_prototype_roles": list(result.caption_prototype_roles),
            "line_numbers": result.line_numbers,
            "include_title": result.include_title,
            "strip_level_one_headings": result.strip_level_one_headings,
            "heading_before": result.heading_before,
            "native_toc": result.native_toc,
            "end_matter_placement": result.end_matter_placement,
            "inline_math": result.inline_math,
            "table_notes": result.table_notes,
            "table_note_diagnostics": result.table_note_diagnostics,
            "table_span": result.table_span,
            "table_grouping": result.table_grouping,
            "restart_heading_numbering": result.restart_heading_numbering,
            "body_first_line_chars": result.body_first_line_chars,
            "page_break_before_h1": result.page_break_before_h1,
            "figure_span": result.figure_span,
            "body_font_size": result.body_font_size,
            "abstract_font_size": result.abstract_font_size,
            "caption_font_size": result.caption_font_size,
            "reference_font_size": result.reference_font_size,
        },
        "citation_map": dict(result.citation_map),
        "used_citations": list(result.used_citations),
        "reference_keys": list(result.reference_keys),
        "bibliography_scope": result.bibliography_scope,
        "citation_numbering": result.citation_numbering,
        "bibliography_profile": result.bibliography_profile,
        "style_map": dict(result.style_map),
        "figures": [dict(figure) for figure in result.figures],
        "tables": [dict(table) for table in result.tables],
        "numbering_prefix": result.numbering_prefix,
        **({"structured_captions": result.captions} if result.captions is not None else {}),
        "template_sections": {
            "before": result.template_sections_before,
            "after": result.template_sections_after,
            "geometry": [list(value) for value in result.section_geometry],
            "body_columns_before": result.body_columns_before,
            "body_columns_after": result.body_columns_after,
            "column_layout": result.column_layout,
            "source_indices": list(result.section_sources),
        },
        "verification": dict(result.verification),
        "environment": {
            "python": sys.version.split()[0],
            "python_docx": docx.__version__,
            "lxml": lxml.__version__,
            "pillow": PIL.__version__,
        },
    }
    _publish_bytes([
        (manifest_path, _manifest_bytes(manifest)),
        (checksum_file, _format_checksum_line(digest, recorded).encode("utf-8")),
    ])
    return manifest_path, checksum_file
