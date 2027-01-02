"""Selector grammars: where inside an artifact a reference points.

The selector is the part of a ``data:`` reference after ``#``.  Two grammars
exist, chosen by what the artifact's loader returns:

* a JSON-like tree is addressed with an RFC 6901 JSON Pointer,
  ``/results/barrier/value``;
* a ``Table`` is addressed by key: ``row[sample=a1]/energy`` for a cell,
  ``row[sample=a1]`` for a record, ``column/energy`` for a column.

Nothing is matched approximately.  A table has no positional row selector:
a row number changes when the file is sorted or a row is inserted, so it is
not an identity.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Mapping

from .errors import DataError
from .formats import Table


_INDEX_RE = re.compile(r"0|[1-9][0-9]*")
_NEEDS_QUOTES = set(',]="')


def _error(code: str, label: str, reason: str, **details: Any) -> DataError:
    return DataError(code, f"{label}: {reason}", details=details)


# --- JSON Pointer ---------------------------------------------------------

def parse_pointer(selector: str, *, label: str = "selector") -> tuple[str, ...]:
    """Split an RFC 6901 pointer into its reference tokens.

    ``""`` is the whole document.  Any other pointer starts with ``/``;
    ``~1`` stands for ``/`` and ``~0`` for ``~``.  Anything else raises
    ``DataError`` (``data.selector_syntax``).
    """

    if selector == "":
        return ()
    if not selector.startswith("/"):
        raise _error(
            "data.selector_syntax", label, f"a JSON Pointer selector starts with '/', got {selector!r}",
        )
    tokens = []
    for raw in selector[1:].split("/"):
        if re.search(r"~(?![01])", raw):
            raise _error("data.selector_syntax", label, f"'~' must be followed by 0 or 1 in pointer token {raw!r}")
        tokens.append(raw.replace("~1", "/").replace("~0", "~"))
    return tuple(tokens)


def format_pointer(tokens: tuple[str, ...] | list[str]) -> str:
    """The JSON Pointer text for *tokens* (the inverse of ``parse_pointer``)."""

    return "".join("/" + token.replace("~", "~0").replace("/", "~1") for token in tokens)


def select_pointer(tree: Any, tokens: tuple[str, ...], *, label: str) -> Any:
    """Return the value at *tokens* in *tree*.

    A missing object member and an array index that is out of range or not a
    plain non-negative integer raise ``data.selector_no_match``.  A pointer
    that continues into a string, number, boolean or null raises
    ``data.selector_scalar``.
    """

    current = tree
    for depth, token in enumerate(tokens):
        here = format_pointer(tokens[:depth]) or "the document root"
        if isinstance(current, Mapping):
            if token not in current:
                raise _error("data.selector_no_match", label, f"no member {token!r} at {here}")
            current = current[token]
        elif isinstance(current, (list, tuple)):
            if _INDEX_RE.fullmatch(token) is None or int(token) >= len(current):
                raise _error(
                    "data.selector_no_match", label,
                    f"no element {token!r} at {here} (an array of {len(current)}; indexes are 0-based integers)",
                )
            current = current[int(token)]
        else:
            raise _error(
                "data.selector_scalar", label,
                f"the pointer continues with {token!r} into a {_scalar_name(current)} at {here}",
            )
    return current


def _scalar_name(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, str):
        return "string"
    return "number"


# --- Table selectors --------------------------------------------------------

@dataclass(frozen=True)
class TableSelector:
    """A parsed table selector.

    ``kind`` is ``cell`` (``row[...]/column``), ``row`` (``row[...]``) or
    ``column`` (``column/name``).  ``conditions`` are the ``(key column,
    value)`` pairs of a row selector; ``column`` is empty for ``row``.
    """

    kind: str
    conditions: tuple[tuple[str, str], ...] = ()
    column: str = ""


def _quote(text: str) -> str:
    if text and text == text.strip() and not (_NEEDS_QUOTES & set(text)):
        return text
    return '"' + text.replace('"', '""') + '"'


def row_selector(key: Mapping[str, str], column: str | None = None) -> str:
    """Build the selector for the record with *key*, or for one of its cells.

    This is how a figure names the record a mark was drawn from:
    ``row_selector({"sample": "a1"})`` is ``row[sample=a1]`` and
    ``row_selector({"sample": "a1"}, "energy")`` is ``row[sample=a1]/energy``.
    Names and values containing ``,``, ``]``, ``=`` or ``"``, or with outer
    whitespace, are double-quoted with ``"`` doubled.
    """

    if not key:
        raise ValueError("a row selector needs at least one key column")
    for name, value in key.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise ValueError(f"row selector keys and values are strings: {name!r}={value!r}")
    text = "row[" + ",".join(f"{_quote(name)}={_quote(value)}" for name, value in key.items()) + "]"
    if column is None:
        return text
    if not column:
        raise ValueError("a cell selector needs a column name")
    return f"{text}/{column}"


def _token(text: str, pos: int, *, label: str, selector: str) -> tuple[str, int]:
    """Read one bare or quoted token starting at *pos*; return it and the next position."""

    if pos < len(text) and text[pos] == '"':
        out = []
        pos += 1
        while True:
            if pos >= len(text):
                raise _error("data.selector_syntax", label, f"unterminated quoted text in selector {selector!r}")
            if text[pos] == '"':
                if pos + 1 < len(text) and text[pos + 1] == '"':
                    out.append('"')
                    pos += 2
                    continue
                return "".join(out), pos + 1
            out.append(text[pos])
            pos += 1
    start = pos
    while pos < len(text) and text[pos] not in _NEEDS_QUOTES:
        pos += 1
    token = text[start:pos]
    if not token or token != token.strip():
        raise _error(
            "data.selector_syntax", label,
            f"expected a name or value at character {start + 1} of selector {selector!r} "
            "(quote text that is empty, has outer spaces or contains , ] = or \")",
        )
    return token, pos


def parse_table_selector(selector: str, *, label: str = "selector") -> TableSelector:
    """Parse ``row[key=value,...]``, ``row[key=value,...]/column`` or ``column/name``.

    Anything else raises ``DataError`` (``data.selector_syntax``).  The
    column name after ``/`` is taken verbatim to the end of the selector.
    """

    if selector.startswith("column/"):
        column = selector[len("column/"):]
        if not column:
            raise _error("data.selector_syntax", label, "'column/' needs a column name")
        return TableSelector("column", (), column)
    if not selector.startswith("row["):
        raise _error(
            "data.selector_syntax", label,
            f"a table selector is 'row[key=value,...]', 'row[key=value,...]/column' or 'column/name', got {selector!r}",
        )
    pos = len("row[")
    conditions: list[tuple[str, str]] = []
    while True:
        name, pos = _token(selector, pos, label=label, selector=selector)
        if pos >= len(selector) or selector[pos] != "=":
            raise _error("data.selector_syntax", label, f"expected '=' after key column {name!r} in selector {selector!r}")
        value, pos = _token(selector, pos + 1, label=label, selector=selector)
        if any(existing == name for existing, _ in conditions):
            raise _error("data.selector_syntax", label, f"key column {name!r} is given twice in selector {selector!r}")
        conditions.append((name, value))
        if pos < len(selector) and selector[pos] == ",":
            pos += 1
            continue
        if pos < len(selector) and selector[pos] == "]":
            pos += 1
            break
        raise _error("data.selector_syntax", label, f"expected ',' or ']' at character {pos + 1} of selector {selector!r}")
    rest = selector[pos:]
    if not rest:
        return TableSelector("row", tuple(conditions))
    if not rest.startswith("/") or len(rest) == 1:
        raise _error("data.selector_syntax", label, f"expected '/column' after ']' in selector {selector!r}")
    return TableSelector("cell", tuple(conditions), rest[1:])


@dataclass(frozen=True)
class TableMatch:
    """What a table selector resolved to.

    ``keys`` and ``rows`` hold the matched records: exactly one for ``cell``
    and ``row``, every record for ``column``.
    """

    selector: TableSelector
    keys: tuple[dict[str, str], ...]
    rows: tuple[tuple[Any, ...], ...]


def select_table(table: Table, selector: TableSelector, *, label: str) -> TableMatch:
    """Apply *selector* to *table*.

    Refused: a condition on a column that is not a declared key
    (``data.selector_key``), a column the table does not have
    (``data.selector_column``), no matching record
    (``data.selector_no_match``), and more than one matching record
    (``data.selector_ambiguous``).  Key values are compared as exact strings.
    """

    if selector.column and selector.column not in table.columns:
        raise _error(
            "data.selector_column", label,
            f"unknown column {selector.column!r} (columns: {', '.join(table.columns)})", column=selector.column,
        )
    if selector.kind == "column":
        return TableMatch(selector, tuple(table.key_of(row) for row in table.rows), table.rows)
    for name, _value in selector.conditions:
        if name not in table.columns:
            raise _error(
                "data.selector_column", label,
                f"unknown column {name!r} in the row condition (key columns: {', '.join(table.key)})", column=name,
            )
        if name not in table.key:
            raise _error(
                "data.selector_key", label,
                f"column {name!r} is not declared as a key (key columns: {', '.join(table.key)}); "
                "a record is selected by its key only",
                column=name,
            )
    conditions = dict(selector.conditions)
    if len(conditions) == len(selector.conditions) and set(conditions) == set(table.key):
        found = table.find(conditions)
        matched = [] if found is None else [found]
    else:
        # A partial key can match several records, which is refused below.
        wanted = [(table.columns.index(name), value) for name, value in selector.conditions]
        matched = [row for row in table.rows if all(row[position] == value for position, value in wanted)]
    if not matched:
        raise _error("data.selector_no_match", label, "no record has that key")
    if len(matched) > 1:
        free = [name for name in table.key if name not in dict(selector.conditions)]
        raise _error(
            "data.selector_ambiguous", label,
            f"{len(matched)} records match; also give key column(s) {', '.join(free)}", matches=len(matched),
        )
    return TableMatch(selector, (table.key_of(matched[0]),), (matched[0],))


# --- Overlap, for reverse impact queries --------------------------------------

def selectors_overlap(artifact_format: str, first: str, second: str) -> bool:
    """Whether two selectors on one artifact can address common content.

    An empty selector is the whole artifact and overlaps everything.  Two
    JSON Pointers overlap when one is a prefix of the other.  Two table
    selectors overlap unless they name different columns or give different
    values for the same key column.  For a format other than ``json`` and
    ``table``, and for a selector that does not parse, the answer is ``True``:
    an impact query over-reports and never under-reports.
    """

    if not first or not second:
        return True
    try:
        if artifact_format in {"json", "npy", "npz", "cif"}:
            one, two = parse_pointer(first), parse_pointer(second)
            shared = min(len(one), len(two))
            return one[:shared] == two[:shared]
        if artifact_format in {"table", "jsonl"}:
            left, right = parse_table_selector(first), parse_table_selector(second)
            if left.column and right.column and left.column != right.column:
                return False
            given = dict(left.conditions)
            return all(given.get(name, value) == value for name, value in right.conditions)
    except DataError:
        return True
    return True


__all__ = [
    "TableMatch", "TableSelector", "format_pointer", "parse_pointer", "parse_table_selector", "row_selector",
    "select_pointer", "select_table", "selectors_overlap",
]
