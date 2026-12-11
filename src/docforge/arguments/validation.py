"""Deterministic checks on an argument graph: references and freshness.

The checks answer three questions and no others: does every anchor still
point at one block, is each piece of evidence the version that was last
assessed, and does a verifiable review exist for exactly those versions.
They do not judge whether the evidence supports the claim.  When evidence
changes, the claim is reported as a candidate for reassessment; its text and
its conclusion are left alone.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from typing import Any, Mapping

from ..contracts import Digest, Receipt, ResourceRef, parse_digest, read_receipt, validate_id
from ..pipeline.models import Diagnostic, ValidationReport
from ..semantic import SemanticDocument
from .anchors import locate_connective, resolve_block
from .model import ArgumentGraph, Claim, Evidence, claim_content_digest, claim_version


REVIEW_KIND = "argument.review"
VERDICTS = ("accepted", "rejected", "needs-revision")
# A review that does not accept the claim is recorded as a failed receipt.
VERDICT_STATUS = {"accepted": "pass", "rejected": "fail", "needs-revision": "fail"}
REVIEWER_ACTOR_TYPES = ("human", "agent")

# current     the assessed version is the current version
# stale       the current version differs: the claim is a candidate for reassessment
# unassessed  no assessed version is recorded on the claim
# unknown     the caller supplied no current version for the reference
EVIDENCE_STATES = ("current", "stale", "unassessed", "unknown")

# current  a verified receipt binds exactly the recorded evidence versions, and all of them are current
# stale    a verified receipt exists, but the claim or its evidence changed after it
# unknown  the receipt could not be read (no receipts root) or an evidence version is unknown
# invalid  the receipt is absent, altered, replaced, or not a review of this claim
# missing  the claim records no review
REVIEW_STATES = ("current", "stale", "unknown", "invalid", "missing")


def current_versions(graph: ArgumentGraph, evidence_versions: Mapping[str, str] | None) -> dict[str, Digest]:
    """Return the current version of every reference the checks can know about.

    *evidence_versions* maps unversioned ``ResourceRef`` text to the current
    version digest and comes from the caller.  Claim versions are added from
    the graph (``claim_version``); the mapping must not contain ``claim:``
    keys, because the graph is the only authority on its own claims.
    """

    versions: dict[str, Digest] = {}
    if evidence_versions is not None and not isinstance(evidence_versions, Mapping):
        raise ValueError(f"evidence versions must be a mapping, got {type(evidence_versions).__name__}")
    for key, value in (evidence_versions or {}).items():
        try:
            ref = ResourceRef.parse(key)
        except ValueError as exc:
            raise ValueError(f"evidence versions: malformed key: {exc}") from exc
        if ref.version:
            raise ValueError(f"evidence versions: key {key!r} must not carry '@version'; the value is the version")
        if ref.kind == "claim":
            raise ValueError(
                f"evidence versions: key {key!r} names a claim; claim versions are computed from the graph"
            )
        versions[key] = parse_digest(value, label=f"current version of {ref.without_selector()}")
    for claim in graph.claims:
        versions[f"claim:{claim.id}"] = claim_version(graph, claim.id)
    return versions


def lookup_version(versions: Mapping[str, Digest], ref_text: str) -> tuple[Digest, str]:
    """Return ``(version, key)`` for *ref_text*, or ``("", "")`` when no version is known.

    The exact reference is tried first, then the reference without its
    selector, then each enclosing part up to the whole artifact.  A version
    of the whole therefore answers for a piece of it when the piece has no
    entry of its own, which errs on the side of reporting a change.
    """

    ref = ResourceRef.parse(ref_text)
    keys = [str(ref)]
    bare = ref.without_selector()
    keys.append(str(bare))
    segments = bare.part.split("/") if bare.part else []
    while segments:
        segments.pop()
        keys.append(str(ResourceRef(bare.kind, bare.id, part="/".join(segments))))
    for key in dict.fromkeys(keys):
        if key in versions:
            return versions[key], key
    return "", ""


@dataclass(frozen=True)
class EvidenceState:
    """Freshness of one evidence entry of a claim."""

    ref: str
    role: str
    state: str
    assessed: Digest = ""
    current: Digest = ""
    resolved_by: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ref": self.ref, "role": self.role, "state": self.state, "assessed": self.assessed or None,
            "current": self.current or None, "resolved_by": self.resolved_by or None,
        }


@dataclass(frozen=True)
class ReviewState:
    """State of a claim's review.  ``actor``, ``verdict`` and ``created_at`` come from a verified receipt only."""

    state: str
    reason: str = ""
    path: str = ""
    digest: Digest = ""
    actor_type: str = ""
    actor_id: str = ""
    verdict: str = ""
    created_at: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"state": self.state, "reason": self.reason}
        if self.path:
            payload["path"] = self.path
            payload["digest"] = self.digest
        if self.actor_id:
            payload["actor"] = {"type": self.actor_type, "id": self.actor_id}
            payload["verdict"] = self.verdict
            payload["created_at"] = self.created_at or None
        return payload


@dataclass(frozen=True)
class ClaimAssessment:
    """What the deterministic checks found for one claim."""

    claim_id: str
    evidence: tuple[EvidenceState, ...]
    review: ReviewState

    @property
    def reassess(self) -> bool:
        """True when at least one piece of evidence changed after it was assessed."""

        return any(item.state == "stale" for item in self.evidence)

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim": self.claim_id, "reassess": self.reassess,
            "evidence": [item.to_dict() for item in self.evidence], "review": self.review.to_dict(),
        }


def _evidence_state(entry: Evidence, versions: Mapping[str, Digest]) -> EvidenceState:
    current, key = lookup_version(versions, entry.ref)
    if not entry.version:
        state = "unassessed"
    elif not current:
        state = "unknown"
    else:
        state = "current" if current == entry.version else "stale"
    return EvidenceState(entry.ref, entry.role, state, assessed=entry.version, current=current, resolved_by=key)


def display_ref(ref_text: str) -> str:
    """Reference text that is safe in a diagnostic message: the selector is left out.

    ``Diagnostic`` rewrites text that looks like an absolute path, and a
    selector such as ``#/rows/3`` does.
    """

    ref = ResourceRef.parse(ref_text)
    return str(ref.without_selector()) + (" (with selector)" if ref.selector else "")


def _receipt_problem(receipt: Receipt, claim: Claim) -> str:
    """Say why *receipt* is not a review of *claim*, or return ``""``."""

    assert claim.review is not None
    if receipt.digest != claim.review.digest:
        return (
            f"the receipt at {claim.review.path} has digest {receipt.digest}, "
            f"not the digest {claim.review.digest} recorded on the claim"
        )
    if receipt.kind != REVIEW_KIND:
        return f"the receipt is of kind {receipt.kind!r}, not {REVIEW_KIND!r}"
    if receipt.subject != f"claim:{claim.id}":
        return f"the receipt is about {receipt.subject}, not claim:{claim.id}"
    if receipt.actor.type not in REVIEWER_ACTOR_TYPES:
        return f"the receipt's actor is a {receipt.actor.type}; a review is given by a human or an agent"
    if receipt.evidence != "imported":
        return f"the receipt's evidence level is {receipt.evidence!r}; a review is an attributed judgment ('imported')"
    verdict = receipt.parameters.get("verdict")
    if verdict not in VERDICTS:
        return f"the receipt's verdict is {verdict!r} (known: {', '.join(VERDICTS)})"
    if VERDICT_STATUS[verdict] != receipt.status:
        return f"the receipt's verdict {verdict!r} does not fit its status {receipt.status!r}"
    if receipt.outputs:
        return "the receipt binds outputs; a review produces none"
    return ""


def _review_state(
    claim: Claim, evidence: tuple[EvidenceState, ...], receipts_root: str | os.PathLike[str] | None,
) -> ReviewState:
    if claim.review is None:
        return ReviewState("missing", reason="no review is recorded on the claim")
    path, digest = claim.review.path, claim.review.digest
    if receipts_root is None:
        return ReviewState("unknown", reason="no receipts root was given, so the receipt was not read", path=path, digest=digest)
    try:
        receipt = read_receipt(receipts_root, path)
    except FileNotFoundError:
        return ReviewState("invalid", reason=f"the receipt file {path} does not exist", path=path, digest=digest)
    except (ValueError, OSError) as exc:
        return ReviewState("invalid", reason=f"the receipt could not be verified: {exc}", path=path, digest=digest)
    problem = _receipt_problem(receipt, claim)
    if problem:
        return ReviewState("invalid", reason=problem, path=path, digest=digest)

    def result(state: str, reason: str) -> ReviewState:
        return ReviewState(
            state, reason=reason, path=path, digest=digest, actor_type=receipt.actor.type, actor_id=receipt.actor.id,
            verdict=receipt.parameters["verdict"], created_at=receipt.created_at,
        )

    if receipt.parameters.get("claim") != claim_content_digest(claim):
        return result("stale", "the claim's statement, kind, scope, assumptions or limitations changed after the review")
    bound = sorted((item.role, item.ref, item.digest) for item in receipt.inputs)
    recorded = sorted((item.role, item.ref, item.assessed) for item in evidence)
    if bound != recorded:
        return result("stale", "the review binds other evidence or other versions than the claim records now")
    changed = [display_ref(item.ref) for item in evidence if item.state == "stale"]
    if changed:
        return result("stale", f"evidence changed after the review: {', '.join(changed)}")
    unknown = [display_ref(item.ref) for item in evidence if item.state == "unknown"]
    if unknown:
        return result("unknown", f"no current version is available for: {', '.join(unknown)}")
    return result("current", "")


def assess_claims(
    graph: ArgumentGraph,
    *,
    evidence_versions: Mapping[str, str] | None = None,
    receipts_root: str | os.PathLike[str] | None = None,
) -> dict[str, ClaimAssessment]:
    """Return the evidence and review state of every claim, keyed by claim id, in graph order.

    Without *evidence_versions* every assessed piece of evidence is
    ``unknown`` (except cited claims, whose versions come from the graph).
    Without *receipts_root* no receipt is read and a recorded review is
    ``unknown``.  Neither case is reported as current.
    """

    versions = current_versions(graph, evidence_versions)
    assessments: dict[str, ClaimAssessment] = {}
    for claim in graph.claims:
        evidence = tuple(_evidence_state(entry, versions) for entry in claim.evidence)
        assessments[claim.id] = ClaimAssessment(claim.id, evidence, _review_state(claim, evidence, receipts_root))
    return assessments


class _Findings:
    """Collects diagnostics; ``soft`` findings are warnings unless the check is strict."""

    def __init__(self, strict: bool) -> None:
        self.strict = strict
        self.items: list[Diagnostic] = []

    def error(self, code: str, message: str, **details: Any) -> None:
        self.items.append(Diagnostic("error", code, message, details=details))

    def soft(self, code: str, message: str, **details: Any) -> None:
        self.items.append(Diagnostic("error" if self.strict else "warning", code, message, details=details))


def _check_block(findings: _Findings, owner: str, anchor: Any, documents: Mapping[str, SemanticDocument] | None, **ids: str):
    """Resolve the block of one anchor and report what is wrong with it.  Return the block or ``None``."""

    details = dict(ids, document=anchor.document, **({"block": anchor.block} if anchor.block else {"label": anchor.label}))
    if documents is None or anchor.document not in documents:
        findings.soft(
            "argument.anchor.unchecked",
            f"{owner}: document {anchor.document} was not supplied, so the anchor at {anchor.target} was not checked",
            **details,
        )
        return None
    resolution = resolve_block(documents[anchor.document], anchor)
    if resolution.state != "resolved":
        hint = ""
        if resolution.candidates:
            hint = (
                f"; the quoted text occurs in block(s) {', '.join(resolution.candidates)}, "
                "update the anchor if one of them is meant"
            )
        findings.error(
            f"argument.anchor.{resolution.state}",
            f"{owner}: {resolution.detail}; the anchor was not moved to another block{hint}",
            reason=resolution.reason, candidates=list(resolution.candidates), **details,
        )
        return None
    if anchor.block and not anchor.quote:
        findings.soft(
            "argument.anchor.unpinned",
            f"{owner}: the anchor at block {anchor.block} of document {anchor.document} has no quote; "
            "block ids assigned by the readers are positional, so a shifted id would not be noticed",
            **details,
        )
    return resolution.block


def check_arguments(
    graph: ArgumentGraph,
    *,
    documents: Mapping[str, SemanticDocument] | None = None,
    evidence_versions: Mapping[str, str] | None = None,
    receipts_root: str | os.PathLike[str] | None = None,
    strict: bool = False,
) -> ValidationReport:
    """Check anchors, evidence freshness and review freshness of *graph*.

    *documents* maps document ids to the documents the anchors refer to.
    *evidence_versions* maps unversioned reference text to current version
    digests.  *receipts_root* is the directory review receipt paths are
    relative to.

    Broken references are errors: an anchor or connective that is
    unresolved or ambiguous, and a review receipt that is absent, altered,
    replaced or about something else.  Everything the check could not
    confirm is a warning, and an error when *strict* is true: stale,
    unassessed and unknown evidence; a missing, stale, unknown or
    non-accepting review; an anchor whose document was not supplied or that
    has no quote; a connective that cannot be wrapped.  The report status is
    ``fail`` with any error, ``warn`` with only warnings, otherwise ``pass``.
    """

    for document_id in documents or {}:
        validate_id(document_id, label="document id")
    findings = _Findings(strict)
    for claim in graph.claims:
        for anchor in claim.anchors:
            _check_block(findings, f"claim {claim.id}", anchor, documents, claim=claim.id)
    for relation in graph.relations:
        if relation.anchor is None:
            continue
        anchor = relation.anchor
        block = _check_block(findings, f"relation {relation.id}", anchor, documents, relation=relation.id)
        if block is None:
            continue
        location = locate_connective(block, anchor)
        details = {"relation": relation.id, "document": anchor.document, "block": block.id, "count": location.count}
        if location.state in {"unresolved", "ambiguous"}:
            findings.error(f"argument.connective.{location.state}", f"relation {relation.id}: {location.detail}", **details)
        elif location.state == "formatted":
            findings.soft("argument.connective.formatted", f"relation {relation.id}: {location.detail}", **details)

    assessments = assess_claims(graph, evidence_versions=evidence_versions, receipts_root=receipts_root)
    evidence_counts = {state: 0 for state in EVIDENCE_STATES}
    review_counts = {state: 0 for state in REVIEW_STATES}
    for claim_id, assessment in assessments.items():
        for index, item in enumerate(assessment.evidence, start=1):
            evidence_counts[item.state] += 1
            details = {"claim": claim_id, "evidence": index, "ref": item.ref, "role": item.role}
            shown = f"evidence {index} ({display_ref(item.ref)})"
            if item.state == "stale":
                findings.soft(
                    "argument.evidence.stale",
                    f"claim {claim_id}: {shown} changed since it was assessed; the claim is a candidate for "
                    "reassessment and was not modified",
                    assessed=item.assessed, current=item.current, **details,
                )
            elif item.state == "unassessed":
                findings.soft(
                    "argument.evidence.unassessed",
                    f"claim {claim_id}: {shown} has no assessed version recorded",
                    **details,
                )
            elif item.state == "unknown":
                findings.soft(
                    "argument.evidence.unknown",
                    f"claim {claim_id}: no current version was supplied for {shown}, so its freshness is unknown",
                    **details,
                )
        review = assessment.review
        review_counts[review.state] += 1
        details = {"claim": claim_id, "state": review.state}
        if review.path:
            details["receipt"] = review.path
        if review.state == "invalid":
            findings.error("argument.review.invalid", f"claim {claim_id}: the review is not valid: {review.reason}", **details)
        elif review.state in {"missing", "stale", "unknown"}:
            findings.soft(f"argument.review.{review.state}", f"claim {claim_id}: review {review.state}: {review.reason}", **details)
        elif review.verdict != "accepted":
            findings.soft(
                "argument.review.rejected",
                f"claim {claim_id}: the current review by {review.actor_type} {review.actor_id} is {review.verdict!r}",
                verdict=review.verdict, actor=review.actor_id, **details,
            )

    severities = {item.severity for item in findings.items}
    status = "fail" if "error" in severities else "warn" if "warning" in severities else "pass"
    metrics = {
        "claims": len(graph.claims),
        "relations": len(graph.relations),
        "evidence": evidence_counts,
        "reviews": review_counts,
        "reassess": [claim_id for claim_id, assessment in assessments.items() if assessment.reassess],
    }
    return ValidationReport(status, tuple(findings.items), metrics)


__all__ = [
    "EVIDENCE_STATES", "REVIEWER_ACTOR_TYPES", "REVIEW_KIND", "REVIEW_STATES", "VERDICTS", "VERDICT_STATUS",
    "ClaimAssessment", "EvidenceState", "ReviewState", "assess_claims", "check_arguments", "current_versions",
    "lookup_version",
]
