"""Inspection metadata: what a caller may supply, what is embedded, and how a handle's state is decided.

The renderer does not compute provenance.  The data, figure and argument
packages hand it a JSON mapping; this module validates that mapping, adds the
schema name and returns the record that is embedded in the page as the
``df-metadata`` element.  It also holds the two rules the renderer applies
to every handle: which metadata entries describe a reference, and which
state a handle may show.
"""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence

from ..contracts import (
    HTML_SCHEMA,
    STATES,
    OccurrenceId,
    ResourceRef,
    canonical_json,
    is_absolute_path,
    parse_digest,
)


# Keys of the embedded record that hold mappings keyed by reference text.
SECTION_RESOURCES = "resources"
SECTION_OCCURRENCES = "occurrences"
SECTION_RELATIONS = "relations"
SECTION_BUILD = "build"
METADATA_SECTIONS = (SECTION_RESOURCES, SECTION_OCCURRENCES, SECTION_RELATIONS, SECTION_BUILD)
# Keys the renderer writes itself; a caller may not supply them.
SOURCE_REVISION = "source_revision"
RESERVED_KEYS = ("schema", "document", "resource", SOURCE_REVISION)

_MAX_REPORTED_PATHS = 5


def build_metadata(
    inspection: Mapping[str, Any] | None,
    *,
    document_id: str = "",
    resource: str = "",
    source_revision: str | None = None,
) -> dict[str, Any]:
    """Validate *inspection* and return the record to embed.

    The result always has ``schema``, ``snapshot`` (a digest or ``None``),
    ``resources``, ``occurrences``, ``relations`` and ``build``, plus
    ``document`` (the document id) or ``resource`` (the reference of a
    standalone resource page).  Other top-level keys of *inspection* are
    carried unchanged; the inspector ignores them.

    ``ValueError`` (or ``TypeError`` for a value JSON cannot hold) is raised,
    naming the offending key or JSON path, when: the mapping is not strict
    JSON data; a reserved key is supplied; a section is not a mapping of
    mappings; a ``resources`` key is not ``ResourceRef`` text, a ``relations``
    key is not a ``relation:`` reference or an ``occurrences`` key is not
    ``OccurrenceId`` text; an entry's ``state`` is not one of ``STATES``;
    ``snapshot`` is not a digest; or any string (value or key) is or contains
    a machine path (``is_path_text``).
    """

    if inspection is None:
        inspection = {}
    if not isinstance(inspection, Mapping):
        raise ValueError(f"inspection metadata must be a mapping, got {type(inspection).__name__}")
    # canonical_json refuses NaN, non-string keys and non-JSON types and names the JSON path.
    data = json.loads(canonical_json(dict(inspection)))
    _check_integer_range(data, "$")
    reserved = [key for key in RESERVED_KEYS if key in data]
    if reserved:
        raise ValueError(f"inspection metadata must not set the reserved key(s): {', '.join(reserved)}")
    problems = _path_locations(data, "$")
    if problems:
        shown = ", ".join(problems[:_MAX_REPORTED_PATHS])
        more = f" and {len(problems) - _MAX_REPORTED_PATHS} more" if len(problems) > _MAX_REPORTED_PATHS else ""
        raise ValueError(
            f"inspection metadata holds an absolute path or file: URL (or text containing one) at {shown}{more}; "
            "store a workspace-relative path, and keep a selector inside its reference text"
        )
    snapshot = data.pop("snapshot", None)
    if snapshot is not None:
        snapshot = parse_digest(snapshot, label="inspection snapshot")
    record: dict[str, Any] = {"schema": HTML_SCHEMA, "snapshot": snapshot}
    if document_id:
        record["document"] = document_id
    if resource:
        record["resource"] = resource
    if source_revision is not None:
        record[SOURCE_REVISION] = parse_digest(source_revision, label="source revision")
    for name in METADATA_SECTIONS:
        section = data.pop(name, {})
        if not isinstance(section, dict):
            raise ValueError(f"inspection {name} must be a mapping, got {type(section).__name__}")
        if name != SECTION_BUILD:
            for key, entry in section.items():
                _check_entry(name, key, entry)
        record[name] = section
    record.update(data)
    return record


def _check_integer_range(value: Any, path: str) -> None:
    """JSON.parse stores numbers in binary64. Reject integer data it cannot represent reliably."""

    if type(value) is int and abs(value) > (1 << 53) - 1:
        raise ValueError(f"inspection integer at {path} exceeds the exact browser range; supply its decimal text")
    if isinstance(value, dict):
        for key, item in value.items():
            _check_integer_range(item, f"{path}.{key}")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _check_integer_range(item, f"{path}[{index}]")


def _check_entry(section: str, key: str, entry: Any) -> None:
    ref: ResourceRef | None = None
    try:
        if section == SECTION_OCCURRENCES:
            OccurrenceId.parse(key)
        else:
            ref = ResourceRef.parse(key)
            if section == SECTION_RELATIONS and ref.kind != "relation":
                raise ValueError(f"not a relation reference: {key!r}")
    except ValueError as error:
        raise ValueError(f"inspection {section} key is not valid: {error}") from error
    if not isinstance(entry, dict):
        raise ValueError(f"inspection {section} entry {key!r} must be a mapping, got {type(entry).__name__}")
    if "state" in entry and entry["state"] not in STATES:
        raise ValueError(
            f"inspection {section} entry {key!r} has state {entry['state']!r}; expected one of {', '.join(STATES)}"
        )
    if ref is not None and ref.version and "version" in entry and entry["version"] != ref.version:
        raise ValueError(f"inspection {section} entry {key!r} version disagrees with the pinned version in its key")
    if "upstream" in entry:
        upstream = entry["upstream"]
        if not isinstance(upstream, list):
            raise ValueError(f"inspection {section} entry {key!r} upstream must be an array of resource references")
        for index, ref_text in enumerate(upstream):
            try:
                ResourceRef.parse(ref_text)
            except ValueError as error:
                raise ValueError(f"inspection {section} entry {key!r} upstream[{index}] is not a resource reference") from error
    if "panels" in entry:
        panels = entry["panels"]
        if ref is None or ref.kind != "figure" or ref.part or not isinstance(panels, list):
            raise ValueError(f"inspection {section} entry {key!r} panels require a whole figure reference and an array")
        for index, text in enumerate(panels):
            panel = ResourceRef.parse(text)
            if (panel.kind != "figure" or panel.id != ref.id or panel.version != ref.version
                    or not panel.part or "/" in panel.part):
                raise ValueError(f"inspection {section} entry {key!r} panels[{index}] must identify its own panel")
    if "gaps" in entry:
        gaps = entry["gaps"]
        if not isinstance(gaps, list):
            raise ValueError(f"inspection {section} entry {key!r} gaps must be an array of status records")
        for index, item in enumerate(gaps):
            if not isinstance(item, dict) or set(item) - {"state", "evidence"}:
                raise ValueError(f"inspection {section} entry {key!r} gaps[{index}] may only record state and evidence")
            if item.get("state") not in STATES:
                raise ValueError(f"inspection {section} entry {key!r} gaps[{index}] has an unknown state")


# A machine path inside a longer string: a drive path, a UNC share, a home
# directory, a file: URL, or a POSIX path under a common system or user root.
# A POSIX path under any other root inside a sentence is not recognized.
_EMBEDDED_PATH = re.compile(
    r"(?:^|[\s\"'(\[<=,;])(?:[A-Za-z]:[\\/]|\\\\[^\s\\]|~[\\/]"
    r"|/(?:home|Users|usr|etc|var|tmp|mnt|opt|root|private|Volumes|srv|media|run)/)"
    r"|\bfile:[\\/]",
    re.IGNORECASE,
)


def is_path_text(text: str) -> bool:
    """Whether *text* is, or contains, something that looks like a machine path.

    True when the whole string starts like an absolute path
    (``docforge.contracts.is_absolute_path``), starts with ``file:``, or
    contains a drive path, UNC share, ``~/`` path, ``file:/`` URL, or a POSIX
    path under a common root (``/home/``, ``/Users/``, ``/tmp/``, ...) after
    white space or punctuation.
    """

    return is_absolute_path(text) or text[:5].lower() == "file:" or _EMBEDDED_PATH.search(text) is not None


def _path_locations(value: Any, path: str) -> list[str]:
    """JSON paths of the strings (values and keys) that are absolute paths or ``file:`` URLs."""

    found: list[str] = []
    if isinstance(value, str):
        if is_path_text(value):
            found.append(path)
    elif isinstance(value, dict):
        for key, item in value.items():
            if is_path_text(key):
                found.append(f"{path} (key)")
            found.extend(_path_locations(item, f"{path}.{key}"))
    elif isinstance(value, list):
        for index, item in enumerate(value):
            found.extend(_path_locations(item, f"{path}[{index}]"))
    return found


def absolute_path_problems(value: Any) -> tuple[str, ...]:
    """The JSON paths in *value* whose string (value or key) passes ``is_path_text``."""

    return tuple(_path_locations(value, "$"))


def metadata_entries(metadata: Mapping[str, Any], ref: ResourceRef) -> tuple[tuple[str, Mapping[str, Any]], ...]:
    """The metadata entries that describe *ref*, most specific first.

    An entry describes a reference when its key is the reference text itself,
    or the same text without the selector (the entry for the whole resource
    version).  An entry for another version, or for the unpinned reference,
    does not describe a pinned reference.  Keys are looked up in
    ``resources`` and then in ``relations``.
    """

    found: list[tuple[str, Mapping[str, Any]]] = []
    for key in dict.fromkeys((str(ref), str(ref.without_selector()))):
        for section in (SECTION_RESOURCES, SECTION_RELATIONS):
            entries = metadata.get(section)
            entry = entries.get(key) if isinstance(entries, Mapping) else None
            if isinstance(entry, Mapping):
                found.append((key, entry))
    return tuple(found)


def stated_states(entries: Sequence[Mapping[str, Any] | None]) -> tuple[str, ...]:
    """The valid ``state`` values of *entries*, in order; entries without one are skipped."""

    return tuple(entry["state"] for entry in entries if entry is not None and entry.get("state") in STATES)


def resolve_state(declared: str, stated: Sequence[str], *, has_entry: bool) -> tuple[str, str]:
    """Decide the state a handle shows.  Returns ``(state, note)``.

    *declared* is the state the document tree gives the handle (``""`` when
    it gives none); *stated* are the states of its metadata entries.

    * No metadata entry: ``unknown``, note ``no-metadata``.  What the tree
      declares is not enough on its own.
    * Nothing states a state: ``unknown``, note ``unstated``.
    * All statements agree: that state, no note.
    * They disagree: the first statement that is not ``current`` (the tree
      first, then the entries in order), note ``conflict``.  ``current`` is
      shown only when nothing contradicts it.
    """

    if not has_entry:
        return "unknown", "no-metadata"
    statements = [state for state in (declared, *stated) if state]
    if not statements:
        return "unknown", "unstated"
    if all(state == statements[0] for state in statements):
        return statements[0], ""
    return next(state for state in statements if state != "current"), "conflict"


__all__ = [
    "METADATA_SECTIONS", "RESERVED_KEYS", "absolute_path_problems", "build_metadata", "is_path_text",
    "metadata_entries", "resolve_state", "stated_states",
]
