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
from dataclasses import dataclass, replace
from typing import Any, Mapping

from ..contracts import Digest, Receipt, ResourceRef, digest_json, parse_digest, read_receipt, validate_id
from ..pipeline.models import Diagnostic, ValidationReport
from ..semantic import SemanticDocument
from .anchors import ConnectiveCuts, locate_connective, reserve_connective, resolve_block, reviewed_anchors_digest
from .model import ArgumentGraph, Claim, Evidence, claim_content_digest, claim_premises, claim_version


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

    A selector or panel must be identified explicitly by the resolver.
    """

    ref = ResourceRef.parse(ref_text)
    key = str(ref)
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
class UpstreamIssue:
    """A claim this claim rests on is not settled.

    ``claim`` is the upstream claim id.  ``via`` is the relation id when the
    dependence is a declared relation, or ``""`` when the upstream claim is
    cited as evidence; ``type`` is the relation type or the evidence role.
    ``stale`` is true when the upstream claim's evidence (or something it
    rests on in turn) changed; false when only its review is not current.
    """

    claim: str
    via: str
    type: str
    reason: str
    stale: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim": self.claim, "via": self.via or "evidence", "type": self.type, "reason": self.reason,
            "stale": self.stale,
        }

    def describe(self) -> str:
        how = f"{self.type}, relation {self.via}" if self.via else f"cited as evidence, role {self.type}"
        return f"claim {self.claim} ({how}): {self.reason}"


@dataclass(frozen=True)
class ClaimAssessment:
    """What the deterministic checks found for one claim."""

    claim_id: str
    evidence: tuple[EvidenceState, ...]
    review: ReviewState
    upstream: tuple[UpstreamIssue, ...] = ()

    @property
    def reassess(self) -> bool:
        """True when evidence changed after it was assessed or a claim this one rests on is not settled."""

        return self.review.state == "stale" or bool(self.upstream) or any(item.state == "stale" for item in self.evidence)

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim": self.claim_id, "reassess": self.reassess,
            "evidence": [item.to_dict() for item in self.evidence], "review": self.review.to_dict(),
            "upstream": [item.to_dict() for item in self.upstream],
        }


PREMISE_ROLE = "premise"


def premise_sources(graph: ArgumentGraph, claim_id: str) -> list[tuple[str, str, str]]:
    """Claims *claim_id* rests on, as ``(upstream claim id, relation id or "", relation type or evidence role)``.

    These are the sources of dependence relations that target the claim (in
    relation order) and the claims it cites as evidence (in evidence order).
    """

    claim = graph.claim(claim_id)
    rows = [
        (relation.source, relation.id, relation.type)
        for relation in graph.relations
        if relation.target == claim_id and relation.source and relation.carries_dependence
    ]
    rows.extend(
        (entry.ref.split(":", 1)[1], "", entry.role) for entry in claim.evidence if entry.ref.startswith("claim:")
    )
    return rows


def premise_bindings(graph: ArgumentGraph, claim_id: str) -> list[tuple[str, str, Digest]]:
    """``(role, ref, version)`` of each claim *claim_id* rests on through a dependence relation.

    A review receipt binds these besides the evidence, so a review no longer
    matches once a premise claim is reworded, reassessed or given new
    premises.  Claims cited as evidence are bound as evidence already.
    """

    upstream = sorted({source for source, via, _ in premise_sources(graph, claim_id) if via})
    return [(PREMISE_ROLE, f"claim:{source}", claim_version(graph, source)) for source in upstream]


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


def _bare_ref(ref_text: str) -> str:
    """Reference text without its selector, for diagnostic details (which are redacted like messages)."""

    return str(ResourceRef.parse(ref_text).without_selector())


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
    graph: ArgumentGraph,
    claim: Claim,
    evidence: tuple[EvidenceState, ...],
    premises: list[tuple[str, str, Digest]],
    receipts_root: str | os.PathLike[str] | None,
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
    if receipt.parameters.get("anchors", digest_json([])) != reviewed_anchors_digest(claim.anchors):
        return result("stale", "the review does not bind the current anchor declarations or their block content")
    if receipt.parameters.get("premises", digest_json([])) != digest_json(claim_premises(graph, claim.id)):
        return result("stale", "the relation types, conditions or assumptions changed after the review")
    bound = sorted((item.role, item.ref, item.digest) for item in receipt.inputs)
    recorded = sorted((item.role, item.ref, item.assessed) for item in evidence)
    if sorted(item for item in bound if item[0] != PREMISE_ROLE) != recorded:
        return result("stale", "the review binds other evidence or other versions than the claim records now")
    if sorted(item for item in bound if item[0] == PREMISE_ROLE) != sorted(premises):
        return result(
            "stale",
            "the claims this claim rests on through relations changed after the review, or the relations changed",
        )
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
        review = _review_state(graph, claim, evidence, premise_bindings(graph, claim.id), receipts_root)
        assessments[claim.id] = ClaimAssessment(claim.id, evidence, review)
    return _propagate(graph, assessments)


def _unsettled(assessment: ClaimAssessment, upstream: list[UpstreamIssue]) -> tuple[str, bool]:
    """Why a claim others rest on is not settled, and whether that is a change; ``("", False)`` when settled."""

    changed = [display_ref(item.ref) for item in assessment.evidence if item.state == "stale"]
    if changed:
        return f"its evidence changed since it was assessed: {', '.join(changed)}", True
    if upstream:
        names = ", ".join(dict.fromkeys(item.claim for item in upstream))
        return f"it rests on claim(s) that need reassessment: {names}", any(item.stale for item in upstream)
    review = assessment.review
    if review.state != "current":
        return f"its review is {review.state}", False
    if review.verdict != "accepted":
        return f"its current review gives the verdict {review.verdict!r}", False
    return "", False


def _propagate(graph: ArgumentGraph, base: dict[str, ClaimAssessment]) -> dict[str, ClaimAssessment]:
    """Flag every claim that rests, directly or through other claims, on a claim that is not settled.

    A claim rests on the sources of the dependence relations that target it
    and on the claims it cites as evidence.  The flags are computed to a fixed
    point, so chains and cycles of relations are followed.  A review that
    would otherwise be ``current`` becomes ``stale``: the reviewer judged the
    claim while what it rests on was in a state that no longer holds or was
    never confirmed.
    """

    sources = {claim.id: premise_sources(graph, claim.id) for claim in graph.claims}
    upstream: dict[str, list[UpstreamIssue]] = {claim.id: [] for claim in graph.claims}
    changed = True
    while changed:
        changed = False
        for claim in graph.claims:
            for source, via, kind in sources[claim.id]:
                known = [item for item in upstream[claim.id] if (item.claim, item.via, item.type) == (source, via, kind)]
                reason, stale = _unsettled(base[source], upstream[source])
                if not reason:
                    continue
                if known and (known[0].reason, known[0].stale) == (reason, stale):
                    continue
                if known:
                    upstream[claim.id].remove(known[0])
                upstream[claim.id].append(UpstreamIssue(source, via, kind, reason, stale))
                changed = True
    result: dict[str, ClaimAssessment] = {}
    for claim in graph.claims:
        order = {row: index for index, row in enumerate(sources[claim.id])}
        issues = tuple(sorted(upstream[claim.id], key=lambda item: order[(item.claim, item.via, item.type)]))
        assessment = base[claim.id]
        review = assessment.review
        if issues and review.state == "current":
            names = ", ".join(dict.fromkeys(item.claim for item in issues))
            review = replace(
                review, state="stale",
                reason=f"claim(s) this claim rests on need reassessment: {names}",
            )
        result[claim.id] = replace(assessment, review=review, upstream=issues)
    return result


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
    if resolution.reason == "unpinned":
        findings.soft("argument.anchor.unpinned", f"{owner}: {resolution.detail}", **details)
        return None
    if resolution.state != "resolved":
        hint = ""
        if resolution.candidates:
            hint = (
                f"; candidate block(s): {', '.join(resolution.candidates)}; update the anchor if one is meant"
            )
        findings.error(
            f"argument.anchor.{resolution.state}",
            f"{owner}: {resolution.detail}; the anchor was not moved to another block{hint}",
            reason=resolution.reason, candidates=list(resolution.candidates), **details,
        )
        return None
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
    has an unverified positional id; a connective that cannot be wrapped.  The report status is
    ``fail`` with any error, ``warn`` with only warnings, otherwise ``pass``.
    """

    for document_id in documents or {}:
        validate_id(document_id, label="document id")
    findings = _Findings(strict)
    document_cuts: dict[str, ConnectiveCuts] = {}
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
        else:
            other = reserve_connective(document_cuts.setdefault(anchor.document, {}), block.id, location, relation.id)
            if other:
                findings.error(
                    "argument.connective.unresolved", f"relation {relation.id} overlaps relation {other}", **details,
                )

    assessments = assess_claims(graph, evidence_versions=evidence_versions, receipts_root=receipts_root)
    evidence_counts = {state: 0 for state in EVIDENCE_STATES}
    review_counts = {state: 0 for state in REVIEW_STATES}
    for claim_id, assessment in assessments.items():
        for index, item in enumerate(assessment.evidence, start=1):
            evidence_counts[item.state] += 1
            details = {"claim": claim_id, "evidence": index, "ref": _bare_ref(item.ref), "role": item.role}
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
        for issue in assessment.upstream:
            findings.soft(
                "argument.upstream.reassess",
                f"claim {claim_id}: rests on {issue.describe()}; the claim is a candidate for reassessment "
                "and was not modified",
                claim=claim_id, upstream=issue.claim, relation=issue.via or None, type=issue.type, stale=issue.stale,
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
    "PREMISE_ROLE", "ClaimAssessment", "EvidenceState", "ReviewState", "UpstreamIssue", "assess_claims",
    "check_arguments", "current_versions", "display_ref", "lookup_version", "premise_bindings", "premise_sources",
]
