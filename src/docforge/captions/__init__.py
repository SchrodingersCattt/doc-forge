"""Structured captions resolved into ordinary Markdown (``docforge.captions.v1``).

A JSON sidecar holds the caption text. Markdown sources place it with
``{{caption:ID}}`` and cite it with ``{{ref:ID}}`` or ``{{ref:ID.PANEL}}``.
:func:`resolve_captions` writes plain Markdown that the existing parser and
renderers read, so there is no second document model. Rich inline text is
copied verbatim.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence


SCHEMA = "docforge.captions.v1"
MANIFEST_SCHEMA = "docforge.captions-manifest.v1"

_ID = r"[A-Za-z0-9][A-Za-z0-9_:-]*"
_PANEL = r"[A-Za-z0-9][A-Za-z0-9_-]*"
_DIRECTIVE = re.compile(rf"^\s*\{{\{{caption:({_ID})\}}\}}\s*$")
_REF = re.compile(rf"\{{\{{ref:({_ID})(?:\.({_PANEL}))?\}}\}}")
# A code span closes on a backtick run of the same length; escaped ones do not open.
_CODE_SPAN = re.compile(r"(?<![`\\])(`+)(?!`)[^\n]*?(?<!`)\1(?!`)")
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)
# The colon is required: ``E_{{ref}}`` is ordinary TeX and ``{{ ref('x') }}`` ordinary template text.
_LEFTOVER = re.compile(r"\{\{\s*(?:ref|caption)\s*[:\uff1a]", re.IGNORECASE)
_AUTHORED = re.compile(
    r"^(?:(?:Supplementary|Supp\.?|Extended\s+Data)\s+)?(?:(?P<table>Table)|Figure|Fig\.|Scheme|Chart)\s*:?\s*"
    r"[A-Za-z]{0,2}\d+\s*[.:|]|^(?:补充|附)?(?:(?P<cjk_table>表)|图)\s*[A-Za-z]{0,2}\d+(?:[\s.:|：。、．]|$)",
    re.IGNORECASE,
)
_IMAGE_LINE = re.compile(r"^\s*!\[.*\]\(.*\)\s*(\{.*\})?\s*$")
_FENCE = re.compile(r"^\s*(```|~~~)")
_AUTHORED_TABLE_LABEL = re.compile(r"^Table [A-Za-z]*\d+$")


@dataclass(frozen=True)
class Panel:
    id: str
    label: str
    text: str


@dataclass(frozen=True)
class Caption:
    id: str
    kind: str
    lead: str
    panels: tuple[Panel, ...] = ()
    references: str = ""
    note: str = ""
    label: str = ""
    figure: str = ""
    metadata: Mapping[str, Any] | None = None

    def body(self) -> str:
        parts = [self.lead, *(f"({panel.label}) {panel.text}" for panel in self.panels)]
        return " ".join(part for part in (*parts, self.references, self.note) if part)


def _fields(payload: Any, where: str, required: Sequence[str], optional: Sequence[str]) -> Mapping[str, Any]:
    if not isinstance(payload, dict):
        raise ValueError(f"{where}: expected an object")
    unknown = sorted(set(payload) - set(required) - set(optional))
    missing = sorted(set(required) - set(payload))
    if unknown or missing:
        raise ValueError(f"{where}: unknown fields {unknown}, missing fields {missing}")
    return payload


def _text(payload: Mapping[str, Any], key: str, where: str, *, required: bool = False) -> str:
    value = payload.get(key, "")
    if not isinstance(value, str) or value.splitlines() not in ([], [value]):
        raise ValueError(f"{where}: {key!r} must be a single-line string")
    if "<!--" in value:
        raise ValueError(f"{where}: {key!r} must not contain an HTML comment")
    if required and not value.strip():
        raise ValueError(f"{where}: {key!r} must not be empty")
    return value.strip()


_OWN_NUMBER = re.compile(
    r"^(?:(?:Supplementary|Supp\.?|Extended\s+Data)\s+)?(?:Figure|Fig\.?|Scheme|Chart|Table)\s*"
    r"[A-Za-z]{0,2}\d+(?-i:[a-z])?(?![A-Za-z0-9_]|\.\d)|^(?:补充|附)?[图表]\s*[A-Za-z]{0,2}\d+(?!\.\d|\d)",
    re.IGNORECASE,
)


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(pairs)
    if len(result) != len(pairs):
        names = [key for key, _ in pairs]
        raise ValueError(f"captions file: duplicate JSON key(s) {sorted({n for n in names if names.count(n) > 1})}")
    return result


def load_captions(path: Path) -> dict[str, Caption]:
    """Read and validate a caption sidecar, keyed by target id."""

    payload = _fields(json.loads(Path(path).read_text(encoding="utf-8-sig"), object_pairs_hook=_unique_keys), "captions file", ("schema", "captions"), ())
    if payload["schema"] != SCHEMA:
        raise ValueError(f"captions file: schema must be {SCHEMA!r}")
    if not isinstance(payload["captions"], list):
        raise ValueError("captions file: 'captions' must be a list")
    result: dict[str, Caption] = {}
    for index, raw in enumerate(payload["captions"]):
        where = f"captions[{index}]"
        item = _fields(raw, where, ("id", "kind", "lead"), ("panels", "references", "note", "label", "figure", "metadata"))
        ident = _text(item, "id", where, required=True)
        if not re.fullmatch(_ID, ident):
            raise ValueError(f"{where}: invalid id {ident!r}")
        if ident in result:
            raise ValueError(f"{where}: duplicate caption id {ident!r}")
        kind = _text(item, "kind", where, required=True)
        if kind not in {"figure", "table"}:
            raise ValueError(f"{where}: kind must be 'figure' or 'table'")
        label = _text(item, "label", where)
        if label and (kind != "table" or not _AUTHORED_TABLE_LABEL.match(label)):
            raise ValueError(f"{where}: 'label' is an authored table label such as 'Table S5'; figures are numbered in order")
        raw_panels = item.get("panels", [])
        if not isinstance(raw_panels, list):
            raise ValueError(f"{where}: 'panels' must be a list")
        panels: list[Panel] = []
        for position, raw_panel in enumerate(raw_panels):
            at = f"{where}.panels[{position}]"
            entry = _fields(raw_panel, at, ("label", "text"), ("id",))
            panel_label = _text(entry, "label", at, required=True)
            if not re.fullmatch(_PANEL, panel_label):
                raise ValueError(f"{at}: invalid panel label {panel_label!r}")
            panels.append(Panel(_text(entry, "id", at) or panel_label, panel_label, _text(entry, "text", at, required=True)))
        for name, values in (("label", [p.label for p in panels]), ("id", [p.id for p in panels])):
            if len(values) != len(set(values)):
                raise ValueError(f"{where}: duplicate panel {name}")
        if _OWN_NUMBER.match(_MARKUP.sub("", _text(item, "lead", where)).strip()):
            raise ValueError(f"{where}: 'lead' must not carry its own number; numbers are generated")
        metadata = item.get("metadata")
        if metadata is not None and not isinstance(metadata, dict):
            raise ValueError(f"{where}: 'metadata' must be an object")
        result[ident] = Caption(
            ident, kind, _text(item, "lead", where, required=True), tuple(panels),
            _text(item, "references", where), _text(item, "note", where), label, _text(item, "figure", where), metadata,
        )
    return result


def _mask(text: str) -> str:
    """Blank out fenced code, closed comments and inline code, keeping offsets."""

    def blank(value: str) -> str:
        return re.sub(r"[^\n]", " ", value)

    lines = text.split("\n")
    fence = ""
    for index, line in enumerate(lines):
        marker = _FENCE.match(line)
        if fence:
            lines[index] = blank(line)
            if marker and marker.group(1) == fence:
                fence = ""
        elif marker:
            fence = marker.group(1)
            lines[index] = blank(line)
    masked = _COMMENT.sub(lambda match: blank(match.group(0)), "\n".join(lines))
    return _CODE_SPAN.sub(lambda match: blank(match.group(0)), masked)


def _visible_lines(lines: Sequence[str]) -> list[bool]:
    """Mark lines that hold content outside code and comments."""

    return [bool(line.strip()) for line in _mask("\n".join(lines)).split("\n")] if lines else []


def _sub_refs(text: str, replace) -> str:
    """Apply ``replace`` to references outside code and comments."""

    masked = _mask(text)
    pieces: list[str] = []
    end = 0
    for match in _REF.finditer(text):
        if masked[match.start()] != " ":
            pieces += [text[end:match.start()], replace(match)]
            end = match.end()
    return "".join(pieces) + text[end:]


def _reject_leftover(name: str, text: str, mask=_mask) -> None:
    """Fail on any directive spelling that would otherwise be printed or dropped."""

    if "{{" not in text:
        return
    masked = mask(text)
    match = _LEFTOVER.search(masked)
    if match:
        line = masked.count("\n", 0, match.start()) + 1
        raise ValueError(
            f"{name}:{line}: unresolved {text[match.start():].splitlines()[0][:40]!r}; "
            "write {{ref:ID}} or {{ref:ID.PANEL}}, and {{caption:ID}} alone on its line, and supply the sidecar (--captions)"
        )


reject_leftover_directives = _reject_leftover


def reject_leftover_in_bundle(name: str, text: str) -> None:
    """The same check for bundle parts, which have comments but no code syntax."""

    _reject_leftover(name, text, lambda value: _COMMENT.sub(lambda m: re.sub(r"[^\n]", " ", m.group(0)), value))


def _authored_kind(line: str) -> str:
    """``figure``, ``table`` or ``""`` for a hand-written caption line."""

    plain = _MARKUP.sub("", line).strip()
    if re.match(r"^Table\s*[:：]", plain, re.IGNORECASE):
        return "table"
    match = _AUTHORED.match(plain)
    if not match:
        return ""
    return "table" if match.group("table") or match.group("cjk_table") else "figure"


def _neighbor(lines: Sequence[str], index: int, step: int) -> str:
    index += step
    # Blank lines and reversible-bundle attribute or comment lines are not content.
    while 0 <= index < len(lines) and (not lines[index].strip() or lines[index].lstrip().startswith(("{:", "<!--"))):
        index += step
    return lines[index].strip() if 0 <= index < len(lines) else ""


def _content(lines: Sequence[str]) -> list[tuple[int, str]]:
    """Content lines, with each table collapsed to one ``<table>`` entry."""

    result: list[tuple[int, str]] = []
    block = False
    for index, line in enumerate(lines):
        value = line.strip()
        if block:
            block = value != ":::"
        elif value.startswith("::: table"):
            block = True
            result.append((index, "<table>"))
        elif value.startswith("|"):
            if not result or result[-1][1] != "<table>":
                result.append((index, "<table>"))
        elif value and not value.startswith(("{:", "<!--")) and not re.match(r"^Table\s+(note|foot|span|grouping|widths)\s*:", value, re.IGNORECASE):
            result.append((index, value))
    return result


def _check_placement(source: Path, lines: Sequence[str], index: int, caption: Caption) -> None:
    where = f"{source.name}:{index + 1}"
    content = _content(lines)
    at = next(position for position, (line, _) in enumerate(content) if line == index)

    def entry(offset: int) -> str:
        position = at + offset
        return content[position][1] if 0 <= position < len(content) else ""

    competing = ValueError(f"{where}: competing caption sources for {caption.id!r}; remove the authored caption")
    if caption.kind == "figure":
        if not _IMAGE_LINE.match(entry(-1)):
            raise ValueError(f"{where}: figure caption {caption.id!r} must follow its image")
        after = _authored_kind(entry(1))
        if after == "figure" or (after == "table" and entry(2) != "<table>"):
            raise competing
        return
    if entry(1) != "<table>":
        if _authored_kind(entry(1)) == "table":
            raise competing
        raise ValueError(f"{where}: table caption {caption.id!r} must precede its table")
    if _authored_kind(entry(-1)) == "table":
        raise competing
    if _authored_kind(entry(2)) == "table" and entry(3) != "<table>":
        raise competing


def _build_order(blocks: list, end_matter_placement: str) -> list:
    """Move end-matter blocks last, as template assembly does with placement ``end``."""

    if end_matter_placement != "end":
        return blocks
    retained: list = []
    deferred: list = []
    in_end_matter = False
    for block in blocks:
        if block.kind == "heading" and block.level == 1:
            label = block.text.strip().rstrip(":\uff1a").casefold()
            in_end_matter = label in {"table of contents", "graphical abstract", "toc"}
        (deferred if in_end_matter else retained).append(block)
    return retained + deferred


def _numbers(
    texts: Sequence[str], sources: Sequence[Path], sentinels: Mapping[str, str], prefix: str,
    end_matter_placement: str = "source",
) -> dict[str, str]:
    """Number captions with the same counters the renderers use."""

    from ..markdown.launcher import (
        _explicit_table_label, _image_visible_caption, _next_table_number,
        _reserved_table_labels, _table_label_key, parse_markdown,
    )
    from ..markdown.template import _next_caption_number

    blocks: list = []
    for text, source in zip(texts, sources):
        blocks += parse_markdown(source, text=text, check_placeholders=False)
    in_abstract = False
    for block in blocks:
        if block.kind == "heading" and block.level == 1:
            in_abstract = block.text.strip().lower() == "abstract"
        elif in_abstract and block.kind == "image" and sentinels:
            raise ValueError("Structured captions cannot be numbered when the Abstract holds a figure; move it out")
    blocks = _build_order(blocks, end_matter_placement)
    reserved = _reserved_table_labels(blocks)
    counters: dict[tuple[str, str], int] = {}
    table = 1
    numbers: dict[str, str] = {}
    for index, block in enumerate(blocks):
        if block.kind == "image":
            following = blocks[index + 1] if index + 1 < len(blocks) else None
            visible, _ = _image_visible_caption(block, following)
            number = _next_caption_number(visible, counters)
            for sentinel, ident in sentinels.items():
                if sentinel in visible:
                    numbers[ident] = f"Figure {prefix}{number}"
        elif block.kind == "table_caption":
            authored = _explicit_table_label(block)
            if not authored:
                table = _next_table_number(table, prefix, reserved)
            for sentinel, ident in sentinels.items():
                if sentinel in block.text:
                    numbers[ident] = authored or f"Table {prefix}{table}"
            if not authored:
                reserved.add(_table_label_key(f"Table {prefix}{table}"))
                table += 1
    return numbers


def _panel_checks(captions: Sequence[Caption], figures: Sequence[Path]) -> dict[str, str]:
    from ..figures.model import load_figure

    specs = {}
    for path in figures:
        spec = load_figure(path)
        if spec.id in specs:
            raise ValueError(f"Duplicate figure manifest id {spec.id!r}")
        specs[spec.id] = spec
    checks: dict[str, str] = {}
    for caption in captions:
        if caption.kind != "figure":
            continue
        spec = specs.get(caption.figure or caption.id)
        if spec is None:
            checks[caption.id] = "unverified"
            continue
        declared = [panel.id for panel in caption.panels]
        trusted = [panel.id for panel in spec.panels]
        if declared != trusted:
            raise ValueError(f"Panel mismatch for {caption.id!r}: caption declares {declared}, figure manifest has {trusted}")
        checks[caption.id] = "verified"
    return checks


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _place(sources: Sequence[Path], known: Mapping[str, Caption], contents: Sequence[str] | None = None):
    """Read sources and locate every caption directive."""

    if contents is None:
        contents = [source.read_text(encoding="utf-8-sig") for source in sources]
    originals = [content.splitlines() for content in contents]
    placements: list[dict[int, Caption]] = []
    placed: dict[str, str] = {}
    for source, lines in zip(sources, originals):
        visible = _visible_lines(lines)
        found: dict[int, Caption] = {}
        for index, line in enumerate(lines):
            match = _DIRECTIVE.match(line) if visible[index] else None
            if not match:
                continue
            ident = match.group(1)
            if ident not in known:
                raise ValueError(f"{source.name}:{index + 1}: unresolved caption id {ident!r}")
            if ident in placed:
                raise ValueError(f"{source.name}:{index + 1}: caption {ident!r} is already placed at {placed[ident]}")
            placed[ident] = f"{source.name}:{index + 1}"
            _check_placement(source, lines, index, known[ident])
            found[index] = known[ident]
        rest = ["" if index in found else line for index, line in enumerate(lines)]
        _reject_leftover(source.name, _sub_refs("\n".join(rest), lambda match: ""))
        placements.append(found)
    return originals, placements, placed


def _expand(originals, placements, render, pad: str = "\n") -> list[str]:
    texts = []
    for lines, found in zip(originals, placements):
        out = list(lines)
        for index, caption in found.items():
            out[index] = f"{pad}{render(caption)}{pad}"
        texts.append("\n".join(out) + "\n")
    return texts


def _number_sources(sources, originals, placements, placed, prefix, end_matter_placement) -> dict[str, str]:
    sentinels = {f"dfcaption{index:04d}x": ident for index, ident in enumerate(placed)}
    by_ident = {ident: sentinel for sentinel, ident in sentinels.items()}

    def probe(caption: Caption) -> str:
        if caption.kind == "figure":
            return f"Figure 0. {by_ident[caption.id]}"
        return f"{caption.label}. {by_ident[caption.id]}" if caption.label else f"Table: {by_ident[caption.id]}"

    numbers = _numbers(_expand(originals, placements, probe), sources, sentinels, prefix, end_matter_placement)
    lost = sorted(set(placed) - set(numbers))
    if lost:
        raise ValueError(f"Captions were not recognized at their placement: {lost}")
    return numbers


def _finish(originals, placements, known, numbers, external, names: Sequence[str] = (), literal: bool = False):
    """Substitute numbered captions and references into the sources.

    ``literal`` is for reversible bundles, where a caption is one paragraph
    line that already carries its printed number.
    """

    used_external: dict[str, str] = {}

    def reference(match: re.Match[str]) -> str:
        ident, panel = match.group(1), match.group(2)
        if ident in numbers:
            number = numbers[ident]
        elif ident in external:
            number = used_external[ident] = external[ident]
        else:
            raise ValueError(f"Unresolved caption reference {match.group(0)}")
        if panel and panel not in [item.label for item in known[ident].panels]:
            raise ValueError(f"Unresolved panel reference {match.group(0)}")
        return number + (panel or "")

    def render(caption: Caption) -> str:
        body = caption.body()
        if caption.kind == "table" and not caption.label and not literal:
            return f"Table: {body}"
        return f"{numbers[caption.id]}. {body}"

    texts = [_sub_refs(text, reference) for text in _expand(originals, placements, render, "" if literal else "\n")]
    for name, text in zip(names, texts):
        _reject_leftover(name, text)
    return texts, used_external


_LITERAL_CAPTION = re.compile(r"^(Figure|Scheme|Chart|Table)\s+([A-Za-z]*?)(\d+)\s*[.:|]", re.IGNORECASE)
# Looks like a hand-written caption but is not in the countable form above.
_LOOSE_CAPTION = re.compile(
    r"^(?:(?i:Supplementary|Extended\s+Data)\s+)?(?:(?i:Figure|Fig\.?|Scheme|Chart|Table)|图|表)\s*[A-Za-z]{0,2}\d+[a-z]?"
    r"(?:\s*$|\s*[.:|–—：。．-]|\s+(?=[A-Z\u4e00-\u9fff]))"
)
_MARKUP = re.compile(r"<[^>]*>|\{[^{}]*\}|[*_\[\]]")


def _literal_numbers(originals, placements, prefix: str) -> dict[str, str]:
    """Number bundle captions, which are literal text, in document order.

    A kind that holds a structured caption must come out as 1, 2, 3, ...;
    anything else means hand-written numbers would be duplicated or skipped.
    """

    sequence: list[Any] = []
    reserved: set[str] = set()
    unclear: list[str] = []
    for lines, found in zip(originals, placements):
        visible = _visible_lines(lines)
        for index, line in enumerate(lines):
            if index in found:
                sequence.append(found[index])
                reserved.add(found[index].label)
                continue
            plain = _MARKUP.sub("", line).strip() if visible[index] else ""
            match = _LITERAL_CAPTION.match(plain)
            if match:
                kind = match.group(1).lower()
                sequence.append((kind, match.group(2), int(match.group(3))))
                reserved.add(f"{kind.capitalize()} {match.group(2)}{match.group(3)}")
            elif _LOOSE_CAPTION.match(plain):
                unclear.append(plain[:40])
    structured = {item.kind for item in sequence if not isinstance(item, tuple)}
    if structured and unclear:
        raise ValueError(f"Caption numbering is ambiguous; write these as 'Figure N.' or structure them: {unclear}")
    counters: dict[str, int] = {}
    used: dict[str, list[tuple[str, int]]] = {}
    authored: set[str] = set()
    numbers: dict[str, str] = {}
    for item in sequence:
        if isinstance(item, tuple):
            kind, shown_prefix, value = item
        elif item.label:
            kind = item.kind
            authored.add(kind)
            numbers[item.id] = item.label
            match = re.match(r"Table ([A-Za-z]*?)(\d+)$", item.label)
            shown_prefix, value = match.group(1), int(match.group(2))
        else:
            kind, shown_prefix = item.kind, prefix
            value = counters.get(kind, 0) + 1
            while f"{kind.capitalize()} {prefix}{value}" in reserved:
                value += 1
            numbers[item.id] = f"{kind.capitalize()} {prefix}{value}"
        counters[kind] = value
        used.setdefault(kind, []).append((shown_prefix, value))
    for kind in sorted(structured):
        seen = used[kind]
        expected = list(dict.fromkeys(seen)) if kind in authored else [(prefix, n + 1) for n in range(len(seen))]
        if seen != expected:
            shown = [f"{kind.capitalize()} {p}{n}" for p, n in seen]
            raise ValueError(f"Hand-written and structured captions conflict in numbering: {shown}")
    return numbers


def _reject_shared_numbers(numbers: Mapping[str, str], external: Mapping[str, str]) -> None:
    shared = sorted(set(numbers.values()) & set(external.values()))
    if shared:
        raise ValueError(f"This document and its companion both number {shared}; set the companion's numbering prefix")


def expand_bundle_parts(
    parts: Sequence[Path],
    contents: Sequence[str],
    captions: Path,
    *,
    numbering_prefix: str = "",
    figures: Sequence[Path] = (),
    companion_parts: Sequence[Path] = (),
    companion_prefix: str = "",
) -> tuple[list[str], dict[str, Any]]:
    """Resolve captions inside reversible-bundle parts."""

    known = load_captions(captions)
    originals, placements, placed = _place(parts, known, contents)
    numbers = _literal_numbers(originals, placements, numbering_prefix)
    external: dict[str, str] = {}
    if companion_parts:
        other, other_placements, other_placed = _place(companion_parts, known)
        if set(placed) & set(other_placed):
            raise ValueError("Captions placed in both this document and its companion")
        external = _literal_numbers(other, other_placements, companion_prefix)
        _reject_shared_numbers(numbers, external)
    texts, used_external = _finish(
        originals, placements, known, numbers, external, [Path(part).name for part in parts], literal=True,
    )
    return texts, _record(
        parts, texts, captions, known, placed, numbers, used_external, external, figures,
        companion_parts, numbering_prefix, companion_prefix,
    )


def expand_captions(
    sources: Sequence[Path],
    captions: Path,
    *,
    numbering_prefix: str = "",
    figures: Sequence[Path] = (),
    companions: Sequence[Path] = (),
    companion_prefix: str = "",
    end_matter_placement: str = "source",
    companion_end_matter_placement: str = "source",
) -> tuple[list[str], dict[str, Any]]:
    """Return each source with its captions resolved, plus the dependency record.

    Nothing is written. ``companions`` are the sources of the other document
    (main for an SI build and the reverse). Their captions are numbered with
    ``companion_prefix`` so ``{{ref:...}}`` can point at them.
    """

    sources = [Path(source) for source in sources]
    companions = [Path(source) for source in companions]
    captions = Path(captions)
    if not sources:
        raise ValueError("At least one Markdown source is required")
    known = load_captions(captions)
    originals, placements, placed = _place(sources, known)
    numbers = _number_sources(sources, originals, placements, placed, numbering_prefix, end_matter_placement)
    external: dict[str, str] = {}
    if companions:
        other, other_placements, other_placed = _place(companions, known)
        repeated = sorted(set(placed) & set(other_placed))
        if repeated:
            raise ValueError(f"Captions placed in both this document and its companion: {repeated}")
        external = _number_sources(companions, other, other_placements, other_placed, companion_prefix, companion_end_matter_placement)
    _reject_shared_numbers(numbers, external)
    texts, used_external = _finish(
        originals, placements, known, numbers, external, [source.name for source in sources],
    )
    return texts, _record(
        sources, texts, captions, known, placed, numbers, used_external, external, figures,
        companions, numbering_prefix, companion_prefix,
    )


def _record(
    sources, texts, captions, known, placed, numbers, used_external, external, figures,
    companions, numbering_prefix, companion_prefix,
) -> dict[str, Any]:
    checks = _panel_checks([known[ident] for ident in placed], figures)
    order = list(known)

    def entry(ident: str) -> dict[str, Any]:
        caption = known[ident]
        record: dict[str, Any] = {
            "id": ident, "kind": caption.kind, "number": numbers[ident], "placed_at": placed[ident],
            "sidecar_pointer": f"/captions/{order.index(ident)}",
        }
        if ident in checks:
            record["panel_check"] = checks[ident]
        if caption.metadata:
            record["metadata"] = dict(caption.metadata)
        return record

    return {
        "schema": MANIFEST_SCHEMA,
        "numbering_prefix": numbering_prefix,
        "captions_file": _file_record(captions),
        "figure_manifests": [_file_record(Path(path)) for path in figures],
        "companions": [_file_record(path) for path in companions],
        "companion_prefix": companion_prefix,
        "external_refs": used_external,
        "sources": [
            {**_file_record(source), "resolved_sha256": _digest(text.encode("utf-8"))}
            for source, text in zip(sources, texts)
        ],
        "captions": [entry(ident) for ident in placed],
        "unused": sorted(set(known) - set(placed) - set(external)),
    }


def _file_record(path: Path) -> dict[str, str]:
    return {"name": path.name, "sha256": _digest(path.read_bytes())}


def resolve_captions(
    sources: Sequence[Path],
    captions: Path,
    *,
    manifest: Path | None = None,
    force: bool = False,
    **options: Any,
) -> dict[str, Any]:
    """Write ``<name>.resolved.md`` beside each source and a dependency manifest.

    ``sources`` must be given in build order. ``options`` are those of
    :func:`expand_captions`. Nothing is written when any check fails.
    """

    sources = [Path(source) for source in sources]
    captions = Path(captions)
    if not sources:
        raise ValueError("At least one Markdown source is required")
    outputs = [source.with_name(f"{source.stem}.resolved.md") for source in sources]
    manifest = Path(manifest) if manifest else sources[0].with_name(f"{sources[0].stem}.captions-manifest.json")
    extra = [*options.get("figures", ()), *options.get("companions", ())]
    inputs = {Path(path).resolve() for path in (*sources, captions, *extra)}
    targets = [*outputs, manifest]
    if len({path.resolve() for path in targets}) != len(targets) or inputs & {path.resolve() for path in targets}:
        raise ValueError("Caption outputs must be distinct from each other and from every input")
    for target in targets:
        if target.exists() and not force:
            raise FileExistsError(f"Output exists (use --force): {target}")
    texts, record = expand_captions(sources, captions, **options)
    for output, source_record in zip(outputs, record["sources"]):
        source_record["output"] = output.name
    files = [(output, text.encode("utf-8")) for output, text in zip(outputs, texts)]
    _write_all([*files, (manifest, _manifest_bytes(record))])
    return record


def _manifest_bytes(record: Mapping[str, Any]) -> bytes:
    return (json.dumps(record, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _write_all(files: Sequence[tuple[Path, bytes]]) -> None:
    """Replace every destination, or leave all of them as they were."""

    staged: list[tuple[Path, Path]] = []
    backups: list[tuple[Path, bytes | None]] = []
    try:
        for destination, data in files:
            if destination.is_dir():
                raise ValueError(f"Output is a directory: {destination}")
            handle, name = tempfile.mkstemp(prefix=".docforge-captions-", dir=destination.parent)
            staged.append((Path(name), destination))
            with os.fdopen(handle, "wb") as stream:
                stream.write(data)
        for temporary, destination in staged:
            previous = destination.read_bytes() if destination.exists() else None
            os.replace(temporary, destination)
            backups.append((destination, previous))
    except BaseException:
        for destination, previous in reversed(backups):
            if previous is None:
                destination.unlink(missing_ok=True)
            else:
                destination.write_bytes(previous)
        raise
    finally:
        for temporary, _ in staged:
            temporary.unlink(missing_ok=True)


def write_caption_manifest(path: Path, record: Mapping[str, Any]) -> None:
    _write_all([(Path(path), _manifest_bytes(record))])


__all__ = [
    "Caption", "MANIFEST_SCHEMA", "Panel", "SCHEMA", "expand_bundle_parts", "expand_captions", "load_captions", "resolve_captions",
    "write_caption_manifest",
]
