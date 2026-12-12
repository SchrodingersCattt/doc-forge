"""Project an argument graph onto a document for the HTML backend.

``annotate_document`` returns a copy of a ``SemanticDocument`` whose anchored
blocks and connectives carry ``df-ref`` attributes, plus the metadata an
inspector shows for them.  It renders no HTML.

The annotated tree is a projection for rendering.  Its ``semantic_hash()``
differs from the source document's, and it must not be written back to the
Markdown or TeX source.
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Any, Mapping

from ..contracts import validate_id
from ..semantic import BlockNode, InlineNode, SemanticDocument
from .anchors import locate_connective, resolve_block
from .model import ArgumentGraph
from .validation import ClaimAssessment, assess_claims


# Attribute names on semantic nodes.  The HTML backend turns ``df-ref`` and
# ``df-state`` into ``data-df-ref`` and ``data-df-state`` and adds the
# ``df-claim`` / ``df-relation`` class from ``docforge.contracts.dom``.
ATTR_REF = "df-ref"
ATTR_STATE = "df-state"
# Every claim anchored at a block, space separated, when ``df-ref`` cannot
# name them all.  Likewise for relations sharing one connective.
ATTR_CLAIMS = "df-claims"
ATTR_RELATIONS = "df-relations"


def claim_state(assessment: ClaimAssessment) -> str:
    """Handle state of a claim from its evidence: ``stale``, ``unknown``, ``current`` or ``""``.

    ``stale`` when any evidence changed or a claim it rests on has changed
    evidence (``UpstreamIssue.stale``), otherwise ``unknown`` when any
    evidence is unassessed or has no known current version or a claim it
    rests on is otherwise unsettled, otherwise ``current``.  A claim with
    neither evidence nor premises has no state.  The claim's own review is
    not part of it.
    """

    states = {item.state for item in assessment.evidence}
    if not states and not assessment.upstream:
        return ""
    if "stale" in states or any(item.stale for item in assessment.upstream):
        return "stale"
    if states & {"unknown", "unassessed"} or assessment.upstream:
        return "unknown"
    return "current"


def _split_text(node: InlineNode, cuts: list[tuple[int, int, list[str]]]) -> list[InlineNode]:
    """Split a plain text inline around *cuts* and wrap each cut in a ``span`` naming its relations."""

    pieces: list[InlineNode] = []
    cursor = 0
    for start, end, relation_ids in cuts:
        if start > cursor:
            pieces.append(InlineNode("text", text=node.text[cursor:start]))
        refs = [f"relation:{relation_id}" for relation_id in relation_ids]
        attrs = {ATTR_REF: refs[0]}
        if len(refs) > 1:
            attrs[ATTR_RELATIONS] = " ".join(refs)
        pieces.append(InlineNode("span", children=(InlineNode("text", text=node.text[start:end]),), attrs=attrs))
        cursor = end
    if cursor < len(node.text):
        pieces.append(InlineNode("text", text=node.text[cursor:]))
    return pieces


def annotate_document(
    document: SemanticDocument,
    document_id: str,
    graph: ArgumentGraph,
    *,
    evidence_versions: Mapping[str, str] | None = None,
    receipts_root: str | os.PathLike[str] | None = None,
) -> tuple[SemanticDocument, dict[str, Any]]:
    """Return ``(annotated document, inspector metadata)`` for *document*.

    Only anchors whose ``document`` equals *document_id* are applied.

    * A block anchored by a claim gets ``df-ref`` = ``claim:<id>`` and, when
      the claim has evidence, ``df-state``.  When several claims anchor the
      block, ``df-ref`` names the first in graph order and ``df-claims``
      lists all of them, space separated.  A block that already carries a
      ``df-ref`` keeps it; the claims are then listed in ``df-claims`` only.
    * A relation's connective is wrapped in a ``span`` inline with ``df-ref``
      = ``relation:<id>``.  The text inline that holds it is split around the
      connective; formatted inlines are never restructured.  Relations that
      name the same occurrence share one span (``df-relations`` lists them).

    An anchor that does not resolve is left out of the tree and its entry in
    the metadata has ``state`` ``unresolved`` or ``ambiguous`` with a reason.
    Nothing is attached to another block instead.

    The metadata is JSON data: ``{"resources": {"claim:<id>": {...},
    "relation:<id>": {...}}}`` for every claim and relation of the graph,
    with the evidence and review states from ``assess_claims``.  Review notes
    are not included.
    """

    validate_id(document_id, label="document id")
    assessments = assess_claims(graph, evidence_versions=evidence_versions, receipts_root=receipts_root)
    resources: dict[str, Any] = {}

    block_claims: dict[str, list[str]] = {}
    for claim in graph.claims:
        anchors: list[dict[str, Any]] = []
        for anchor in claim.anchors:
            entry = anchor.to_dict()
            if anchor.document == document_id:
                resolution = resolve_block(document, anchor)
                entry["state"] = resolution.state
                if resolution.block is not None:
                    entry["resolved_block"] = resolution.block.id
                    claims_here = block_claims.setdefault(resolution.block.id, [])
                    if claim.id not in claims_here:
                        claims_here.append(claim.id)
                else:
                    entry["reason"] = resolution.detail
            anchors.append(entry)
        assessment = assessments[claim.id]
        resources[f"claim:{claim.id}"] = {
            "id": claim.id,
            "statement": claim.statement,
            "kind": claim.kind,
            "scope": claim.scope,
            "assumptions": list(claim.assumptions),
            "limitations": list(claim.limitations),
            "anchors": anchors,
            "evidence": [item.to_dict() for item in assessment.evidence],
            "state": claim_state(assessment) or None,
            "reassess": assessment.reassess,
            "upstream": [item.to_dict() for item in assessment.upstream],
            "review": assessment.review.to_dict(),
        }

    # (block id, inline index) -> accepted cuts as (start, end, relation ids), kept sorted by start.
    cuts: dict[tuple[str, int], list[tuple[int, int, list[str]]]] = {}
    for relation in graph.relations:
        entry = {
            "id": relation.id,
            "type": relation.type,
            "source": relation.source or None,
            "text": relation.text or None,
            "target": relation.target,
            "note": relation.note,
            "dependence": relation.carries_dependence,
        }
        resources[f"relation:{relation.id}"] = entry
        anchor = relation.anchor
        if anchor is None:
            continue
        entry["anchor"] = described = anchor.to_dict()
        if anchor.document != document_id:
            continue
        resolution = resolve_block(document, anchor)
        if resolution.block is None:
            described["state"], described["reason"] = resolution.state, resolution.detail
            continue
        described["resolved_block"] = resolution.block.id
        location = locate_connective(resolution.block, anchor)
        if location.state != "resolved":
            # A connective in formatted text exists but cannot be exposed; for the reader of the
            # HTML it is not an inspectable anchor, so it is reported as unresolved.
            described["state"] = "ambiguous" if location.state == "ambiguous" else "unresolved"
            described["reason"] = location.detail
            continue
        accepted = cuts.setdefault((resolution.block.id, location.inline), [])
        same = [cut for cut in accepted if (cut[0], cut[1]) == (location.start, location.end)]
        overlapping = [cut for cut in accepted if cut[0] < location.end and location.start < cut[1]]
        if same:
            same[0][2].append(relation.id)
        elif overlapping:
            described["state"] = "unresolved"
            described["reason"] = (
                f"connective {anchor.connective!r} overlaps the connective of relation {overlapping[0][2][0]} "
                f"in block {resolution.block.id}; only the first is wrapped"
            )
            continue
        else:
            accepted.append((location.start, location.end, [relation.id]))
            accepted.sort(key=lambda cut: cut[0])
        described["state"] = "resolved"

    def rebuild(block: BlockNode) -> BlockNode:
        children = tuple(rebuild(child) for child in block.children)
        changes: dict[str, Any] = {}
        if any(new is not old for new, old in zip(children, block.children)):
            changes["children"] = children
        if any((block.id, index) in cuts for index in range(len(block.inlines))):
            inlines: list[InlineNode] = []
            for index, node in enumerate(block.inlines):
                if (block.id, index) in cuts:
                    inlines.extend(_split_text(node, cuts[(block.id, index)]))
                else:
                    inlines.append(node)
            changes["inlines"] = tuple(inlines)
        claim_ids = block_claims.get(block.id)
        if claim_ids:
            attrs = dict(block.attrs)
            refs = [f"claim:{claim_id}" for claim_id in claim_ids]
            if ATTR_REF in attrs:
                attrs[ATTR_CLAIMS] = " ".join(refs)
            else:
                attrs[ATTR_REF] = refs[0]
                state = claim_state(assessments[claim_ids[0]])
                if state:
                    attrs[ATTR_STATE] = state
                if len(refs) > 1:
                    attrs[ATTR_CLAIMS] = " ".join(refs)
            changes["attrs"] = tuple(attrs.items())
        return replace(block, **changes) if changes else block

    blocks = tuple(rebuild(block) for block in document.blocks)
    annotated = replace(document, blocks=blocks) if any(new is not old for new, old in zip(blocks, document.blocks)) else document
    return annotated, {"resources": resources}


__all__ = ["ATTR_CLAIMS", "ATTR_REF", "ATTR_RELATIONS", "ATTR_STATE", "annotate_document", "claim_state"]
