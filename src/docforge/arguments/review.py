"""Record an attributed review of a claim as a receipt.

A review is a judgment by a named human or agent about one claim and the
evidence versions it was read against.  It is stored as an ``imported``
receipt: nothing was computed, and the reviewer's identity is recorded as
given, not authenticated.  The deterministic checks later verify that such a
receipt exists for the versions the claim records; they never produce one.
"""

from __future__ import annotations

import os
from dataclasses import replace
from typing import Mapping

from ..contracts import Actor, Binding, Receipt, digest_json, portable_path, utc_timestamp, write_receipt
from .anchors import reviewed_anchors_digest
from .model import ArgumentGraph, ReviewRef, claim_content_digest, claim_premises
from .validation import (
    REVIEW_KIND, REVIEWER_ACTOR_TYPES, VERDICT_STATUS, VERDICTS, current_versions, display_ref, lookup_version,
    premise_bindings,
)


REVIEW_LIMITATIONS = (
    "records a reviewer's judgment; it does not show that the evidence supports the claim",
    "the reviewer identity is recorded as given and is not authenticated",
)


def record_review(
    graph: ArgumentGraph,
    claim_id: str,
    *,
    actor: Actor,
    verdict: str,
    evidence_versions: Mapping[str, str] | None,
    root: str | os.PathLike[str],
    relative_path: str | os.PathLike[str],
    note: str = "",
    overwrite: bool = False,
) -> ArgumentGraph:
    """Write a review receipt for *claim_id* and return the graph that points at it.

    The receipt has kind ``argument.review``, subject ``claim:<id>``,
    evidence level ``imported`` and status ``pass`` for the verdict
    ``accepted`` and ``fail`` for ``rejected`` and ``needs-revision``.  Its
    inputs bind every evidence reference of the claim to its current version,
    taken from *evidence_versions* (and from the graph for cited claims),
    and every claim it rests on through a dependence relation, in role
    ``premise``, to that claim's current ``claim_version``.
    Its parameters hold the verdict, the note and digests of the claim's
    content, anchors, and declared premises.

    The returned graph has those versions recorded as the claim's assessed
    versions and the claim's review set to the receipt's path and digest.
    The graph file is not written here; the caller saves it.

    Raises ``ValueError`` when the claim is unknown, the actor is not a human
    or an agent, the verdict is unknown, or a cited evidence reference has no
    current version: a review cannot attest to evidence nobody can identify.
    ``FileExistsError`` when the receipt file exists and *overwrite* is false.
    """

    claim = graph.claim(claim_id)
    if not isinstance(actor, Actor) or actor.type not in REVIEWER_ACTOR_TYPES:
        raise ValueError(
            f"claim {claim_id}: a review is given by an Actor of type {' or '.join(REVIEWER_ACTOR_TYPES)}, got "
            f"{actor.type if isinstance(actor, Actor) else type(actor).__name__!r}"
        )
    if verdict not in VERDICTS:
        raise ValueError(f"claim {claim_id}: unknown verdict {verdict!r} (known: {', '.join(VERDICTS)})")
    if not isinstance(note, str):
        raise ValueError(f"claim {claim_id}: the review note must be a string, got {type(note).__name__}")
    versions = current_versions(graph, evidence_versions)
    resolved = [(entry, lookup_version(versions, entry.ref)[0]) for entry in claim.evidence]
    unknown = [display_ref(entry.ref) for entry, version in resolved if not version]
    if unknown:
        raise ValueError(
            f"claim {claim_id}: no current version for evidence {', '.join(unknown)}; "
            "a review cannot attest to evidence whose version is unknown"
        )
    receipt = Receipt(
        kind=REVIEW_KIND,
        subject=f"claim:{claim.id}",
        actor=actor,
        evidence="imported",
        status=VERDICT_STATUS[verdict],
        inputs=tuple(Binding(entry.role, entry.ref, version) for entry, version in resolved)
        + tuple(Binding(role, ref, version) for role, ref, version in premise_bindings(graph, claim.id)),
        parameters={
            "verdict": verdict, "note": note, "claim": claim_content_digest(claim),
            "anchors": reviewed_anchors_digest(claim.anchors),
            "premises": digest_json(claim_premises(graph, claim.id)),
        },
        limitations=REVIEW_LIMITATIONS,
        created_at=utc_timestamp(),
    )
    path = portable_path(relative_path, label="review receipt path")
    write_receipt(receipt, root, path, overwrite=overwrite)
    reviewed = replace(
        claim,
        evidence=tuple(replace(entry, version=version) for entry, version in resolved),
        review=ReviewRef(path, receipt.digest),
    )
    return graph.replace_claim(reviewed)


__all__ = ["REVIEW_LIMITATIONS", "record_review"]
