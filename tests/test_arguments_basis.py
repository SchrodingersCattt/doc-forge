from __future__ import annotations

from dataclasses import replace

import pytest

from docforge.arguments import (
    Anchor, ArgumentGraph, Claim, Evidence, Relation, RelationAnchor, annotate_document, assess_claims,
    check_arguments, record_review,
)
from docforge.contracts import Actor, digest_bytes
from docforge.semantic import BlockNode, InlineNode, SemanticDocument


def test_review_requires_the_exact_part(tmp_path):
    graph = ArgumentGraph((Claim("c", "Observed.", "observation", evidence=(Evidence("figure:f/missing", "supports"),)),))
    with pytest.raises(ValueError, match="no current version"):
        record_review(graph, "c", actor=Actor("human", "reader"), verdict="accepted", root=tmp_path,
                      relative_path="review.json", evidence_versions={"figure:f": digest_bytes(b"f")})


def test_reviews_bind_the_full_scientific_basis(tmp_path):
    graph = ArgumentGraph(
        (Claim("a", "First.", "observation", evidence=(Evidence("data:x", "supports"),)),
         Claim("b", "Second.", "result"), Claim("c", "Third.", "interpretation")),
        (Relation("one", "support", "b", source="a"), Relation("two", "support", "c", source="b"),
         Relation("when", "condition", "b", text="before sampling")),
    )
    versions = {"data:x": digest_bytes(b"first")}

    def review(graph, name):
        return record_review(graph, name, actor=Actor("human", "reader"), verdict="accepted",
                             evidence_versions=versions, root=tmp_path, relative_path=name + ".json", overwrite=True)

    for name in ("a", "b", "c"):
        graph = review(graph, name)
    for edit in (replace(graph.relations[0], type="cause"), replace(graph.relations[2], text="after sampling")):
        relations = tuple(edit if item.id == edit.id else item for item in graph.relations)
        states = assess_claims(replace(graph, relations=relations), evidence_versions=versions, receipts_root=tmp_path)
        assert states["b"].review.state == "stale" and states["b"].reassess
    versions["data:x"] = digest_bytes(b"second")
    graph = review(review(graph, "a"), "b")
    states = assess_claims(graph, evidence_versions=versions, receipts_root=tmp_path)
    assert states["b"].review.state == "current"
    assert states["c"].review.state == "stale" and states["c"].reassess


def test_strict_and_annotation_agree_on_unresolved_anchors():
    doc = SemanticDocument(blocks=(
        BlockNode("b1", "paragraph", inlines=(InlineNode("text", text="The sample worsened because of time."),)),
        BlockNode("b2", "paragraph", inlines=(InlineNode("text", text="The sample improved."),)),
    ))
    graph = ArgumentGraph(
        (Claim("a", "Improved.", "result", anchors=(Anchor("main", block="b1", quote="The sample"),)),
         Claim("b", "Cause.", "interpretation")),
        tuple(Relation(name, kind, "b", source="a", anchor=RelationAnchor(
            "main", block="b1", quote="worsened", connective=word,
        )) for name, kind, word in (("one", "cause", "because"), ("two", "support", "because of"))),
    )
    checked = check_arguments(graph, documents={"main": doc}, strict=True)
    assert {item.code for item in checked.diagnostics} >= {"argument.anchor.ambiguous", "argument.connective.unresolved"}
    _, meta = annotate_document(doc, "main", graph)
    assert meta["resources"]["claim:a"]["anchors"][0]["state"] == "ambiguous"
    assert meta["resources"]["relation:two"]["anchor"]["state"] == "unresolved"
