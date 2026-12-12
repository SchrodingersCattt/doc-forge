"""annotate_document: df-ref attributes and connective spans on a Markdown-read document."""

from __future__ import annotations

import json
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
    annotate_document,
    block_anchor_digest,
)
from docforge.contracts import digest_bytes
from docforge.semantic import BlockNode, InlineNode, SemanticDocument

V1 = digest_bytes(b"version one")
V2 = digest_bytes(b"version two")

MARKDOWN = """# Results

The signal rises with temperature, therefore the rate is thermally activated.

However, the rate falls above 400 K; however this may be an artifact.

We *therefore* conclude nothing.

- a list item that nobody anchors
"""


@pytest.fixture()
def document(tmp_path: Path) -> SemanticDocument:
    (tmp_path / "main.md").write_text(MARKDOWN, encoding="utf-8")
    return read(tmp_path / "main.md").document


def graph(document: SemanticDocument) -> ArgumentGraph:
    digests = {block.id: block_anchor_digest(block) for block in document.walk()}
    return ArgumentGraph(
        (
            Claim(
                "rise", "The signal rises.", "observation",
                anchors=(Anchor("main", block="b2", quote="signal rises", block_digest=digests["b2"]),),
                evidence=(Evidence("data:series", "supports", V1),),
            ),
            Claim("active", "Activated.", "interpretation", anchors=(Anchor("main", block="b2", quote="activated", block_digest=digests["b2"]),)),
            Claim("gone", "Was deleted.", "result", anchors=(Anchor("main", block="b9", quote="signal rises"),)),
            Claim("falls", "Falls.", "observation", anchors=(Anchor("other", block="b3", block_digest=digests["b3"]),)),
        ),
        (
            Relation("r1", "inference", "active", source="rise",
                     anchor=RelationAnchor("main", "therefore", block="b2", quote="signal rises", block_digest=digests["b2"])),
            Relation("r2", "explanation", "active", source="rise",
                     anchor=RelationAnchor("main", "THEREFORE", block="b2", quote="signal rises", block_digest=digests["b2"])),
            Relation("r3", "contrast", "falls", source="rise",
                     anchor=RelationAnchor("main", "however", block="b3", quote="rate falls", block_digest=digests["b3"], occurrence=2, of=2)),
            Relation("r4", "support", "falls", source="active",
                     anchor=RelationAnchor("main", "therefore", block="b4", quote="conclude", block_digest=digests["b4"])),
            Relation("r5", "association", "gone", source="falls",
                     anchor=RelationAnchor("main", "however", block="b3", quote="rate falls", block_digest=digests["b3"])),
        ),
    )


def by_id(document: SemanticDocument) -> dict[str, BlockNode]:
    return {block.id: block for block in document.walk()}


def test_annotation_sets_expected_attrs_and_changes_nothing_else(document: SemanticDocument) -> None:
    annotated, metadata = annotate_document(document, "main", graph(document), evidence_versions={"data:series": V2})
    before, after = by_id(document), by_id(annotated)
    assert list(before) == list(after)
    for block_id in before:
        assert before[block_id].plain() == after[block_id].plain()
        assert before[block_id].kind == after[block_id].kind
    assert [block.plain() for block in document.blocks] == [block.plain() for block in annotated.blocks]

    # b2: two claims share the block, two relations share one connective.
    b2 = after["b2"]
    assert dict(b2.attrs) == {"df-ref": "claim:rise", "df-claims": "claim:rise claim:active", "df-state": "stale"}
    assert [(node.kind, node.plain(), dict(node.attrs)) for node in b2.inlines] == [
        ("text", "The signal rises with temperature, ", {}),
        ("span", "therefore", {"df-ref": "relation:r1", "df-relations": "relation:r1 relation:r2"}),
        ("text", " the rate is thermally activated.", {}),
    ]
    # b3: the second "however" is wrapped; the first is ambiguous for r5 and left alone.
    b3 = after["b3"]
    assert b3.attrs == before["b3"].attrs
    assert [(node.kind, node.plain()) for node in b3.inlines] == [
        ("text", "However, the rate falls above 400 K; "),
        ("span", "however"),
        ("text", " this may be an artifact."),
    ]
    # Every other block is the same object: formatted text (b4) is not restructured.
    for block_id in before:
        if block_id not in {"b2", "b3"}:
            assert after[block_id] is before[block_id], block_id

    resources = metadata["resources"]
    assert resources["claim:gone"]["anchors"][0]["state"] == "unresolved"
    assert "resolved_block" not in resources["claim:gone"]["anchors"][0]
    assert "state" not in resources["claim:falls"]["anchors"][0]  # anchored in another document
    assert resources["claim:rise"]["state"] == "stale" and resources["claim:rise"]["reassess"] is True
    assert resources["claim:rise"]["evidence"][0]["state"] == "stale"
    assert resources["claim:active"]["upstream"] == ["claim:rise"]
    assert resources["claim:active"]["upstream_issues"][0]["claim"] == "rise"
    assert "state" not in resources["claim:gone"]
    assert resources["relation:r4"]["anchor"]["state"] == "unresolved"
    assert "formatted" in resources["relation:r4"]["anchor"]["reason"]
    assert resources["relation:r5"]["anchor"]["state"] == "ambiguous"
    assert resources["relation:r3"]["anchor"]["state"] == "resolved"
    assert resources["relation:r1"]["type"] == "inference" and resources["relation:r1"]["dependence"] is True
    json.dumps(metadata)


def test_annotation_is_deterministic_and_the_source_tree_is_untouched(document: SemanticDocument) -> None:
    original = document.to_dict()
    first = annotate_document(document, "main", graph(document))
    second = annotate_document(document, "main", graph(document))
    assert first[0] == second[0] and json.dumps(first[1], sort_keys=True) == json.dumps(second[1], sort_keys=True)
    assert document.to_dict() == original
    assert first[0].semantic_hash() != document.semantic_hash()


def test_only_anchors_of_the_given_document_id_apply(document: SemanticDocument) -> None:
    annotated, metadata = annotate_document(document, "other", graph(document))
    after = by_id(annotated)
    # "falls" rests (r4) on a claim that rests on an unreviewed claim, so its state is unknown.
    assert dict(after["b3"].attrs) == {"df-ref": "claim:falls", "df-state": "unknown"}
    assert after["b3"].inlines == document.blocks[2].inlines
    assert [block for block_id, block in after.items() if block_id != "b3"] == [
        block for block in document.walk() if block.id != "b3"
    ]
    assert metadata["resources"]["claim:falls"]["anchors"][0]["state"] == "resolved"
    assert "state" not in metadata["resources"]["claim:rise"]["anchors"][0]
    assert annotate_document(document, "third", graph(document))[0] is document


def test_block_that_already_carries_df_ref_keeps_it() -> None:
    block = BlockNode(
        "b1", "paragraph", inlines=(InlineNode("text", text="A figure is cited here."),),
        attrs={"df-ref": "figure:fit"},
    )
    document = SemanticDocument(blocks=(block,))
    claims = (Claim("cite", "Cited.", "result", anchors=(Anchor("doc", block="b1", quote="cited", block_digest=block_anchor_digest(block)),)),)
    annotated, _ = annotate_document(document, "doc", ArgumentGraph(claims))
    assert dict(annotated.blocks[0].attrs) == {"df-ref": "figure:fit", "df-claims": "claim:cite"}


def test_overlapping_connectives_wrap_only_the_first() -> None:
    document = SemanticDocument(blocks=(BlockNode("b1", "paragraph", inlines=(InlineNode("text", text="and so on"),)),))
    claims = (Claim("a", "A.", "result"), Claim("b", "B.", "result"))
    digest = block_anchor_digest(document.blocks[0])
    relations = (
        Relation("r1", "support", "b", source="a", anchor=RelationAnchor("doc", "and so", block="b1", block_digest=digest)),
        Relation("r2", "inference", "b", source="a", anchor=RelationAnchor("doc", "so on", block="b1", block_digest=digest)),
    )
    annotated, metadata = annotate_document(document, "doc", ArgumentGraph(claims, relations))
    assert [node.plain() for node in annotated.blocks[0].inlines] == ["and so", " on"]
    assert metadata["resources"]["relation:r2"]["anchor"]["state"] == "unresolved"
    assert "overlaps" in metadata["resources"]["relation:r2"]["anchor"]["reason"]
