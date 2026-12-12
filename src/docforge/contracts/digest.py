"""Digest strings, strict canonical JSON and artifact version identities.

A digest proves that two byte strings are identical.  It does not prove that
the bytes are scientifically correct, that a computation was executed, or that
anyone reviewed the result.  Receipts (``docforge.contracts.receipt``) carry
those separate statements.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
from pathlib import Path
from typing import Any

from ..pipeline.models import sha256_file


# A digest is a plain string so it can be stored in JSON, compared with ``==``
# and embedded in a ``ResourceRef`` without conversion.
Digest = str

DIGEST_ALGORITHM = "sha256"
_DIGEST_RE = re.compile(r"sha256:[0-9a-f]{64}")
_HEX_RE = re.compile(r"[0-9a-f]{64}")


def is_digest(value: object) -> bool:
    """Return True when *value* is a ``sha256:<64 lowercase hex>`` string."""

    return isinstance(value, str) and _DIGEST_RE.fullmatch(value) is not None


def parse_digest(value: object, *, label: str = "digest") -> Digest:
    """Return *value* unchanged when it is a digest; raise ``ValueError`` otherwise.

    Upper-case hex, a bare hex string and other algorithms are rejected rather
    than normalized, so one payload has exactly one digest string.
    """

    if not is_digest(value):
        raise ValueError(f"{label} must be 'sha256:' followed by 64 lowercase hex digits: {value!r}")
    return str(value)


def digest_from_hex(hexdigest: str, *, label: str = "sha256") -> Digest:
    """Wrap a bare lowercase SHA-256 hex string (as in ``ArtifactRef.sha256``)."""

    if not isinstance(hexdigest, str) or _HEX_RE.fullmatch(hexdigest) is None:
        raise ValueError(f"{label} must be 64 lowercase hex digits: {hexdigest!r}")
    return f"{DIGEST_ALGORITHM}:{hexdigest}"


def digest_hex(digest: Digest) -> str:
    """Return the bare hex part of a digest (for ``ArtifactRef.sha256`` and checksum files)."""

    return parse_digest(digest).split(":", 1)[1]


def digest_bytes(payload: bytes) -> Digest:
    """Digest of an in-memory byte string."""

    if not isinstance(payload, (bytes, bytearray, memoryview)):
        raise TypeError(f"digest_bytes expects bytes, got {type(payload).__name__}; encode text explicitly")
    return f"{DIGEST_ALGORITHM}:{hashlib.sha256(payload).hexdigest()}"


def digest_file(path: str | os.PathLike[str]) -> Digest:
    """Digest of a file's bytes, read in chunks so large payloads are not loaded at once."""

    return f"{DIGEST_ALGORITHM}:{sha256_file(Path(path))}"


def _child(path: str, key: str) -> str:
    return f"{path}.{key}" if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", key) else f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def _check_json(value: Any, path: str) -> None:
    """Raise an error naming *path* when *value* is not strict JSON data."""

    if value is None or isinstance(value, bool):
        return
    if isinstance(value, str):
        try:
            value.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise ValueError(f"canonical JSON: string at {path} is not valid Unicode text (unpaired surrogate)") from exc
        return
    if isinstance(value, int):
        return
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"canonical JSON: non-finite number at {path}: {value!r}")
        return
    if isinstance(value, dict):
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"canonical JSON: object key at {path} must be a string, got {type(key).__name__}: {key!r}")
            _check_json(key, f"{path} (key {key!r})")
            _check_json(item, _child(path, key))
        return
    if isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_json(item, f"{path}[{index}]")
        return
    raise TypeError(f"canonical JSON: unsupported type at {path}: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Serialize *value* as strict, unredacted, deterministic JSON text.

    This is not ``docforge.pipeline.models.canonical_json``.  That function
    feeds build manifests: it replaces path-like strings with a placeholder
    and stringifies unknown objects, so two different scientific payloads can
    serialize identically.  This function never changes a value.

    Rules: object keys sorted by code point, separators ``,`` and ``:`` with
    no whitespace, non-ASCII characters written as themselves (encode the
    result as UTF-8).  Only ``dict`` with string keys, ``list``/``tuple``,
    ``str``, ``int``, ``float``, ``bool`` and ``None`` are accepted.  NaN and
    infinities, non-string keys and every other type (``Path``, ``set``,
    ``bytes``, dataclasses, ...) raise ``TypeError`` or ``ValueError`` naming
    the JSON path of the offending value, for example ``$.rows[3].energy``.

    A tuple serializes as a JSON array.  Numbers keep their Python type:
    ``1`` serializes as ``1`` and ``1.0`` as ``1.0``, so they are different
    payloads with different digests, and ``0.0`` differs from ``-0.0``.
    Strings are not Unicode-normalized.
    """

    _check_json(value, "$")
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def digest_json(value: Any) -> Digest:
    """Digest of the UTF-8 encoding of ``canonical_json(value)``."""

    return digest_bytes(canonical_json(value).encode("utf-8"))


def version_id(payload_digest: Digest, *, provenance_digest: Digest | None = None, schema: str = "") -> Digest:
    """Identity of one artifact version.

    A logical id names a resource across time; a version names the actual
    payload together with the provenance that is relevant to it.  The version
    id is the digest of the canonical JSON object
    ``{"payload": ..., "provenance": ..., "schema": ...}``.

    * ``payload_digest`` is the digest of the artifact's bytes (or of its
      canonical JSON).
    * ``provenance_digest`` is the digest of whatever the producer declares as
      relevant provenance, typically a receipt digest.  The same bytes with
      different provenance are different versions; ``None`` means no
      provenance was recorded, which is itself a distinct version.
    * ``schema`` names the payload's schema or media type so the same bytes
      read under two schemas are not confused.

    The result identifies a version; it says nothing about whether the
    payload is correct or whether the recorded provenance is true.
    """

    if not isinstance(schema, str):
        raise TypeError(f"version schema must be a string, got {type(schema).__name__}")
    return digest_json({
        "payload": parse_digest(payload_digest, label="payload digest"),
        "provenance": None if provenance_digest is None else parse_digest(provenance_digest, label="provenance digest"),
        "schema": schema,
    })


__all__ = [
    "DIGEST_ALGORITHM", "Digest", "canonical_json", "digest_bytes", "digest_file", "digest_from_hex", "digest_hex",
    "digest_json", "is_digest", "parse_digest", "version_id",
]
