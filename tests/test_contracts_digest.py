"""Digest strings, strict canonical JSON and version identities."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest

from docforge.contracts import (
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
from docforge.pipeline.models import canonical_json as manifest_canonical_json

HEX = hashlib.sha256(b"abc").hexdigest()


def test_digest_form() -> None:
    digest = digest_bytes(b"abc")
    assert digest == f"sha256:{HEX}"
    assert is_digest(digest)
    assert parse_digest(digest) == digest
    assert digest_hex(digest) == HEX
    assert digest_from_hex(HEX) == digest


@pytest.mark.parametrize(
    "value",
    [HEX, f"sha256:{HEX.upper()}", f"SHA256:{HEX}", f"sha256:{HEX[:-1]}", f"sha256:{HEX}0", f"md5:{HEX[:32]}",
     f"sha256:{HEX}\n", f" sha256:{HEX}", "", None, 7, b"sha256:" + HEX.encode()],
)
def test_non_digests_are_rejected(value: object) -> None:
    assert not is_digest(value)
    with pytest.raises(ValueError, match="payload digest"):
        parse_digest(value, label="payload digest")


def test_digest_from_hex_rejects_other_forms() -> None:
    for value in (f"sha256:{HEX}", HEX.upper(), HEX[:10], None):
        with pytest.raises(ValueError, match="64 lowercase hex"):
            digest_from_hex(value)


def test_digest_bytes_refuses_text() -> None:
    with pytest.raises(TypeError, match="encode text explicitly"):
        digest_bytes("abc")  # type: ignore[arg-type]


def test_digest_file_matches_bytes_for_a_multi_chunk_file(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 5000  # larger than one read chunk
    path = tmp_path / "payload.bin"
    path.write_bytes(payload)
    assert digest_file(path) == digest_bytes(payload)
    assert digest_file(str(path)) == digest_bytes(payload)
    with pytest.raises(FileNotFoundError):
        digest_file(tmp_path / "missing.bin")


def test_canonical_json_is_sorted_compact_and_unescaped() -> None:
    value = {"b": [1, 2.5, True, None], "a": {"z": "é", "y": "x"}, "c": ("t", 1)}
    assert canonical_json(value) == '{"a":{"y":"x","z":"é"},"b":[1,2.5,true,null],"c":["t",1]}'


def test_digest_is_stable_across_key_order() -> None:
    first = {"energy": 1.25, "unit": "eV", "rows": [{"a": 1, "b": 2}]}
    second = {"rows": [{"b": 2, "a": 1}], "unit": "eV", "energy": 1.25}
    assert canonical_json(first) == canonical_json(second)
    assert digest_json(first) == digest_json(second)
    assert digest_json(first) == digest_bytes(canonical_json(first).encode("utf-8"))


def test_list_order_and_number_type_are_part_of_the_payload() -> None:
    assert digest_json([1, 2]) != digest_json([2, 1])
    assert canonical_json(1) == "1" and canonical_json(1.0) == "1.0"
    assert digest_json({"value": 1}) != digest_json({"value": 1.0})
    assert digest_json(0.0) != digest_json(-0.0)
    assert digest_json(True) != digest_json(1)


def test_canonical_json_is_not_the_redacting_manifest_serializer() -> None:
    first = {"selector": "/rows/3/energy"}
    second = {"selector": "/rows/4/energy"}
    # The manifest serializer hides path-like strings, so it cannot tell these apart.
    assert manifest_canonical_json(first) == manifest_canonical_json(second)
    assert canonical_json(first) != canonical_json(second)
    assert "/rows/3/energy" in canonical_json(first)


@pytest.mark.parametrize(
    ("value", "error", "path"),
    [
        ({"rows": [{"energy": float("nan")}]}, ValueError, "$.rows[0].energy"),
        ({"rows": [1, float("inf")]}, ValueError, "$.rows[1]"),
        ([float("-inf")], ValueError, "$[0]"),
        ({"a": {1: "x"}}, TypeError, "$.a"),
        ({"a": {None: "x"}}, TypeError, "$.a"),
        ({"a": [Path("x")]}, TypeError, "$.a[0]"),
        ({"a": {"b c": {1, 2}}}, TypeError, '$.a["b c"]'),
        ({"a": b"bytes"}, TypeError, "$.a"),
        (object(), TypeError, "$"),
        ({"a": "\ud800"}, ValueError, "$.a"),
    ],
)
def test_canonical_json_rejections_name_the_json_path(value: object, error: type, path: str) -> None:
    with pytest.raises(error) as caught:
        canonical_json(value)
    assert path in str(caught.value)
    with pytest.raises(error):
        digest_json(value)


def test_version_identifies_payload_and_provenance() -> None:
    payload = digest_bytes(b"1.25")
    receipt_a = digest_bytes(b"run a")
    receipt_b = digest_bytes(b"run b")
    bare = version_id(payload)
    assert is_digest(bare)
    assert bare != payload
    assert version_id(payload) == bare
    # Same bytes, different provenance: different versions.
    assert len({bare, version_id(payload, provenance_digest=receipt_a), version_id(payload, provenance_digest=receipt_b)}) == 3
    # Same bytes and provenance read under another schema: a different version.
    assert version_id(payload, provenance_digest=receipt_a, schema="example.table.v1") != version_id(
        payload, provenance_digest=receipt_a
    )
    assert version_id(payload, provenance_digest=receipt_a, schema="") == digest_json(
        {"payload": payload, "provenance": receipt_a, "schema": ""}
    )


def test_version_id_rejects_bad_digests() -> None:
    payload = digest_bytes(b"x")
    with pytest.raises(ValueError, match="payload digest"):
        version_id(HEX)
    with pytest.raises(ValueError, match="provenance digest"):
        version_id(payload, provenance_digest="unknown")
    with pytest.raises(TypeError, match="schema"):
        version_id(payload, schema=None)  # type: ignore[arg-type]
