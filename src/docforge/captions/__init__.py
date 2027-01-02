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
_CODE_SPAN = re.compile(r"(`+)(?:(?!\1).)+?\1")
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
    if not isinstance(value, str) or "\n" in value or "\r" in value:
        raise ValueError(f"{where}: {key!r} must be a single-line string")
    if required and not value.strip():
        raise ValueError(f"{where}: {key!r} must not be empty")
    return value.strip()


def load_captions(path: Path) -> dict[str, Caption]:
    """Read and validate a caption sidecar, keyed by target id."""

    payload = _fields(json.loads(Path(path).read_text(encoding="utf-8-sig")), "captions file", ("schema", "captions"), ())
    if payload["schema"] != SCHEMA:
        raise ValueError(f"captions file: schema must be {SCHEMA!r}")
    if not isinstance(payload["captions"], list):
        raise ValueError("captions file: 'captions' must be a list")
    result: dict[str, Caption] = {}
    for index, raw in enumerate(payload["captions"]):
        where = f"captions[{index}]"
        item = _fields(raw, where, ("id", "kind", "lead"), ("panels", "references", "note", "label", "figure"))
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
        result[ident] = Caption(
            ident, kind, _text(item, "lead", where, required=True), tuple(panels),
            _text(item, "references", where), _text(item, "note", where), label, _text(item, "figure", where),
        )
    return result


def _visible_lines(lines: Sequence[str]) -> list[bool]:
    """Mark lines outside fenced code and multi-line HTML comments."""

    visible: list[bool] = []
    fence = ""
    comment = False
    for line in lines:
        marker = _FENCE.match(line)
        if comment:
            visible.append(False)
            comment = "-->" not in line
        elif fence:
            visible.append(False)
            if marker and marker.group(1) == fence:
                fence = ""
        elif marker:
            visible.append(False)
            fence = marker.group(1)
        else:
            comment = line.rfind("<!--") > line.rfind("-->")
            visible.append(not line.lstrip().startswith("<!--"))
    return visible


def _sub_refs(line: str, replace) -> str:
    """Apply ``replace`` to references outside inline code spans."""

    pieces: list[str] = []
    end = 0
    for span in _CODE_SPAN.finditer(line):
        pieces += [_REF.sub(replace, line[end:span.start()]), span.group(0)]
        end = span.end()
    return "".join(pieces) + _REF.sub(replace, line[end:])


def _neighbor(lines: Sequence[str], index: int, step: int) -> str:
    index += step
    while 0 <= index < len(lines) and not lines[index].strip():
        index += step
    return lines[index].strip() if 0 <= index < len(lines) else ""


def _check_placement(source: Path, lines: Sequence[str], index: int, caption: Caption) -> None:
    from ..markdown.inline import is_caption

    where = f"{source.name}:{index + 1}"
    before, after = _neighbor(lines, index, -1), _neighbor(lines, index, 1)
    authored = re.compile(r"^Table(\s*:|\s+[A-Za-z]*\d+[.:])", re.IGNORECASE)
    if caption.kind == "figure":
        if not _IMAGE_LINE.match(before):
            raise ValueError(f"{where}: figure caption {caption.id!r} must follow its image")
        if after and is_caption(after) and not authored.match(after):
            raise ValueError(f"{where}: competing caption sources for {caption.id!r}; remove the authored caption")
        return
    if authored.match(before) or authored.match(after):
        raise ValueError(f"{where}: competing caption sources for {caption.id!r}; remove the authored caption")
    following = index + 1
    while following < len(lines) and (not lines[following].strip() or re.match(r"^\s*Table\s+\w+\s*:", lines[following])):
        following += 1
    if following >= len(lines) or not lines[following].lstrip().startswith("|"):
        raise ValueError(f"{where}: table caption {caption.id!r} must precede its table")


def _numbers(texts: Sequence[str], sources: Sequence[Path], sentinels: Mapping[str, str], prefix: str) -> dict[str, str]:
    """Number captions with the same counters the renderers use."""

    from ..markdown.launcher import (
        _explicit_table_label, _image_visible_caption, _next_table_number,
        _reserved_table_labels, _table_label_key, parse_markdown,
    )
    from ..markdown.template import _next_caption_number

    blocks = []
    for text, source in zip(texts, sources):
        with tempfile.TemporaryDirectory() as directory:
            staged = Path(directory) / source.name
            staged.write_text(text, encoding="utf-8")
            blocks += parse_markdown(staged)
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


def resolve_captions(
    sources: Sequence[Path],
    captions: Path,
    *,
    numbering_prefix: str = "",
    figures: Sequence[Path] = (),
    manifest: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    """Write ``<name>.resolved.md`` beside each source and a dependency manifest.

    ``sources`` must be given in build order and ``numbering_prefix`` must match
    the build. Nothing is written when any check fails.
    """

    sources = [Path(source) for source in sources]
    captions = Path(captions)
    if not sources:
        raise ValueError("At least one Markdown source is required")
    outputs = [source.with_name(f"{source.stem}.resolved.md") for source in sources]
    manifest = Path(manifest) if manifest else sources[0].with_name(f"{sources[0].stem}.captions-manifest.json")
    inputs = {path.resolve() for path in (*sources, captions, *map(Path, figures))}
    targets = [*outputs, manifest]
    if len({path.resolve() for path in targets}) != len(targets) or inputs & {path.resolve() for path in targets}:
        raise ValueError("Caption outputs must be distinct from each other and from every input")
    for target in targets:
        if target.exists() and not force:
            raise FileExistsError(f"Output exists (use --force): {target}")

    known = load_captions(captions)
    originals = [source.read_text(encoding="utf-8-sig").splitlines() for source in sources]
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
        placements.append(found)

    def expand(render) -> list[str]:
        texts = []
        for lines, found in zip(originals, placements):
            out = list(lines)
            for index, caption in found.items():
                out[index] = f"\n{render(caption)}\n"
            texts.append("\n".join(out) + "\n")
        return texts

    sentinels = {f"dfcaption{index:04d}x": ident for index, ident in enumerate(placed)}
    by_ident = {ident: sentinel for sentinel, ident in sentinels.items()}

    def probe(caption: Caption) -> str:
        if caption.kind == "figure":
            return f"Figure 0. {by_ident[caption.id]}"
        return f"{caption.label}. {by_ident[caption.id]}" if caption.label else f"Table: {by_ident[caption.id]}"

    numbers = _numbers(expand(probe), sources, sentinels, numbering_prefix)
    lost = sorted(set(placed) - set(numbers))
    if lost:
        raise ValueError(f"Captions were not recognized at their placement: {lost}")

    def reference(match: re.Match[str]) -> str:
        ident, panel = match.group(1), match.group(2)
        if ident not in numbers:
            raise ValueError(f"Unresolved caption reference {match.group(0)}")
        if panel and panel not in [item.label for item in known[ident].panels]:
            raise ValueError(f"Unresolved panel reference {match.group(0)}")
        return numbers[ident] + (panel or "")

    def render(caption: Caption) -> str:
        body = _sub_refs(caption.body(), reference)
        if caption.kind == "figure":
            return f"{numbers[caption.id]}. {body}"
        return f"{caption.label}. {body}" if caption.label else f"Table: {body}"

    texts = []
    for text in expand(render):
        lines = text.split("\n")
        visible = _visible_lines(lines)
        texts.append("\n".join(_sub_refs(line, reference) if seen else line for line, seen in zip(lines, visible)))

    checks = _panel_checks([known[ident] for ident in placed], figures)
    record: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA,
        "numbering_prefix": numbering_prefix,
        "captions_file": {"name": captions.name, "sha256": _digest(captions.read_bytes())},
        "figure_manifests": [{"name": Path(path).name, "sha256": _digest(Path(path).read_bytes())} for path in figures],
        "sources": [
            {"name": source.name, "sha256": _digest(source.read_bytes()),
             "output": output.name, "output_sha256": _digest(text.encode("utf-8"))}
            for source, output, text in zip(sources, outputs, texts)
        ],
        "captions": [
            {"id": ident, "kind": known[ident].kind, "number": numbers[ident], "placed_at": placed[ident],
             **({"panel_check": checks[ident]} if ident in checks else {})}
            for ident in placed
        ],
        "unused": sorted(set(known) - set(placed)),
    }
    for output, text in zip(outputs, texts):
        output.write_bytes(text.encode("utf-8"))
    manifest.write_text(json.dumps(record, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return record


__all__ = ["Caption", "MANIFEST_SCHEMA", "Panel", "SCHEMA", "load_captions", "resolve_captions"]
