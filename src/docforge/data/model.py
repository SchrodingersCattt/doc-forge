"""The declaration of one scientific data artifact.

Vocabulary (issue 81, section 3): a *datum* has a stable logical identity;
a *version* identifies its actual payload together with its relevant
provenance; a *document occurrence* is one use of a datum in a document and
is a separate identity owned by the document packages.  ``DataArtifact`` is
the datum side: one file in the consumer workspace under a logical id.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field, replace
from typing import Any, Mapping

from ..contracts import ResourceRef, canonical_json, is_absolute_path, portable_path, validate_id
from .errors import DataError, single_line
from .quantity import validate_unit
from .selectors import parse_pointer


DATA_SCHEMA = "docforge.data.v1"

# ``role`` is an open label in logical-id grammar.  These are the values
# other packages and the documentation use; nothing here branches on them.
CONVENTIONAL_ROLES = ("observation", "analysis", "plot-data", "asset")

_FIELDS = frozenset({"id", "path", "format", "key", "role", "description", "units", "receipt"})


def version_schema(facts: Mapping[str, Any]) -> str:
    """The ``schema`` argument of ``version_id`` for an artifact with these declared *facts*.

    The lock stores the facts and recomputes the version from them, so this
    is the single place the two agree on.
    """

    return f"{DATA_SCHEMA}:{canonical_json(dict(facts))}"


def _relative_path(value: object, *, label: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string, got {type(value).__name__}")
    single_line(value, label=label, allow_empty=False)
    return portable_path(value, label=label)


@dataclass(frozen=True)
class DataArtifact:
    """One file of scientific data in the consumer workspace.

    * ``id``: the logical id; the reference is ``data:<id>``.
    * ``path``: workspace-relative location of the payload.
    * ``format``: ``json``, ``table`` (CSV, or TSV for ``.tsv``/``.tab``,
      with a header row) or a format added with ``register_format``.
    * ``key``: for a table, the column(s) whose values identify a record.
      Required for ``table``, not allowed for ``json``.
    * ``role``: what the artifact is to the project.  Open vocabulary;
      conventional values are ``observation``, ``analysis``, ``plot-data``
      and ``asset``.
    * ``description``: one line of text.
    * ``units``: unit of a bare number, by location: a column name for a
      table, a JSON Pointer for a JSON artifact.
    * ``receipt``: workspace-relative path of the ``docforge.receipt.v1``
      record that produced or imported the payload, or ``""`` when nobody
      can say where the file came from.

    Declaring an artifact reads no file.  The path is checked for shape here
    and confined to the workspace whenever it is opened.
    """

    id: str
    path: str
    format: str
    key: tuple[str, ...] = ()
    role: str = "analysis"
    description: str = ""
    units: Mapping[str, str] = field(default_factory=dict)
    receipt: str = ""

    def __post_init__(self) -> None:
        try:
            validate_id(self.id, label="data artifact id")
            label = f"data artifact {self.id}"
            object.__setattr__(self, "path", _relative_path(self.path, label=f"{label}: path"))
            validate_id(self.format, label=f"{label}: format")
            validate_id(self.role, label=f"{label}: role")
            if isinstance(self.key, str) or not isinstance(self.key, (list, tuple)):
                raise ValueError(f"{label}: key must be a list of column names, got {type(self.key).__name__}")
            key = tuple(self.key)
            for name in key:
                single_line(name, label=f"{label}: key column", allow_empty=False)
            if len(set(key)) != len(key):
                raise ValueError(f"{label}: key columns are repeated: {', '.join(key)}")
            if self.format == "table" and not key:
                raise ValueError(f"{label}: a table needs the key column(s) that identify a record")
            if self.format == "json" and key:
                raise ValueError(f"{label}: key columns apply to tables, not to a json artifact")
            object.__setattr__(self, "key", key)
            single_line(self.description, label=f"{label}: description")
            if is_absolute_path(self.description):
                raise ValueError(f"{label}: description must not start like an absolute path: {self.description!r}")
            if not isinstance(self.units, Mapping):
                raise ValueError(f"{label}: units must be a mapping, got {type(self.units).__name__}")
            units: dict[str, str] = {}
            for location in sorted(self.units, key=str):
                single_line(location, label=f"{label}: units location")
                if self.format == "json":
                    parse_pointer(location, label=f"{label}: units location {location!r}")
                elif not location:
                    raise ValueError(f"{label}: units need a column name")
                units[location] = validate_unit(self.units[location])
            object.__setattr__(self, "units", units)
            if self.receipt:
                object.__setattr__(self, "receipt", _relative_path(self.receipt, label=f"{label}: receipt"))
                if self.receipt == self.path:
                    raise ValueError(f"{label}: the receipt path is the payload path: {self.path}")
            elif not isinstance(self.receipt, str):
                raise ValueError(f"{label}: receipt must be a path string")
        except DataError:
            raise
        except ValueError as exc:
            raise DataError(
                "data.registry_invalid", str(exc), artifact=self.id if isinstance(self.id, str) else "",
            ) from exc

    @property
    def ref(self) -> ResourceRef:
        """The unpinned reference to the whole artifact, ``data:<id>``."""

        return ResourceRef("data", self.id)

    def facts(self) -> dict[str, Any]:
        """The declared facts a version depends on: how the same bytes are read.

        Changing the format, the key or a declared unit changes what a
        selector returns without changing a byte of the payload, so these
        are part of the version and are stored in the lock.
        """

        return {"format": self.format, "key": list(self.key), "units": dict(self.units)}

    def version_schema(self) -> str:
        """The ``schema`` argument of ``version_id`` for this artifact."""

        return version_schema(self.facts())

    def with_changes(self, **changes: Any) -> "DataArtifact":
        """A copy with some fields replaced (and validated again)."""

        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"id": self.id, "path": self.path, "format": self.format}
        if self.key:
            payload["key"] = list(self.key)
        payload["role"] = self.role
        if self.description:
            payload["description"] = self.description
        if self.units:
            payload["units"] = dict(self.units)
        if self.receipt:
            payload["receipt"] = self.receipt
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DataArtifact":
        if not isinstance(value, Mapping):
            raise DataError("data.registry_invalid", f"a data artifact must be a mapping, got {type(value).__name__}")
        label = f"data artifact {json.dumps(value.get('id'), ensure_ascii=False, default=str)}"
        unknown = sorted(str(name) for name in value if name not in _FIELDS)
        if unknown:
            raise DataError("data.registry_invalid", f"{label} has unknown field(s): {', '.join(unknown)}")
        missing = [name for name in ("id", "path", "format") if name not in value]
        if missing:
            raise DataError("data.registry_invalid", f"{label} is missing field(s): {', '.join(missing)}")
        return cls(
            id=value["id"], path=value["path"], format=value["format"], key=value.get("key", ()),
            role=value.get("role", "analysis"), description=value.get("description", ""),
            units=value.get("units", {}), receipt=value.get("receipt", ""),
        )


__all__ = ["CONVENTIONAL_ROLES", "DATA_SCHEMA", "DataArtifact", "version_schema"]
