"""Data-to-claim impact and usage records."""

from __future__ import annotations

import pytest

from docforge.arguments import (
    ArgumentGraph,
    Claim,
    Evidence,
    Relation,
    claims_affected_by,
    ref_affects,
    to_usage_records,
)
from docforge.contracts import digest_bytes

V1 = digest_bytes(b"version one")


def graph() -> ArgumentGraph:
    return ArgumentGraph(
        (
            Claim("rise", "Rises.", "observation", evidence=(Evidence("data:series#/rows/3", "supports", V1),)),
            Claim("fit", "Fits.", "result", evidence=(Evidence("figure:fit/panel-a", "supports"),)),
            Claim("active", "Activated.", "interpretation"),
            Claim("mech", "One barrier.", "mechanism"),
            Claim("cited", "Builds on mech.", "interpretation", evidence=(Evidence("claim:mech", "context"),)),
            Claim("aside", "Elsewhere it falls.", "observation"),
        ),
        (
            Relation("r1", "inference", "active", source="rise"),
            Relation("r2", "explanation", "active", source="mech"),
            Relation("r3", "cause", "mech", source="active"),
            Relation("r4", "contrast", "aside", source="active"),
            Relation("r5", "association", "aside", source="rise"),
            Relation("r6", "condition", "mech", text="dilute limit"),
        ),
    )


def summary(affected) -> list[tuple[str, list[str]]]:
    return [(item.claim, [step.describe() for step in item.path]) for item in affected]


def test_impact_follows_dependence_relations_with_the_explaining_path() -> None:
    affected = claims_affected_by(graph(), ["data:series@" + V1])
    assert summary(affected) == [
        ("rise", ["claim rise cites data:series#/rows/3"]),
        ("active", ["claim rise cites data:series#/rows/3", "claim active rests on claim rise (inference, relation r1)"]),
        ("mech", [
            "claim rise cites data:series#/rows/3",
            "claim active rests on claim rise (inference, relation r1)",
            "claim mech rests on claim active (cause, relation r3)",
        ]),
        ("cited", [
            "claim rise cites data:series#/rows/3",
            "claim active rests on claim rise (inference, relation r1)",
            "claim mech rests on claim active (cause, relation r3)",
            "claim cited cites claim:mech",
        ]),
    ]
    # Neither contrast nor association carries dependence.
    assert "aside" not in {item.claim for item in affected}
    assert affected[1].to_dict()["path"][1] == {
        "via": "relation", "claim": "active", "relation": "r1", "type": "inference", "source": "rise",
    }


def test_claim_reference_lists_what_rests_on_it_but_not_itself() -> None:
    assert [item.claim for item in claims_affected_by(graph(), "claim:mech")] == ["active", "cited"]
    with pytest.raises(ValueError, match="unknown claim id: ghost"):
        claims_affected_by(graph(), ["claim:ghost"])
    with pytest.raises(ValueError):
        claims_affected_by(graph(), ["not a ref"])


def test_selector_and_part_matching_rule() -> None:
    assert ref_affects("data:series", "data:series#/rows/3")
    assert ref_affects("data:series#/rows/3", "data:series")
    assert ref_affects("data:series#/rows/3", "data:series#/rows/3")
    assert not ref_affects("data:series#/rows/4", "data:series#/rows/3")
    assert ref_affects("figure:fit", "figure:fit/panel-a")
    assert ref_affects("figure:fit/panel-a", "figure:fit")
    assert not ref_affects("figure:fit/panel-b", "figure:fit/panel-a")
    assert not ref_affects("data:fit", "figure:fit")
    assert [item.claim for item in claims_affected_by(graph(), "figure:fit/panel-b")] == []
    assert [item.claim for item in claims_affected_by(graph(), "figure:fit")] == ["fit"]


def test_impact_changes_nothing() -> None:
    before = graph()
    claims_affected_by(before, ["data:series"])
    assert before.to_dict() == graph().to_dict()


def test_usage_records() -> None:
    assert to_usage_records(graph()) == [
        {"consumer": "claim:rise", "uses": ["data:series#/rows/3"]},
        {"consumer": "claim:fit", "uses": ["figure:fit/panel-a"]},
        {"consumer": "claim:active", "uses": ["claim:rise", "claim:mech"]},
        {"consumer": "claim:mech", "uses": ["claim:active"]},
        {"consumer": "claim:cited", "uses": ["claim:mech"]},
    ]
