"""Shipped scientific payload adapters, their selectors and their refusals."""

from __future__ import annotations

import io
import struct
import zipfile
from decimal import Decimal
from pathlib import Path

import pytest

from docforge.cli import main
from docforge.data import (
    DataArtifact, DataError, DataRegistry, DataResolver, candidate_lock, parse_payload, register_format,
    registered_formats, write_lock, write_registry,
)
from docforge.data import adapters, formats


def _parse(format: str, payload: bytes, key=()):
    return parse_payload(DataArtifact("sample", "sample.bin", format, key=key), payload)


def _npy(descr: str, shape: tuple, body: bytes, *, order: bool = False, header: str | None = None) -> bytes:
    text = header if header is not None else repr({"descr": descr, "fortran_order": order, "shape": shape})
    raw = text.encode("latin-1")
    return b"\x93NUMPY\x01\x00" + struct.pack("<H", len(raw)) + raw + body


def _npz(*members: tuple[str, bytes], method: int = zipfile.ZIP_DEFLATED) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", method) as archive:
        for name, payload in members:
            archive.writestr(name, payload)
    return stream.getvalue()


def _refused(format: str, payload: bytes, message: str, key=()) -> None:
    with pytest.raises(DataError, match=message) as caught:
        _parse(format, payload, key)
    assert caught.value.code == "data.corrupt"


def _resolver(root: Path, artifact: DataArtifact, payload: bytes) -> DataResolver:
    (root / artifact.path).write_bytes(payload)
    registry = DataRegistry((artifact,))
    write_registry(root, registry)
    lock = candidate_lock(root, registry)
    write_lock(root, lock)
    return DataResolver(root, registry, lock, mode="pinned")


CIF = b"""data_demo
_cell_length_a 5.431(2)
_cell_length_b 5.431
_chemical_name 'a demo; structure'
_note
;two
lines
;
_unknown ?
loop_
_atom_site_label
_atom_site_type_symbol
_atom_site_fract_x
A1 A 0.25(1) # first
'B 2' B 1.5e-1
loop_ _geom_bond_distance 1.5 1.6
"""


def test_npy_arrays_read_every_numeric_width_in_both_byte_orders() -> None:
    assert _parse("npy", _npy("<f8", (2, 2), struct.pack("<4d", 0.1, 2, 3, 4)))["data"] == [[0.1, 2.0], [3.0, 4.0]]
    assert _parse("npy", _npy(">i2", (2,), struct.pack(">2h", -1, 300)))["data"] == [-1, 300]
    assert _parse("npy", _npy("<f4", (), struct.pack("<f", 0.1)))["data"] == Decimal("0.1")
    assert _parse("npy", _npy("|u1", (2, 0, 3), b""))["data"] == [[], []]


def test_npy_agrees_with_numpy_where_it_is_installed() -> None:
    numpy = pytest.importorskip("numpy")
    source = numpy.arange(24).reshape(2, 3, 4)
    for dtype in ("i1", "<i8", ">i4", "u2", "<f2", ">f4", "f8"):
        for order in "CF":
            stream = io.BytesIO()
            numpy.save(stream, numpy.array(source, dtype=dtype, order=order))
            assert _parse("npy", stream.getvalue())["data"] == source.tolist(), (dtype, order)
    stream = io.BytesIO()
    numpy.savez_compressed(stream, grid=source, scale=numpy.float32(0.3))
    loaded = _parse("npz", stream.getvalue())
    assert loaded["grid"]["data"] == source.tolist() and loaded["scale"]["data"] == Decimal("0.3")
    stream = io.BytesIO()
    numpy.save(stream, numpy.array([{"run": "code"}], dtype=object), allow_pickle=True)
    _refused("npy", stream.getvalue(), "unsupported NPY dtype")


@pytest.mark.parametrize(("payload", "message"), [
    (b"junk", "not an NPY"),
    (_npy("|O", (1,), b"cos\nsystem\n"), "unsupported NPY dtype"),
    (_npy("<c8", (1,), b"\0" * 8), "unsupported NPY dtype"),
    (_npy("|b1", (1,), b"\1"), "unsupported NPY dtype"),
    (_npy("=f8", (1,), b"\0" * 8), "unsupported NPY dtype"),
    (_npy("|f8", (1,), b"\0" * 8), "ambiguous byte order"),
    (_npy("<f8", (2,), b"\0" * 8), "its shape needs 16"),
    (_npy("<f8", (1,), b"\0" * 9), "its shape needs 8"),
    (_npy("<f8", (-1,), b""), "shape or order"),
    (_npy("<f8", (True,), b"\0" * 8), "shape or order"),
    (_npy("<f8", (10**9, 10**9), b""), "more than the"),
    (_npy("<f8", (10**9, 0), b""), "more than the"),
    (_npy("<f8", (1,), struct.pack("<d", float("nan"))), "not finite"),
    (_npy("", (), b"", header="__import__('os').getcwd()"), "not a literal"),
    (_npy("", (), b"", header="{'descr': '<f8'}"), "must declare"),
    (b"\x93NUMPY\x01\x00\xff\xffshort", "truncated"),
    (b"\x93NUMPY\x09\x00\x00\x00", "unsupported NPY version"),
])
def test_bad_npy_payloads_are_refused(payload: bytes, message: str) -> None:
    _refused("npy", payload, message)


def test_bad_npz_archives_are_refused(monkeypatch) -> None:
    good = _npy("|u1", (1,), b"\1")
    _refused("npz", b"PK junk", "not a readable NPZ")
    _refused("npz", _npz(), "no arrays")
    _refused("npz", _npz(("../x.npy", good)), "unexpected NPZ member")
    _refused("npz", _npz(("x.txt", b"x")), "unexpected NPZ member")
    with pytest.warns(UserWarning, match="Duplicate"):
        repeated = _npz(("x.npy", good), ("x.npy", good))
    _refused("npz", repeated, "repeats array")
    _refused("npz", _npz(("x.npy", _npy("|O", (1,), b"."))), "array 'x': unsupported NPY dtype")
    monkeypatch.setattr(adapters, "MAX_ELEMENTS", 10)
    _refused("npz", _npz(("x.npy", b"\0" * 1_000_000)), "larger than this reader accepts")
    _refused("npz", _npz(("a.npy", _npy("|u1", (6,), b"\0" * 6)), ("b.npy", _npy("|u1", (6,), b"\0" * 6))), "more than the 4")


def test_json_lines_records_resolve_by_key_and_pin_their_bytes(tmp_path: Path) -> None:
    artifact = DataArtifact("runs", "runs.jsonl", "jsonl", key=("case", "run"), units={"energy": "eV"})
    payload = b'{"case":"a","run":"1","energy":1.250}\n{"run":"2","case":"a","energy":null}\n'
    resolver = _resolver(tmp_path, artifact, payload)
    datum = resolver.resolve("data:runs#row[case=a,run=1]/energy")
    assert (str(datum.value.value), datum.value.unit) == ("1.250", "eV")
    assert len(resolver.resolve_table("data:runs").records) == 2
    for selector, code in (("row[case=a]/energy", "data.selector_ambiguous"), ("row[energy=1.25]", "data.selector_key"),
                           ("/0/energy", "data.selector_format"), ("row[case=a,run=2]/energy", "data.value_empty")):
        with pytest.raises(DataError) as caught:
            resolver.resolve(f"data:runs#{selector}")
        assert caught.value.code == code
    (tmp_path / "runs.jsonl").write_bytes(payload.replace(b"1.250", b"1.251"))
    with pytest.raises(DataError):
        DataResolver(tmp_path, resolver.registry, resolver.lock, mode="pinned").resolve("data:runs#row[case=a,run=1]/energy")


@pytest.mark.parametrize(("payload", "message"), [
    (b'{"id":"a","x":1}\n{"id":"a","x":2}', "duplicate key"),
    (b'{"id":1,"x":1}', "non-text value in key"),
    (b'{"id":"a","x":1}\n{"id":"b"}', "fields of line 1: x"),
    (b'{"id":"a","x":1,"x":2}', "line 1 is not one JSON value"),
    (b'{"id":"a","x":NaN}', "line 1 is not one JSON value"),
    (b'{"id":"a","x":[1]}', "not a scalar"),
    (b'{"id":"a"}\n\n{"id":"b"}', "line 2 is not one JSON value"),
    (b'{"id":"a"}{"id":"b"}', "line 1 is not one JSON value"),
    (b"[1]", "must be a JSON object"), (b"", "no columns"), (b"\xff", "not UTF-8"),
])
def test_bad_json_lines_are_refused(payload: bytes, message: str) -> None:
    _refused("jsonl", payload, message, ("id",))


def test_json_lines_need_a_key_and_tree_formats_refuse_one() -> None:
    _refused("jsonl", b'{"id":"a"}', "need the key")
    for format in ("npy", "npz", "cif"):
        _refused(format, b"", "key columns do not apply", ("id",))


def test_cif_values_sites_and_uncertainties(tmp_path: Path) -> None:
    resolver = _resolver(tmp_path, DataArtifact("cell", "cell.cif", "cif", units={"/items/_cell_length_a": "Å"}), CIF)
    length = resolver.resolve("data:cell#/items/_cell_length_a").value
    assert (length.value, length.uncertainty, length.unit) == (Decimal("5.431"), Decimal("0.002"), "Å")
    assert resolver.resolve("data:cell#/atom_sites/A1/_atom_site_fract_x").value.uncertainty == Decimal("0.01")
    assert resolver.resolve("data:cell#/atom_sites/B 2/_atom_site_fract_x").value.value == Decimal("0.15")
    assert resolver.resolve("data:cell#/items/_note").value == "two\nlines"
    assert resolver.resolve("data:cell#/unaddressed").value == ["_geom_bond_distance"]
    for selector, code in (("/atom_sites/0", "data.selector_no_match"), ("/items/_unknown", "data.value_empty"),
                           ("row[a=b]", "data.selector_format")):
        with pytest.raises(DataError) as caught:
            resolver.resolve(f"data:cell#{selector}")
        assert caught.value.code == code


@pytest.mark.parametrize(("payload", "message"), [
    (b"", "named data_ block"), (b"data_\n_a 1", "named data_ block"),
    (b"data_a\n_x 1\ndata_b\n_x 2", "several data blocks"),
    (b"data_a\n_x 1\n_X 2", "given twice"), (b"data_a\n_x\n_y 1", "has no value"),
    (b"data_a\nloop_ _a _b 1 2 3", "ragged"), (b"data_a\nloop_ _a", "ragged or empty"), (b"data_a\nloop_ 1 2", "ragged"),
    (b"data_a\nloop_ _atom_site_label A1 A1", "empty or repeated"), (b"data_a\nloop_ _atom_site_label ?", "empty or repeated"),
    (b"data_a\n_x 'open", "malformed CIF value"), (b"data_a\n_x\n;open", "unterminated"),
    (b"data_a\n_x 1 2", "unexpected CIF text"), (b"data_a\nsave_x\n_x 1", "unexpected CIF text"), (b"data_\xff", "not UTF-8"),
])
def test_bad_cif_payloads_are_refused(payload: bytes, message: str) -> None:
    _refused("cif", payload, message)


def test_shipped_formats_work_in_the_command_and_consumers_can_still_claim_their_names(tmp_path: Path, capsys, monkeypatch) -> None:
    assert {"cif", "jsonl", "npy", "npz"} <= set(registered_formats())
    _resolver(tmp_path, DataArtifact("cell", "cell.cif", "cif"), CIF)
    assert main(["data", "verify", "--workspace", str(tmp_path)]) == 0
    monkeypatch.setattr(formats, "_LOADERS", dict(formats._LOADERS))
    monkeypatch.setattr(formats, "_SHIPPED", set(formats._SHIPPED))
    register_format("npy", lambda payload, artifact: {"own": 1})
    assert _parse("npy", b"") == {"own": 1}
    with pytest.raises(ValueError, match="already registered"):
        register_format("npy", lambda payload, artifact: {})
