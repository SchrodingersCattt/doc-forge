"""Logical ids, resource references and occurrence identities."""

from __future__ import annotations

import pytest

from docforge.contracts import (
    MAX_ID_LENGTH,
    RESOURCE_KINDS,
    OccurrenceId,
    ResourceRef,
    digest_bytes,
    is_known_kind,
    parse_occurrence,
    parse_ref,
    validate_id,
)

VERSION = digest_bytes(b"payload")


@pytest.mark.parametrize("value", ["a", "result.metric", "response_curve", "panel-a", "a1.b2_c3-d4", "x" * MAX_ID_LENGTH])
def test_valid_ids_are_returned_unchanged(value: str) -> None:
    assert validate_id(value, label="id") == value


@pytest.mark.parametrize(
    "value",
    [
        "", "Result", "1abc", "_a", "a.", "a..b", "a b", "a/b", "a:b", "a@b", "a#b", "é", "a\n",
        "figure 3", "x" * (MAX_ID_LENGTH + 1), None, 3,
    ],
)
def test_invalid_ids_are_rejected_and_named(value: object) -> None:
    with pytest.raises(ValueError) as error:
        validate_id(value, label="datum id")
    assert "datum id" in str(error.value)
    assert repr(value) in str(error.value)


def test_known_kinds_are_explicit() -> None:
    assert RESOURCE_KINDS == frozenset(
        {"data", "figure", "claim", "relation", "obligation", "document", "occurrence", "receipt"}
    )
    assert is_known_kind("figure")
    assert not is_known_kind("table")
    assert not is_known_kind(None)


@pytest.mark.parametrize(
    "text",
    [
        "data:result.metric",
        "figure:response_curve/panel_a",
        "figure:response_curve/panel_a/series-1",
        f"data:result.metric@{VERSION}",
        "data:result.metric#/rows/3/energy",
        f"data:result.metric@{VERSION}#/rows/3/energy",
        f"figure:response_curve/panel_a@{VERSION}#mark[case=a1]:x=2",
        "data:result.metric#a#b@c",
        "claim:main.finding",
        "relation:r1",
        "obligation:coverage.replicates",
        "document:main",
        "occurrence:main/sec.results/p3",
        "receipt:render.response_curve",
    ],
)
def test_reference_text_round_trips_exactly(text: str) -> None:
    ref = ResourceRef.parse(text)
    assert str(ref) == text
    assert ResourceRef.parse(str(ref)) == ref
    assert parse_ref(text) == ref
    assert parse_ref(ref) is ref


def test_reference_fields() -> None:
    ref = ResourceRef.parse(f"figure:response_curve/panel_a@{VERSION}#mark[case=a1]:x=2")
    assert (ref.kind, ref.id, ref.part, ref.version, ref.selector) == (
        "figure", "response_curve", "panel_a", VERSION, "mark[case=a1]:x=2",
    )
    plain = ResourceRef("data", "result.metric")
    assert (plain.part, plain.version, plain.selector) == ("", "", "")
    assert ResourceRef("data", "result.metric", part=None, version=None, selector=None) == plain


def test_selector_is_kept_verbatim_after_the_first_hash() -> None:
    ref = ResourceRef.parse("data:table.main#/rows/3/energy=[1:2]#x@y z")
    assert ref.selector == "/rows/3/energy=[1:2]#x@y z"
    assert ref.version == ""


def test_pin_and_unpin() -> None:
    ref = ResourceRef.parse("data:result.metric#/value")
    pinned = ref.with_version(VERSION)
    assert str(pinned) == f"data:result.metric@{VERSION}#/value"
    # Unpinning drops the version only, so pinning and unpinning is a round trip.
    assert pinned.unpinned() == ref
    assert str(pinned.without_selector()) == f"data:result.metric@{VERSION}"
    assert pinned.unpinned().without_selector() == ResourceRef("data", "result.metric")
    part = ResourceRef.parse(f"figure:response_curve/panel_a@{VERSION}#mark-3")
    assert str(part.unpinned()) == "figure:response_curve/panel_a#mark-3"
    assert str(part.without_selector()) == f"figure:response_curve/panel_a@{VERSION}"
    with pytest.raises(ValueError, match="version of data:result.metric"):
        ref.with_version("sha256:abc")


@pytest.mark.parametrize(
    "text",
    [
        "", "data", "data:", ":x", "table:x", "Data:x", "data:X", "data:x/", "data:x//a", "data:x/A",
        "data:x@", "data:x@sha256:abc", "data:x@md5:" + "0" * 32, "data:x@" + "0" * 64,
        "data:x@SHA256:" + "0" * 64, "data:x@sha256:" + "A" * 64, "data:x#", "data:x#a\nb", "data:x#a\x00",
        "data:x#a\x7f", " data:x", "data:x ", "data:x y", "data:x/p q", "figure 3",
        f"data:x#sel@{VERSION}x\x01",
        "data:x#\ud800", "data:x#a\udfffb", "data:x#a b", "data:x#a ", "data:x\ud800", "data:é",
    ],
)
def test_malformed_references_are_rejected(text: str) -> None:
    with pytest.raises(ValueError):
        ResourceRef.parse(text)


def test_every_accepted_reference_can_be_encoded() -> None:
    with pytest.raises(ValueError, match="unpaired surrogate \\(U\\+D800\\), which cannot be encoded as UTF-8"):
        ResourceRef.parse("data:x#\ud800")
    with pytest.raises(ValueError, match="unpaired surrogate"):
        ResourceRef("data", "x", selector="row \udc00")
    with pytest.raises(ValueError, match="line or paragraph separator \\(U\\+2028\\)"):
        ResourceRef.parse("data:x#a b")
    # Ordinary non-ASCII selector text stays valid and encodable.
    ref = ResourceRef.parse("data:x#行[名=é]/Δ")
    assert str(ref).encode("utf-8").decode("utf-8") == "data:x#行[名=é]/Δ"


def test_reference_errors_say_what_is_wrong() -> None:
    with pytest.raises(ValueError, match="unknown resource kind: 'table'"):
        ResourceRef.parse("table:x")
    with pytest.raises(ValueError, match="empty selector"):
        ResourceRef.parse("data:x#")
    with pytest.raises(ValueError, match="control character"):
        ResourceRef.parse("data:x#a\tb")
    with pytest.raises(ValueError, match="must be a string"):
        ResourceRef.parse(None)
    with pytest.raises(ValueError, match="part of figure:f"):
        ResourceRef("figure", "f", part="Panel A")


def test_display_numbers_and_offsets_are_not_ids() -> None:
    for text in ("figure:Figure 3", "figure:3", "occurrence:main/1024", "data:C:/project/raw.csv", "data:/srv/raw.csv"):
        with pytest.raises(ValueError):
            ResourceRef.parse(text)


def test_occurrence_round_trip_and_ref_conversion() -> None:
    occurrence = OccurrenceId.parse("occurrence:main/sec.results/p3")
    assert (occurrence.document_id, occurrence.anchor) == ("main", "sec.results/p3")
    assert str(occurrence) == "occurrence:main/sec.results/p3"
    assert parse_occurrence(str(occurrence)) == occurrence
    assert parse_occurrence(occurrence) is occurrence
    ref = occurrence.to_ref()
    assert ref == ResourceRef("occurrence", "main", part="sec.results/p3")
    assert str(ref) == str(occurrence)
    assert OccurrenceId.from_ref(ref) == occurrence
    assert OccurrenceId.from_ref(str(ref)) == occurrence


def test_two_occurrences_of_one_datum_are_distinct_from_it_and_each_other() -> None:
    datum = ResourceRef.parse("data:result.metric")
    first = OccurrenceId("main", "abstract/value-1")
    second = OccurrenceId("si", "table.s2/cell-4")
    assert first != second
    assert first.to_ref() != datum and second.to_ref() != datum


@pytest.mark.parametrize(
    "text",
    [
        "occurrence:main", "occurrence:main/", "occurrence:/p3", "occurrence:Main/p3", "occurrence:main/P3",
        "occurrence:main/a//b", "data:main/p3", "main/p3", "occurrence:main/p3#x", "occurrence:main/p 3", "", None,
    ],
)
def test_malformed_occurrences_are_rejected(text: object) -> None:
    with pytest.raises(ValueError):
        OccurrenceId.parse(text)


def test_occurrence_from_ref_refuses_what_it_would_drop() -> None:
    with pytest.raises(ValueError, match="not an occurrence reference"):
        OccurrenceId.from_ref("data:result.metric/a")
    with pytest.raises(ValueError, match="no anchor"):
        OccurrenceId.from_ref("occurrence:main")
    with pytest.raises(ValueError, match="no version or selector"):
        OccurrenceId.from_ref(f"occurrence:main/p3@{VERSION}")
    with pytest.raises(ValueError, match="no version or selector"):
        OccurrenceId.from_ref("occurrence:main/p3#x")
    with pytest.raises(ValueError, match="non-empty anchor"):
        OccurrenceId("main", "")
