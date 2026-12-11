"""Which claims rest on a given piece of evidence.

The query marks candidates for reassessment.  It reads the declared graph
and changes nothing: no claim text, no assessed version, no review.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from ..contracts import ResourceRef, parse_ref
from .model import ArgumentGraph


@dataclass(frozen=True)
class ImpactStep:
    """One step of the explanation why a claim is affected.

    ``via == "evidence"``: ``claim`` cites ``cited``, which matches the
    changed reference ``changed``.  ``via == "relation"``: relation
    ``relation`` of type ``relation_type`` makes ``claim`` rest on
    ``source``.
    """

    via: str
    claim: str
    changed: str = ""
    cited: str = ""
    relation: str = ""
    relation_type: str = ""
    source: str = ""

    def to_dict(self) -> dict[str, Any]:
        if self.via == "evidence":
            return {"via": "evidence", "claim": self.claim, "changed": self.changed, "cited": self.cited}
        return {
            "via": "relation", "claim": self.claim, "relation": self.relation, "type": self.relation_type,
            "source": self.source,
        }

    def describe(self) -> str:
        if self.via == "evidence":
            return f"claim {self.claim} cites {self.cited}"
        return f"claim {self.claim} rests on claim {self.source} ({self.relation_type}, relation {self.relation})"


@dataclass(frozen=True)
class AffectedClaim:
    """A claim that is a candidate for reassessment, with the shortest path that explains why."""

    claim: str
    path: tuple[ImpactStep, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"claim": self.claim, "path": [step.to_dict() for step in self.path]}


def _parts_overlap(first: str, second: str) -> bool:
    """True when one part path equals or encloses the other (``""`` is the whole artifact)."""

    left = first.split("/") if first else []
    right = second.split("/") if second else []
    shorter = min(len(left), len(right))
    return left[:shorter] == right[:shorter]


def ref_affects(changed: ResourceRef | str, cited: ResourceRef | str) -> bool:
    """Return True when a change to *changed* touches what *cited* refers to.

    Versions are ignored.  Kind and id must be equal.  The parts must be
    equal or one must enclose the other, so a changed figure affects a cited
    panel of it and a changed panel affects a citation of the whole figure,
    but not a citation of another panel.  Selectors are opaque text: they
    match when they are equal or when either side has none.  Two different
    selectors never match, even if one location lies inside the other.
    """

    changed, cited = parse_ref(changed), parse_ref(cited)
    if (changed.kind, changed.id) != (cited.kind, cited.id):
        return False
    if not _parts_overlap(changed.part, cited.part):
        return False
    return not changed.selector or not cited.selector or changed.selector == cited.selector


def _dependents(graph: ArgumentGraph, claim_id: str) -> list[ImpactStep]:
    """Claims that rest directly on *claim_id*: through a dependence relation or by citing it."""

    steps = [
        ImpactStep("relation", relation.target, relation=relation.id, relation_type=relation.type, source=claim_id)
        for relation in graph.relations
        if relation.source == claim_id and relation.carries_dependence
    ]
    cited = f"claim:{claim_id}"
    for claim in graph.claims:
        if any(entry.ref == cited for entry in claim.evidence):
            steps.append(ImpactStep("evidence", claim.id, changed=cited, cited=cited))
    return steps


def claims_affected_by(graph: ArgumentGraph, refs: Iterable[ResourceRef | str]) -> list[AffectedClaim]:
    """Return the claims that rest on any of *refs*, each with an explaining path.

    First come the claims that cite a matching reference as evidence (see
    ``ref_affects``), in graph order.  Then, breadth first, the claims
    reached from those through relations of the dependence types
    (``support``, ``inference``, ``cause``, ``explanation``, ``condition``,
    ``assumption``; followed from source to target) and through claims cited
    as evidence.  ``association``, ``contrast`` and ``contradiction`` are not
    followed.  A ``claim:<id>`` reference asks what rests on that claim; the
    claim itself is not listed.  Each claim appears once, with the first
    (shortest) path found.

    A malformed reference and a reference to a claim the graph does not hold
    raise ``ValueError``.
    """

    if isinstance(refs, (str, ResourceRef)):
        refs = [refs]
    changed = [parse_ref(ref).unpinned() for ref in refs]
    found: dict[str, AffectedClaim] = {}
    origins: set[str] = set()
    queue: list[AffectedClaim] = []

    def visit(step: ImpactStep, path: tuple[ImpactStep, ...], *, cites_changed: bool = False) -> None:
        # A claim named in the query is not reported as resting on itself,
        # but it is reported when it cites another changed reference.
        if step.claim in found or (step.claim in origins and not cites_changed):
            return
        found[step.claim] = AffectedClaim(step.claim, path + (step,))
        queue.append(found[step.claim])

    for ref in changed:
        if ref.kind == "claim":
            if ref.part or ref.selector:
                raise ValueError(f"a claim is referenced whole, without a part or selector: {ref}")
            graph.claim(ref.id)
            origins.add(ref.id)
    for ref in changed:
        if ref.kind == "claim":
            for step in _dependents(graph, ref.id):
                visit(step, ())
            continue
        for claim in graph.claims:
            for entry in claim.evidence:
                if ref_affects(ref, entry.ref):
                    visit(ImpactStep("evidence", claim.id, changed=str(ref), cited=entry.ref), (), cites_changed=True)
                    break
    index = 0
    while index < len(queue):
        current = queue[index]
        index += 1
        for step in _dependents(graph, current.claim):
            visit(step, current.path)
    return queue


def to_usage_records(graph: ArgumentGraph) -> list[dict[str, Any]]:
    """Return the graph's dependency edges as plain ``{"consumer", "uses"}`` records.

    One record per claim that depends on something, in graph order:
    ``consumer`` is ``claim:<id>`` and ``uses`` lists the unversioned
    evidence references the claim cites, followed by ``claim:<source>`` for
    every dependence relation that targets it.  Entries are not repeated.
    """

    records: list[dict[str, Any]] = []
    for claim in graph.claims:
        uses = [entry.ref for entry in claim.evidence]
        uses.extend(
            f"claim:{relation.source}" for relation in graph.relations
            if relation.target == claim.id and relation.source and relation.carries_dependence
        )
        if uses:
            records.append({"consumer": f"claim:{claim.id}", "uses": list(dict.fromkeys(uses))})
    return records


__all__ = ["AffectedClaim", "ImpactStep", "claims_affected_by", "ref_affects", "to_usage_records"]
