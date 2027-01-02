"""Payload formats: the keyed table model, the two built-in loaders and the adapter registry.

A loader turns the bytes of one artifact into either a JSON-like tree
(addressed with JSON Pointer selectors) or a ``Table`` (addressed with
``row[...]`` / ``column/...`` selectors).  ``json`` and ``table`` are built
in.  Other formats are added by consumer code with ``register_format``; a
loader is a Python function the consumer registers in its own process, never
something named in a data file.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Callable, Iterable

from ..contracts import validate_id
from .errors import DataError, loads_strict

if TYPE_CHECKING:
    from .model import DataArtifact


BUILTIN_FORMATS = ("json", "table")

# The JSON number grammar.  A cell such as ``007`` or ``+1`` is therefore
# text, which keeps zero-padded identifiers intact.
_NUMBER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?")
_INTEGER_RE = re.compile(r"-?(?:0|[1-9][0-9]*)")


@dataclass(frozen=True)
class Table:
    """Records identified by the values of their key column(s).

    ``rows`` holds one tuple per record, aligned with ``columns``.  Key cells
    are non-empty strings and each key occurs once; a table that breaks
    either rule cannot be constructed, because its records could not be told
    apart.  Other cells are ``int``, ``Decimal`` (or ``float`` from an
    adapter), ``str``, or ``None`` for an empty cell.  A row number is not
    part of the model: it changes when rows are sorted or inserted.
    """

    columns: tuple[str, ...]
    key: tuple[str, ...]
    rows: tuple[tuple[Any, ...], ...]

    def __post_init__(self) -> None:
        columns, key = tuple(self.columns), tuple(self.key)
        rows = tuple(tuple(row) for row in self.rows)
        object.__setattr__(self, "columns", columns)
        object.__setattr__(self, "key", key)
        object.__setattr__(self, "rows", rows)
        if not columns:
            raise ValueError("table has no columns")
        for name in columns:
            if not isinstance(name, str) or not name:
                raise ValueError(f"table has an empty or non-text column name: {name!r}")
        repeated = sorted({name for name in columns if columns.count(name) > 1})
        if repeated:
            raise ValueError(f"table repeats column name(s): {', '.join(repeated)}")
        if not key:
            raise ValueError("table needs at least one key column")
        missing = [name for name in key if name not in columns]
        if missing:
            raise ValueError(f"key column(s) not in the table header: {', '.join(missing)}")
        if len(set(key)) != len(key):
            raise ValueError(f"key columns are repeated: {', '.join(key)}")
        positions = tuple(columns.index(name) for name in key)
        index: dict[tuple[str, ...], int] = {}
        for number, row in enumerate(rows):
            if len(row) != len(columns):
                raise ValueError(f"record {number + 1} has {len(row)} cells, the header has {len(columns)}")
            identity = tuple(row[position] for position in positions)
            for name, cell in zip(key, identity):
                if not isinstance(cell, str) or not cell:
                    raise ValueError(f"record {number + 1} has an empty or non-text value in key column {name!r}")
            if identity in index:
                raise ValueError(
                    f"duplicate key {_key_text(key, identity)}: records {index[identity] + 1} and {number + 1}"
                )
            index[identity] = number
        object.__setattr__(self, "_positions", positions)
        object.__setattr__(self, "_index", index)

    def key_of(self, row: tuple[Any, ...]) -> dict[str, str]:
        """The key of *row* as ``{key column: value}``."""

        return {name: row[position] for name, position in zip(self.key, self._positions)}  # type: ignore[attr-defined]

    def find(self, key: dict[str, str]) -> tuple[Any, ...] | None:
        """The one record whose complete key is *key*, without scanning the table."""

        if set(key) != set(self.key):
            raise ValueError(f"find needs a value for every key column: {', '.join(self.key)}")
        number = self._index.get(tuple(key[name] for name in self.key))  # type: ignore[attr-defined]
        return None if number is None else self.rows[number]

    def record(self, row: tuple[Any, ...]) -> dict[str, Any]:
        """*row* as ``{column: value}``."""

        return dict(zip(self.columns, row))


def _key_text(key: Iterable[str], values: Iterable[str]) -> str:
    return ", ".join(f"{name}={value!r}" for name, value in zip(key, values))


def _cell(text: str) -> Any:
    if text == "":
        return None
    if _INTEGER_RE.fullmatch(text):
        return int(text)
    if _NUMBER_RE.fullmatch(text):
        return Decimal(text)
    return text


def table_delimiter(path: str) -> str:
    """Tab for ``.tsv`` and ``.tab`` files, comma for everything else."""

    return "\t" if path.lower().endswith((".tsv", ".tab")) else ","


def _load_table(payload: bytes, artifact: "DataArtifact") -> Table:
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"not UTF-8 text: {exc.reason} at byte {exc.start}") from exc
    reader = csv.reader(io.StringIO(text, newline=""), delimiter=table_delimiter(artifact.path), strict=True)
    header: list[str] | None = None
    rows: list[tuple[Any, ...]] = []
    try:
        for cells in reader:
            if header is None:
                header = cells
                if not header:
                    raise ValueError("the header row is empty")
                keyed = [name in artifact.key for name in header]
                continue
            if len(cells) != len(header):
                raise ValueError(
                    f"ragged table: line {reader.line_num} has {len(cells)} cells, the header has {len(header)}"
                )
            rows.append(tuple(cell if is_key else _cell(cell) for cell, is_key in zip(cells, keyed)))
    except csv.Error as exc:
        raise ValueError(f"malformed delimited text at line {reader.line_num}: {exc}") from exc
    if header is None:
        raise ValueError("the file has no header row")
    return Table(tuple(header), artifact.key, tuple(rows))


def _load_json(payload: bytes, artifact: "DataArtifact") -> Any:
    return loads_strict(payload, exact=True)


Loader = Callable[[bytes, "DataArtifact"], Any]

_LOADERS: dict[str, Loader] = {"json": _load_json, "table": _load_table}
# Adapters that come with the package. A consumer may register its own loader
# under one of these names exactly as before they were shipped.
_SHIPPED: set[str] = set()


def register_format(name: str, loader: Loader, *, replace: bool = False) -> None:
    """Register *loader* for artifacts whose ``format`` is *name*.

    ``loader(payload: bytes, artifact: DataArtifact)`` returns a ``Table``
    (built with the artifact's ``key``) or a JSON-like tree of ``dict``,
    ``list``, ``str``, ``int``, ``float``/``Decimal``, ``bool`` and ``None``,
    and raises ``ValueError`` for a payload it cannot read.  The built-in
    formats cannot be replaced; a shipped adapter (``docforge.data.adapters``)
    can.  The registry is per process: the ``docforge data`` command sees only
    the built-in and shipped formats.
    """

    validate_id(name, label="format name")
    if name in BUILTIN_FORMATS:
        raise ValueError(f"the built-in format {name!r} cannot be replaced")
    if not callable(loader):
        raise TypeError(f"loader for format {name!r} must be callable")
    if name in _LOADERS and name not in _SHIPPED and not replace:
        raise ValueError(f"format {name!r} is already registered; pass replace=True to replace it")
    _LOADERS[name] = loader
    _SHIPPED.discard(name)


def _register_shipped(name: str, loader: Loader) -> None:
    register_format(name, loader)
    _SHIPPED.add(name)


def registered_formats() -> tuple[str, ...]:
    """Names of the formats that can be loaded in this process, sorted."""

    return tuple(sorted(_LOADERS))


def parse_payload(artifact: "DataArtifact", payload: bytes) -> Any:
    """Parse the bytes of *artifact*; raise ``DataError`` for an unknown format or an unreadable payload."""

    loader = _LOADERS.get(artifact.format)
    if loader is None:
        raise DataError(
            "data.format_unknown",
            f"artifact {artifact.id}: no loader is registered for format {artifact.format!r} "
            f"(registered: {', '.join(registered_formats())})",
            artifact=artifact.id, details={"format": artifact.format},
        )
    try:
        content = loader(payload, artifact)
    except DataError:
        raise
    except (ValueError, RecursionError) as exc:
        raise DataError(
            "data.corrupt", f"artifact {artifact.id}: payload {artifact.path} cannot be read as {artifact.format}: {exc}",
            artifact=artifact.id, details={"path": artifact.path, "format": artifact.format},
        ) from exc
    if isinstance(content, Table):
        if content.key != artifact.key:
            raise DataError(
                "data.corrupt",
                f"artifact {artifact.id}: the loader for {artifact.format!r} keyed the table by "
                f"{', '.join(content.key)}, the registry declares {', '.join(artifact.key) or 'no key'}",
                artifact=artifact.id,
            )
        unknown = sorted(name for name in artifact.units if name not in content.columns)
        if unknown:
            raise DataError(
                "data.registry_invalid",
                f"artifact {artifact.id}: units are declared for column(s) the table does not have: {', '.join(unknown)}",
                artifact=artifact.id, details={"columns": unknown},
            )
    return content


__all__ = ["BUILTIN_FORMATS", "Loader", "Table", "parse_payload", "register_format", "registered_formats", "table_delimiter"]
