"""check_arguments: anchors, connectives and evidence freshness."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest

from docforge.api import read
from docforge.arguments import (
    Anchor,
    ArgumentGraph,
    Claim,
    Evidence,
    Relation,
    RelationAnchor,
    assess_claims,
    block_anchor_digest,
    check_arguments,
    lookup_version,
    read_sources,
)
from docforge.contracts import digest_bytes
from docforge.semantic import BlockNode, InlineNode, SemanticDocument

V1 = digest_bytes(b"version one")
V2 = digest_bytes(b"version two")

MARKDOWN = """# Results

The signal rises with temperature, therefore the rate is thermally activated.

However, the rate falls above 400 K; however this may be an artifact.

We *therefore* conclude nothing.

The fit is good.
"""

TEX = r"""\documentclass{article}
\begin{document}
\section{Results}
The signal rises with temperature, therefore the rate is thermally activated.\label{par:rise}

The fit is good.
\end{document}
"""


@pytest.fixture()
def documents(tmp_path: Path) -> dict[str, SemanticDocument]:
    (tmp_path / "main.md").write_text(MARKDOWN, encoding="utf-8")
    return {"main": read(tmp_path / "main.md").document}


def found(report) -> list:
    """Anchor, connective and evidence findings; the review findings every unreviewed claim gets are left out."""

    return [item for item in report.diagnostics if not item.code.startswith(("argument.review.", "argument.upstream."))]


def codes(report) -> list[tuple[str, str]]:
    return [(item.severity, item.code) for item in found(report)]


def claim(anchor: Anchor, **extra) -> Claim:
    return Claim("rise", "The signal rises.", "observation", anchors=(anchor,), **extra)


def test_markdown_blocks_are_as_the_tests_expect(documents) -> None:
    blocks = {block.id: block.plain() for block in documents["main"].walk()}
    assert blocks["b2"].startswith("The signal rises") and blocks["b3"].startswith("However")
    assert blocks["b4"] == "We therefore conclude nothing."


def test_resolved_anchor_with_quote_passes(documents) -> None:
    digest = block_anchor_digest(documents["main"].blocks[1])
    graph = ArgumentGraph((claim(Anchor("main", block="b2", quote="signal  rises\nwith", block_digest=digest)),))
    report = check_arguments(graph, documents=documents)
    assert codes(report) == []
    assert [item.code for item in report.diagnostics] == ["argument.review.missing"]


def test_bare_block_id_is_unpinned_warning_and_strict_error(documents) -> None:
    graph = ArgumentGraph((claim(Anchor("main", block="b2")),))
    assert codes(check_arguments(graph, documents=documents)) == [("warning", "argument.anchor.unpinned")]
    strict = check_arguments(graph, documents=documents, strict=True)
    assert strict.status == "fail" and codes(strict) == [("error", "argument.anchor.unpinned")]


def test_deleted_block_is_unresolved_and_never_remapped(documents) -> None:
    graph = ArgumentGraph((claim(Anchor("main", block="b9", quote="signal rises")),))
    report = check_arguments(graph, documents=documents)
    assert report.status == "fail"
    (item,) = found(report)
    assert item.code == "argument.anchor.unresolved" and item.severity == "error"
    assert item.details["reason"] == "missing" and item.details["candidates"] == ["b2"]
    assert "was not moved to another block" in item.message and "claim rise" in item.message


def test_block_id_that_now_holds_other_text_is_unresolved(documents) -> None:
    # The paragraph that was b2 when the anchor was written is now b3 (a paragraph was inserted).
    graph = ArgumentGraph((claim(Anchor("main", block="b2", quote="the rate falls above")),))
    (item,) = found(check_arguments(graph, documents=documents))
    assert item.code == "argument.anchor.unresolved" and item.details["reason"] == "quote"
    assert item.details["candidates"] == ["b3"]


def test_duplicate_block_ids_and_labels_are_ambiguous() -> None:
    def paragraph(block_id: str, text: str, label: str = "") -> BlockNode:
        inlines = [InlineNode("text", text=text)]
        if label:
            inlines.append(InlineNode("span", text=label, attrs={"label": label}))
        return BlockNode(block_id, "paragraph", inlines=tuple(inlines))

    duplicated = SemanticDocument(blocks=(paragraph("b1", "one", "x"), paragraph("b1", "two"), paragraph("b2", "three", "x")))
    graph = ArgumentGraph((
        Claim("one", "One.", "result", anchors=(Anchor("doc", block="b1", quote="one"),)),
        Claim("two", "Two.", "result", anchors=(Anchor("doc", label="x"),)),
    ))
    report = check_arguments(graph, documents={"doc": duplicated})
    assert [(item.code, item.details.get("claim"), item.details["reason"]) for item in found(report)] == [
        ("argument.anchor.ambiguous", "one", "duplicate"),
        ("argument.anchor.ambiguous", "two", "duplicate"),
    ]


def test_label_anchor_resolves_in_a_tex_source(tmp_path: Path) -> None:
    (tmp_path / "paper.tex").write_text(TEX, encoding="utf-8")
    documents = read_sources(tmp_path, {"paper": "paper.tex"})
    graph = ArgumentGraph(
        (Claim("rise", "Rises.", "observation", anchors=(Anchor("paper", label="par:rise", quote="signal rises"),)),),
        (),
    )
    assert codes(check_arguments(graph, documents=documents)) == []
    # The label marker the TeX reader keeps in the paragraph is not prose: "rise" in "par:rise" is no connective.
    claims = (Claim("rise", "Rises.", "observation"), Claim("active", "Activated.", "interpretation"))
    for connective, expected in (("rise", [("error", "argument.connective.unresolved")]), ("therefore", [])):
        anchor = RelationAnchor("paper", connective, label="par:rise", quote="signal rises")
        relations = (Relation("r1", "inference", "active", source="rise", anchor=anchor),)
        assert codes(check_arguments(ArgumentGraph(claims, relations), documents=documents)) == expected
    missing = ArgumentGraph((Claim("rise", "Rises.", "observation", anchors=(Anchor("paper", label="par:gone"),)),))
    (item,) = found(check_arguments(missing, documents=documents))
    assert item.code == "argument.anchor.unresolved" and item.details["label"] == "par:gone"


def test_document_not_supplied_is_unchecked(documents) -> None:
    graph = ArgumentGraph((claim(Anchor("other", block="b2", quote="x")),))
    assert codes(check_arguments(graph)) == [("warning", "argument.anchor.unchecked")]
    assert codes(check_arguments(graph, documents=documents, strict=True)) == [("error", "argument.anchor.unchecked")]


def relation_graph(anchor: RelationAnchor, relation_type: str = "inference") -> ArgumentGraph:
    claims = (Claim("rise", "Rises.", "observation"), Claim("active", "Activated.", "interpretation"))
    return ArgumentGraph(claims, (Relation("r1", relation_type, "active", source="rise", anchor=anchor),))


@pytest.mark.parametrize(
    ("anchor", "expected"),
    [
        (RelationAnchor("main", "Therefore", block="b2", quote="signal rises"), []),
        (RelationAnchor("main", "hence", block="b2", quote="signal rises"), [("error", "argument.connective.unresolved")]),
        (RelationAnchor("main", "however", block="b3", quote="rate falls"), [("error", "argument.connective.ambiguous")]),
        (RelationAnchor("main", "however", block="b3", quote="rate falls", occurrence=2, of=2), []),
        (
            RelationAnchor("main", "however", block="b3", quote="rate falls", occurrence=2, of=3),
            [("error", "argument.connective.ambiguous")],
        ),
        # Whole words only: "the" does not match inside "therefore".
        (RelationAnchor("main", "the", block="b4", quote="conclude"), [("error", "argument.connective.unresolved")]),
        # A phrase matches across any run of whitespace.
        (RelationAnchor("main", "rate  is", block="b2", quote="signal rises"), []),
        (RelationAnchor("main", "therefore", block="b4", quote="conclude"), [("warning", "argument.connective.formatted")]),
        (
            RelationAnchor("main", "therefore", block="b9", quote="signal rises"),
            [("error", "argument.anchor.unresolved")],
        ),
    ],
)
def test_connectives(documents, anchor: RelationAnchor, expected) -> None:
    block = next((block for block in documents["main"].walk() if block.id == anchor.block), None)
    if block is not None:
        anchor = replace(anchor, block_digest=block_anchor_digest(block))
    assert codes(check_arguments(relation_graph(anchor), documents=documents)) == expected


def test_connective_counts_are_reported(documents) -> None:
    report = check_arguments(
        relation_graph(RelationAnchor(
            "main", "however", block="b3", quote="rate falls",
            block_digest=block_anchor_digest(documents["main"].blocks[2]),
        )), documents=documents,
    )
    (item,) = found(report)
    assert item.details["count"] == 2 and "relation r1" in item.message and "'occurrence'" in item.message


def evidence_graph(version: str = V1, **extra) -> ArgumentGraph:
    return ArgumentGraph((
        Claim(
            "rise", "The signal rises with temperature.", "observation",
            evidence=(Evidence("data:series.signal#/rows/3", "supports", version),), **extra,
        ),
    ))


def test_evidence_current_then_stale_without_touching_the_claim() -> None:
    graph = evidence_graph()
    before = graph.to_dict()
    current = check_arguments(graph, evidence_versions={"data:series.signal#/rows/3": V1})
    assert [item.code for item in current.diagnostics] == ["argument.review.missing"]
    assert current.metrics["evidence"]["current"] == 1 and current.metrics["reassess"] == []

    stale = check_arguments(graph, evidence_versions={"data:series.signal#/rows/3": V2})
    assert stale.status == "warn"
    item = next(item for item in stale.diagnostics if item.code == "argument.evidence.stale")
    assert item.severity == "warning" and "candidate for reassessment" in item.message
    assert item.details["assessed"] == V1 and item.details["current"] == V2
    # Diagnostic text redacts path-like text, so the selector is left out of message and details.
    assert "<absolute-path>" not in item.message and item.details["ref"] == "data:series.signal"
    assert stale.metrics["reassess"] == ["rise"]
    assert graph.to_dict() == before and graph.claim("rise").statement == "The signal rises with temperature."
    assessment = assess_claims(graph, evidence_versions={"data:series.signal#/rows/3": V2})["rise"]
    assert assessment.reassess and assessment.evidence[0].state == "stale"
    assert assessment.evidence[0].ref == "data:series.signal#/rows/3"

    strict = check_arguments(graph, evidence_versions={"data:series.signal#/rows/3": V2}, strict=True)
    assert strict.status == "fail" and ("error", "argument.evidence.stale") in codes(strict)


def test_evidence_unassessed_and_unknown() -> None:
    assert ("warning", "argument.evidence.unassessed") in codes(
        check_arguments(evidence_graph(""), evidence_versions={"data:series.signal#/rows/3": V1})
    )
    unknown = check_arguments(evidence_graph(), evidence_versions={})
    assert ("warning", "argument.evidence.unknown") in codes(unknown)
    assert unknown.metrics["evidence"] == {"current": 0, "stale": 0, "unassessed": 0, "unknown": 1}


def test_version_lookup_requires_the_resolved_selector_or_part() -> None:
    versions = {"data:series": V1, "figure:fit/panel-a": V2}
    assert lookup_version(versions, "data:series/signal#/rows/3") == ("", "")
    assert lookup_version(versions, "figure:fit/panel-a") == (V2, "figure:fit/panel-a")
    assert lookup_version(versions, "figure:fit") == ("", "")


def test_evidence_versions_are_validated() -> None:
    graph = evidence_graph()
    with pytest.raises(ValueError, match="names a claim"):
        check_arguments(graph, evidence_versions={"claim:rise": V1})
    with pytest.raises(ValueError, match="must not carry '@version'"):
        check_arguments(graph, evidence_versions={f"data:x@{V1}": V1})
    with pytest.raises(ValueError, match="current version of data:x"):
        check_arguments(graph, evidence_versions={"data:x": "not-a-digest"})
    with pytest.raises(ValueError, match="document id"):
        check_arguments(graph, documents={"Bad Id": SemanticDocument()})


def test_cited_claim_versions_come_from_the_graph() -> None:
    base = evidence_graph()
    upstream = base.claim("rise")
    from docforge.arguments import claim_version

    downstream = Claim(
        "active", "Activated.", "interpretation",
        evidence=(Evidence("claim:rise", "supports", claim_version(base, "rise")),),
    )
    graph = ArgumentGraph((upstream, downstream))
    states = assess_claims(graph, evidence_versions={"data:series.signal#/rows/3": V1})
    assert states["active"].evidence[0].state == "current"
    reworded = graph.replace_claim(Claim(
        "rise", "The signal rises.", "observation", evidence=upstream.evidence,
    ))
    states = assess_claims(reworded, evidence_versions={"data:series.signal#/rows/3": V1})
    assert states["active"].evidence[0].state == "stale"
