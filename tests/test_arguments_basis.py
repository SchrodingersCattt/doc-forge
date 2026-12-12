from __future__ import annotations

from dataclasses import replace

import pytest

from docforge.api import read
from docforge.arguments import (
    Anchor, ArgumentGraph, Claim, Evidence, Relation, RelationAnchor, annotate_document, assess_claims,
    block_anchor_digest, check_arguments, record_review,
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
            "main", block="b1", quote="worsened", connective=word, block_digest=block_anchor_digest(doc.blocks[0]),
        )) for name, kind, word in (("one", "cause", "because"), ("two", "support", "because of"))),
    )
    checked = check_arguments(graph, documents={"main": doc}, strict=True)
    assert {item.code for item in checked.diagnostics} >= {"argument.anchor.ambiguous", "argument.connective.unresolved"}
    _, meta = annotate_document(doc, "main", graph)
    assert meta["resources"]["claim:a"]["anchors"][0]["state"] == "ambiguous"
    assert meta["resources"]["relation:two"]["anchor"]["state"] == "unresolved"


def test_reviewed_positional_anchor_does_not_follow_replacement_paragraph(tmp_path):
    source = tmp_path / "paper.md"
    source.write_text("The sample improved.\n", encoding="utf-8")
    document = read(source).document
    block_digest = block_anchor_digest(document.blocks[0])
    anchor = Anchor("main", block="b1", quote="The sample", block_digest=block_digest)
    graph = ArgumentGraph((Claim("a", "Improved.", "result", anchors=(anchor,)),))
    graph = record_review(graph, "a", actor=Actor("human", "reader"), verdict="accepted", evidence_versions={},
                          root=tmp_path, relative_path="accepted.json")
    assert check_arguments(graph, documents={"main": document}, receipts_root=tmp_path, strict=True).ok

    source.write_text("The sample worsened.\n", encoding="utf-8")
    changed = read(source).document
    check = check_arguments(graph, documents={"main": changed}, receipts_root=tmp_path, strict=True)
    assert [(item.code, item.details["reason"]) for item in check.diagnostics] == [("argument.anchor.unresolved", "content")]
    projected, metadata = annotate_document(changed, "main", graph, receipts_root=tmp_path)
    assert projected is changed
    assert metadata["resources"]["claim:a"]["anchors"][0]["state"] == "unresolved"

    updated_anchor = replace(anchor, block_digest=block_anchor_digest(changed.blocks[0]))
    repinned = graph.replace_claim(replace(graph.claim("a"), anchors=(updated_anchor,)))
    check = check_arguments(repinned, documents={"main": changed}, receipts_root=tmp_path, strict=True)
    assert [item.code for item in check.diagnostics] == ["argument.review.stale"]
    _, metadata = annotate_document(changed, "main", repinned, receipts_root=tmp_path)
    assert metadata["resources"]["claim:a"]["anchors"][0]["state"] == "resolved"
    assert metadata["resources"]["claim:a"]["review"]["state"] == "stale"

    corrected = repinned.replace_claim(replace(repinned.claim("a"), statement="Worsened."))
    refreshed = record_review(corrected, "a", actor=Actor("human", "reader"), verdict="accepted",
                              evidence_versions={}, root=tmp_path, relative_path="accepted-new.json")
    assert check_arguments(refreshed, documents={"main": changed}, receipts_root=tmp_path, strict=True).ok

    legacy = graph.replace_claim(replace(graph.claim("a"), anchors=(replace(anchor, block_digest=""),)))
    check = check_arguments(legacy, documents={"main": changed}, receipts_root=tmp_path, strict=True)
    assert {(item.severity, item.code) for item in check.diagnostics} == {
        ("error", "argument.anchor.unpinned"), ("error", "argument.review.stale"),
    }
    assert annotate_document(changed, "main", legacy)[0] is changed


def test_review_follows_explicit_relocation_of_identical_guarded_block(tmp_path):
    source = tmp_path / "paper.md"
    source.write_text("The sample improved.\n", encoding="utf-8")
    document = read(source).document
    old_block = document.blocks[0]
    anchor = Anchor("main", block=old_block.id, block_digest=block_anchor_digest(old_block))
    graph = ArgumentGraph((Claim("a", "Improved.", "result", anchors=(anchor,)),))
    graph = record_review(graph, "a", actor=Actor("human", "reader"), verdict="accepted", evidence_versions={},
                          root=tmp_path, relative_path="accepted.json")

    source.write_text("A new opening paragraph.\n\nThe sample improved.\n", encoding="utf-8")
    shifted = read(source).document
    relocated_block = shifted.blocks[1]
    assert relocated_block.id != old_block.id
    assert block_anchor_digest(relocated_block) == anchor.block_digest
    relocated = replace(anchor, block=relocated_block.id)
    graph = graph.replace_claim(replace(graph.claim("a"), anchors=(relocated,)))
    assert check_arguments(graph, documents={"main": shifted}, receipts_root=tmp_path, strict=True).ok


def test_explicit_stable_block_id_resolves_without_content_pin():
    block = BlockNode("observed-improvement", "paragraph", inlines=(InlineNode("text", text="The sample improved again."),))
    document = SemanticDocument(blocks=(block,))
    graph = ArgumentGraph((Claim("a", "Improved.", "result", anchors=(Anchor("main", block=block.id),)),))
    assert annotate_document(document, "main", graph)[0].blocks[0].attr("df-ref") == "claim:a"


@pytest.mark.parametrize("middle_relations", [
    (Relation("back", "support", "a", source="b"),),
    (Relation("first", "support", "a", source="c"), Relation("second", "inference", "c", source="b")),
])
def test_argument_graph_rejects_mixed_circular_evidence_pins(middle_relations):
    claims = (Claim("a", "A.", "result"), Claim("b", "B.", "result", evidence=(Evidence("claim:a", "supports"),)),
              Claim("c", "C.", "result"))
    with pytest.raises(ValueError, match=r"claim evidence pin creates a cycle with dependence relations: b -> a -> (c -> )?b"):
        ArgumentGraph(claims, middle_relations)
    ArgumentGraph(claims, (Relation("aligned", "support", "b", source="a"),))
    ArgumentGraph(claims, (Relation("undirected", "association", "a", source="b"),))
