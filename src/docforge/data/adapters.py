"""Shipped scientific payload adapters: ``npy``, ``npz``, ``jsonl`` and ``cif``.

They use ``register_format`` and the standard library only. NumPy files are
read from their documented layout, so no object is ever unpickled. Anything
with more than one reading is refused instead of guessed.
"""

from __future__ import annotations

import ast
import io
import math
import re
import stat
import struct
import zipfile
import zlib
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Iterator

from .errors import loads_strict
from .formats import Table, _register_shipped

if TYPE_CHECKING:
    from .model import DataArtifact


MAX_ELEMENTS = 2_000_000
_MAX_HEADER = 65_536
_MAX_MEMBERS = 1_000
_CODES = {"i1": "b", "i2": "h", "i4": "i", "i8": "q", "u1": "B", "u2": "H", "u4": "I", "u8": "Q",
          "f2": "e", "f4": "f", "f8": "d"}
_DIGITS = {"e": 5, "f": 9}


def _no_key(artifact: "DataArtifact") -> None:
    if artifact.key:
        raise ValueError(f"key columns do not apply to {artifact.format}; select with a JSON Pointer")


# --- NumPy ------------------------------------------------------------------

def _shortest(value: float, code: str) -> Decimal:
    """The shortest decimal that reads back as the same half or single precision number."""

    for digits in range(1, _DIGITS[code]):
        text = f"{value:.{digits}g}"
        try:
            if struct.unpack(code, struct.pack(code, float(text)))[0] == value:
                return Decimal(text)
        except OverflowError:
            continue
    return Decimal(f"{value:.{_DIGITS[code]}g}")


def _array(payload: bytes, budget: int = MAX_ELEMENTS) -> dict[str, Any]:
    if payload[:6] != b"\x93NUMPY" or len(payload) < 10:
        raise ValueError("not an NPY file")
    version = (payload[6], payload[7])
    if version == (1, 0):
        start, length = 10, struct.unpack("<H", payload[8:10])[0]
    elif version in {(2, 0), (3, 0)} and len(payload) >= 12:
        start, length = 12, struct.unpack("<I", payload[8:12])[0]
    else:
        raise ValueError(f"unsupported NPY version {version[0]}.{version[1]}")
    if length > _MAX_HEADER or start + length > len(payload):
        raise ValueError("the NPY header is truncated or too large")
    try:
        text = payload[start:start + length].decode("utf-8" if version == (3, 0) else "latin-1")
        header = ast.literal_eval(text.strip())
    except (ValueError, SyntaxError, MemoryError, RecursionError, TypeError) as error:
        raise ValueError("the NPY header is not a literal mapping") from error
    if not isinstance(header, dict) or set(header) != {"descr", "fortran_order", "shape"}:
        raise ValueError("the NPY header must declare descr, fortran_order and shape")
    dtype, fortran, shape = header["descr"], header["fortran_order"], header["shape"]
    if not isinstance(dtype, str) or re.fullmatch(r"[<>|][iuf][1248]", dtype) is None or dtype[1:] not in _CODES:
        raise ValueError(f"unsupported NPY dtype {dtype!r}: only integer and real arrays up to 64 bits are read")
    if (dtype[0] == "|") != (dtype[2] == "1"):
        raise ValueError(f"NPY dtype {dtype!r} has an ambiguous byte order")
    if not isinstance(fortran, bool) or not isinstance(shape, tuple) or any(
            type(size) is not int or size < 0 for size in shape) or len(shape) > 32:
        raise ValueError("the NPY shape or order is invalid")
    count = math.prod(shape)
    if count > budget or any(size > budget for size in shape):
        raise ValueError(f"the array has more than the {budget} elements this reader accepts")
    code, width = _CODES[dtype[1:]], int(dtype[2])
    body = payload[start + length:]
    if len(body) != count * width:
        raise ValueError(f"the NPY data has {len(body)} bytes, its shape needs {count * width}")
    values: list[Any] = list(struct.unpack(f"{'>' if dtype[0] == '>' else '<'}{count}{code}", body))
    if dtype[1] == "f":
        for position, value in enumerate(values):
            if not math.isfinite(value):
                raise ValueError(f"element {position} in storage order is not finite")
        if code in _DIGITS:
            values = [_shortest(value, code) for value in values]
    data: Any = values
    if not shape:
        data = values[0]
    elif fortran:
        for size in shape[:-1]:
            # Column-major data: split every stride of the leading axis first.
            data = [data[offset:offset + size] for offset in range(0, len(data), size)] if size else []
        data = _reverse_axes(data, len(shape)) if count else _empty(shape)
    elif count:
        for size in reversed(shape[1:]):
            data = [data[offset:offset + size] for offset in range(0, len(data), size)]
    else:
        data = _empty(shape)
    return {"dtype": dtype, "shape": list(shape), "data": data}


def _empty(shape: tuple[int, ...]) -> list[Any]:
    zero = shape.index(0)
    if math.prod(shape[:zero]) > MAX_ELEMENTS:
        raise ValueError("the empty array shape is too large")

    def level(depth: int) -> list[Any]:
        return [] if depth == zero else [level(depth + 1) for _ in range(shape[depth])]

    return level(0)


def _reverse_axes(data: Any, depth: int) -> Any:
    """Transpose a nested list with *depth* axes so the axes run in the opposite order."""

    if depth == 1:
        return data
    size = len(_first_leaf(data, depth))
    return [_reverse_axes(_take(data, depth, index), depth - 1) for index in range(size)]


def _first_leaf(data: Any, depth: int) -> list[Any]:
    while depth > 1:
        data, depth = data[0], depth - 1
    return data


def _take(data: Any, depth: int, index: int) -> Any:
    return data[index] if depth == 1 else [_take(item, depth - 1, index) for item in data]


def _load_npy(payload: bytes, artifact: "DataArtifact") -> Any:
    _no_key(artifact)
    return _array(payload)


def _load_npz(payload: bytes, artifact: "DataArtifact") -> Any:
    _no_key(artifact)
    arrays: dict[str, Any] = {}
    remaining = MAX_ELEMENTS
    try:
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            infos = archive.infolist()
            if len(infos) > _MAX_MEMBERS:
                raise ValueError(f"the NPZ archive has more than {_MAX_MEMBERS} arrays")
            for info in infos:
                name = info.orig_filename
                if not name.endswith(".npy") or len(name) == 4 or any(
                        ord(char) < 32 or char in "/\\:" for char in name) or stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError(f"unexpected NPZ member {name!r}")
                if name[:-4] in arrays:
                    raise ValueError(f"the NPZ archive repeats array {name[:-4]!r}")
                if info.flag_bits & 1 or info.compress_type not in {zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED}:
                    raise ValueError(f"NPZ member {name!r} is encrypted or uses an unsupported compression")
                # Largest accepted element is 8 bytes; bound the inflated size before reading it.
                limit = remaining * 8 + _MAX_HEADER + 12
                if info.file_size > limit:
                    raise ValueError(f"NPZ member {name!r} is larger than this reader accepts")
                with archive.open(info) as stream:
                    content = stream.read(limit + 1)
                if len(content) != info.file_size:
                    raise ValueError(f"NPZ member {name!r} has an inconsistent size")
                try:
                    arrays[name[:-4]] = _array(content, remaining)
                except ValueError as error:
                    raise ValueError(f"array {name[:-4]!r}: {error}") from error
                remaining -= math.prod(arrays[name[:-4]]["shape"])
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, RuntimeError, EOFError, OSError) as error:
        raise ValueError(f"not a readable NPZ archive: {error}") from error
    except zlib.error as error:
        raise ValueError("an NPZ member has corrupt compressed data") from error
    if not arrays:
        raise ValueError("the NPZ archive has no arrays")
    return arrays


# --- JSON Lines ---------------------------------------------------------------

def _load_jsonl(payload: bytes, artifact: "DataArtifact") -> Table:
    if not artifact.key:
        raise ValueError("JSON Lines records need the key field(s) that identify them")
    try:
        text = payload.decode("utf-8-sig")
    except UnicodeDecodeError as error:
        raise ValueError(f"not UTF-8 text: {error.reason} at byte {error.start}") from error
    lines = text.split("\n")
    if lines[-1] == "":
        lines.pop()
    columns: tuple[str, ...] = ()
    rows = []
    for number, line in enumerate(lines, 1):
        try:
            record = loads_strict(line, exact=True)
        except ValueError as error:
            raise ValueError(f"line {number} is not one JSON value: {error}") from error
        if not isinstance(record, dict) or not record:
            raise ValueError(f"line {number} must be a JSON object with fields")
        if not columns:
            columns = tuple(record)
        if set(record) != set(columns):
            odd = sorted(set(record) ^ set(columns))
            raise ValueError(f"line {number} does not have the fields of line 1: {', '.join(odd)}")
        nested = [name for name, value in record.items() if isinstance(value, (dict, list))]
        if nested:
            raise ValueError(f"line {number} field {nested[0]!r} is not a scalar")
        rows.append(tuple(record[name] for name in columns))
    return Table(columns, artifact.key, tuple(rows))


# --- CIF ----------------------------------------------------------------------

_CIF_NUMBER = re.compile(r"([+-]?)((?:\d+\.?\d*|\.\d+))(?:\((\d+)\))?(?:[eE]([+-]?\d{1,3}))?(?:\((\d+)\))?\Z", re.ASCII)
_CIF_TOKEN = re.compile(r"""\s*(?:\#[^\n]*|'(?P<single>(?:[^'\n]|'(?=\S))*)'(?=\s|\Z)|"(?P<double>(?:[^"\n]|"(?=\S))*)"(?=\s|\Z)|(?P<bare>\S+))""")


def _cif_tokens(text: str) -> Iterator[tuple[str, bool]]:
    """Yield ``(text, quoted)``; semicolon text fields and comments are recognized only where CIF allows them."""

    position = 0
    while position < len(text):
        if text[position] == ";" and (position == 0 or text[position - 1] == "\n"):
            end = text.find("\n;", position)
            if end < 0:
                raise ValueError("unterminated CIF text field")
            yield text[position + 1:end], True
            position = end + 2
            if position < len(text) and not text[position].isspace():
                raise ValueError("a CIF text field must be followed by white space")
            continue
        if text[position].isspace():
            position += 1
            continue
        match = _CIF_TOKEN.match(text, position)
        assert match is not None
        position = match.end()
        if (bare := match["bare"]) is not None:
            if bare[0] in "'\"[]$":
                raise ValueError(f"malformed CIF value {bare[:40]!r}")
            yield bare, False
        elif match["single"] is not None or match["double"] is not None:
            yield match["single"] if match["single"] is not None else match["double"], True


def _cif_value(text: str, quoted: bool) -> Any:
    if quoted:
        return text
    if text in {"?", "."}:
        return None
    match = _CIF_NUMBER.match(text)
    if match is None:
        return text
    sign, digits, error, exponent, late = match.groups()
    if error and late:
        raise ValueError(f"CIF number {text!r} has two uncertainties")
    shift = int(exponent or 0)
    value = Decimal(sign + digits).scaleb(shift)
    error = error or late
    if error is None:
        return value
    places = len(digits.partition(".")[2])
    return {"value": value, "uncertainty": Decimal(error).scaleb(shift - places)}


def _load_cif(payload: bytes, artifact: "DataArtifact") -> Any:
    _no_key(artifact)
    try:
        text = payload.decode("utf-8-sig").replace("\r\n", "\n")
    except UnicodeDecodeError as error:
        raise ValueError(f"not UTF-8 text: {error.reason} at byte {error.start}") from error
    tokens = list(_cif_tokens(text))
    if not tokens or tokens[0][1] or not tokens[0][0].lower().startswith("data_") or len(tokens[0][0]) == 5:
        raise ValueError("a CIF file starts with a named data_ block")
    items: dict[str, Any] = {}
    sites: dict[str, Any] = {}
    unaddressed: list[str] = []
    seen: set[str] = set()

    def declare(name: str) -> str:
        name = name.lower()
        if name in seen:
            raise ValueError(f"CIF item {name} is given twice")
        seen.add(name)
        return name

    def reserved(token: tuple[str, bool]) -> bool:
        return not token[1] and (token[0].startswith("_") or token[0].lower() == "loop_"
                                 or re.match(r"(?:data_|save_|global_|stop_)", token[0], re.IGNORECASE) is not None)

    position = 1
    while position < len(tokens):
        word, quoted = tokens[position]
        if not quoted and word.startswith("_"):
            name = declare(word)
            if position + 1 >= len(tokens) or reserved(tokens[position + 1]):
                raise ValueError(f"CIF item {name} has no value")
            items[name] = _cif_value(*tokens[position + 1])
            position += 2
        elif not quoted and word.lower() == "loop_":
            position += 1
            names = []
            while position < len(tokens) and not tokens[position][1] and tokens[position][0].startswith("_"):
                names.append(declare(tokens[position][0]))
                position += 1
            values = []
            while position < len(tokens) and not reserved(tokens[position]):
                values.append(_cif_value(*tokens[position]) if names else None)
                position += 1
            if not names or not values or len(values) % len(names):
                raise ValueError(f"the CIF loop over {names[0] if names else 'nothing'} is ragged or empty")
            if "_atom_site_label" not in names:
                unaddressed.extend(names)
                continue
            start = position - len(values)
            column = names.index("_atom_site_label")
            for offset in range(0, len(values), len(names)):
                label = tokens[start + offset + column][0]
                if label in {"", "?", "."} or label in sites:
                    raise ValueError(f"atom site label {label!r} is empty or repeated")
                row = dict(zip(names, values[offset:offset + len(names)]))
                row["_atom_site_label"] = label
                sites[label] = row
        elif not quoted and word.lower().startswith("data_"):
            raise ValueError("the CIF file has several data blocks; register one file per structure")
        else:
            raise ValueError(f"unexpected CIF text {word[:40]!r}")
    return {"block": tokens[0][0][5:], "items": items, "atom_sites": sites, "unaddressed": sorted(unaddressed)}


SHIPPED_FORMATS = ("cif", "jsonl", "npy", "npz")
# Formats whose whole artifact is a keyed table, like the built-in ``table``.
KEYED_FORMATS = ("jsonl", "table")

for _name, _loader in (("npy", _load_npy), ("npz", _load_npz), ("jsonl", _load_jsonl), ("cif", _load_cif)):
    _register_shipped(_name, _loader)


__all__ = ["KEYED_FORMATS", "MAX_ELEMENTS", "SHIPPED_FORMATS"]
