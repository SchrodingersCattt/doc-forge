"""Scientific arguments: explicit claims, their evidence and typed relations.

An author declares which statement rests on which evidence and how
statements relate.  The package validates those declarations, checks that
anchors still resolve and that evidence and reviews are current, answers
which claims rest on a changed piece of evidence, records attributed reviews
as receipts and projects the graph onto a document for the HTML backend.

It does not extract claims from prose, does not infer a relation from a
connective word and does not judge whether evidence supports a claim.  See
``docs/arguments.md``.
"""

from __future__ import annotations

from .anchors import BlockResolution, ConnectiveLocation, block_anchor_digest, block_text, locate_connective, resolve_block
from .annotate import ATTR_CLAIMS, ATTR_REF, ATTR_RELATIONS, ATTR_STATE, annotate_document, claim_state
from .impact import AffectedClaim, ImpactStep, claims_affected_by, ref_affects, to_usage_records
from .model import (
    CLAIM_KINDS,
    DEFAULT_GRAPH_NAME,
    DEPENDENCE_RELATION_TYPES,
    EVIDENCE_REF_KINDS,
    EVIDENCE_ROLES,
    RELATION_TYPES,
    SCHEMA,
    SYMMETRIC_RELATION_TYPES,
    TEXT_SOURCE_RELATION_TYPES,
    Anchor,
    ArgumentGraph,
    Claim,
    Evidence,
    Relation,
    RelationAnchor,
    ReviewRef,
    claim_content_digest,
    claim_version,
)
from .review import REVIEW_LIMITATIONS, record_review
from .store import dumps_graph, load_evidence_versions, load_graph, read_sources, write_graph
from .validation import (
    EVIDENCE_STATES,
    PREMISE_ROLE,
    REVIEW_KIND,
    REVIEW_STATES,
    REVIEWER_ACTOR_TYPES,
    VERDICT_STATUS,
    VERDICTS,
    ClaimAssessment,
    EvidenceState,
    ReviewState,
    UpstreamIssue,
    assess_claims,
    check_arguments,
    current_versions,
    lookup_version,
    premise_bindings,
    premise_sources,
)

__all__ = [
    "ATTR_CLAIMS", "ATTR_REF", "ATTR_RELATIONS", "ATTR_STATE", "CLAIM_KINDS", "DEFAULT_GRAPH_NAME",
    "DEPENDENCE_RELATION_TYPES", "EVIDENCE_REF_KINDS", "EVIDENCE_ROLES", "EVIDENCE_STATES", "PREMISE_ROLE", "RELATION_TYPES",
    "REVIEWER_ACTOR_TYPES", "REVIEW_KIND", "REVIEW_LIMITATIONS", "REVIEW_STATES", "SCHEMA",
    "SYMMETRIC_RELATION_TYPES", "TEXT_SOURCE_RELATION_TYPES", "VERDICTS", "VERDICT_STATUS",
    "AffectedClaim", "Anchor", "ArgumentGraph", "BlockResolution", "Claim", "ClaimAssessment",
    "ConnectiveLocation", "Evidence", "EvidenceState", "ImpactStep", "Relation", "RelationAnchor", "ReviewRef",
    "ReviewState", "UpstreamIssue",
    "annotate_document", "assess_claims", "block_anchor_digest", "block_text", "check_arguments", "claim_content_digest", "claim_state",
    "claim_version", "claims_affected_by", "current_versions", "dumps_graph", "load_evidence_versions",
    "load_graph", "locate_connective", "lookup_version", "premise_bindings", "premise_sources", "read_sources", "record_review", "ref_affects",
    "resolve_block", "to_usage_records", "write_graph",
]
