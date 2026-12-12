"""Resolve ``data:`` references against a workspace, its registry and its lock.

``DataResolver.resolve(ref)`` turns ``data:<id>[@version][#selector]`` into a
``ResolvedDatum``: the selected value classified as a quantity, text,
boolean, array, record or column, together with the exact version it came
from, the receipt behind it and its freshness.  ``resolve_table(ref)``
returns the keyed records of a whole table, which is what figures draw.

Two modes:

* ``pinned`` (publication): only artifacts whose current files are exactly
  the locked version resolve.  Stale, unlocked, missing and corrupt
  artifacts raise ``DataError``.
* ``draft``: stale and unlocked artifacts resolve from the current bytes and
  report that state; missing and corrupt artifacts still raise.

In both modes a reference that pins a version (``@sha256:...``) must name
the version that is locked and on disk; anything else is wrong-version
evidence and raises ``data.version_mismatch``.
"""

from __future__ import annotations

import os
from copy import deepcopy
from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any, Mapping

from ..contracts import Digest, Receipt, ResourceRef, is_absolute_path, parse_ref
from ..pipeline.models import _redact_text
from .errors import DataError
from .formats import Table
from .lock import DataLock, LockEntry, artifact_status
from .model import DataArtifact
from .observe import Observation, Observations
from .quantity import Conversion, Quantity, decimal_text
from .registry import DataRegistry
from .selectors import parse_pointer, parse_table_selector, select_pointer, select_table


RESOLVE_MODES = ("pinned", "draft")
VALUE_KINDS = ("quantity", "text", "boolean", "array", "record", "column")

# Freshness of a resolved datum mapped onto the HTML handle states of
# ``docforge.contracts.dom``: an unlocked datum has no accepted version.
_DOM_STATE = {"current": "current", "stale": "stale", "unlocked": "unknown"}
_QUANTITY_FIELDS = frozenset({"value", "unit", "uncertainty"})


def json_safe(value: Any) -> Any:
    """*value* as JSON data with no digit lost.

    A ``Decimal`` (a number with a fraction or an exponent, read from a data
    file) becomes its exact decimal text, a ``Quantity`` its ``to_dict()``;
    integers, text, booleans and ``None`` are kept; mappings and sequences
    are converted item by item.
    """

    if isinstance(value, Quantity):
        return value.to_dict()
    if isinstance(value, Decimal):
        return decimal_text(value)
    if isinstance(value, float):
        return decimal_text(Decimal(repr(value)))
    if isinstance(value, Mapping):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return value


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float, Decimal)) and not isinstance(value, bool)


def _contains_private_path(value: Any) -> bool:
    if isinstance(value, str):
        return (
            is_absolute_path(value.strip()) or _redact_text(value) != value
            or "file:/" in value.lower() or value.startswith(("~/", "~\\"))
        )
    if isinstance(value, Mapping):
        return any(_contains_private_path(key) or _contains_private_path(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return any(_contains_private_path(item) for item in value)
    return False


def _selector_contains_path(ref: ResourceRef) -> bool:
    selector = ref.selector
    if ref.kind != "data":
        return _contains_private_path(selector)
    if selector.startswith("/"):
        try:
            return _contains_private_path(parse_pointer(selector))
        except DataError:
            return _contains_private_path(selector)
    if selector.startswith(("row[", "column/")):
        try:
            selected = parse_table_selector(selector)
        except DataError:
            # An external receipt may use a format-specific selector.
            return _contains_private_path(selector)
        return _contains_private_path((selected.conditions, selected.column))
    return _contains_private_path(selector)


@dataclass(frozen=True)
class ResolvedDatum:
    """One resolved ``data:`` reference.

    * ``ref``: the canonical reference, pinned to ``version``:
      ``data:<id>@<version>[#selector]``.
    * ``kind``: one of ``VALUE_KINDS``.  ``value`` is a ``Quantity`` for
      ``quantity``; ``str`` for ``text``; ``bool`` for ``boolean``; the JSON
      list for ``array``; ``{column or member: value}`` for ``record``; the
      cells in table order for ``column``.
    * ``keys``: for table selections, the key of the selected record (one
      entry) or of every record (``column``); empty for JSON artifacts.
    * ``version``: the version the value was read from;
      ``locked_version`` the accepted one (``None`` when unlocked).  They
      differ only for a ``stale`` datum in draft mode.
    * ``state``: ``current``, ``stale`` or ``unlocked`` (``stale`` and
      ``unlocked`` occur only in draft mode).
    * ``receipt``: the verified receipt behind the payload, or ``None``
      when the artifact has none (evidence ``unknown``).
    """

    ref: ResourceRef
    artifact: DataArtifact
    kind: str
    value: Any
    selector: str
    payload_digest: Digest
    version: Digest
    state: str
    locked_version: Digest | None = None
    receipt: Receipt | None = None
    keys: tuple[Mapping[str, str], ...] = field(default_factory=tuple)

    @property
    def evidence(self) -> str:
        """The receipt's evidence level, or ``unknown`` when there is no receipt."""

        return self.receipt.evidence if self.receipt is not None else "unknown"

    @property
    def dom_state(self) -> str:
        """The ``data-df-state`` value for an HTML handle (``current``, ``stale`` or ``unknown``)."""

        return _DOM_STATE[self.state]

    @property
    def quantity(self) -> Quantity:
        """The value as a ``Quantity``; ``DataError`` (``data.value_kind``) for any other kind."""

        if self.kind != "quantity":
            raise DataError(
                "data.value_kind", f"{self.ref} is {self.kind}, not a quantity", artifact=self.artifact.id,
            )
        return self.value

    def to_inspection(self) -> dict[str, Any]:
        """The JSON-safe record an HTML inspector shows for this value.

        Holds the reference, the exact value (decimal text, never a rounded
        float), unit and uncertainty, selector, versions and freshness, the
        producing operation, actor and parameters from the receipt, the
        evidence level, the upstream references the receipt binds as inputs,
        and the receipt's limitations.  Paths are workspace-relative; nothing
        names the machine the workspace is on.
        """

        quantity = self.value if self.kind == "quantity" else None
        receipt = self.receipt
        value = json_safe(self.value)
        metadata = (receipt.parameters, receipt.limitations, receipt.actor.to_dict()) if receipt else ()
        refs = [self.ref]
        if receipt:
            refs.extend(ResourceRef.parse(binding.ref) for binding in receipt.inputs)
        if _contains_private_path((value, self.keys, metadata)) or any(_selector_contains_path(ref) for ref in refs):
            raise DataError(
                "data.inspection_private", f"data:{self.artifact.id} contains a machine path in inspection data",
                artifact=self.artifact.id,
            )
        return {
            "ref": str(self.ref),
            "artifact": self.artifact.id,
            "role": self.artifact.role,
            "path": self.artifact.path,
            "kind": self.kind,
            "value": value,
            "unit": quantity.unit if quantity is not None else None,
            "uncertainty": decimal_text(quantity.uncertainty) if quantity and quantity.uncertainty is not None else None,
            "keys": [dict(item) for item in self.keys],
            "selector": "#" + self.selector if self.selector.startswith("/") else self.selector or None,
            "version": self.version,
            "locked_version": self.locked_version,
            "payload_digest": self.payload_digest,
            "state": self.state,
            "evidence": self.evidence,
            "receipt": None if receipt is None else {
                "path": self.artifact.receipt,
                "digest": receipt.digest,
                "kind": receipt.kind,
                "status": receipt.status,
                "actor": receipt.actor.to_dict(),
                "parameters": receipt.parameters,
                "limitations": list(receipt.limitations),
            },
            "upstream": [] if receipt is None else [
                {"role": item.role, "ref": item.ref, "digest": item.digest} for item in receipt.inputs
            ],
        }


@dataclass(frozen=True)
class ResolvedTable:
    """All records of a table artifact, for figures and tables.

    ``records`` holds one ``(key, record)`` pair per row in file order;
    ``key`` maps the key column(s) to their text, ``record`` every column to
    its cell (``int``, ``Decimal``, ``str`` or ``None`` for an empty cell).
    ``units`` are the declared column units.  Version, state and receipt
    mean what they mean on ``ResolvedDatum``; ``ref`` is pinned and has no
    selector.  Use ``row_selector(key, column)`` to name one drawn record or
    cell in a figure's mark-to-data mapping.
    """

    ref: ResourceRef
    artifact: DataArtifact
    columns: tuple[str, ...]
    key: tuple[str, ...]
    records: tuple[tuple[Mapping[str, str], Mapping[str, Any]], ...]
    units: Mapping[str, str]
    payload_digest: Digest
    version: Digest
    state: str
    locked_version: Digest | None = None
    receipt: Receipt | None = None

    @property
    def evidence(self) -> str:
        return self.receipt.evidence if self.receipt is not None else "unknown"


@dataclass(frozen=True)
class _Loaded:
    observation: Observation
    state: str
    entry: LockEntry | None


class DataResolver:
    """Resolve ``data:`` references for one build.

    Each artifact is read once per resolver and the result is reused, so all
    values one document takes from an artifact come from the same bytes.
    Create a new resolver to see later changes.  The resolver never writes:
    it does not update the lock or the registry.
    """

    def __init__(
        self,
        workspace: str | os.PathLike[str],
        registry: DataRegistry,
        lock: DataLock | None,
        *,
        mode: str = "pinned",
    ) -> None:
        if mode not in RESOLVE_MODES:
            raise ValueError(f"resolver mode must be one of {', '.join(RESOLVE_MODES)}: {mode!r}")
        if not isinstance(registry, DataRegistry):
            raise TypeError(f"registry must be a DataRegistry, got {type(registry).__name__}")
        if lock is not None and not isinstance(lock, DataLock):
            raise TypeError(f"lock must be a DataLock or None, got {type(lock).__name__}")
        self.workspace = Path(workspace)
        self.registry = registry
        self.lock = lock
        self.mode = mode
        self._observations = Observations(self.workspace, registry)

    @property
    def conversions(self) -> tuple[Conversion, ...]:
        """The declared unit conversions to format resolved quantities with.

        In pinned mode they must be the conversions the lock accepted:
        otherwise ``DataError`` (``data.stale``), because a changed factor
        changes displayed numbers without changing any data file.
        """

        registry_digest = self.registry.conversions_digest
        if self.mode == "pinned" and (self.lock is None or self.lock.conversions != registry_digest):
            raise DataError(
                "data.stale",
                "the declared unit conversions differ from the ones in the data lock; accept the lock again "
                "or resolve in draft mode",
            )
        return self.registry.conversions

    def _load(self, ref: ResourceRef) -> _Loaded:
        text = str(ref)
        if ref.kind != "data":
            raise DataError("data.ref_kind", f"{text} is not a data reference")
        if ref.part:
            raise DataError(
                "data.ref_part", f"{text}: data references have no part; select inside the artifact with '#'",
                artifact=ref.id,
            )
        artifact = self.registry.get(ref.id)
        observation = self._observations.get(artifact.id)
        if observation.error is not None:
            error = observation.error
            raise DataError(error.code, f"{text}: {error}", artifact=artifact.id, details=error.diagnostic.details)
        entry = self.lock.get(artifact.id) if self.lock is not None else None
        status = artifact_status(observation, entry, self._observations.stale_dependency(artifact.id))
        if self.mode == "pinned" and status.state != "current":
            hint = (
                "accept the current data with 'docforge data lock --accept' or resolve in draft mode"
                if status.state == "stale" else "add it to the lock with 'docforge data lock --accept'"
            )
            raise DataError(
                status.code, f"{text}: {status.message}; pinned resolution refuses it ({hint})",
                artifact=artifact.id, details={"state": status.state, "changed": list(status.changed)},
            )
        if ref.version:
            if entry is not None and ref.version != entry.version:
                raise DataError(
                    "data.version_mismatch",
                    f"{text} pins a version that is not the locked version {entry.version} of data:{artifact.id}",
                    artifact=artifact.id, details={"requested": ref.version, "locked": entry.version},
                )
            if ref.version != observation.version:
                raise DataError(
                    "data.version_mismatch",
                    f"{text} pins a version that is not the version on disk ({observation.version}, "
                    f"state {status.state})",
                    artifact=artifact.id, details={"requested": ref.version, "current": observation.version},
                )
        return _Loaded(observation, status.state, entry)

    def resolve(self, ref: ResourceRef | str) -> ResolvedDatum:
        """Resolve one reference; ``DataError`` with a stable ``data.*`` code when it cannot be used."""

        ref = parse_ref(ref)
        loaded = self._load(ref)
        observation = loaded.observation
        artifact = observation.artifact
        label = str(ref.unpinned())
        content = observation.content
        keys: tuple[Mapping[str, str], ...] = ()
        if isinstance(content, Table):
            if not ref.selector:
                raise DataError(
                    "data.selector_required",
                    f"{label}: a table artifact needs a selector (row[...], row[...]/column or column/name); "
                    "use resolve_table for the whole table",
                    artifact=artifact.id,
                )
            if ref.selector.startswith("/"):
                raise DataError(
                    "data.selector_format",
                    f"{label}: data:{artifact.id} is a table; JSON Pointer selectors apply to json artifacts",
                    artifact=artifact.id,
                )
            match = select_table(content, parse_table_selector(ref.selector, label=label), label=label)
            selector = match.selector
            keys = match.keys
            if selector.kind == "row":
                kind, value = "record", content.record(match.rows[0])
            elif selector.kind == "column":
                position = content.columns.index(selector.column)
                kind, value = "column", tuple(row[position] for row in match.rows)
            else:
                cell = match.rows[0][content.columns.index(selector.column)]
                kind, value = _classify(cell, unit=artifact.units.get(selector.column, ""), label=label, artifact=artifact)
        else:
            if ref.selector and not ref.selector.startswith("/"):
                raise DataError(
                    "data.selector_format",
                    f"{label}: data:{artifact.id} is {artifact.format}; its selectors are JSON Pointers starting with '/'",
                    artifact=artifact.id,
                )
            tokens = parse_pointer(ref.selector, label=label)
            selected = select_pointer(content, tokens, label=label)
            kind, value = _classify(selected, unit=artifact.units.get(ref.selector, ""), label=label, artifact=artifact)
        return deepcopy(ResolvedDatum(
            ref=ResourceRef("data", artifact.id, version=observation.version, selector=ref.selector),
            artifact=artifact, kind=kind, value=value, selector=ref.selector,
            payload_digest=observation.payload_digest, version=observation.version, state=loaded.state,
            locked_version=loaded.entry.version if loaded.entry is not None else None,
            receipt=observation.receipt, keys=keys,
        ))

    def resolve_table(self, ref: ResourceRef | str) -> ResolvedTable:
        """Resolve a whole table artifact (a reference without a selector) to its keyed records."""

        ref = parse_ref(ref)
        label = str(ref.unpinned())
        if ref.selector:
            raise DataError(
                "data.selector_format", f"{label}: resolve_table takes the whole artifact; drop the selector",
                artifact=ref.id,
            )
        loaded = self._load(ref)
        observation = loaded.observation
        artifact = observation.artifact
        table = observation.content
        if not isinstance(table, Table):
            raise DataError(
                "data.value_kind", f"{label}: data:{artifact.id} is {artifact.format}, not a table", artifact=artifact.id,
            )
        records = tuple((table.key_of(row), table.record(row)) for row in table.rows)
        return deepcopy(ResolvedTable(
            ref=ResourceRef("data", artifact.id, version=observation.version), artifact=artifact,
            columns=table.columns, key=table.key, records=records, units=dict(artifact.units),
            payload_digest=observation.payload_digest, version=observation.version, state=loaded.state,
            locked_version=loaded.entry.version if loaded.entry is not None else None, receipt=observation.receipt,
        ))


def _classify(value: Any, *, unit: str, label: str, artifact: DataArtifact) -> tuple[str, Any]:
    """Return ``(kind, value)`` for one selected JSON value or table cell.

    A number is a quantity in the declared unit of its location (or without
    a unit).  An object whose members are among ``value``, ``unit`` and
    ``uncertainty`` and include ``value`` is a quantity; its own unit must
    agree with a declared one.  ``null`` and an empty cell are refused:
    there is no value to show.
    """

    if value is None:
        raise DataError("data.value_empty", f"{label}: the selected value is empty (null)", artifact=artifact.id)
    if isinstance(value, bool):
        return "boolean", value
    if _is_number(value):
        return "quantity", Quantity(value, unit)
    if isinstance(value, str):
        return "text", value
    if isinstance(value, (list, tuple)):
        return "array", list(value)
    if isinstance(value, Mapping):
        if "value" in value and set(value) <= _QUANTITY_FIELDS:
            if not _is_number(value["value"]) or (
                value.get("uncertainty") is not None and not _is_number(value["uncertainty"])
            ):
                raise DataError(
                    "data.quantity_invalid",
                    f"{label}: a quantity object needs a number 'value' and a number or null 'uncertainty'",
                    artifact=artifact.id,
                )
            own = value.get("unit")
            if own is not None and not isinstance(own, str):
                raise DataError("data.quantity_invalid", f"{label}: a quantity 'unit' is text", artifact=artifact.id)
            if own and unit and own != unit:
                raise DataError(
                    "data.unit_conflict",
                    f"{label}: the value says unit {own!r}, the registry declares {unit!r} for this location",
                    artifact=artifact.id,
                )
            return "quantity", Quantity(value["value"], own or unit, value.get("uncertainty"))
        return "record", dict(value)
    raise DataError(
        "data.value_kind", f"{label}: unsupported value type {type(value).__name__}", artifact=artifact.id,
    )


__all__ = ["RESOLVE_MODES", "VALUE_KINDS", "DataResolver", "ResolvedDatum", "ResolvedTable", "json_safe"]
