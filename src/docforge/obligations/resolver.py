"""How the audit package reads evidence: a small protocol and a file-based implementation.

The audit model does not own scientific data.  It asks an ``EvidenceResolver``
four questions about a ``ResourceRef``: does it exist, which version is it,
what records does it hold, what values does it select.  A data package can
answer them from its lock and selectors; ``FileEvidenceResolver`` answers them
from JSON and CSV files named in an explicit artifact map.
"""

from __future__ import annotations

import csv
import io
import os
import re
from copy import deepcopy
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Protocol

from ..contracts import Digest, ResourceRef, digest_bytes, digest_file, digest_json, parse_ref, portable_path, version_id
from ..pipeline.models import confined_path
from ._io import parse_json, read_structured


ARTIFACTS_SCHEMA = "docforge.audit.artifacts.v1"
ARTIFACT_FORMATS = ("json", "csv", "file")
_ENTRY_KEYS = frozenset({"path", "format", "key"})
_FORMAT_BY_SUFFIX = {".json": "json", ".csv": "csv"}


class EvidenceError(ValueError):
    """Evidence named by a reference is not mapped, cannot be read, or has the wrong shape."""


class EvidenceResolver(Protocol):
    """What the audit package needs from whoever holds the evidence.

    Every method takes a ``ResourceRef``.  A version pinned in the reference
    is not interpreted here: ``digest`` reports the version the resolver
    holds and the caller compares.  A method that cannot answer raises
    ``EvidenceError`` (a ``ValueError``); ``exists`` returns ``False``
    instead of raising.

    One resolver instance describes one consistent state. Its digest binds
    the bytes and any decoding or mapping that affects records or values.
    Records and values returned to callers must be isolated from stored
    evidence and from other callers.
    """

    def exists(self, ref: ResourceRef) -> bool:
        """Whether the resource and any declared selector can be read."""
        ...

    def digest(self, ref: ResourceRef) -> Digest:
        """Version of the resource. Raise EvidenceError if a declared selector is absent or invalid."""
        ...

    def records(self, ref: ResourceRef) -> list[Mapping[str, Any]]:
        """The keyed records the reference selects, one mapping per record."""
        ...

    def values(self, ref: ResourceRef) -> list[Any]:
        """The scalar values the reference selects (a column, a list, or one value as a one-item list)."""
        ...


@dataclass(frozen=True)
class ArtifactEntry:
    """One line of the artifact map: where a resource's bytes are and how to read them."""

    ref: str
    path: str
    format: str
    key: str = ""

    def to_dict(self) -> dict[str, str]:
        payload = {"path": self.path, "format": self.format}
        if self.key:
            payload["key"] = self.key
        return payload


def artifact_name(ref: ResourceRef | str) -> str:
    """The artifact-map key of a reference: ``kind:id[/part]`` without version or selector."""

    return str(parse_ref(ref).unpinned().without_selector())


def selections_overlap(first: str, second: str) -> bool:
    """Whether selectors on the same payload could read overlapping evidence."""

    return (
        not first or not second or first == second
        or (first.startswith("/") and second.startswith("/")
            and (first.startswith(second + "/") or second.startswith(first + "/")))
    )


def _entry(name: object, value: object) -> ArtifactEntry:
    if not isinstance(name, str):
        raise ValueError(f"artifact map key must be reference text, got {type(name).__name__}: {name!r}")
    try:
        ref = ResourceRef.parse(name)
    except ValueError as exc:
        raise ValueError(f"artifact map key is not a resource reference: {exc}") from exc
    if ref.version or ref.selector:
        raise ValueError(f"artifact map key {name!r} must not carry a version or a selector")
    if not isinstance(value, Mapping):
        raise ValueError(f"artifact {name}: entry must be a mapping with 'path', got {type(value).__name__}")
    unknown = sorted(str(key) for key in value if key not in _ENTRY_KEYS)
    if unknown:
        raise ValueError(f"artifact {name}: unknown key(s): {', '.join(unknown)}")
    if not isinstance(value.get("path"), str):
        raise ValueError(f"artifact {name}: 'path' must be a workspace-relative path string")
    path = portable_path(value["path"], label=f"artifact {name} path")
    fmt = value.get("format", _FORMAT_BY_SUFFIX.get(Path(path).suffix.casefold()))
    if fmt not in ARTIFACT_FORMATS:
        raise ValueError(
            f"artifact {name}: 'format' must be one of {', '.join(ARTIFACT_FORMATS)} "
            f"(it is inferred only for .json and .csv files): {fmt!r}"
        )
    key = value.get("key", "")
    if not isinstance(key, str):
        raise ValueError(f"artifact {name}: 'key' must be a column or field name, got {type(key).__name__}")
    return ArtifactEntry(ref=name, path=path, format=fmt, key=key)


def _pointer(document: Any, selector: str, *, name: str) -> Any:
    """Follow a JSON pointer (RFC 6901) into *document*."""

    if not selector.startswith("/"):
        raise EvidenceError(f"{name}: a selector into a JSON artifact must be a JSON pointer starting with '/'")
    current = document
    for raw in selector[1:].split("/"):
        if re.search(r"~(?![01])", raw):
            raise EvidenceError(f"{name}: JSON pointer contains an invalid escape in {raw!r}")
        token = raw.replace("~1", "/").replace("~0", "~")
        if isinstance(current, dict):
            if token not in current:
                raise EvidenceError(f"{name}: the selector names a field that does not exist: {token!r}")
            current = current[token]
        elif isinstance(current, list):
            if not token.isascii() or not token.isdigit() or (len(token) > 1 and token.startswith("0")):
                raise EvidenceError(f"{name}: the selector needs a list index, got {token!r}")
            if int(token) >= len(current):
                raise EvidenceError(f"{name}: the selector index {token} is outside the list")
            current = current[int(token)]
        else:
            raise EvidenceError(f"{name}: the selector goes below a scalar value at {token!r}")
    return current


def _csv_rows(payload: bytes, *, name: str) -> tuple[list[str], list[dict[str, str]]]:
    try:
        text = payload.decode("utf-8-sig")
        rows = list(csv.reader(io.StringIO(text, newline=""), strict=True))
    except (UnicodeDecodeError, csv.Error) as exc:
        raise EvidenceError(f"{name}: not a readable UTF-8 CSV table: {exc}") from exc
    if not rows:
        raise EvidenceError(f"{name}: the CSV table has no header row")
    header = rows[0]
    if len(set(header)) != len(header) or any(not column for column in header):
        raise EvidenceError(f"{name}: CSV column names must be non-empty and unique")
    records: list[dict[str, str]] = []
    for number, row in enumerate(rows[1:], start=2):
        if not row:
            continue  # a blank line holds no record
        if len(row) != len(header):
            raise EvidenceError(f"{name}: CSV line {number} has {len(row)} field(s), the header has {len(header)}")
        records.append(dict(zip(header, row)))
    return header, records


class FileEvidenceResolver:
    """Answer evidence questions from JSON and CSV files in a workspace.

    *artifacts* maps reference text without version or selector
    (``data:observations``, ``figure:response/panel_a``) to
    ``{"path": ..., "format": ..., "key": ...}``:

    * ``path`` is workspace-relative and confined to the workspace; links
      and traversal are refused.
    * ``format`` is ``json``, ``csv`` or ``file`` (opaque bytes: only
      ``exists`` and ``digest`` work).  It may be omitted for ``.json`` and
      ``.csv`` files.
    * ``key`` optionally names the id column or field ``values`` returns
      when a reference selects whole records.

    Selectors: into a JSON artifact, a JSON pointer (``#/cases``); into a CSV
    table, a column name for ``values`` (``#case_id``). ``digest`` validates
    the selector and returns the evidence version, binding the file's bytes
    and the artifact's format and key. Opaque files use their byte digest.

    Each file is read once per resolver and its content kept, so the digest
    and the parsed content always belong to the same bytes.  Create a new
    resolver to see files that changed.
    """

    def __init__(self, workspace: str | os.PathLike[str], artifacts: Mapping[str, Mapping[str, Any]]) -> None:
        self.workspace = Path(workspace).resolve()
        if not isinstance(artifacts, Mapping):
            raise ValueError(f"artifact map must be a mapping, got {type(artifacts).__name__}")
        self._entries = {entry.ref: entry for entry in (_entry(name, value) for name, value in artifacts.items())}
        self._digests: dict[str, Digest] = {}
        self._parsed: dict[str, Any] = {}
        self._map_path: Path | None = None
        self._map_problem = ""

    @classmethod
    def from_file(cls, workspace: str | os.PathLike[str], path: str | os.PathLike[str]) -> "FileEvidenceResolver":
        """Build a resolver from an artifact-map file (JSON, or YAML with PyYAML).

        The file is ``{"schema": "docforge.audit.artifacts.v1", "artifacts": {...}}``.
        """

        path = Path(path).absolute()
        resolver = cls(workspace, cls._read_map(path))
        resolver._map_path = path
        return resolver

    @staticmethod
    def _read_map(path: Path) -> Mapping[str, Mapping[str, Any]]:
        document = read_structured(path, label="artifact map")
        if not isinstance(document, Mapping):
            raise ValueError("artifact map must be a mapping with 'schema' and 'artifacts'")
        unknown = sorted(str(key) for key in document if key not in {"schema", "artifacts"})
        if unknown:
            raise ValueError(f"artifact map has unknown key(s): {', '.join(unknown)}")
        if document.get("schema") != ARTIFACTS_SCHEMA:
            raise ValueError(f"unsupported artifact map schema: {document.get('schema')!r} (expected {ARTIFACTS_SCHEMA})")
        return document.get("artifacts", {})

    def fresh(self) -> "FileEvidenceResolver":
        """Open a fresh snapshot of the evidence and any file-backed artifact map.

        If a previously loaded map cannot be read, the new snapshot reports
        evidence as unavailable and retains the map location for later retries.
        """

        if self._map_path is not None:
            try:
                return self.from_file(self.workspace, self._map_path)
            except (OSError, ValueError, RuntimeError):
                clone = FileEvidenceResolver(self.workspace, {})
                clone._map_path = self._map_path
                clone._map_problem = f"artifact map {self._map_path.name!r} cannot be read or parsed"
                return clone
        clone = FileEvidenceResolver(self.workspace, {})
        clone._entries = dict(self._entries)
        return clone

    def entries(self) -> tuple[ArtifactEntry, ...]:
        """The artifact map, sorted by reference."""

        return tuple(self._entries[name] for name in sorted(self._entries))

    def _lookup(self, ref: ResourceRef) -> ArtifactEntry:
        if self._map_problem:
            raise EvidenceError(self._map_problem)
        name = artifact_name(ref)
        entry = self._entries.get(name)
        if entry is None:
            raise EvidenceError(f"{name} is not in the artifact map")
        return entry

    def _file(self, entry: ArtifactEntry) -> Path:
        try:
            path = confined_path(self.workspace, entry.path, allow_missing=False)
        except FileNotFoundError as exc:
            raise EvidenceError(f"{entry.ref}: file {entry.path} does not exist") from exc
        except ValueError as exc:
            raise EvidenceError(f"{entry.ref}: file {entry.path} is not usable: {exc}") from exc
        if not path.is_file():
            raise EvidenceError(f"{entry.ref}: {entry.path} is not a regular file")
        return path

    def _load(self, entry: ArtifactEntry) -> Any:
        """Read the artifact once; remember its digest and, for JSON and CSV, its parsed content."""

        if entry.ref in self._digests:
            return self._parsed.get(entry.ref)
        path = self._file(entry)
        try:
            if entry.format == "file":
                self._digests[entry.ref] = digest_file(path)
                return None
            payload = path.read_bytes()
        except OSError as exc:
            raise EvidenceError(f"{entry.ref}: file {entry.path} cannot be read ({exc.strerror or type(exc).__name__})") from exc
        if entry.format == "json":
            try:
                parsed: Any = parse_json(payload, label=f"{entry.ref} ({entry.path})")
            except ValueError as exc:
                raise EvidenceError(str(exc)) from exc
        else:
            parsed = _csv_rows(payload, name=entry.ref)
        self._digests[entry.ref] = digest_bytes(payload)
        self._parsed[entry.ref] = parsed
        return parsed

    def exists(self, ref: ResourceRef) -> bool:
        try:
            self.digest(ref)
        except EvidenceError:
            return False
        return True

    def digest(self, ref: ResourceRef) -> Digest:
        ref = parse_ref(ref)
        entry = self._lookup(ref)
        content = self._load(entry)
        if ref.selector:
            self._select(entry, content, ref.selector)
        payload = self._digests[entry.ref]
        if entry.format == "file":
            return payload
        mapping_digest = digest_json({"format": entry.format, "key": entry.key})
        return version_id(payload, provenance_digest=mapping_digest, schema="docforge.audit.file-evidence.v1")

    def payload_digest(self, ref: ResourceRef) -> Digest:
        """Byte digest, independent of how the artifact is mapped for reading."""

        entry = self._lookup(parse_ref(ref))
        self._load(entry)
        return self._digests[entry.ref]

    @staticmethod
    def _select(entry: ArtifactEntry, content: Any, selector: str) -> Any:
        if not selector:
            return content
        if entry.format == "json":
            return _pointer(content, selector, name=entry.ref)
        if entry.format == "csv":
            if selector not in content[0]:
                raise EvidenceError(f"{entry.ref}: the CSV table has no column {selector!r}")
            return [row[selector] for row in content[1]]
        raise EvidenceError(f"{entry.ref}: an opaque file does not support a selector")

    def _content(self, ref: ResourceRef) -> tuple[ArtifactEntry, Any]:
        entry = self._lookup(ref)
        if entry.format == "file":
            raise EvidenceError(f"{entry.ref}: an artifact of format 'file' has a digest but no readable records or values")
        return entry, self._load(entry)

    def records(self, ref: ResourceRef) -> list[Mapping[str, Any]]:
        ref = parse_ref(ref)
        entry, content = self._content(ref)
        if entry.format == "csv":
            if ref.selector:
                raise EvidenceError(f"{entry.ref}: records of a CSV table take no selector")
            return deepcopy(content[1])
        located = self._select(entry, content, ref.selector)
        if not isinstance(located, list) or not all(isinstance(item, dict) for item in located):
            raise EvidenceError(f"{entry.ref}: the reference must select a list of objects to be read as records")
        return deepcopy(located)

    def values(self, ref: ResourceRef) -> list[Any]:
        ref = parse_ref(ref)
        entry, content = self._content(ref)
        if entry.format == "csv":
            column = ref.selector or entry.key
            if not column:
                raise EvidenceError(f"{entry.ref}: name a column with a selector or give the artifact a 'key'")
            return self._select(entry, content, column)
        located = self._select(entry, content, ref.selector)
        if isinstance(located, dict):
            raise EvidenceError(f"{entry.ref}: the reference selects an object, not a list of values")
        if not isinstance(located, list):
            return [located]
        if located and all(isinstance(item, dict) for item in located):
            if not entry.key:
                raise EvidenceError(f"{entry.ref}: the reference selects records; give the artifact a 'key' to read their ids")
            for index, item in enumerate(located):
                if entry.key not in item:
                    raise EvidenceError(f"{entry.ref}: record {index + 1} has no field {entry.key!r}")
            return deepcopy([item[entry.key] for item in located])
        if any(isinstance(item, (dict, list)) for item in located):
            raise EvidenceError(f"{entry.ref}: the reference selects a list that is not a flat list of values")
        return list(located)


__all__ = [
    "ARTIFACTS_SCHEMA", "ARTIFACT_FORMATS", "ArtifactEntry", "EvidenceError", "EvidenceResolver",
    "FileEvidenceResolver", "artifact_name",
]
