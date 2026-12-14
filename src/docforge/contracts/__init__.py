"""Minimal contracts shared by the scientific compiler packages.

These are the few things the data, figure, HTML, audit and argument packages
must agree on: how a resource is named and referenced, what a digest and a
version are, what a receipt looks like, how layered configuration resolves,
how a missing capability is reported and how an HTML inspection handle is
spelled.  The schemas of those packages are not defined here.

The package uses only the standard library and ``docforge.pipeline.models``
/ ``docforge.publish``.  See ``docs/contracts.md`` and
``docs/adr/0002-scientific-compiler-contracts.md``.
"""

from __future__ import annotations

from .capability import CAPABILITY_STATUSES, Capability, CapabilityReport
from .config import CONFIG_LAYERS, ConfigLayer, ResolvedConfig, resolve_config
from .digest import (
    Digest,
    canonical_json,
    digest_bytes,
    digest_file,
    digest_from_hex,
    digest_hex,
    digest_json,
    is_digest,
    parse_digest,
    version_id,
)
from .dom import (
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
    handle_attrs,
)
from .ids import (
    ID_PATTERN,
    MAX_ID_LENGTH,
    RESOURCE_KINDS,
    OccurrenceId,
    ResourceRef,
    is_known_kind,
    parse_occurrence,
    parse_ref,
    validate_id,
)
from .paths import ABSOLUTE_PATH_PLACEHOLDER, absolute_path_locations, is_absolute_path, portable_path
from .receipt import (
    ACTOR_TYPES,
    EVIDENCE_LEVELS,
    RECEIPT_SCHEMA,
    RECEIPT_STATUSES,
    Actor,
    Binding,
    Receipt,
    read_receipt,
    utc_timestamp,
    write_receipt,
)
from .snapshot import SNAPSHOT_SCHEMA, InputPin, Snapshot

__all__ = [
    "ABSOLUTE_PATH_PLACEHOLDER", "ACTOR_TYPES", "ATTR_OCCURRENCE", "ATTR_REF", "ATTR_STATE", "CAPABILITY_STATUSES",
    "CLASS_BY_KIND", "CLASS_MARK", "CLASS_PANEL", "CONFIG_LAYERS", "EVIDENCE_LEVELS", "HANDLE_CLASSES", "HTML_SCHEMA",
    "ID_PATTERN", "MAX_ID_LENGTH", "METADATA_ELEMENT_ID", "RECEIPT_SCHEMA", "RECEIPT_STATUSES", "RESOURCE_KINDS",
    "SNAPSHOT_SCHEMA", "STATES",
    "Actor", "Binding", "Capability", "CapabilityReport", "ConfigLayer", "Digest", "InputPin", "OccurrenceId",
    "Receipt", "ResolvedConfig", "ResourceRef", "Snapshot",
    "absolute_path_locations", "canonical_json", "digest_bytes", "digest_file", "digest_from_hex", "digest_hex",
    "digest_json", "handle_attrs", "is_absolute_path", "is_digest", "is_known_kind", "parse_digest",
    "parse_occurrence", "parse_ref", "portable_path", "read_receipt", "resolve_config", "utc_timestamp",
    "validate_id", "version_id", "write_receipt",
]
