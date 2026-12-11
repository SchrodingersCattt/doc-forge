"""Scientific data artifacts: declarations, selectors, quantities and formatting.

This package is the data half of roadmap slice V2 of issue 81.  What exists
so far is the declaration side and the value side: the registry of data
artifacts, the two payload loaders, the selector grammars, and quantities
with declared unit conversions and deterministic decimal formatting.

The lock, the resolver, the producer helpers, lineage queries and the
``docforge data`` command are not part of the package yet.
"""

from __future__ import annotations

from .errors import DataError
from .formats import BUILTIN_FORMATS, Table, parse_payload, register_format, registered_formats
from .model import CONVENTIONAL_ROLES, DATA_SCHEMA, DataArtifact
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
    "BUILTIN_FORMATS", "CONVENTIONAL_ROLES", "DATA_SCHEMA", "DEFAULT_REGISTRY", "UNCERTAINTY_NOTATIONS",
    "Conversion", "DataArtifact", "DataError", "DataRegistry", "FormattedQuantity", "Quantity", "Table", "TableMatch",
    "TableSelector",
    "convert", "format_pointer", "format_quantity", "load_registry", "parse_payload", "parse_pointer",
    "parse_table_selector", "quantity_parts", "read_registry", "register_format", "registered_formats",
    "row_selector", "select_pointer", "select_table", "selectors_overlap", "validate_unit", "write_registry",
]
