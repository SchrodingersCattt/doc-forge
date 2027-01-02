"""Scientific data artifacts: registry, selectors, quantities, versions, lock, resolution and lineage.

This package is the data half of roadmap slice V2 of issue 81.

* ``DataRegistry`` / ``DataArtifact``: the one listing of a workspace's
  data files (``docforge.data.json``).
* Selectors: JSON Pointer for JSON artifacts, ``row[key=value]/column``,
  ``row[...]`` and ``column/name`` for keyed tables.
* ``Quantity`` and ``format_quantity``: decimal formatting with declared
  unit conversions.
* ``DataLock``: accepted versions (``docforge.data.lock.json``);
  ``candidate_lock``, ``diff_lock``, ``write_lock``, ``verify_lock``.
* ``DataResolver``: ``resolve`` and ``resolve_table`` in ``pinned`` or
  ``draft`` mode.
* ``recorded_run`` and ``import_artifact``: receipts written when data is
  produced or registered.
* ``Lineage``: ``trace`` upstream and ``impact`` downstream, with
  ``docforge.usage.v1`` usage records naming consumers.

See ``docs/data.md``.
"""

from __future__ import annotations

from .emit import RECEIPT_SUFFIX, RecordedRun, import_artifact, receipt_path_for, recorded_run
from .errors import DataError
from .adapters import KEYED_FORMATS, SHIPPED_FORMATS
from .formats import BUILTIN_FORMATS, Table, parse_payload, register_format, registered_formats
from .lineage import (
    USAGE_SCHEMA,
    Consumer,
    DerivedArtifact,
    Impact,
    Lineage,
    Trace,
    TraceHop,
    TraceInput,
    UsageRecord,
    UsageSet,
    impact,
    read_usage,
    trace,
    write_usage,
)
from .lock import (
    DEFAULT_LOCK,
    LOCK_SCHEMA,
    LOCK_STATES,
    ArtifactStatus,
    DataLock,
    LockChange,
    LockDiff,
    LockEntry,
    LockReport,
    candidate_lock,
    diff_lock,
    load_lock,
    read_lock,
    verify_lock,
    write_lock,
)
from .model import CONVENTIONAL_ROLES, DATA_SCHEMA, DataArtifact
from .observe import Observation, observe
from .operations import OperationDescription
from .quantity import (
    UNCERTAINTY_NOTATIONS,
    Conversion,
    FormattedQuantity,
    Quantity,
    convert,
    format_quantity,
    quantity_parts,
    validate_unit,
)
from .registry import DEFAULT_REGISTRY, DataRegistry, load_registry, read_registry, write_registry
from .resolver import RESOLVE_MODES, VALUE_KINDS, DataResolver, ResolvedDatum, ResolvedTable, json_safe
from .selectors import (
    TableMatch,
    TableSelector,
    format_pointer,
    parse_pointer,
    parse_table_selector,
    row_selector,
    select_pointer,
    select_table,
    selectors_overlap,
)

__all__ = [
    "BUILTIN_FORMATS", "CONVENTIONAL_ROLES", "DATA_SCHEMA", "DEFAULT_LOCK", "DEFAULT_REGISTRY", "KEYED_FORMATS", "LOCK_SCHEMA",
    "LOCK_STATES", "RECEIPT_SUFFIX", "RESOLVE_MODES", "SHIPPED_FORMATS", "UNCERTAINTY_NOTATIONS", "USAGE_SCHEMA", "VALUE_KINDS",
    "ArtifactStatus", "Consumer", "Conversion", "DataArtifact", "DataError", "DataLock", "DataRegistry",
    "DataResolver", "DerivedArtifact", "FormattedQuantity", "Impact", "Lineage", "LockChange", "LockDiff",
    "LockEntry", "LockReport", "Observation", "OperationDescription", "Quantity", "RecordedRun", "ResolvedDatum", "ResolvedTable", "Table",
    "TableMatch", "TableSelector", "Trace", "TraceHop", "TraceInput", "UsageRecord", "UsageSet",
    "candidate_lock", "convert", "diff_lock", "format_pointer", "format_quantity", "impact", "import_artifact",
    "json_safe", "load_lock", "load_registry", "observe", "parse_payload", "parse_pointer", "parse_table_selector",
    "quantity_parts", "read_lock", "read_registry", "read_usage", "receipt_path_for", "recorded_run",
    "register_format", "registered_formats", "row_selector", "select_pointer", "select_table", "selectors_overlap",
    "trace", "validate_unit", "verify_lock", "write_lock", "write_registry", "write_usage",
]
