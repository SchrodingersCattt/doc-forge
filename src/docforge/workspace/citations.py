"""Number citations for scientific HTML without rendering a Word document.

The numbering rules are the shared bibliography plan. ``command`` keeps the
historical split: ``\\mainref`` uses the companion document's number and
``\\cite`` / ``\\citep`` start an ``S`` sequence. ``continue`` reuses the
companion number for every command and continues the same sequence for keys
that the companion did not number.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..adapters.inlines import citation_command
from ..bibliography import format_entry, load_json, plan_citation_keys
from ..html.render import block_dom_id
from ..latex_syntax import CITATION_COMMANDS, split_citation_keys
from ..pipeline.models import Diagnostic, confined_path
from ..semantic import BlockNode, InlineNode, SemanticDocument, text_node


def _walk(nodes: tuple[InlineNode, ...]):
    for node in nodes:
        yield node
        yield from _walk(node.children)


def _uses(document: SemanticDocument) -> tuple[tuple[str, bool], ...]:
    found: dict[tuple[str, bool], None] = {}
    for block in document.walk():
        for node in _walk(block.inlines):
            if node.kind != "citation":
                continue
            inherited = CITATION_COMMANDS[citation_command(node)].inherited
            for key in split_citation_keys(node.attr("keys")):
                found.setdefault((key, inherited), None)
    return tuple(found)


def _style(name: str) -> tuple[bool, bool, str]:
    if name in {"bracket", "bracketed"}:
        return True, False, "bracketed"
    if name == "superscript":
        return False, True, "superscript"
    if name == "superscript-bracketed":
        return True, True, "superscript-bracketed"
    raise ValueError(
        "scientific HTML citation_format must be bracket, bracketed, superscript, "
        f"or superscript-bracketed; got {name!r}"
    )


def _href(key: str, *, local: bool, parent: str | None) -> str:
    anchor = block_dom_id(f"bib-{key}")
    if local or not parent:
        return "#" + anchor
    return f"{parent}.html#{anchor}"


def _citation_link(
    node: InlineNode,
    key: str,
    mapping: Mapping[str, str | int],
    inherited: Mapping[str, int],
    local: set[str],
    parent: str | None,
) -> dict[str, str] | None:
    """Resolve one key for this citation command.

    ``\\mainref`` and ``\\cite`` are different numbering domains. A key that
    appears in both keeps the companion number on ``\\mainref`` and the local
    number on ``\\cite`` / ``\\citep``.
    """

    command = citation_command(node)
    if CITATION_COMMANDS[command].inherited and key in inherited:
        return {"key": key, "label": str(inherited[key]), "href": _href(key, local=False, parent=parent)}
    if key not in mapping:
        return None
    return {"key": key, "label": str(mapping[key]), "href": _href(key, local=key in local, parent=parent)}


def _retag(
    node: InlineNode,
    mapping: Mapping[str, str | int],
    inherited: Mapping[str, int],
    local: set[str],
    parent: str | None,
    brackets: bool,
    superscript: bool,
) -> InlineNode:
    if node.kind != "citation":
        children = tuple(_retag(child, mapping, inherited, local, parent, brackets, superscript) for child in node.children)
        return replace(node, children=children) if children != node.children else node
    keys = split_citation_keys(node.attr("keys"))
    payload = [_citation_link(node, key, mapping, inherited, local, parent) for key in keys]
    if any(item is None for item in payload):
        return node
    attrs = dict(node.attrs)
    attrs["cite-links"] = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    attrs["cite-brackets"] = "true" if brackets else "false"
    attrs["cite-superscript"] = "true" if superscript else "false"
    return replace(node, attrs=tuple(attrs.items()))


def _retag_block(
    block: BlockNode,
    mapping: Mapping[str, str | int],
    inherited: Mapping[str, int],
    local: set[str],
    parent: str | None,
    brackets: bool,
    superscript: bool,
) -> BlockNode:
    return replace(
        block,
        inlines=tuple(_retag(node, mapping, inherited, local, parent, brackets, superscript) for node in block.inlines),
        children=tuple(
            _retag_block(child, mapping, inherited, local, parent, brackets, superscript) for child in block.children
        ),
    )


def reference_texts(root: Path, bibliography: str, profile: str) -> dict[str, str]:
    """Format every entry of a JSON bibliography."""

    entries = load_json(confined_path(root, bibliography, allow_missing=False))
    return {key: format_entry(entry, profile=profile) for key, entry in entries.items()}


def _reference_section(
    target: str, keys: Sequence[str], labels: Mapping[str, int | str], texts: Mapping[str, str],
) -> BlockNode:
    return BlockNode(
        f"{target}-bibliography", "bibliography",
        inlines=(text_node("References"),),
        children=tuple(
            BlockNode(
                f"bib-{key}", "reference_entry",
                inlines=(text_node(f"[{labels[key]}] {texts[key]}"),),
                attrs=(("key", key), ("text", texts[key])),
            )
            for key in keys
        ),
    )


def _described(document: SemanticDocument, root: Path, title: str, metadata: str | None) -> SemanticDocument:
    if not metadata and not title:
        return document
    from ..markdown.template import parse_metadata

    authors = document.metadata.authors
    affiliations = document.metadata.affiliations
    shown = title or document.metadata.title
    if metadata:
        described = parse_metadata(confined_path(root, metadata, allow_missing=False))
        shown = title or described.title or shown
        if described.authors:
            authors = (described.authors,)
        affiliations = tuple(item for item in (described.affiliations, *described.contacts) if item)
    return replace(
        document, metadata=replace(document.metadata, title=shown, authors=authors, affiliations=affiliations),
    )


def complete_from_docx(
    document: SemanticDocument, record: Mapping[str, Any], texts: Mapping[str, str] | None, *, root: Path, target: str,
    title: str, metadata: str | None,
) -> SemanticDocument:
    """Add the references and byline to HTML whose numbers come from the DOCX citation map.

    The DOCX build decides the numbers and which entries this document lists,
    so both outputs show the same reference section.
    """

    keys = tuple(record.get("reference_keys", ()))
    if texts is not None and keys:
        if missing := [key for key in keys if key not in texts]:
            raise ValueError(f"target {target}: the HTML bibliography lacks {', '.join(missing)}, which the DOCX lists")
        section = _reference_section(target, keys, record["citation_map"], texts)
        document = replace(document, blocks=(*document.blocks, section))
    return _described(document, root, title, metadata)


def apply_html_citations(
    document: SemanticDocument,
    *,
    root: Path,
    target: str,
    bibliography: str,
    base: Mapping[str, int] | None,
    parent: str | None,
    numbering: str,
    inheritance: str,
    scope: str,
    citation_format: str,
    profile: str,
    strict: bool,
    title: str,
    metadata: str | None,
) -> tuple[SemanticDocument, dict[str, Any], tuple[Diagnostic, ...]]:
    """Return the document with linked citation numbers and a bibliography."""

    brackets, superscript, format_name = _style(citation_format)
    if scope not in {"auto", "all", "new-only"}:
        raise ValueError("bibliography_scope must be auto, all or new-only")
    if inheritance not in {"shared", "command", "continue"}:
        raise ValueError("citation_inheritance must be shared, command or continue")
    path = confined_path(root, bibliography, allow_missing=False)
    entries = load_json(path)
    cited = _uses(document)
    diagnostics: list[Diagnostic] = []
    severity = "error" if strict else "warning"
    missing = sorted({key for key, _inherited in cited if key not in entries})
    for key in missing:
        diagnostics.append(Diagnostic(
            severity, "workspace.citation_missing",
            f"target {target}: citation {key!r} is not in the bibliography",
            details={"target": target, "key": key},
        ))
    known = tuple(item for item in cited if item[0] not in set(missing))
    base_numbers = dict(base or {})
    used, mapping, inherited = plan_citation_keys(
        known, entries, base_numbers or None, numbering=numbering, inheritance=inheritance,  # type: ignore[arg-type]
    )
    resolved_scope = "new-only" if scope == "auto" and base_numbers else "all" if scope == "auto" else scope
    if resolved_scope == "all":
        local_keys = list(used)
    else:
        local_keys = [key for key in used if key not in inherited or mapping[key] != inherited[key]]
    local = set(local_keys)
    blocks = tuple(_retag_block(block, mapping, inherited, local, parent, brackets, superscript) for block in document.blocks)
    if local_keys:
        blocks = (*blocks, _reference_section(
            target, local_keys, mapping, {key: format_entry(entries[key], profile=profile) for key in local_keys},
        ))
    if missing and not strict:
        blocks = (*blocks, BlockNode(
            f"{target}-citation-gaps", "paragraph",
            inlines=(text_node("Missing bibliography entries: " + ", ".join(missing)),),
        ))
    updated = replace(document, blocks=blocks)
    updated = _described(updated, root, title, metadata)
    record = {
        "schema": "docforge.compile.citations.v1",
        "target": target,
        "citation_map": {key: mapping[key] for key in used},
        "inherited_citation_map": dict(inherited),
        "citation_format": format_name,
        "used_citations": list(used),
        "reference_keys": local_keys,
        "citation_numbering": numbering,
        "bibliography_scope": resolved_scope,
        "numbering_prefix": "" if inheritance == "continue" else ("S" if base_numbers else ""),
        "citation_inheritance": inheritance,
    }
    return updated, record, tuple(diagnostics)
