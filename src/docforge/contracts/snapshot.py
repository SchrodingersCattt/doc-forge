"""The resolved inputs of one build, as a single comparable identity.

Every backend output of one build (HTML, DOCX, PDF, a standalone figure)
reports the digest of the same ``Snapshot``.  Two outputs with the same
snapshot digest were produced from the same pinned bytes; that says nothing
about whether their backends rendered those bytes equally well.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from .digest import Digest, digest_json, parse_digest
from .ids import validate_id
from .paths import portable_path


SNAPSHOT_SCHEMA = "docforge.snapshot.v1"

_PIN_FIELDS = frozenset({"role", "id", "digest", "path"})
_SNAPSHOT_FIELDS = frozenset({"schema", "digest", "pins"})


@dataclass(frozen=True)
class InputPin:
    """One input fixed to the bytes that were actually used.

    ``role`` is an open label in logical-id grammar (``source``, ``data``,
    ``figure``, ``config``, ``toolchain``, ...).  ``id`` is the logical id of
    the input within that role.  ``digest`` is the digest of its bytes, taken
    from the working tree as built, so uncommitted and untracked files are
    pinned as they are.  ``path`` is an optional workspace-relative location
    kept for people reading the manifest; it is not part of the snapshot
    digest, so moving a file without changing it keeps the snapshot.
    """

    role: str
    id: str
    digest: Digest
    path: str = ""

    def __post_init__(self) -> None:
        validate_id(self.role, label="pin role")
        validate_id(self.id, label=f"{self.role} pin id")
        parse_digest(self.digest, label=f"digest of {self.role} pin {self.id}")
        if not isinstance(self.path, str):
            raise ValueError(f"path of {self.role} pin {self.id} must be a string, got {type(self.path).__name__}")
        if self.path:
            object.__setattr__(self, "path", portable_path(self.path, label=f"path of {self.role} pin {self.id}"))

    def to_dict(self) -> dict[str, str]:
        payload = {"role": self.role, "id": self.id, "digest": self.digest}
        if self.path:
            payload["path"] = self.path
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "InputPin":
        if not isinstance(value, Mapping):
            raise ValueError(f"snapshot pin must be a mapping, got {type(value).__name__}")
        unknown = sorted(str(key) for key in value if key not in _PIN_FIELDS)
        if unknown:
            raise ValueError(f"snapshot pin has unknown field(s): {', '.join(unknown)}")
        missing = [name for name in ("role", "id", "digest") if name not in value]
        if missing:
            raise ValueError(f"snapshot pin is missing field(s): {', '.join(missing)}")
        return cls(role=value["role"], id=value["id"], digest=value["digest"], path=value.get("path", ""))


@dataclass(frozen=True)
class Snapshot:
    """A set of ``InputPin`` items, unique by ``(role, id)`` and stored sorted.

    The order in which pins are supplied does not matter: two snapshots with
    the same pins are equal and have the same digest.
    """

    pins: tuple[InputPin, ...] = ()

    def __post_init__(self) -> None:
        if isinstance(self.pins, (str, bytes)) or not isinstance(self.pins, (list, tuple)):
            raise ValueError(f"snapshot pins must be a list of InputPin, got {type(self.pins).__name__}")
        seen: set[tuple[str, str]] = set()
        for pin in self.pins:
            if not isinstance(pin, InputPin):
                raise ValueError(f"snapshot pins must be InputPin objects, got {type(pin).__name__}")
            if (pin.role, pin.id) in seen:
                raise ValueError(f"snapshot pins {pin.role} input {pin.id!r} more than once")
            seen.add((pin.role, pin.id))
        object.__setattr__(self, "pins", tuple(sorted(self.pins, key=lambda pin: (pin.role, pin.id))))

    @property
    def digest(self) -> Digest:
        """Digest over the schema and every pin's role, id and digest (not its path)."""

        return digest_json({
            "schema": SNAPSHOT_SCHEMA,
            "pins": [{"role": pin.role, "id": pin.id, "digest": pin.digest} for pin in self.pins],
        })

    def get(self, role: str, id: str) -> InputPin:
        """Return the pin for ``(role, id)``; raise ``KeyError`` naming it when absent."""

        for pin in self.pins:
            if pin.role == role and pin.id == id:
                return pin
        raise KeyError(f"snapshot has no {role} pin {id!r}")

    def to_dict(self) -> dict[str, Any]:
        return {"schema": SNAPSHOT_SCHEMA, "digest": self.digest, "pins": [pin.to_dict() for pin in self.pins]}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Snapshot":
        """Rebuild a snapshot; refuse an unknown schema, unknown fields or a digest that does not match."""

        if not isinstance(value, Mapping):
            raise ValueError(f"snapshot must be a mapping, got {type(value).__name__}")
        unknown = sorted(str(key) for key in value if key not in _SNAPSHOT_FIELDS)
        if unknown:
            raise ValueError(f"snapshot has unknown field(s): {', '.join(unknown)}")
        if value.get("schema") != SNAPSHOT_SCHEMA:
            raise ValueError(f"unsupported snapshot schema: {value.get('schema')!r} (expected {SNAPSHOT_SCHEMA})")
        missing = [name for name in ("digest", "pins") if name not in value]
        if missing:
            raise ValueError(f"snapshot is missing field(s): {', '.join(missing)}")
        stored = parse_digest(value["digest"], label="snapshot digest")
        pins = value["pins"]
        if isinstance(pins, (str, bytes)) or not isinstance(pins, (list, tuple)):
            raise ValueError(f"snapshot pins must be a list, got {type(pins).__name__}")
        snapshot = cls(tuple(InputPin.from_dict(item) for item in pins))
        if snapshot.digest != stored:
            raise ValueError(f"snapshot does not match its digest: stored {stored}, pins give {snapshot.digest}")
        return snapshot


__all__ = ["SNAPSHOT_SCHEMA", "InputPin", "Snapshot"]
