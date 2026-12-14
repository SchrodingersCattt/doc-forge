"""Shared names for the inspection handles in generated HTML.

Every package that emits HTML marks an inspectable element the same way: a
fixed class, the resource it shows, the document occurrence it belongs to
and, when known, its freshness state.  The names live here so that the
packages emitting figures, documents and arguments cannot drift apart.

This module defines names and one validating helper.  It renders nothing and
it fixes nothing else about the HTML document; the rest of the structure
belongs to the HTML backend.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Mapping

from .ids import OccurrenceId, ResourceRef, parse_occurrence, parse_ref


HTML_SCHEMA = "docforge.html.v1"

# Attribute values: ResourceRef text, OccurrenceId text, one of STATES.
ATTR_REF = "data-df-ref"
ATTR_OCCURRENCE = "data-df-occurrence"
ATTR_STATE = "data-df-state"

# current      the shown value matches the pinned version
# stale        a newer version or changed upstream evidence exists
# unknown      freshness could not be determined
# unavailable  the evidence needed to decide is missing
STATES = ("current", "stale", "unknown", "unavailable")

CLASS_BY_KIND: Mapping[str, str] = MappingProxyType({
    "data": "df-data",
    "figure": "df-figure",
    "claim": "df-claim",
    "relation": "df-relation",
})
# A panel is a figure reference with a part: figure:<id>/<panel>.
CLASS_PANEL = "df-panel"
# A mark is a drawn element whose reference is the data record it draws.
CLASS_MARK = "df-mark"
HANDLE_CLASSES = frozenset({*CLASS_BY_KIND.values(), CLASS_PANEL, CLASS_MARK})

# The id of the single <script type="application/json"> element that carries
# inspection metadata for the page.
METADATA_ELEMENT_ID = "df-metadata"


def handle_attrs(
    ref: ResourceRef | str,
    *,
    occurrence: OccurrenceId | str | None = None,
    state: str | None = None,
    css_class: str | None = None,
) -> dict[str, str]:
    """Return the HTML attributes of one inspection handle.

    The result always has ``class`` and ``data-df-ref``; ``data-df-occurrence``
    and ``data-df-state`` are present when given.  *ref* and *occurrence* are
    validated and written in their canonical text form.

    Without ``css_class`` the class is ``CLASS_BY_KIND[ref.kind]``; a kind
    with no entry raises ``ValueError``.  An explicit ``css_class`` must be
    one of ``HANDLE_CLASSES`` and must fit the reference: a kind class only
    on a reference of that kind, ``df-panel`` only on a ``figure`` reference
    with a part, ``df-mark`` only on a ``data`` reference.

    Values are returned unescaped.  A selector may contain ``"``, ``<`` and
    ``&``, so the caller's HTML serializer must escape every attribute value.
    """

    resource = parse_ref(ref)
    if css_class is None:
        if resource.kind not in CLASS_BY_KIND:
            raise ValueError(
                f"no HTML handle class for resource kind {resource.kind!r} "
                f"(kinds with a class: {', '.join(sorted(CLASS_BY_KIND))}): {resource}"
            )
        css_class = CLASS_BY_KIND[resource.kind]
    elif css_class not in HANDLE_CLASSES:
        raise ValueError(f"unknown HTML handle class {css_class!r} (known: {', '.join(sorted(HANDLE_CLASSES))})")
    elif css_class == CLASS_PANEL:
        if resource.kind != "figure" or not resource.part:
            raise ValueError(f"class {CLASS_PANEL!r} needs a figure reference with a part, got {resource}")
    elif css_class == CLASS_MARK:
        if resource.kind != "data":
            raise ValueError(f"class {CLASS_MARK!r} needs a data reference, got {resource}")
    elif CLASS_BY_KIND.get(resource.kind) != css_class:
        raise ValueError(f"class {css_class!r} does not fit a {resource.kind} reference: {resource}")

    attrs = {"class": css_class, ATTR_REF: str(resource)}
    if occurrence is not None:
        attrs[ATTR_OCCURRENCE] = str(parse_occurrence(occurrence))
    if state is not None:
        if state not in STATES:
            raise ValueError(f"handle state must be one of {', '.join(STATES)}: {state!r}")
        attrs[ATTR_STATE] = state
    return attrs


__all__ = [
    "ATTR_OCCURRENCE", "ATTR_REF", "ATTR_STATE", "CLASS_BY_KIND", "CLASS_MARK", "CLASS_PANEL", "HANDLE_CLASSES",
    "HTML_SCHEMA", "METADATA_ELEMENT_ID", "STATES", "handle_attrs",
]
