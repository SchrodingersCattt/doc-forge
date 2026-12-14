"""The shared HTML inspection-handle vocabulary."""

from __future__ import annotations

import pytest

from docforge.contracts import (
    ATTR_OCCURRENCE,
    ATTR_REF,
    ATTR_STATE,
    CLASS_BY_KIND,
    CLASS_MARK,
    CLASS_PANEL,
    HANDLE_CLASSES,
    HTML_SCHEMA,
    METADATA_ELEMENT_ID,
    STATES,
    OccurrenceId,
    ResourceRef,
    digest_bytes,
    handle_attrs,
)

VERSION = digest_bytes(b"payload")


def test_vocabulary_is_fixed() -> None:
    assert HTML_SCHEMA == "docforge.html.v1"
    assert (ATTR_REF, ATTR_OCCURRENCE, ATTR_STATE) == ("data-df-ref", "data-df-occurrence", "data-df-state")
    assert STATES == ("current", "stale", "unknown", "unavailable")
    assert dict(CLASS_BY_KIND) == {"data": "df-data", "figure": "df-figure", "claim": "df-claim", "relation": "df-relation"}
    assert (CLASS_PANEL, CLASS_MARK) == ("df-panel", "df-mark")
    assert HANDLE_CLASSES == {"df-data", "df-figure", "df-claim", "df-relation", "df-panel", "df-mark"}
    assert METADATA_ELEMENT_ID == "df-metadata"
    with pytest.raises(TypeError):
        CLASS_BY_KIND["table"] = "df-table"  # type: ignore[index]


def test_handle_for_a_bound_value() -> None:
    attrs = handle_attrs(
        f"data:result.metric@{VERSION}#/value",
        occurrence="occurrence:main/abstract/value-1",
        state="current",
    )
    assert attrs == {
        "class": "df-data",
        "data-df-ref": f"data:result.metric@{VERSION}#/value",
        "data-df-occurrence": "occurrence:main/abstract/value-1",
        "data-df-state": "current",
    }
    assert list(attrs) == ["class", "data-df-ref", "data-df-occurrence", "data-df-state"]


def test_handle_accepts_objects_and_omits_what_is_not_given() -> None:
    attrs = handle_attrs(ResourceRef("figure", "response_curve"), occurrence=OccurrenceId("main", "fig-2"))
    assert attrs == {"class": "df-figure", "data-df-ref": "figure:response_curve", "data-df-occurrence": "occurrence:main/fig-2"}
    assert handle_attrs("claim:main.finding") == {"class": "df-claim", "data-df-ref": "claim:main.finding"}
    assert handle_attrs("relation:r1", state="stale")["class"] == "df-relation"
    for state in STATES:
        assert handle_attrs("data:x", state=state)["data-df-state"] == state


def test_panel_and_mark_classes() -> None:
    assert handle_attrs("figure:response_curve/panel_a", css_class=CLASS_PANEL)["class"] == "df-panel"
    assert handle_attrs("figure:response_curve/panel_a")["class"] == "df-figure"
    assert handle_attrs("data:plot.points#/rows/3", css_class=CLASS_MARK) == {
        "class": "df-mark", "data-df-ref": "data:plot.points#/rows/3",
    }
    assert handle_attrs("data:x", css_class="df-data")["class"] == "df-data"
    with pytest.raises(ValueError, match="'df-panel' needs a figure reference with a part, got figure:response_curve"):
        handle_attrs("figure:response_curve", css_class=CLASS_PANEL)
    with pytest.raises(ValueError, match="'df-panel' needs a figure reference"):
        handle_attrs("data:x/y", css_class=CLASS_PANEL)
    with pytest.raises(ValueError, match="'df-mark' needs a data reference, got figure:response_curve/panel_a"):
        handle_attrs("figure:response_curve/panel_a", css_class=CLASS_MARK)
    with pytest.raises(ValueError, match="'df-claim' does not fit a data reference"):
        handle_attrs("data:x", css_class="df-claim")
    with pytest.raises(ValueError, match="unknown HTML handle class 'highlight'"):
        handle_attrs("data:x", css_class="highlight")


def test_handle_rejections() -> None:
    with pytest.raises(ValueError, match="no HTML handle class for resource kind 'receipt'"):
        handle_attrs("receipt:render.one")
    with pytest.raises(ValueError, match="unknown resource kind"):
        handle_attrs("table:t1")
    with pytest.raises(ValueError):
        handle_attrs("result.metric")
    with pytest.raises(ValueError, match="occurrence id must start with 'occurrence:'"):
        handle_attrs("data:x", occurrence="main/p3")
    with pytest.raises(ValueError, match="invalid occurrence id"):
        handle_attrs("data:x", occurrence="occurrence:main/P 3")
    with pytest.raises(ValueError, match="handle state must be one of current, stale, unknown, unavailable: 'verified'"):
        handle_attrs("data:x", state="verified")


def test_values_are_returned_unescaped_for_the_serializer_to_escape() -> None:
    selector = 'row[name="a<b"]&c'
    attrs = handle_attrs(f"data:table.main#{selector}")
    assert attrs[ATTR_REF] == f"data:table.main#{selector}"
    assert '"' in attrs[ATTR_REF] and "<" in attrs[ATTR_REF] and "&" in attrs[ATTR_REF]
