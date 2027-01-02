"""Project a ``SemanticDocument`` (or one figure fragment) to a static inspection page.

The page is a generated projection of the canonical source.  It is one HTML
file that opens from the file system: styles, the inspector script and the
inspection metadata are inlined, a Content Security Policy forbids every
network load, and the document text is complete without JavaScript.

The fixed element ids, classes and attributes are the constants below and
the handle names in ``docforge.contracts.dom``.  This module only renders:
writing the page to disk, a contract check of a written page and the CLI
command are not part of it.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Mapping, Sequence

from ..adapters.protocol import require_valid_document
from ..contracts import (
    ATTR_OCCURRENCE,
    ATTR_REF,
    ATTR_STATE,
    CLASS_PANEL,
    HANDLE_CLASSES,
    HTML_SCHEMA,
    METADATA_ELEMENT_ID,
    STATES,
    Capability,
    CapabilityReport,
    OccurrenceId,
    ResourceRef,
    digest_bytes,
    handle_attrs,
    validate_id,
)
from ..pipeline.models import Diagnostic
from ..semantic import BlockNode, InlineNode, SemanticDocument
from .assets import BASE_CSS, INSPECTOR_JS, THEME_CSS
from .markup import SVG, Element, el, serialize_document
from .media import embed_image, verify_raster_data_url
from .metadata import SECTION_OCCURRENCES, build_metadata, is_path_text, metadata_entries, resolve_state, stated_states
from .sanitize import check_image_path, check_link, css_external_reference, sanitize_fragment, script_json


# Attribute names on semantic nodes.  The binding and argument packages mark
# bound content with these; the renderer turns them into handles.
NODE_ATTR_REF = "df-ref"
NODE_ATTR_OCCURRENCE = "df-occurrence"
NODE_ATTR_STATE = "df-state"

# Fixed element ids and attributes of a page, besides the handle names in docforge.contracts.dom.
DOCUMENT_ELEMENT_ID = "df-document"
RESOURCE_ELEMENT_ID = "df-resource"
INSPECTOR_ELEMENT_ID = "df-inspector"
SUMMARY_ELEMENT_ID = "df-summary"
ATTR_SOURCE = "data-df-source"
ATTR_DOCUMENT = "data-df-document"
ATTR_KIND = "data-df-kind"
CLASS_UNREPRESENTED = "df-unrepresented"
CLASS_INVALID_HANDLE = "df-invalid-handle"
BLOCK_ID_PREFIX = "df-b-"
LABEL_ID_PREFIX = "df-l-"
# Separates a block's DOM id from an id inside its embedded fragment.  It is
# not produced by the id encoding, so the two id spaces cannot meet.
FRAGMENT_ID_SEPARATOR = ":"

_ID_SAFE = re.compile(r"[A-Za-z0-9_-]")
_LANGUAGE_CLASS = re.compile(r"[A-Za-z0-9_+-]{1,32}\Z")
_LANGUAGE_TAG = re.compile(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{1,8})*\Z")
_HEADER_SCOPES = frozenset({"row", "col", "rowgroup", "colgroup"})
_NOUNS = {
    "df-data": "data value", "df-figure": "figure", "df-panel": "figure panel", "df-mark": "plot mark",
    "df-claim": "claim", "df-relation": "relation",
}
_INLINE_TAGS = {
    "emph": "em", "strong": "strong", "subscript": "sub", "superscript": "sup", "underline": "u", "strike": "s",
}


def _encode_id(text: str) -> str:
    return "".join(char if _ID_SAFE.match(char) else f".{ord(char):x}." for char in text)


def block_dom_id(block_id: str) -> str:
    """The DOM id of the element rendered for a block: ``df-b-`` plus the encoded block id.

    ASCII letters, digits, ``_`` and ``-`` are kept.  Every other character
    is written as ``.<hex code point>.``.  The encoding is one-to-one, so
    distinct block ids give distinct DOM ids.
    """

    return BLOCK_ID_PREFIX + _encode_id(block_id)


def label_dom_id(label: str) -> str:
    """The DOM id of the anchor rendered for a source label (``\\label{...}``)."""

    return LABEL_ID_PREFIX + _encode_id(label)


def html_capabilities() -> CapabilityReport:
    """What the HTML backend does, degrades or cannot do."""

    return CapabilityReport("html", (
        Capability("document.structure", "supported"),
        Capability(
            "inspection.handles", "supported",
            "the inspector panel needs JavaScript in the viewer; text, state markers and metadata do not",
        ),
        Capability("pagination", "unsupported", "one continuous page: no page breaks, page numbers or running heads"),
        Capability(
            "math.typesetting", "degraded",
            "KaTeX MathML is written at build time; TeX it cannot parse stays visible as source "
            "with a diagnostic; the page loads no math script",
        ),
        Capability(
            "crossref.numbering", "unsupported",
            "a cross-reference links to its label and shows the label key; no numbers are generated",
        ),
        Capability(
            "citation.formatting", "degraded",
            "citations show their keys and link to a reference entry that carries the same key; no style is applied",
        ),
        Capability(
            "table.headers", "degraded",
            "header cells are written only where the tree marks a row or cell with header=true",
        ),
        Capability(
            "media.embedding", "degraded",
            "local PNG, JPEG and GIF images can be embedded; other formats require a relative image link or a fragment",
        ),
        Capability("style.profile", "unsupported", "StyleProfile and template styles are not applied"),
    ))


@dataclass(frozen=True)
class HandleInfo:
    """One inspection handle written to the page."""

    ref: str
    css_class: str
    state: str
    occurrence: str = ""

    def to_dict(self) -> dict[str, str]:
        payload = {"ref": self.ref, "class": self.css_class, "state": self.state}
        if self.occurrence:
            payload["occurrence"] = self.occurrence
        return payload


@dataclass(frozen=True)
class HtmlResult:
    """A rendered page with what the renderer found while writing it.

    ``html`` is the complete document.  ``diagnostics`` lists losses,
    neutralized input, handle problems and the capability statements this
    page ran into.  ``capabilities`` is the backend's full report.
    ``handles`` are the inspection handles in page order.  ``metadata`` is
    the record embedded as ``df-metadata``.
    """

    html: str
    diagnostics: tuple[Diagnostic, ...]
    capabilities: CapabilityReport
    handles: tuple[HandleInfo, ...] = ()
    metadata: Mapping[str, Any] = field(default_factory=dict)
    document_id: str = ""

    @property
    def errors(self) -> tuple[Diagnostic, ...]:
        return tuple(item for item in self.diagnostics if item.severity == "error")

    @property
    def ok(self) -> bool:
        """True when no diagnostic is an error."""

        return not self.errors

    @property
    def digest(self) -> str:
        """``sha256:<hex>`` of the UTF-8 bytes of ``html``."""

        return digest_bytes(self.html.encode("utf-8"))

    def state_counts(self) -> dict[str, int]:
        """Number of handles per state, for every state in ``STATES``."""

        counts = {state: 0 for state in STATES}
        for handle in self.handles:
            counts[handle.state] += 1
        return counts

    def to_dict(self) -> dict[str, object]:
        """A JSON report of the render.  The page text itself is not included."""

        return {
            "schema": HTML_SCHEMA,
            "document_id": self.document_id,
            "digest": self.digest,
            "snapshot": self.metadata.get("snapshot"),
            "states": self.state_counts(),
            "handles": [handle.to_dict() for handle in self.handles],
            "capabilities": self.capabilities.to_dict(),
            "diagnostics": [item.to_dict() for item in self.diagnostics],
        }


class _Page:
    """What one render accumulates: diagnostics, claimed DOM ids, handles and state notes."""

    def __init__(self, metadata: dict[str, Any], document_id: str) -> None:
        self.metadata = metadata
        self.document_id = document_id
        self.diagnostics: list[Diagnostic] = []
        self.ids: set[str] = {METADATA_ELEMENT_ID}
        self.handles: list[HandleInfo] = []
        self.occurrences: set[str] = set()
        self.state_notes: dict[tuple[str, str], int] = {}
        self.exercised: set[str] = set()

    def add(self, severity: str, code: str, message: str, **details: object) -> None:
        self.diagnostics.append(Diagnostic(severity, code, message, details=details))

    def loss(self, code: str, message: str, **details: object) -> None:
        self.add("warning", code, message, category="loss", **details)

    def claim(self, dom_id: str, *, where: str) -> bool:
        """Reserve *dom_id*.  A second claim is an error and the caller writes no id."""

        if dom_id in self.ids:
            self.add("error", "html.duplicate_id", f"{where}: DOM id {dom_id} is already used; the id was not written")
            return False
        self.ids.add(dom_id)
        return True

    def apply_handle(
        self,
        element: Element,
        ref_text: str,
        occurrence_text: str,
        declared: str,
        *,
        where: str,
        button: bool,
        css_class: str | None = None,
        label: str = "",
    ) -> bool:
        """Turn *element* into an inspection handle, or mark it invalid and report why."""

        try:
            ref = ResourceRef.parse(ref_text)
            if css_class is None and ref.kind == "figure" and ref.part:
                css_class = CLASS_PANEL
            attrs = handle_attrs(ref, css_class=css_class)
        except ValueError as error:
            self.add(
                "error", "html.invalid_handle",
                f"{where}: {NODE_ATTR_REF} is not a usable inspection reference and was not written: {error}",
            )
            _add_class(element, CLASS_INVALID_HANDLE)
            return False
        occurrence = self._occurrence(occurrence_text, where)
        if declared and declared not in STATES:
            self.add(
                "error", "html.invalid_state",
                f"{where}: {NODE_ATTR_STATE} {declared!r} is not one of {', '.join(STATES)}; the handle is shown as unknown",
            )
            state, note = "unknown", ""
        else:
            entries = metadata_entries(self.metadata, ref)
            occurrence_entry = self.metadata[SECTION_OCCURRENCES].get(occurrence) if occurrence else None
            stated = stated_states([occurrence_entry, *(entry for _key, entry in entries)])
            state, note = resolve_state(declared, stated, has_entry=bool(entries))
        if note:
            key = (note, str(ref.unpinned().without_selector()))
            self.state_notes[key] = self.state_notes.get(key, 0) + 1
        css_class = attrs["class"]
        _add_class(element, css_class, first=True)
        element.attrs[ATTR_REF] = attrs[ATTR_REF]
        if occurrence:
            element.attrs[ATTR_OCCURRENCE] = occurrence
        element.attrs[ATTR_STATE] = state
        element.attrs["tabindex"] = "0"
        name = f"{ref.kind}:{ref.id}" + (f"/{ref.part}" if ref.part else "")
        description = f"{_NOUNS[css_class]} {name}, state: {state}"
        if button:
            shown = " ".join(label.split())[:120]
            element.attrs["role"] = "button"
            element.attrs["aria-label"] = f"{shown} ({description})" if shown and not is_path_text(shown) else description
        else:
            element.attrs["title"] = description
        self.handles.append(HandleInfo(attrs[ATTR_REF], css_class, state, occurrence))
        return True

    def _occurrence(self, text: str, where: str) -> str:
        if not text:
            return ""
        try:
            occurrence = OccurrenceId.parse(text)
        except ValueError as error:
            self.add("error", "html.invalid_occurrence", f"{where}: {NODE_ATTR_OCCURRENCE} was not written: {error}")
            return ""
        if self.document_id and occurrence.document_id != self.document_id:
            self.add(
                "error", "html.invalid_occurrence",
                f"{where}: occurrence {occurrence} belongs to document {occurrence.document_id!r}, "
                f"not to {self.document_id!r}; it was not written",
            )
            return ""
        if str(occurrence) in self.occurrences:
            self.add(
                "error", "html.duplicate_occurrence",
                f"{where}: occurrence {occurrence} is already used by another element; it was not written",
            )
            return ""
        self.occurrences.add(str(occurrence))
        return str(occurrence)

    def state_diagnostics(self) -> list[Diagnostic]:
        messages = {
            "no-metadata": "no inspection metadata was supplied for {ref}; {count} handle(s) are shown as unknown",
            "unstated": "neither the document nor the metadata states a state for {ref}; {count} handle(s) are shown as unknown",
            "conflict": "the document and the metadata disagree about the state of {ref}; {count} handle(s) show the state that is not current",
        }
        codes = {
            "no-metadata": "html.handle_without_metadata", "unstated": "html.state_unstated",
            "conflict": "html.state_conflict",
        }
        return [
            Diagnostic("warning", codes[note], messages[note].format(ref=ref, count=count), details={"ref": ref, "count": count})
            for (note, ref), count in sorted(self.state_notes.items())
        ]


def _add_class(element: Element, name: str, *, first: bool = False) -> None:
    tokens = [token for token in element.attrs.get("class", "").split() if token != name]
    tokens.insert(0 if first else len(tokens), name)
    attrs = {"class": " ".join(tokens)}
    attrs.update((key, value) for key, value in element.attrs.items() if key != "class")
    element.attrs.clear()
    element.attrs.update(attrs)


def _plain(nodes: Sequence[InlineNode]) -> str:
    """Visible text of inlines.  A label anchor has no visible text."""

    parts: list[str] = []
    for node in nodes:
        if node.kind == "span" and node.attr("label"):
            continue
        if node.kind in {"text", "code", "math"}:
            parts.append(node.text)
        elif node.kind == "break":
            parts.append(" ")
        elif node.kind == "citation":
            parts.append("[" + ", ".join(_citation_keys(node)) + "]")
        else:
            parts.append(_plain(node.children) or node.text)
    return "".join(parts)


def _citation_keys(node: InlineNode) -> list[str]:
    return [key.strip() for key in node.attr("keys").split(",") if key.strip()]


def _walk_inlines(nodes: Sequence[InlineNode]):
    for node in nodes:
        yield node
        yield from _walk_inlines(node.children)


class _DocumentRenderer:
    """Walks one semantic tree and builds the ``article`` element."""

    def __init__(
        self,
        document: SemanticDocument,
        page: _Page,
        fragments: Mapping[str, str | bytes],
        asset_root: Path | None,
    ) -> None:
        self.document = document
        self.page = page
        self.fragments = fragments
        self.asset_root = asset_root
        self.used_fragments: set[str] = set()
        self.labels: dict[str, str] = {}
        self.citation_targets: dict[str, str] = {}
        self.heading_shift = 0
        self._index_targets()

    def _index_targets(self) -> None:
        block_ids = {block.id for block in self.document.walk()}
        for block in self.document.walk():
            if block.kind == "reference_entry" and block.attr("key"):
                self.citation_targets.setdefault(block.attr("key"), block_dom_id(block.id))
            for node in _walk_inlines(block.inlines):
                label = node.attr("label") if node.kind == "span" else ""
                if not label:
                    continue
                if label in self.labels:
                    self.page.add(
                        "warning", "html.duplicate_label",
                        f"block {block.id}: label {label!r} is defined more than once; links go to its first definition",
                        block=block.id, label=label,
                    )
                elif block.kind in {"figure", "table"}:
                    # The label names the float, so a link goes to the float's own element.
                    self.labels[label] = block_dom_id(block.id)
                else:
                    self.labels[label] = label_dom_id(label)
        for reference in self.document.references:
            if reference.kind == "citation" and reference.target in block_ids:
                self.citation_targets.setdefault(reference.key, block_dom_id(reference.target))

    # -- flow ----------------------------------------------------------------

    def flow(self, blocks: Sequence[BlockNode], container: Element) -> None:
        """Render top-level blocks, nesting a ``section`` under every heading."""

        stack: list[tuple[int, Element]] = [(0, container)]
        index = 0
        while index < len(blocks):
            block = blocks[index]
            following = blocks[index + 1] if index + 1 < len(blocks) else None
            if block.kind == "heading":
                level = self._heading_level(block)
                while stack[-1][0] >= level:
                    stack.pop()
                heading = self.block(block)
                section = el("section", {"aria-labelledby": heading.attrs.get("id")})
                stack[-1][1].append(section, "\n")
                stack.append((level, section))
                section.append(heading, "\n")
            elif _is_table_caption(block) and following is not None and following.kind == "table":
                stack[-1][1].append(self.table(following, block))
                index += 1
            elif block.kind == "table" and following is not None and _is_table_caption(following):
                stack[-1][1].append(self.table(block, following), "\n")
                index += 1
            else:
                stack[-1][1].append(self.block(block), "\n")
            index += 1

    def children(self, blocks: Sequence[BlockNode], container: Element) -> None:
        """Render nested blocks (inside a list item, quote, cell or figure) without sections."""

        index = 0
        while index < len(blocks):
            block = blocks[index]
            following = blocks[index + 1] if index + 1 < len(blocks) else None
            if _is_table_caption(block) and following is not None and following.kind == "table":
                container.append(self.table(following, block))
                index += 1
            elif block.kind == "table" and following is not None and _is_table_caption(following):
                container.append(self.table(block, following))
                index += 1
            else:
                container.append(self.block(block))
            index += 1

    # -- blocks --------------------------------------------------------------

    def block(self, block: BlockNode) -> Element:
        method = {
            "paragraph": self.paragraph, "heading": self.heading, "list": self.list, "table": self.table,
            "figure": self.figure, "caption": self.caption, "math": self.math, "code": self.code,
            "quote": self.quote, "thematic_break": self.thematic_break, "bibliography": self.bibliography,
            "reference_entry": self.reference_entry,
        }.get(block.kind)
        if method is None:
            return self.unrepresented(block)
        element = method(block)
        if block.kind != "table":
            self.block_handle(element, block)
        return element

    def base_attrs(self, block: BlockNode, **extra: str | None) -> dict[str, str | None]:
        """The id and source-map attributes every block element carries."""

        where = f"block {block.id}"
        dom_id = block_dom_id(block.id)
        attrs: dict[str, str | None] = {"id": dom_id if self.page.claim(dom_id, where=where) else None}
        attrs[ATTR_SOURCE] = self._source(block)
        attrs.update(extra)
        return attrs

    def _source(self, block: BlockNode) -> str | None:
        provenance = block.provenance
        if provenance is None or not (provenance.source or provenance.anchor):
            return None
        raw = provenance.source.replace("\\", "/")
        name = PurePosixPath(raw).name if raw else ""
        if name != raw:
            self.page.add(
                "warning", "html.source_reduced",
                f"block {block.id}: the source of its provenance was reduced to the file name {name!r}",
                block=block.id,
            )
        anchor = provenance.anchor
        if anchor and (is_path_text(anchor) or "\\" in anchor or ".." in anchor.split("/")):
            self.page.add(
                "warning", "html.source_reduced",
                f"block {block.id}: the anchor of its provenance looks like a path outside the source and was not written",
                block=block.id,
            )
            anchor = ""
        return (name + ("#" + anchor if anchor else "")) or None

    def block_handle(self, element: Element, block: BlockNode, *, button: bool = False) -> None:
        if any(name == NODE_ATTR_REF for name, _ in block.attrs):
            self.page.apply_handle(
                element, block.attr(NODE_ATTR_REF), block.attr(NODE_ATTR_OCCURRENCE), block.attr(NODE_ATTR_STATE),
                where=f"block {block.id}", button=button, label=element.text_content() if button else "",
            )

    def unrepresented(self, block: BlockNode, reason: str = "") -> Element:
        text = block.plain() or next(
            (block.attr(name) for name in ("text", "tex", "html", "raw") if block.attr(name)), "",
        )
        self.page.loss(
            "html.unrepresented_block",
            f"block {block.id}: {reason or f'a {block.kind} block has no HTML representation'}; "
            "its text is shown in a marked container",
            block=block.id, kind=block.kind,
        )
        attrs = self.base_attrs(block, **{"class": CLASS_UNREPRESENTED, ATTR_KIND: block.kind, "role": "note"})
        attrs["aria-label"] = f"{block.kind} content shown as plain text"
        element = el("div", attrs, el("pre", None, text or f"[{block.kind} block without text]"))
        self.block_handle(element, block)
        return element

    def _stray_children(self, block: BlockNode, element: Element) -> None:
        """Blocks nested under a kind that holds only inline content are shown as marked text."""

        if not block.children:
            return
        self.page.loss(
            "html.unrepresented_block",
            f"block {block.id}: blocks nested in a {block.kind} have no HTML representation; "
            "their text is shown in a marked container",
            block=block.id, kind=block.kind,
        )
        text = " ".join(child.plain() for child in block.children)
        element.append(el("span", {"class": CLASS_UNREPRESENTED, ATTR_KIND: block.kind}, text))

    def paragraph(self, block: BlockNode) -> Element:
        role = block.attr("role")
        css = f"df-role-{role}" if role and _LANGUAGE_CLASS.match(role) else None
        element = el("p", self.base_attrs(block, **{"class": css}))
        self.inlines(block.inlines, element, block)
        self._stray_children(block, element)
        return element

    def _heading_level(self, block: BlockNode) -> int:
        raw = block.attr("level")
        return max(1, int(raw)) if raw.isdigit() else 1

    def heading(self, block: BlockNode) -> Element:
        level = self._heading_level(block) + self.heading_shift
        attrs = self.base_attrs(block)
        if level > 6:
            attrs["aria-level"] = str(level)
        element = el(f"h{min(level, 6)}", attrs)
        self.inlines(block.inlines, element, block)
        self._stray_children(block, element)
        return element

    def list(self, block: BlockNode) -> Element:
        ordered = block.attr("ordered") == "true"
        start = block.attr("start")
        attrs = self.base_attrs(block, start=start if ordered and start.isdigit() and start != "1" else None)
        element = el("ol" if ordered else "ul", attrs)
        for child in block.children:
            if child.kind != "list_item":
                element.append(el("li", None, self.block(child)))
                continue
            item = el("li", self.base_attrs(child))
            self.inlines(child.inlines, item, child)
            self.children(child.children, item)
            self.block_handle(item, child)
            element.append(item)
        return element

    def table(self, block: BlockNode, caption: BlockNode | None = None) -> Element:
        element = el("table", self.base_attrs(block))
        captions = [child for child in block.children if child.kind == "caption"]
        if caption is not None:
            captions.append(caption)
        for index, item in enumerate(captions):
            if index == 0:
                node = el("caption", self.base_attrs(item))
                self.inlines(item.inlines, node, item)
                self.block_handle(node, item)
                element.append(node)
            else:
                element.children[0].append(self.unrepresented(item, "a table can carry one caption"))  # type: ignore[union-attr]
        rows = [child for child in block.children if child.kind == "table_row"]
        head = []
        while rows and rows[0].attr("header") == "true":
            head.append(rows.pop(0))
        marked = bool(head)
        for tag, group in (("thead", head), ("tbody", rows)):
            if not group:
                continue
            section = el(tag)
            for row in group:
                line = el("tr", self.base_attrs(row))
                for cell in row.children:
                    if cell.kind != "table_cell":
                        line.append(el("td", None, self.block(cell)))
                        continue
                    written = self.cell(cell, in_header=tag == "thead")
                    marked = marked or written.tag == "th"
                    line.append(written)
                self.block_handle(line, row)
                section.append(line)
            element.append(section)
        strays = [child for child in block.children if child.kind not in {"table_row", "caption"}]
        if strays:
            section = el("tbody")
            for stray in strays:
                section.append(el("tr", None, el("td", None, self.unrepresented(stray, f"a {stray.kind} block is not a table row"))))
            element.append(section)
        if not marked:
            self.page.exercised.add("table.headers")
        self.block_handle(element, block)
        return element

    def cell(self, cell: BlockNode, *, in_header: bool) -> Element:
        header = in_header or cell.attr("header") == "true"
        attrs = self.base_attrs(cell)
        if header:
            scope = cell.attr("scope")
            attrs["scope"] = scope if scope in _HEADER_SCOPES else ("col" if in_header else "row")
        for name in ("colspan", "rowspan"):
            value = cell.attr(name)
            if value.isdigit() and int(value) > 1:
                attrs[name] = value
        alignment = cell.attr("alignment")
        if alignment in {"left", "center", "right"}:
            attrs["class"] = f"df-align-{alignment}"
        element = el("th" if header else "td", attrs)
        if any(name == NODE_ATTR_REF for name, _ in cell.attrs) and not cell.children:
            # The handle is a button inside the cell, so the cell keeps its table role.
            content = el("span")
            self.inlines(cell.inlines, content, cell)
            self.block_handle(content, cell, button=True)
            return element.append(content)
        self.inlines(cell.inlines, element, cell)
        self.children(cell.children, element)
        self.block_handle(element, cell)
        return element

    def figure(self, block: BlockNode) -> Element:
        element = el("figure", self.base_attrs(block))
        captions = [child for child in block.children if child.kind == "caption"]
        alt = block.attr("alt") or (_plain(captions[0].inlines) if captions else "")
        element.append(self._figure_content(block, element.attrs.get("id") or block_dom_id(block.id), alt))
        for child in block.children:
            if child.kind == "caption" and child is captions[0]:
                caption = el("figcaption", self.base_attrs(child))
                self.inlines(child.inlines, caption, child)
                self.block_handle(caption, child)
                element.append(caption)
            else:
                element.append(self.block(child))
        return element

    def _figure_content(self, block: BlockNode, dom_id: str, alt: str) -> Element:
        where = f"block {block.id}"
        ref_text = block.attr(NODE_ATTR_REF)
        try:
            ref = ResourceRef.parse(ref_text) if ref_text else None
        except ValueError:
            ref = None  # The block handle reports the malformed reference.
        pinned = ref if ref is not None and ref.kind == "figure" and ref.version else None
        key = self._fragment_key(block, ref)
        if key is not None:
            self.used_fragments.add(key)
            root = embed_fragment(
                self.page, self.fragments[key], id_prefix=dom_id + FRAGMENT_ID_SEPARATOR, where=where, pinned=pinned,
            )
            if root is not None:
                return root
        elif pinned is not None:
            self.page.add(
                "error", "html.figure_fragment_missing",
                f"{where}: pinned figure {pinned.without_selector()} has no matching versioned fragment",
                block=block.id,
            )
        else:
            resource = self.document.resource(block.attr("resource"))
            path = block.attr("path") or (resource.path if resource is not None else "")
            if path:
                decision = check_image_path(path)
                if self.asset_root is None:
                    self.page.exercised.add("media.embedding")
                if decision.url is None:
                    severity = "error" if self.asset_root is not None else "warning"
                    self.page.add(
                        severity, "html.image_path_rejected",
                        f"{where}: the image path was not written: {decision.reason}", block=block.id, category="loss",
                    )
                elif self.asset_root is None:
                    return el("img", {"src": decision.url, "alt": alt})
                else:
                    try:
                        image = embed_image(self.asset_root, decision.url, resource.sha256 if resource else "")
                    except ValueError as error:
                        self.page.add("error", "html.image_unavailable", f"{where}: {error}", block=block.id)
                    else:
                        return el("img", {"src": image, "alt": alt})
            else:
                self.page.add("warning", "html.figure_without_content", f"{where}: the figure has no fragment and no image path", block=block.id)
        return el("p", {"class": "df-missing"}, "[Figure content is not available in this page.]")

    def _fragment_key(self, block: BlockNode, ref: ResourceRef | None) -> str | None:
        candidates = [] if ref is None else [str(ref), str(ref.without_selector())]
        if ref is None or not (ref.kind == "figure" and ref.version):
            candidates.append(block.attr("resource"))
        return next((key for key in candidates if key and key in self.fragments), None)

    def caption(self, block: BlockNode) -> Element:
        css = "df-table-note" if block.attr("kind") == "table_note" else "df-caption"
        element = el("p", self.base_attrs(block, **{"class": css}))
        self.inlines(block.inlines, element, block)
        self._stray_children(block, element)
        return element

    def math(self, block: BlockNode) -> Element:
        tex = block.attr("tex") or _plain(block.inlines)
        attrs = self.base_attrs(
            block, **{
                "class": "df-math df-math-display", "role": "math",
                "aria-label": "TeX source" if is_path_text(tex) else tex, "data-tex": None if is_path_text(tex) else tex,
            },
        )
        element = el("div", attrs)
        element.append(*self._math_content(tex, True, block.attr("math-bindings"), f"block {block.id}"))
        self._stray_children(block, element)
        return element

    def code(self, block: BlockNode) -> Element:
        language = block.attr("language")
        css = f"language-{language}" if _LANGUAGE_CLASS.match(language) else None
        element = el("pre", self.base_attrs(block), el("code", {"class": css}, block.attr("code") or _plain(block.inlines)))
        self._stray_children(block, element)
        return element

    def quote(self, block: BlockNode) -> Element:
        element = el("blockquote", self.base_attrs(block))
        if block.inlines:
            paragraph = el("p")
            self.inlines(block.inlines, paragraph, block)
            element.append(paragraph)
        self.children(block.children, element)
        return element

    def thematic_break(self, block: BlockNode) -> Element:
        return el("hr", self.base_attrs(block))

    def bibliography(self, block: BlockNode) -> Element:
        element = el("section", self.base_attrs(block, **{"class": "df-bibliography"}))
        if block.inlines:
            heading = el("p", {"class": "df-bibliography-title"})
            self.inlines(block.inlines, heading, block)
            element.append(heading)
        entries = el("ul")
        for child in block.children:
            if child.kind == "reference_entry":
                entries.append(self._reference(child, "li"))
            else:
                entries.append(el("li", None, self.block(child)))
        return element.append(entries if entries.children else None)

    def reference_entry(self, block: BlockNode) -> Element:
        return self._reference(block, "p")

    def _reference(self, block: BlockNode, tag: str) -> Element:
        element = el(tag, self.base_attrs(block, **{"class": "df-reference"}))
        if block.inlines:
            self.inlines(block.inlines, element, block)
        else:
            element.append(block.attr("text"))
        if tag == "li":
            self.children(block.children, element)
            self.block_handle(element, block)
        else:
            self._stray_children(block, element)
        return element

    # -- inlines -------------------------------------------------------------

    def inlines(self, nodes: Sequence[InlineNode], parent: Element, block: BlockNode, *, in_link: bool = False) -> None:
        index = 0
        sequence = tuple(nodes)
        while index < len(sequence):
            node = sequence[index]
            if node.kind == "citation" and node.attr("cite-links"):
                cluster = [node]
                index += 1
                while index < len(sequence):
                    following = sequence[index]
                    if following.kind == "citation" and following.attr("cite-links"):
                        cluster.append(following)
                        index += 1
                        continue
                    if (
                        following.kind == "text" and not following.text.strip()
                        and index + 1 < len(sequence) and sequence[index + 1].kind == "citation"
                        and sequence[index + 1].attr("cite-links")
                    ):
                        index += 1
                        continue
                    break
                parent.append(self._linked_citations(cluster, block, in_link))
                continue
            parent.append(self.inline(node, block, in_link=in_link))
            index += 1

    def inline(self, node: InlineNode, block: BlockNode, *, in_link: bool) -> Element | str:
        rendered = self._inline(node, block, in_link=in_link)
        if not any(name == NODE_ATTR_REF for name, _ in node.attrs):
            return rendered
        if not isinstance(rendered, Element) or rendered.tag != "span" or rendered.attrs:
            rendered = el("span", None, rendered)
        self.page.apply_handle(
            rendered, node.attr(NODE_ATTR_REF), node.attr(NODE_ATTR_OCCURRENCE), node.attr(NODE_ATTR_STATE),
            where=f"block {block.id}", button=True, label=rendered.text_content(),
        )
        return rendered

    def _inline(self, node: InlineNode, block: BlockNode, *, in_link: bool) -> Element | str:
        kind = node.kind
        if kind == "text":
            return node.text
        if kind in _INLINE_TAGS:
            return self._container(_INLINE_TAGS[kind], None, node, block, in_link)
        if kind == "code":
            return el("code", None, node.text)
        if kind == "break":
            return el("br")
        if kind == "math":
            css = "df-math df-math-display" if node.attr("display") == "true" else "df-math"
            element = el("span", {
                "class": css, "role": "math",
                "aria-label": "TeX source" if is_path_text(node.text) else node.text,
                "data-tex": None if is_path_text(node.text) else node.text,
            })
            return element.append(*self._math_content(
                node.text, node.attr("display") == "true", node.attr("math-bindings"), f"block {block.id}",
            ))
        if kind == "span":
            label = node.attr("label")
            if label:
                dom_id = self.labels.get(label, "")
                claimed = bool(dom_id) and dom_id not in self.page.ids and self.page.claim(dom_id, where=f"block {block.id}")
                return el("span", {"class": "df-label", "id": dom_id if claimed else None})
            return self._container("span", None, node, block, in_link)
        if kind == "link":
            return self._link(node, block, in_link)
        if kind == "citation":
            return self._citation(node, in_link)
        text = node.plain() or next((node.attr(name) for name in ("text", "html", "raw") if node.attr(name)), "")
        self.page.loss(
            "html.unrepresented_inline",
            f"block {block.id}: a {kind} inline has no HTML representation; its text is shown in a marked container",
            block=block.id, kind=kind,
        )
        return el("span", {"class": CLASS_UNREPRESENTED, ATTR_KIND: kind}, text or f"[{kind}]")

    def _container(self, tag: str, attrs: dict[str, str | None] | None, node: InlineNode, block: BlockNode, in_link: bool) -> Element:
        element = el(tag, attrs)  # type: ignore[arg-type]
        if node.children:
            self.inlines(node.children, element, block, in_link=in_link)
        else:
            element.append(node.text)
        return element

    def _link(self, node: InlineNode, block: BlockNode, in_link: bool) -> Element:
        href = node.attr("href")
        where = f"block {block.id}"
        if in_link:
            self.page.loss("html.nested_link", f"{where}: a link inside a link is written as text", block=block.id)
            return self._container("span", None, node, block, True)
        if href.startswith("#") and len(href) > 1:
            self.page.exercised.add("crossref.numbering")
            target = self.labels.get(href[1:])
            if target is None:
                self.page.add(
                    "warning", "html.unresolved_reference",
                    f"{where}: the reference {href[1:]!r} has no label in this document; it is written as text",
                    block=block.id, label=href[1:],
                )
                return self._container("span", {"class": "df-unresolved-reference"}, node, block, in_link)
            return self._container("a", {"class": "df-crossref", "href": "#" + target}, node, block, True)
        decision = check_link(href)
        if decision.url is None:
            self.page.loss(
                "html.unsafe_url", f"{where}: a link target was not written: {decision.reason}",
                block=block.id, scheme=decision.scheme,
            )
            return self._container("span", {"class": "df-unsafe-link"}, node, block, in_link)
        external = decision.scheme in {"http", "https"}
        return self._container("a", {"href": decision.url, "rel": "noopener noreferrer" if external else None}, node, block, True)

    def _math_content(self, tex: str, display: bool, encoded: str, where: str) -> list[Element | str]:
        from .typeset import bind_math_spans, clear_typeset_markers, typeset_math

        rendered = typeset_math(tex, display=display)
        spans = []
        if encoded:
            try:
                loaded = json.loads(encoded)
            except json.JSONDecodeError:
                loaded = []
            if isinstance(loaded, list):
                spans = [item for item in loaded if isinstance(item, dict)]
        mismatched = [item for item in spans if item.get("mismatch") == "true"]
        spans = [item for item in spans if item.get("mismatch") != "true"]
        notes = [
            el("span", {"class": "df-math-note"}, "Formula span does not match the formatted evidence.")
        ] if mismatched else []
        if rendered is None:
            self.page.exercised.add("math.typesetting")
            from .typeset import renderer_identity

            if not renderer_identity()["available"] and not any(
                item.code == "html.math_renderer_missing" for item in self.page.diagnostics
            ):
                self.page.add(
                    "warning", "html.math_renderer_missing",
                    "Node is not available, so formulas are shown as their TeX source",
                )
            self.page.add(
                "warning", "html.math_unsupported",
                f"{where}: this formula could not be typeset offline and is shown as source",
            )
            if spans:
                self.page.add(
                    "error", "html.math_span",
                    f"{where}: a validated formula span has no inspection handle because the formula was not typeset",
                )
            return [tex, el("span", {"class": "df-math-note"}, "Unsupported formula shown as source."), *notes]
        if spans:
            missing = bind_math_spans(rendered, tex.strip(), spans)
            for span in missing:
                self.page.add(
                    "error", "html.math_span",
                    f"{where}: bound formula text {span.get('span', '')!r} was not rendered as an inspection handle",
                )
            for element in rendered.iter():
                token = element.attrs.get("data-bind")
                if token is None or not token.isdigit():
                    continue
                span = spans[int(token)]
                self.page.apply_handle(
                    element, str(span.get("ref", "")), str(span.get("occurrence", "")), str(span.get("state", "")),
                    where=where, button=True, label=str(span.get("span", "")),
                )
        clear_typeset_markers(rendered)
        rendered.attrs.pop("xmlns", None)
        return [rendered, *notes]

    def _linked_citations(self, nodes: Sequence[InlineNode], block: BlockNode, in_link: bool) -> Element:
        from ..markdown.citations import format_citation_labels
        from .sanitize import check_link

        items = []
        for node in nodes:
            try:
                payload = json.loads(node.attr("cite-links"))
            except json.JSONDecodeError:
                payload = []
            if isinstance(payload, list):
                items.extend(item for item in payload if isinstance(item, dict) and "label" in item)
        brackets = nodes[0].attr("cite-brackets") == "true"
        superscript = nodes[0].attr("cite-superscript") == "true"
        by_label = {str(item["label"]): str(item.get("href", "")) for item in items}
        compressed = format_citation_labels(str(item["label"]) for item in items)
        element = el("sup") if superscript else el("cite", {"class": "df-citation"})
        element.append("[" if brackets else None)

        def link(label: str) -> Element | str:
            href = by_label.get(label, "")
            if not href or in_link:
                return label
            decision = check_link(href)
            if decision.url is None:
                return label
            return el("a", {"href": decision.url}, label)

        for index, part in enumerate(compressed.split(",")):
            element.append("," if index else None)
            if "–" in part:
                start, end = part.split("–", 1)
                element.append(link(start))
                element.append("–")
                element.append(link(end))
            else:
                element.append(link(part))
        element.append("]" if brackets else None)
        if superscript:
            return el("cite", {"class": "df-citation"}, element)
        return element

    def _citation(self, node: InlineNode, in_link: bool) -> Element:
        self.page.exercised.add("citation.formatting")
        element = el("cite", {"class": "df-citation"}, "[")
        for index, key in enumerate(_citation_keys(node)):
            target = self.citation_targets.get(key)
            element.append(", " if index else None)
            element.append(el("a", {"href": "#" + target}, key) if target and not in_link else key)
        return element.append("]")


def _is_table_caption(block: BlockNode) -> bool:
    return block.kind == "caption" and block.attr("kind") == "table"


def figure_ref_matches(pinned: ResourceRef, actual: ResourceRef) -> bool:
    """Whether a whole figure, panel or series identifies a part of the pinned figure."""

    return actual.id == pinned.id and actual.version == pinned.version and (
        not pinned.part or actual.part == pinned.part or actual.part.startswith(pinned.part + "/")
    )


def _check_fragment_content(page: _Page, root: Element, where: str, pinned: ResourceRef | None) -> bool:
    """Verify identities and raster images before attaching any fragment content or handles."""

    valid = True
    for element in root.iter():
        ref_text = element.attrs.get(ATTR_REF, "")
        if pinned is not None and ref_text.startswith("figure:"):
            try:
                ref = ResourceRef.parse(ref_text)
            except ValueError:
                pass  # The handle validator reports malformed references.
            else:
                if not figure_ref_matches(pinned, ref):
                    page.add(
                        "error", "html.figure_fragment_mismatch",
                        f"{where}: fragment reference {ref.without_selector()} disagrees with pinned figure "
                        f"{pinned.without_selector()}; the fragment was not written",
                    )
                    valid = False
        image = element.attrs.get("href", "") if element.tag == "image" else ""
        if image.startswith("data:"):
            try:
                verify_raster_data_url(image)
            except ValueError as error:
                page.add("error", "html.image_unavailable", f"{where}: {error}; the fragment was not written")
                valid = False
    return valid


def embed_fragment(
    page: _Page, fragment: str | bytes, *, id_prefix: str, where: str, pinned: ResourceRef | None = None,
) -> Element | None:
    """Sanitize *fragment*, validate its handles and report what was removed."""

    result = sanitize_fragment(fragment, id_prefix=id_prefix)
    for removal in result.removed:
        page.add(
            "warning" if removal.active else "info", "html.fragment_removed",
            f"{where}: removed {removal.kind} {removal.name!r} from the embedded fragment ({removal.count} time(s))",
            category="security" if removal.active else "sanitize", **removal.to_dict(),
        )
    if result.root is None:
        page.add("error", "html.fragment_rejected", f"{where}: the fragment was not embedded: {result.error}")
        return None
    if not _check_fragment_content(page, result.root, where, pinned):
        return None
    for element in result.root.iter():
        ref = element.attrs.pop(ATTR_REF, None)
        occurrence = element.attrs.pop(ATTR_OCCURRENCE, "")
        declared = element.attrs.pop(ATTR_STATE, "")
        tokens = element.attrs.get("class", "").split()
        classes = [token for token in tokens if token in HANDLE_CLASSES]
        remaining = " ".join(token for token in tokens if token not in HANDLE_CLASSES)
        if remaining:
            element.attrs["class"] = remaining
        else:
            element.attrs.pop("class", None)
        if not ref:
            if ref is not None or occurrence or declared or classes:
                page.add(
                    "error", "html.invalid_handle",
                    f"{where}: a fragment <{element.tag}> has handle attributes or a handle class but no {ATTR_REF}; they were not written",
                )
            continue
        if len(classes) > 1:
            page.add(
                "error", "html.invalid_handle",
                f"{where}: a fragment <{element.tag}> has more than one handle class ({', '.join(classes)}); the handle was not written",
            )
            _add_class(element, CLASS_INVALID_HANDLE)
            continue
        page.apply_handle(
            element, ref, occurrence, declared, where=f"{where}, fragment <{element.tag}>", button=True,
            css_class=classes[0] if classes else None, label=element.attrs.get("aria-label", ""),
        )
    for element in result.root.iter():
        dom_id = element.attrs.get("id")
        if dom_id is not None and not page.claim(dom_id, where=where):
            del element.attrs["id"]
    return result.root


# --- page shell --------------------------------------------------------------

def _hash_source(text: str) -> str:
    digest = hashlib.sha256(text.encode("utf-8")).digest()
    return "'sha256-" + base64.b64encode(digest).decode("ascii") + "'"


def content_security_policy(style: str, script: str) -> str:
    """The policy of a page: nothing loads from the network, only the two inlined texts run.

    ``default-src 'none'`` blocks every fetch.  The style sheet and the
    inspector script are allowed by their SHA-256 hashes, so any other inline
    script, inline style or ``style`` attribute is refused by the browser.
    Images may come from the page's own origin (relative paths) and from
    ``data:`` URLs.  ``base-uri`` and ``form-action`` are closed as well.
    """

    return (
        "default-src 'none'; "
        f"script-src {_hash_source(script)}; "
        f"style-src {_hash_source(style)}; "
        "img-src 'self' data:; base-uri 'none'; form-action 'none'"
    )


def _inspector() -> list[Element | str]:
    title_id = INSPECTOR_ELEMENT_ID + "-title"
    return [
        el("p", {"id": INSPECTOR_ELEMENT_ID + "-status", "class": "df-sr-only", "role": "status", "aria-live": "polite"}),
        "\n",
        el(
            "aside", {"id": INSPECTOR_ELEMENT_ID, "class": "df-inspector", "aria-labelledby": title_id, "hidden": ""},
            el("h2", {"id": title_id, "tabindex": "-1"}, "Inspector"),
            el("button", {"type": "button", "id": INSPECTOR_ELEMENT_ID + "-close"}, "Close"),
            el("div", {"id": INSPECTOR_ELEMENT_ID + "-body"}),
        ),
        "\n",
    ]


def _summary(page: _Page) -> Element | None:
    if not page.handles:
        return None
    counts = {state: 0 for state in STATES}
    for handle in page.handles:
        counts[handle.state] += 1
    text = "Inspection handles in this page: " + ", ".join(f"{counts[state]} {state}" for state in STATES) + "."
    return el("p", {"id": SUMMARY_ELEMENT_ID, "class": "df-summary", "role": "note"}, text)


def _footer(page: _Page) -> Element:
    snapshot = page.metadata.get("snapshot")
    parts = [HTML_SCHEMA, f"snapshot {snapshot}" if snapshot else "no snapshot recorded"]
    return el(
        "footer", {"class": "df-page-footer"},
        el("p", None, "Generated projection of the source document; edit the source, not this page. " + " · ".join(parts)),
        el("noscript", None, "The inspector panel needs JavaScript. The text, the state markers and the embedded metadata do not."),
    )


def _assemble(page: _Page, content: Element, *, title: str, language: str, theme: str | None) -> HtmlResult:
    if theme is not None and not isinstance(theme, str):
        raise ValueError(f"theme must be CSS text, got {type(theme).__name__}")
    style = BASE_CSS + (THEME_CSS if theme is None else theme)
    external = css_external_reference(style)
    if external:
        raise ValueError(f"theme CSS cannot be inlined: it may load a resource ({external[:60]!r}); a page loads nothing")
    try:
        style_element = el("style", None, style)
        serialize_document(el("html", None, style_element))
    except ValueError as error:
        raise ValueError(f"theme CSS cannot be inlined: {error}") from error
    page.diagnostics.extend(page.state_diagnostics())
    capabilities = html_capabilities()
    page.diagnostics.extend(
        item for item in capabilities.to_diagnostics() if item.details["capability"] in page.exercised
    )
    head = el(
        "head", None,
        el("meta", {"charset": "utf-8"}), "\n",
        el("meta", {"http-equiv": "Content-Security-Policy", "content": content_security_policy(style, INSPECTOR_JS)}), "\n",
        el("meta", {"name": "viewport", "content": "width=device-width, initial-scale=1"}), "\n",
        el("meta", {"name": "generator", "content": "docforge"}), "\n",
        el("title", None, title), "\n",
        style_element, "\n",
    )
    main = el("main", None, "\n", _summary(page), "\n", content, "\n", _footer(page), "\n")
    body = el("body", None, "\n", main, "\n")
    body.append(*_inspector())
    body.append(
        el("script", {"type": "application/json", "id": METADATA_ELEMENT_ID}, script_json(page.metadata)), "\n",
        el("script", None, INSPECTOR_JS), "\n",
    )
    root = el("html", {"lang": language if _LANGUAGE_TAG.match(language) else None}, "\n", head, "\n", body, "\n")
    return HtmlResult(
        html=serialize_document(root),
        diagnostics=tuple(page.diagnostics),
        capabilities=capabilities,
        handles=tuple(page.handles),
        metadata=page.metadata,
        document_id=page.document_id,
    )


def render_document(
    document: SemanticDocument,
    *,
    document_id: str,
    inspection: Mapping[str, Any] | None = None,
    fragments: Mapping[str, str | bytes] | None = None,
    title: str | None = None,
    theme: str | None = None,
    asset_root: str | os.PathLike[str] | None = None,
    source_revision: str | None = None,
) -> HtmlResult:
    """Render *document* as one static inspection page.

    ``document_id`` is the logical id of the document; it is written to the
    page and every occurrence handle must belong to it.  ``inspection`` is
    the metadata mapping described in ``docforge.html.metadata``.
    ``fragments`` maps a figure block to pre-rendered SVG or XHTML text; a
    figure looks for its ``df-ref`` text, then the reference without its
    selector while retaining its version. Unpinned figures also look up
    their ``resource`` attribute. With ``asset_root``, relative raster images
    are embedded from that directory. ``source_revision`` records the source
    digest beside the anchors. ``title`` overrides the document title.
    ``theme`` replaces the default theme CSS.

    Problems in the content are returned as diagnostics, never raised: an
    unusable ``df-ref``, an unsafe link, a fragment that was refused, a block
    kind with no representation.  ``ValueError`` is raised for a caller
    mistake: an invalid ``document_id``, an inconsistent tree
    (``SemanticDocument.validate``), or inspection metadata that
    ``build_metadata`` refuses.

    The same inputs, including any embedded image bytes, give the same HTML.
    """

    validate_id(document_id, label="document id")
    require_valid_document(document)
    for key, value in (fragments or {}).items():
        if not isinstance(key, str) or not isinstance(value, (str, bytes)):
            raise ValueError(f"fragments maps reference text to SVG or XHTML text; got {key!r}: {type(value).__name__}")
    page = _Page(build_metadata(inspection, document_id=document_id, source_revision=source_revision), document_id)
    renderer = _DocumentRenderer(document, page, dict(fragments or {}), Path(asset_root) if asset_root is not None else None)
    shown_title = title if title is not None else document.metadata.title
    article = el("article", {"id": DOCUMENT_ELEMENT_ID, ATTR_DOCUMENT: document_id}, "\n")
    page.ids.add(DOCUMENT_ELEMENT_ID)
    if shown_title:
        renderer.heading_shift = 1
        header = el("header", None, el("h1", None, shown_title))
        if document.metadata.authors:
            header.append(el("p", {"class": "df-authors"}, ", ".join(document.metadata.authors)))
        if document.metadata.affiliations:
            header.append(el("p", {"class": "df-affiliations"}, "; ".join(document.metadata.affiliations)))
        article.append(header, "\n")
    renderer.flow(document.blocks, article)
    for key in sorted(set(renderer.fragments) - renderer.used_fragments):
        page.add("warning", "html.fragment_unused", f"fragment {key.split('#')[0]!r} matches no figure block and was not embedded")
    first_heading = next((block for block in document.walk() if block.kind == "heading"), None)
    page_title = shown_title or (_plain(first_heading.inlines).strip() if first_heading is not None else "") or document_id
    return _assemble(page, article, title=page_title, language=document.metadata.language, theme=theme)


def render_resource_page(
    fragment: str | bytes,
    *,
    ref: ResourceRef | str,
    inspection: Mapping[str, Any] | None = None,
    title: str | None = None,
    theme: str | None = None,
) -> HtmlResult:
    """Render one resource fragment (a standalone figure) in the same page shell.

    The fragment is sanitized like an embedded one and wrapped in a
    ``figure`` handle for *ref*, with the same inspector, metadata element
    and policy as a document page.  The page has no document id, so handles
    in it are not checked against one.  A malformed *ref* raises
    ``ValueError``; a fragment that is refused is an error diagnostic and the
    page says that the content is not available.
    """

    resource = ResourceRef.parse(ref) if isinstance(ref, str) else ref
    if not isinstance(resource, ResourceRef):
        raise ValueError(f"ref must be a ResourceRef or its text, got {type(ref).__name__}")
    page = _Page(build_metadata(inspection, resource=str(resource)), "")
    page.ids.add(RESOURCE_ELEMENT_ID)
    name = str(resource.unpinned().without_selector())
    figure = el("figure", {"id": RESOURCE_ELEMENT_ID})
    where = f"resource {name}"
    page.apply_handle(figure, str(resource), "", "", where=where, button=False)
    pinned = resource if resource.kind == "figure" and resource.version else None
    root = embed_fragment(page, fragment, id_prefix=RESOURCE_ELEMENT_ID + FRAGMENT_ID_SEPARATOR, where=where, pinned=pinned)
    figure.append(root if root is not None else el("p", {"class": "df-missing"}, "[Figure content is not available in this page.]"))
    shown_title = title if title is not None else name
    figure.append(el("figcaption", None, shown_title))
    return _assemble(page, figure, title=shown_title, language="", theme=theme)


__all__ = [
    "ATTR_DOCUMENT", "ATTR_KIND", "ATTR_SOURCE", "BLOCK_ID_PREFIX", "CLASS_INVALID_HANDLE", "CLASS_UNREPRESENTED",
    "DOCUMENT_ELEMENT_ID", "FRAGMENT_ID_SEPARATOR", "INSPECTOR_ELEMENT_ID", "LABEL_ID_PREFIX", "NODE_ATTR_OCCURRENCE",
    "NODE_ATTR_REF", "NODE_ATTR_STATE", "RESOURCE_ELEMENT_ID", "SUMMARY_ELEMENT_ID", "HandleInfo", "HtmlResult",
    "block_dom_id", "content_security_policy", "html_capabilities", "label_dom_id", "render_document",
    "render_resource_page",
]
