"""Resolve claim and relation anchors against a ``SemanticDocument``.

An anchor either resolves to exactly one block (and, for a relation, to
exactly one occurrence of its connective) or it is reported as unresolved or
ambiguous.  Nothing here looks for a "nearest" block: when the named block is
gone or holds other text, the functions say so and may list the blocks that
contain the quoted text as candidates for the author, but they never use one.

Validation and annotation both call these functions, so they cannot disagree
about what an anchor points at.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterator

from ..contracts import Digest, canonical_json, digest_json
from ..semantic import BlockNode, InlineNode, SemanticDocument
from .model import Anchor, RelationAnchor


_WHITESPACE = re.compile(r"\s+")
_POSITIONAL_BLOCK_ID = re.compile(r"b[1-9][0-9]*")
_MAX_CANDIDATES = 5
# Block kinds whose text lives in an attribute instead of in inline nodes.
_TEXT_ATTR = {"math": "tex", "code": "code", "reference_entry": "text"}


def _inline_text(node: InlineNode) -> str:
    """Reader-visible text of one inline.  A label marker (``\\label{...}`` read as a span) has none."""

    if node.kind == "span" and node.attr("label") and not node.children:
        return ""
    return node.plain()


def block_text(block: BlockNode) -> str:
    """Text carried by *block* itself, without the text of its child blocks or its label markers."""

    if block.inlines:
        return "".join(_inline_text(node) for node in block.inlines)
    return block.attr(_TEXT_ATTR.get(block.kind, ""))


def block_anchor_digest(block: BlockNode) -> Digest:
    """Digest a block's complete semantic content, excluding ids and source positions."""

    return digest_json(block.project())


def reviewed_anchors_digest(anchors: tuple[Anchor, ...]) -> Digest:
    """Bind anchor declarations while allowing a verified block to move within its document."""
    declarations = []
    for anchor in anchors:
        declaration = anchor.to_dict()
        if anchor.block_digest and _POSITIONAL_BLOCK_ID.fullmatch(anchor.block):
            # The digest identifies this positional block's reviewed content.
            # Validation still requires the author to set its current block id.
            del declaration["block"]
        declarations.append(declaration)
    return digest_json(sorted(declarations, key=canonical_json))


def _squash(text: str) -> str:
    return _WHITESPACE.sub(" ", text).strip()


def _labels(nodes: tuple[InlineNode, ...]) -> Iterator[str]:
    for node in nodes:
        if node.kind == "span" and node.attr("label"):
            yield node.attr("label")
        yield from _labels(node.children)


def _holds_quote(block: BlockNode, quote: str) -> bool:
    """True when *quote* occurs in the text of *block* or of one block inside it.

    Runs of whitespace compare equal.  The comparison is case-sensitive.
    """

    wanted = _squash(quote)
    return any(wanted in _squash(block_text(item)) for item in block.walk())


@dataclass(frozen=True)
class BlockResolution:
    """Result of resolving the block of an anchor.

    ``state`` is ``resolved``, ``unresolved`` or ``ambiguous``.  ``reason``
    identifies a missing or duplicate target, an unverified positional id,
    or content that differs from the stored quote or block digest.
    ``candidates`` lists up to five matching ids as hints for the author.
    """

    state: str
    block: BlockNode | None = None
    reason: str = ""
    detail: str = ""
    candidates: tuple[str, ...] = ()


def resolve_block(document: SemanticDocument, anchor: Anchor | RelationAnchor) -> BlockResolution:
    """Find the one block *anchor* names in *document*, or say why there is none."""

    blocks = list(document.walk())
    if anchor.block:
        matches = [block for block in blocks if block.id == anchor.block]
    else:
        matches = [block for block in blocks if anchor.label in _labels(block.inlines)]
    candidates: tuple[str, ...] = ()
    if anchor.quote:
        wanted = _squash(anchor.quote)
        found = [block.id for block in blocks if wanted in _squash(block_text(block))]
        candidates = tuple(dict.fromkeys(found))[:_MAX_CANDIDATES]
    if not matches:
        return BlockResolution(
            "unresolved", reason="missing", candidates=candidates,
            detail=f"{anchor.target} does not exist in document {anchor.document}",
        )
    if len(matches) > 1:
        return BlockResolution(
            "ambiguous", reason="duplicate",
            detail=f"{anchor.target} occurs {len(matches)} times in document {anchor.document}",
        )
    block = matches[0]
    if sum(1 for item in blocks if item.id == block.id) > 1:
        # Reached through a label, but its id is shared: the block cannot be addressed by id afterwards.
        return BlockResolution(
            "ambiguous", reason="duplicate",
            detail=f"{anchor.target} resolves to block id {block.id}, which occurs more than once in document {anchor.document}",
        )
    if anchor.quote and not _holds_quote(block, anchor.quote):
        return BlockResolution(
            "unresolved", reason="quote", candidates=tuple(item for item in candidates if item != block.id),
            detail=(
                f"{anchor.target} of document {anchor.document} exists but no longer holds the quoted text; "
                "it may be a different block than the one that was anchored"
            ),
        )
    positional = bool(_POSITIONAL_BLOCK_ID.fullmatch(anchor.block))
    if anchor.block_digest:
        if block_anchor_digest(block) != anchor.block_digest:
            return BlockResolution(
                "unresolved", reason="content", candidates=tuple(item for item in candidates if item != block.id),
                detail=f"{anchor.target} of document {anchor.document} differs from the recorded block content",
            )
        if positional:
            same_content = [item.id for item in blocks if block_anchor_digest(item) == anchor.block_digest]
            if len(same_content) > 1:
                return BlockResolution(
                    "ambiguous", reason="content", candidates=tuple(same_content[:_MAX_CANDIDATES]),
                    detail=f"the content at {anchor.target} occurs in multiple blocks of document {anchor.document}",
                )
    elif positional:
        if len(candidates) > 1:
            return BlockResolution(
                "ambiguous", reason="quote", candidates=candidates,
                detail=f"the quote at {anchor.target} occurs in multiple blocks of document {anchor.document}",
            )
        return BlockResolution(
            "unresolved", reason="unpinned",
            detail=f"positional {anchor.target} of document {anchor.document} needs a block_digest or a source label",
        )
    return BlockResolution("resolved", block=block)


def connective_pattern(connective: str) -> "re.Pattern[str]":
    """Whole-word, case-insensitive pattern for *connective*; inner whitespace matches any whitespace run."""

    words = [re.escape(word) for word in connective.split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(words) + r"(?!\w)", re.IGNORECASE)


@dataclass(frozen=True)
class ConnectiveLocation:
    """Result of locating a relation's connective in its anchor block.

    ``state`` is ``resolved``, ``unresolved`` (it does not occur),
    ``ambiguous`` (the number of occurrences is not the number the anchor was
    written for) or ``formatted`` (it occurs, but not inside one plain text
    inline, so it cannot be wrapped without restructuring formatted text).
    ``count`` is the number of whole-word occurrences in the block's text.
    When resolved, ``inline`` is the index into ``block.inlines`` and
    ``start``/``end`` delimit the connective inside that inline's text.
    """

    state: str
    count: int = 0
    inline: int = -1
    start: int = 0
    end: int = 0
    detail: str = ""


def locate_connective(block: BlockNode, anchor: RelationAnchor) -> ConnectiveLocation:
    """Find the occurrence of ``anchor.connective`` that *anchor* names in *block*."""

    pieces = [_inline_text(node) for node in block.inlines]
    text = "".join(pieces)
    matches = list(connective_pattern(anchor.connective).finditer(text))
    count = len(matches)
    quoted = repr(anchor.connective)
    where = f"block {block.id} of document {anchor.document}"
    if count == 0:
        hint = "" if block.inlines else f"; a {block.kind} block has no text of its own, anchor the block that holds the words"
        return ConnectiveLocation("unresolved", detail=f"connective {quoted} does not occur in {where}{hint}")
    if anchor.occurrence is None and count > 1:
        return ConnectiveLocation("ambiguous", count=count, detail=(
            f"connective {quoted} occurs {count} times in {where}; "
            f"set 'occurrence' (1 to {count}) and 'of': {count} in the anchor"
        ))
    if anchor.of is not None and count != anchor.of:
        return ConnectiveLocation("ambiguous", count=count, detail=(
            f"connective {quoted} occurs {count} time(s) in {where} but the anchor was written for "
            f"occurrence {anchor.occurrence} of {anchor.of}; which occurrence is meant can no longer be decided"
        ))
    match = matches[(anchor.occurrence or 1) - 1]
    offset = 0
    for index, piece in enumerate(pieces):
        end = offset + len(piece)
        if offset <= match.start() and match.end() <= end:
            node = block.inlines[index]
            if node.kind == "text" and not node.children and not node.attrs and not node.id:
                return ConnectiveLocation(
                    "resolved", count=count, inline=index, start=match.start() - offset, end=match.end() - offset,
                )
            break
        offset = end
    return ConnectiveLocation("formatted", count=count, detail=(
        f"connective {quoted} in {where} lies inside formatted text or spans several inline nodes; "
        "it is not wrapped as a relation anchor"
    ))


ConnectiveCuts = dict[tuple[str, int], list[tuple[int, int, list[str]]]]


def reserve_connective(cuts: ConnectiveCuts, block_id: str, location: ConnectiveLocation, relation_id: str) -> str:
    """Share identical spans and return the conflicting relation for a partial overlap."""
    accepted = cuts.setdefault((block_id, location.inline), [])
    for start, end, ids in accepted:
        if (start, end) == (location.start, location.end):
            ids.append(relation_id)
            return ""
        if start < location.end and location.start < end:
            return ids[0]
    accepted.append((location.start, location.end, [relation_id]))
    accepted.sort(key=lambda cut: cut[0])
    return ""


__all__ = [
    "BlockResolution", "ConnectiveLocation", "block_anchor_digest", "block_text", "connective_pattern", "locate_connective",
    "resolve_block",
]
