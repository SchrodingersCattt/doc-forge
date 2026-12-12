"""Argument graph: explicit claims, their evidence and typed relations.

The graph is a sidecar written by the author.  Nothing in it is extracted
from prose: a claim exists because someone declared it, and a relation
between two claims exists because someone declared it.  A connective word in
the text ("therefore", "because") can be named as the place where a relation
is shown, but the word does not create the relation and its absence does not
remove one.

The document tree stays the canonical wording.  A claim's ``statement`` is a
short restatement for inspection, and its anchors point at existing
``SemanticDocument`` blocks; they never hold character offsets.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping

from ..contracts import Digest, ResourceRef, digest_json, parse_digest, portable_path, validate_id


SCHEMA = "docforge.arguments.v1"
DEFAULT_GRAPH_NAME = "docforge.arguments.json"

# Suggested claim kinds.  The field is open: any logical id is accepted, so a
# project can add its own kinds without a change here.
CLAIM_KINDS = ("observation", "result", "interpretation", "mechanism", "limitation")

EVIDENCE_ROLES = ("supports", "qualifies", "contradicts", "context")
# What a claim may cite.  A figure panel is a ``figure`` reference with a part.
EVIDENCE_REF_KINDS = ("data", "figure", "claim", "receipt")

RELATION_TYPES = (
    "support", "inference", "cause", "explanation", "association", "contrast", "contradiction", "condition",
    "assumption",
)
# Relations read "the target rests on the source".  Impact follows them from
# source to target.  The other three types state no dependence.
DEPENDENCE_RELATION_TYPES = ("support", "inference", "cause", "explanation", "condition", "assumption")
SYMMETRIC_RELATION_TYPES = ("association", "contrast", "contradiction")
# For these two the source may be free text instead of a claim.
TEXT_SOURCE_RELATION_TYPES = ("condition", "assumption")

_ANCHOR_FIELDS = frozenset({"document", "block", "label", "quote", "block_digest"})
_RELATION_ANCHOR_FIELDS = _ANCHOR_FIELDS | {"connective", "occurrence", "of"}
_EVIDENCE_FIELDS = frozenset({"ref", "role", "version"})
_REVIEW_FIELDS = frozenset({"path", "digest"})
_CLAIM_FIELDS = frozenset({
    "id", "statement", "kind", "scope", "assumptions", "limitations", "anchors", "evidence", "review",
})
_RELATION_FIELDS = frozenset({"id", "type", "source", "target", "text", "anchor", "note"})
_GRAPH_FIELDS = frozenset({"schema", "claims", "relations"})


def _text(value: object, *, label: str, allow_blank: bool = True) -> str:
    """Validate free text: a string that can be encoded as UTF-8, optionally non-blank."""

    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string, got {type(value).__name__}")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError(f"{label} contains text that cannot be encoded as UTF-8") from exc
    if not allow_blank and not value.strip():
        raise ValueError(f"{label} must not be empty")
    return value


def _line(value: object, *, label: str) -> str:
    """Validate a short handle: one non-empty line without surrounding whitespace."""

    _text(value, label=label, allow_blank=False)
    assert isinstance(value, str)
    if value != value.strip() or "\n" in value or "\r" in value:
        raise ValueError(f"{label} must be one line without surrounding whitespace: {value!r}")
    return value


def _record(value: object, *, label: str, allowed: frozenset[str], required: tuple[str, ...] = ()) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping, got {type(value).__name__}")
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ValueError(f"{label} has unknown field(s): {', '.join(unknown)}")
    missing = [name for name in required if name not in value]
    if missing:
        raise ValueError(f"{label} is missing field(s): {', '.join(missing)}")
    return value


def _items(value: object, *, label: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list, got {type(value).__name__}")
    return tuple(value)


def _validate_anchor(anchor: "Anchor | RelationAnchor") -> None:
    validate_id(anchor.document, label="anchor document id")
    for name in ("block", "label", "quote", "block_digest"):
        if not isinstance(getattr(anchor, name), str):
            raise ValueError(f"anchor {name} in document {anchor.document!r} must be a string")
    if bool(anchor.block) == bool(anchor.label):
        raise ValueError(
            f"anchor in document {anchor.document!r} needs exactly one of 'block' (a block id) and "
            "'label' (a label written in the source)"
        )
    if anchor.block:
        _line(anchor.block, label=f"anchor block in document {anchor.document!r}")
    else:
        _line(anchor.label, label=f"anchor label in document {anchor.document!r}")
    if anchor.quote:
        _text(anchor.quote, label=f"anchor quote in document {anchor.document!r}", allow_blank=False)
    if anchor.block_digest:
        if not anchor.block:
            raise ValueError("anchor block_digest requires a block id")
        parse_digest(anchor.block_digest, label=f"digest of {anchor.target} in document {anchor.document!r}")


def _anchor_dict(anchor: "Anchor | RelationAnchor") -> dict[str, Any]:
    payload: dict[str, Any] = {"document": anchor.document}
    if anchor.block:
        payload["block"] = anchor.block
    else:
        payload["label"] = anchor.label
    if anchor.quote:
        payload["quote"] = anchor.quote
    if anchor.block_digest:
        payload["block_digest"] = anchor.block_digest
    return payload


@dataclass(frozen=True)
class Anchor:
    """Where a claim appears: one block of one document.

    ``block`` is a ``SemanticDocument`` block id.  ``label`` is the
    alternative: a label written in the source (``\\label{...}``), which
    resolves to the block that holds it.  Exactly one of the two is given.

    ``quote`` is an optional excerpt used to check the anchor and suggest
    candidate blocks. For positional ids (such as ``b1``), ``block_digest``
    verifies the complete block independently of its position.
    """

    document: str
    block: str = ""
    label: str = ""
    quote: str = ""
    block_digest: str = ""

    def __post_init__(self) -> None:
        _validate_anchor(self)

    @property
    def target(self) -> str:
        """``block <id>`` or ``label <name>``, for messages."""

        return f"block {self.block}" if self.block else f"label {self.label}"

    def to_dict(self) -> dict[str, Any]:
        return _anchor_dict(self)

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Anchor":
        value = _record(value, label="anchor", allowed=_ANCHOR_FIELDS, required=("document",))
        return cls(
            document=value["document"], block=value.get("block", ""), label=value.get("label", ""),
            quote=value.get("quote", ""), block_digest=value.get("block_digest", ""),
        )


@dataclass(frozen=True)
class RelationAnchor:
    """The word or phrase in a block where a relation is shown to the reader.

    ``connective`` must occur in the block's own text as a whole word,
    compared without regard to case.  The anchor also fixes how many times it
    occurs: once when ``occurrence`` is absent, otherwise ``of`` times with
    ``occurrence`` (counted from 1) naming the one that is meant.  When the
    block later holds a different number of occurrences the anchor is
    reported as ambiguous; an index into changed text is not trusted.
    """

    document: str
    connective: str
    block: str = ""
    label: str = ""
    quote: str = ""
    occurrence: int | None = None
    of: int | None = None
    block_digest: str = ""

    def __post_init__(self) -> None:
        _validate_anchor(self)
        where = f"relation anchor in document {self.document!r}"
        _line(self.connective, label=f"connective of {where}")
        if (self.occurrence is None) != (self.of is None):
            raise ValueError(
                f"{where}: 'occurrence' and 'of' are given together (which occurrence, out of how many)"
            )
        if self.occurrence is not None:
            for name in ("occurrence", "of"):
                number = getattr(self, name)
                if isinstance(number, bool) or not isinstance(number, int) or number < 1:
                    raise ValueError(f"{where}: {name!r} must be a positive integer, got {number!r}")
            assert self.of is not None
            if self.occurrence > self.of:
                raise ValueError(f"{where}: occurrence {self.occurrence} is larger than 'of' {self.of}")

    @property
    def target(self) -> str:
        return f"block {self.block}" if self.block else f"label {self.label}"

    def to_dict(self) -> dict[str, Any]:
        payload = _anchor_dict(self)
        payload["connective"] = self.connective
        if self.occurrence is not None:
            payload["occurrence"] = self.occurrence
            payload["of"] = self.of
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "RelationAnchor":
        value = _record(
            value, label="relation anchor", allowed=_RELATION_ANCHOR_FIELDS, required=("document", "connective"),
        )
        return cls(
            document=value["document"], connective=value["connective"], block=value.get("block", ""),
            label=value.get("label", ""), quote=value.get("quote", ""), occurrence=value.get("occurrence"),
            of=value.get("of"), block_digest=value.get("block_digest", ""),
        )


@dataclass(frozen=True)
class Evidence:
    """One thing a claim cites, and the version of it that was last assessed.

    ``ref`` is ``ResourceRef`` text of kind ``data``, ``figure`` (a panel is
    ``figure:<id>/<panel>``), ``claim`` or ``receipt``.  It carries no
    ``@version``: the assessed version lives in ``version`` so there is one
    place to read and update.  ``version`` is empty while nobody has assessed
    the evidence.  ``role`` says how the author uses the evidence; it is a
    declaration, not a computed result.
    """

    ref: str
    role: str
    version: Digest = ""

    def __post_init__(self) -> None:
        try:
            ref = ResourceRef.parse(self.ref)
        except ValueError as exc:
            raise ValueError(f"malformed evidence reference: {exc}") from exc
        if ref.kind not in EVIDENCE_REF_KINDS:
            raise ValueError(
                f"evidence reference {self.ref!r} has kind {ref.kind!r}; evidence is one of "
                f"{', '.join(EVIDENCE_REF_KINDS)}"
            )
        if ref.version:
            raise ValueError(
                f"evidence reference {self.ref!r} must not carry '@version'; record the assessed version in 'version'"
            )
        if ref.kind == "claim" and (ref.part or ref.selector):
            raise ValueError(f"evidence reference {self.ref!r}: a claim is cited whole, without a part or selector")
        if self.role not in EVIDENCE_ROLES:
            raise ValueError(
                f"evidence {self.ref!r} has unknown role {self.role!r} (known: {', '.join(EVIDENCE_ROLES)})"
            )
        if self.version is None:
            object.__setattr__(self, "version", "")
        if self.version:
            parse_digest(self.version, label=f"assessed version of evidence {self.ref!r}")

    def to_dict(self) -> dict[str, Any]:
        return {"ref": self.ref, "role": self.role, "version": self.version or None}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Evidence":
        value = _record(value, label="evidence", allowed=_EVIDENCE_FIELDS, required=("ref", "role"))
        return cls(ref=value["ref"], role=value["role"], version=value.get("version") or "")


@dataclass(frozen=True)
class ReviewRef:
    """Pointer from a claim to its review receipt.

    ``path`` is relative to the receipts root.  ``digest`` is the digest of
    that receipt, so a receipt file that is replaced by another valid receipt
    no longer matches the graph.
    """

    path: str
    digest: Digest

    def __post_init__(self) -> None:
        if not isinstance(self.path, str):
            raise ValueError(f"review receipt path must be a string, got {type(self.path).__name__}")
        object.__setattr__(self, "path", portable_path(self.path, label="review receipt path"))
        parse_digest(self.digest, label=f"digest of review receipt {self.path}")

    def to_dict(self) -> dict[str, str]:
        return {"path": self.path, "digest": self.digest}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ReviewRef":
        value = _record(value, label="review", allowed=_REVIEW_FIELDS, required=("path", "digest"))
        return cls(path=value["path"], digest=value["digest"])


@dataclass(frozen=True)
class Claim:
    """A statement the author stands behind, with its scope and what it rests on."""

    id: str
    statement: str
    kind: str
    scope: str = ""
    assumptions: tuple[str, ...] = ()
    limitations: tuple[str, ...] = ()
    anchors: tuple[Anchor, ...] = ()
    evidence: tuple[Evidence, ...] = ()
    review: ReviewRef | None = None

    def __post_init__(self) -> None:
        validate_id(self.id, label="claim id")
        label = f"claim {self.id}"
        _text(self.statement, label=f"{label}: statement", allow_blank=False)
        validate_id(self.kind, label=f"{label}: kind")
        _text(self.scope, label=f"{label}: scope")
        for name in ("assumptions", "limitations"):
            entries = _items(getattr(self, name), label=f"{label}: {name}")
            for entry in entries:
                _text(entry, label=f"{label}: entry of {name}", allow_blank=False)
            object.__setattr__(self, name, entries)
        anchors = _items(self.anchors, label=f"{label}: anchors")
        seen_anchors: set[tuple[str, str, str]] = set()
        for anchor in anchors:
            if not isinstance(anchor, Anchor):
                raise ValueError(f"{label}: anchors must be Anchor objects, got {type(anchor).__name__}")
            key = (anchor.document, anchor.block, anchor.label)
            if key in seen_anchors:
                raise ValueError(f"{label}: {anchor.target} of document {anchor.document} is anchored twice")
            seen_anchors.add(key)
        object.__setattr__(self, "anchors", anchors)
        evidence = _items(self.evidence, label=f"{label}: evidence")
        seen_refs: set[str] = set()
        for entry in evidence:
            if not isinstance(entry, Evidence):
                raise ValueError(f"{label}: evidence must be Evidence objects, got {type(entry).__name__}")
            if entry.ref in seen_refs:
                raise ValueError(f"{label}: evidence {entry.ref} is cited twice")
            if entry.ref == f"claim:{self.id}":
                raise ValueError(f"{label}: a claim cannot cite itself as evidence")
            seen_refs.add(entry.ref)
        object.__setattr__(self, "evidence", evidence)
        if self.review is not None and not isinstance(self.review, ReviewRef):
            raise ValueError(f"{label}: review must be a ReviewRef, got {type(self.review).__name__}")

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": self.id, "kind": self.kind, "statement": self.statement}
        if self.scope:
            payload["scope"] = self.scope
        if self.assumptions:
            payload["assumptions"] = list(self.assumptions)
        if self.limitations:
            payload["limitations"] = list(self.limitations)
        if self.anchors:
            payload["anchors"] = [anchor.to_dict() for anchor in self.anchors]
        if self.evidence:
            payload["evidence"] = [entry.to_dict() for entry in self.evidence]
        if self.review is not None:
            payload["review"] = self.review.to_dict()
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Claim":
        value = _record(value, label="claim", allowed=_CLAIM_FIELDS, required=("id", "statement", "kind"))
        label = f"claim {value['id']!r}"
        try:
            anchors = tuple(Anchor.from_dict(item) for item in _items(value.get("anchors", ()), label="anchors"))
            evidence = tuple(Evidence.from_dict(item) for item in _items(value.get("evidence", ()), label="evidence"))
            review = ReviewRef.from_dict(value["review"]) if value.get("review") is not None else None
        except ValueError as exc:
            raise ValueError(f"{label}: {exc}") from exc
        return cls(
            id=value["id"], statement=value["statement"], kind=value["kind"], scope=value.get("scope", ""),
            assumptions=_items(value.get("assumptions", ()), label=f"{label}: assumptions"),
            limitations=_items(value.get("limitations", ()), label=f"{label}: limitations"),
            anchors=anchors, evidence=evidence, review=review,
        )


@dataclass(frozen=True)
class Relation:
    """A declared, typed relation between two claims.

    Read every relation as "``source`` <type> ``target``": the source
    supports the target, the target is inferred from the source, the source
    is stated as the cause or the explanation of the target, the target holds
    under the condition or assumption given by the source.  For ``condition``
    and ``assumption`` the source may be free ``text`` instead of a claim.
    ``association``, ``contrast`` and ``contradiction`` have no direction.

    The type is the author's statement.  Nothing here checks that a ``cause``
    relation describes a real cause.
    """

    id: str
    type: str
    target: str
    source: str = ""
    text: str = ""
    anchor: RelationAnchor | None = None
    note: str = ""

    def __post_init__(self) -> None:
        validate_id(self.id, label="relation id")
        label = f"relation {self.id}"
        if self.type not in RELATION_TYPES:
            raise ValueError(f"{label}: unknown relation type {self.type!r} (known: {', '.join(RELATION_TYPES)})")
        validate_id(self.target, label=f"{label}: target claim id")
        _text(self.text, label=f"{label}: text")
        _text(self.note, label=f"{label}: note")
        if not isinstance(self.source, str):
            raise ValueError(f"{label}: source must be a string, got {type(self.source).__name__}")
        if self.type in TEXT_SOURCE_RELATION_TYPES:
            if bool(self.source) == bool(self.text.strip()):
                raise ValueError(f"{label}: a {self.type} relation needs exactly one of 'source' (a claim id) and 'text'")
        elif self.text:
            raise ValueError(f"{label}: 'text' is only allowed for {' and '.join(TEXT_SOURCE_RELATION_TYPES)} relations")
        elif not self.source:
            raise ValueError(f"{label}: a {self.type} relation needs a 'source' claim id")
        if self.source:
            validate_id(self.source, label=f"{label}: source claim id")
            if self.source == self.target:
                raise ValueError(f"{label}: source and target are the same claim ({self.source})")
        if self.anchor is not None and not isinstance(self.anchor, RelationAnchor):
            raise ValueError(f"{label}: anchor must be a RelationAnchor, got {type(self.anchor).__name__}")

    @property
    def carries_dependence(self) -> bool:
        """True when a change to the source makes the target a candidate for reassessment."""

        return self.type in DEPENDENCE_RELATION_TYPES

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": self.id, "type": self.type}
        if self.source:
            payload["source"] = self.source
        if self.text:
            payload["text"] = self.text
        payload["target"] = self.target
        if self.anchor is not None:
            payload["anchor"] = self.anchor.to_dict()
        if self.note:
            payload["note"] = self.note
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Relation":
        value = _record(value, label="relation", allowed=_RELATION_FIELDS, required=("id", "type", "target"))
        try:
            anchor = RelationAnchor.from_dict(value["anchor"]) if value.get("anchor") is not None else None
        except ValueError as exc:
            raise ValueError(f"relation {value['id']!r}: {exc}") from exc
        return cls(
            id=value["id"], type=value["type"], target=value["target"], source=value.get("source", ""),
            text=value.get("text", ""), anchor=anchor, note=value.get("note", ""),
        )


def _evidence_cycle(claims: Mapping[str, Claim]) -> tuple[str, ...]:
    """Return one cycle of claims citing each other as evidence, or ``()``."""

    cited = {
        claim.id: [entry.ref.split(":", 1)[1] for entry in claim.evidence if entry.ref.startswith("claim:")]
        for claim in claims.values()
    }
    done: set[str] = set()
    for start in cited:
        if start in done:
            continue
        # Iterative depth-first walk; ``trail`` is the path from ``start``.
        trail: list[str] = [start]
        pending: list[list[str]] = [list(cited[start])]
        while trail:
            if not pending[-1]:
                done.add(trail.pop())
                pending.pop()
                continue
            following = pending[-1].pop(0)
            if following in trail:
                return tuple(trail[trail.index(following):]) + (following,)
            if following in done:
                continue
            trail.append(following)
            pending.append(list(cited[following]))
    return ()


def _circular_evidence_pin(claims: Mapping[str, Claim], relations: tuple[Relation, ...]) -> tuple[str, ...]:
    """Return a cycle involving an explicit evidence pin and a dependence relation."""

    citations = {
        claim.id: [entry.ref[6:] for entry in claim.evidence if entry.ref.startswith("claim:")]
        for claim in claims.values()
    }
    dependencies = {claim: list(cited) for claim, cited in citations.items()}
    for relation in relations:
        if relation.carries_dependence and relation.source:
            dependencies[relation.target].append(relation.source)
    for dependent, cited in citations.items():
        for source in cited:
            trail: dict[str, str | None] = {source: None}
            pending = [source]
            while pending:
                current = pending.pop()
                if current == dependent:
                    path = [current]
                    previous = trail[current]
                    while previous is not None:
                        path.append(previous)
                        previous = trail[previous]
                    return (dependent, *reversed(path))
                for following in dependencies[current]:
                    if following not in trail:
                        trail[following] = current
                        pending.append(following)
    return ()


@dataclass(frozen=True)
class ArgumentGraph:
    """A ``docforge.arguments.v1`` graph: claims and the relations between them.

    Construction validates the whole graph and raises ``ValueError`` naming
    the offending id.  The order of claims and relations is kept: it decides
    which claim a block's ``df-ref`` names when several claims share a block.
    """

    claims: tuple[Claim, ...] = ()
    relations: tuple[Relation, ...] = ()

    def __post_init__(self) -> None:
        claims = _items(self.claims, label="argument graph claims")
        relations = _items(self.relations, label="argument graph relations")
        object.__setattr__(self, "claims", claims)
        object.__setattr__(self, "relations", relations)
        by_id: dict[str, Claim] = {}
        for claim in claims:
            if not isinstance(claim, Claim):
                raise ValueError(f"argument graph claims must be Claim objects, got {type(claim).__name__}")
            if claim.id in by_id:
                raise ValueError(f"duplicate claim id: {claim.id}")
            by_id[claim.id] = claim
        for claim in claims:
            for entry in claim.evidence:
                if entry.ref.startswith("claim:") and entry.ref.split(":", 1)[1] not in by_id:
                    raise ValueError(f"claim {claim.id}: evidence {entry.ref} names an unknown claim")
        cycle = _evidence_cycle(by_id)
        if cycle:
            raise ValueError(f"claims cite each other as evidence in a cycle: {' -> '.join(cycle)}")
        relation_ids: set[str] = set()
        directed: dict[tuple[str, str, str, str], str] = {}
        undirected: dict[frozenset[str], list[Relation]] = {}
        for relation in relations:
            if not isinstance(relation, Relation):
                raise ValueError(f"argument graph relations must be Relation objects, got {type(relation).__name__}")
            if relation.id in relation_ids:
                raise ValueError(f"duplicate relation id: {relation.id}")
            relation_ids.add(relation.id)
            for end in ("source", "target"):
                claim_id = getattr(relation, end)
                if claim_id and claim_id not in by_id:
                    raise ValueError(f"relation {relation.id}: {end} names an unknown claim: {claim_id}")
            if relation.type in SYMMETRIC_RELATION_TYPES:
                pair = frozenset({relation.source, relation.target})
                for earlier in undirected.setdefault(pair, []):
                    between = " and ".join(sorted(pair))
                    if earlier.type == relation.type:
                        raise ValueError(
                            f"relation {relation.id}: {relation.type} between {between} is already declared by "
                            f"relation {earlier.id}"
                        )
                    if {earlier.type, relation.type} == {"contrast", "contradiction"}:
                        raise ValueError(
                            f"relation {relation.id}: {between} are declared a {relation.type} here and a "
                            f"{earlier.type} by relation {earlier.id}; keep one"
                        )
                undirected[pair].append(relation)
            else:
                key = (relation.type, relation.source, relation.text, relation.target)
                if key in directed:
                    raise ValueError(f"relation {relation.id}: repeats relation {directed[key]}")
                directed[key] = relation.id
        circular_pin = _circular_evidence_pin(by_id, relations)
        if circular_pin:
            raise ValueError(f"claim evidence pin creates a cycle with dependence relations: {' -> '.join(circular_pin)}")

    def claim(self, claim_id: str) -> Claim:
        """Return the claim with *claim_id*; raise ``ValueError`` when there is none."""

        for claim in self.claims:
            if claim.id == claim_id:
                return claim
        raise ValueError(f"unknown claim id: {claim_id}")

    def relation(self, relation_id: str) -> Relation:
        """Return the relation with *relation_id*; raise ``ValueError`` when there is none."""

        for relation in self.relations:
            if relation.id == relation_id:
                return relation
        raise ValueError(f"unknown relation id: {relation_id}")

    def replace_claim(self, claim: Claim) -> "ArgumentGraph":
        """Return a graph in which the claim with the same id is replaced by *claim*."""

        self.claim(claim.id)
        return replace(self, claims=tuple(claim if item.id == claim.id else item for item in self.claims))

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": SCHEMA,
            "claims": [claim.to_dict() for claim in self.claims],
            "relations": [relation.to_dict() for relation in self.relations],
        }

    @property
    def digest(self) -> Digest:
        """Digest of the canonical JSON of ``to_dict()``."""

        return digest_json(self.to_dict())

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ArgumentGraph":
        """Rebuild a graph from its serialized form.

        An unknown schema, unknown or missing fields, wrong types and every
        rule the constructors enforce raise ``ValueError``.
        """

        value = _record(value, label="argument graph", allowed=_GRAPH_FIELDS, required=("schema",))
        if value["schema"] != SCHEMA:
            raise ValueError(f"unsupported argument graph schema: {value['schema']!r} (expected {SCHEMA})")
        return cls(
            claims=tuple(Claim.from_dict(item) for item in _items(value.get("claims", ()), label="claims")),
            relations=tuple(
                Relation.from_dict(item) for item in _items(value.get("relations", ()), label="relations")
            ),
        )


def claim_content_digest(claim: Claim) -> Digest:
    """Digest of what a claim says: id, statement, kind, scope, assumptions and limitations.

    Evidence, anchors and the review pointer are left out.  A review receipt
    stores this digest, so editing the statement after a review shows.
    """

    return digest_json({
        "id": claim.id, "statement": claim.statement, "kind": claim.kind, "scope": claim.scope,
        "assumptions": list(claim.assumptions), "limitations": list(claim.limitations),
    })


def claim_premises(graph: ArgumentGraph, claim_id: str) -> list[list[Any]]:
    """The dependence relations that target *claim_id*, as sorted ``[type, source, text]`` rows.

    ``source`` is a claim id or ``None``; ``text`` is the free-text source of
    a ``condition`` or ``assumption`` relation or ``None``.  Relation ids,
    anchors and notes are left out: renaming a relation changes nothing a
    claim rests on.
    """

    graph.claim(claim_id)
    rows = [
        [relation.type, relation.source or None, relation.text or None]
        for relation in graph.relations
        if relation.target == claim_id and relation.carries_dependence
    ]
    return sorted(rows, key=lambda row: [item or "" for item in row])


def scientific_basis(graph: ArgumentGraph, claim_id: str) -> list[Claim]:
    """The claim and every claim on which it depends, once, including in cycles."""
    pending = [claim_id]
    seen: dict[str, Claim] = {}
    while pending:
        current = pending.pop()
        if current in seen:
            continue
        claim = graph.claim(current)
        seen[current] = claim
        pending.extend(source for _, source, _ in claim_premises(graph, current) if source)
        pending.extend(entry.ref[6:] for entry in claim.evidence if entry.ref.startswith("claim:"))
    return [seen[key] for key in sorted(seen)]


def claim_version(graph: ArgumentGraph, claim_id: str) -> Digest:
    """Version of a claim, for the claims that cite it or rest on it.

    It covers what the claim says, the evidence versions recorded on it and
    the relations it rests on (``claim_premises``).  Reassessing a claim
    against new evidence, rewording it or giving it a new condition therefore
    changes its version, and the reviews of the claims that depend on it no
    longer match.  Anchors and the review pointer are not part of it.
    """

    basis = {}
    for claim in scientific_basis(graph, claim_id):
        evidence = sorted([entry.ref, entry.role, entry.version or None] for entry in claim.evidence)
        basis[claim.id] = {
            "content": claim_content_digest(claim), "evidence": evidence, "premises": claim_premises(graph, claim.id),
        }
    return digest_json({"claim": claim_id, "basis": basis})


__all__ = [
    "CLAIM_KINDS", "DEFAULT_GRAPH_NAME", "DEPENDENCE_RELATION_TYPES", "EVIDENCE_REF_KINDS", "EVIDENCE_ROLES",
    "RELATION_TYPES", "SCHEMA", "SYMMETRIC_RELATION_TYPES", "TEXT_SOURCE_RELATION_TYPES",
    "Anchor", "ArgumentGraph", "Claim", "Evidence", "Relation", "RelationAnchor", "ReviewRef",
    "claim_content_digest", "claim_premises", "claim_version",
]
