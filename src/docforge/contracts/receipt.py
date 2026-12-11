"""One receipt envelope for transforms, imports, renders, checks and reviews.

A receipt states what an actor did to which inputs and outputs, and how
strong the evidence for that statement is.  It records; it does not prove.
The digests in it show that named bytes are the same bytes, not that the
work was scientifically right.

A receipt never claims more than its caller recorded.  There is no helper
that builds a ``recorded`` receipt from a finished output alone: the caller
passes the digests it actually observed, at the time it observed them.
"""

from __future__ import annotations

import copy
import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from ..pipeline.models import confined_path
from ..publish import publish_file, staged_output
from .digest import Digest, canonical_json, digest_json, parse_digest
from .ids import ResourceRef, _text_problem, parse_ref, validate_id
from .paths import absolute_path_locations, is_absolute_path


RECEIPT_SCHEMA = "docforge.receipt.v1"

# How the statement in the receipt is backed (issue 81, section 3).
#   recorded     the actor captured inputs, parameters and outputs while it ran
#   imported     evidence produced elsewhere or entered by hand, taken on trust
#   replayed     a recorded operation was executed again and its outputs compared
#   unknown      a result exists but nobody can say how it was produced
#   unavailable  evidence was required and could not be obtained
EVIDENCE_LEVELS = ("recorded", "imported", "replayed", "unknown", "unavailable")
RECEIPT_STATUSES = ("pass", "fail", "not_applicable")
ACTOR_TYPES = ("tool", "human", "agent")

_TIMESTAMP_RE = re.compile(
    r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d{1,6})?(?:Z|[+-](\d{2}):(\d{2}))",
    re.ASCII,  # without it ``\d`` also matches non-ASCII digits
)
_BINDING_FIELDS = frozenset({"role", "ref", "digest"})
_ACTOR_FIELDS = frozenset({"type", "id", "version"})
_RECEIPT_FIELDS = frozenset({
    "schema", "digest", "kind", "subject", "inputs", "outputs", "actor", "parameters", "evidence", "status",
    "policy", "limitations", "created_at",
})
_REQUIRED_FIELDS = ("schema", "digest", "kind", "subject", "actor", "evidence", "status")


def _plain_text(value: object, *, label: str, allow_empty: bool) -> str:
    """Validate one free-text field: one trimmed line of encodable text that is not an absolute path."""

    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string, got {type(value).__name__}")
    if not value and not allow_empty:
        raise ValueError(f"{label} must not be empty")
    if value != value.strip():
        raise ValueError(f"{label} must not start or end with whitespace: {value!r}")
    problem = _text_problem(value)
    if problem:
        raise ValueError(f"{label} contains {problem}: {value!r}")
    if is_absolute_path(value):
        raise ValueError(f"{label} must not be an absolute path: {value!r}")
    return value


def _mapping(value: object, *, label: str, allowed: frozenset[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label} must be a mapping, got {type(value).__name__}")
    unknown = sorted(str(key) for key in value if key not in allowed)
    if unknown:
        raise ValueError(f"{label} has unknown field(s): {', '.join(unknown)}")
    return value


def _sequence(value: object, *, label: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{label} must be a list, got {type(value).__name__}")
    return tuple(value)


@dataclass(frozen=True)
class Actor:
    """Who or what made the statement: a tool, a human reviewer or an agent.

    ``id`` is an opaque identity such as a tool name or a reviewer handle.
    ``version`` is optional free text (a release number or a code digest).
    The envelope stores what it is told; it does not authenticate the actor.
    """

    type: str
    id: str
    version: str = ""

    def __post_init__(self) -> None:
        if self.type not in ACTOR_TYPES:
            raise ValueError(f"actor type must be one of {', '.join(ACTOR_TYPES)}: {self.type!r}")
        _plain_text(self.id, label="actor id", allow_empty=False)
        _plain_text(self.version, label=f"actor {self.id} version", allow_empty=True)

    def to_dict(self) -> dict[str, str]:
        return {"type": self.type, "id": self.id, "version": self.version}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Actor":
        value = _mapping(value, label="receipt actor", allowed=_ACTOR_FIELDS)
        for name in ("type", "id"):
            if name not in value:
                raise ValueError(f"receipt actor is missing field: {name}")
        return cls(type=value["type"], id=value["id"], version=value.get("version", ""))


@dataclass(frozen=True)
class Binding:
    """One input or output of the receipted operation.

    ``role`` says how the resource took part (``source``, ``plot-data``,
    ``output``; logical-id grammar, open vocabulary).  ``ref`` is
    ``ResourceRef`` text and may pin a version.  ``digest`` is the digest of
    the bytes the actor actually read or wrote; it is required, so a binding
    cannot name a resource without saying which bytes were involved.
    """

    role: str
    ref: str
    digest: Digest

    def __post_init__(self) -> None:
        validate_id(self.role, label="binding role")
        object.__setattr__(self, "ref", str(parse_ref(self.ref)))
        parse_digest(self.digest, label=f"digest of binding {self.role} {self.ref}")

    def to_dict(self) -> dict[str, str]:
        return {"role": self.role, "ref": self.ref, "digest": self.digest}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Binding":
        value = _mapping(value, label="receipt binding", allowed=_BINDING_FIELDS)
        missing = sorted(_BINDING_FIELDS - set(value))
        if missing:
            raise ValueError(f"receipt binding is missing field(s): {', '.join(missing)}")
        return cls(role=value["role"], ref=value["ref"], digest=value["digest"])


def _bindings(values: object, *, label: str) -> tuple[Binding, ...]:
    items = _sequence(values, label=label)
    seen: set[tuple[str, str]] = set()
    for item in items:
        if not isinstance(item, Binding):
            raise ValueError(f"{label} must contain Binding objects, got {type(item).__name__}")
        key = (item.role, item.ref)
        if key in seen:
            raise ValueError(f"{label} bind {item.ref} twice in role {item.role!r}")
        seen.add(key)
    return items


def _timestamp(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError(f"receipt created_at must be a string, got {type(value).__name__}")
    if not value:
        return value
    match = _TIMESTAMP_RE.fullmatch(value)
    if match is None:
        raise ValueError(
            f"receipt created_at must be ISO-8601 with a UTC offset, such as 2026-01-31T12:00:00+00:00: {value!r}"
        )
    year, month, day, hour, minute, second = (int(part) for part in match.groups()[:6])
    offset_hours, offset_minutes = (int(part) if part else 0 for part in match.groups()[6:])
    try:
        datetime(year, month, day, hour, minute, second)
    except ValueError as exc:
        raise ValueError(f"receipt created_at is not a real date and time: {value!r}") from exc
    if offset_hours > 23 or offset_minutes > 59:
        raise ValueError(f"receipt created_at has an invalid UTC offset: {value!r}")
    return value


def utc_timestamp() -> str:
    """Current time in the form ``created_at`` accepts, to the second, in UTC."""

    return datetime.now(timezone.utc).isoformat(timespec="seconds")


@dataclass(frozen=True)
class Receipt:
    """A ``docforge.receipt.v1`` record.

    * ``kind`` names the operation (``data.transform``, ``figure.render``,
      ``audit.check``, ``review``).  Logical-id grammar, open vocabulary.
    * ``subject`` is the ``ResourceRef`` text the receipt is about.
    * ``inputs`` / ``outputs`` are the ``Binding`` items actually read and
      written, in the order the caller gives them (order is content).
    * ``actor`` made the statement.
    * ``parameters`` is strict JSON data.  A string in it that starts like
      an absolute path is refused (see ``is_absolute_path`` for what that
      prefix test does and does not catch).
    * ``evidence`` is one of ``EVIDENCE_LEVELS``; ``status`` one of
      ``RECEIPT_STATUSES``.
    * ``policy`` optionally names the policy id/version the work was judged
      against.
    * ``limitations`` are plain statements of what the receipt does not show.
      Each is one trimmed line of text and, like the actor id and the policy,
      must not start like an absolute path.
    * ``created_at`` is optional and excluded from ``digest``, so the same
      work recorded twice has the same receipt digest.

    Two rules keep a receipt from overstating itself.  ``recorded`` and
    ``replayed`` receipts must bind at least one input or output digest.  A
    receipt whose evidence is ``unknown`` or ``unavailable`` cannot have
    status ``pass``.

    The dataclass is frozen but ``parameters`` is a ``dict``: do not mutate
    it after construction, because ``digest`` is computed from the current
    content.  For the same reason a receipt is not hashable; key by
    ``receipt.digest``.
    """

    kind: str
    subject: str
    actor: Actor
    evidence: str
    status: str
    inputs: tuple[Binding, ...] = ()
    outputs: tuple[Binding, ...] = ()
    parameters: Mapping[str, Any] = field(default_factory=dict)
    policy: str = ""
    limitations: tuple[str, ...] = ()
    created_at: str = ""

    def __post_init__(self) -> None:
        validate_id(self.kind, label="receipt kind")
        object.__setattr__(self, "subject", str(parse_ref(self.subject)))
        label = f"receipt {self.kind} for {self.subject}"
        if not isinstance(self.actor, Actor):
            raise ValueError(f"{label}: actor must be an Actor, got {type(self.actor).__name__}")
        if self.evidence not in EVIDENCE_LEVELS:
            raise ValueError(f"{label}: evidence must be one of {', '.join(EVIDENCE_LEVELS)}: {self.evidence!r}")
        if self.status not in RECEIPT_STATUSES:
            raise ValueError(f"{label}: status must be one of {', '.join(RECEIPT_STATUSES)}: {self.status!r}")
        object.__setattr__(self, "inputs", _bindings(self.inputs, label=f"{label}: inputs"))
        object.__setattr__(self, "outputs", _bindings(self.outputs, label=f"{label}: outputs"))
        if not isinstance(self.parameters, dict):
            raise ValueError(f"{label}: parameters must be a dict, got {type(self.parameters).__name__}")
        # Round-tripping through canonical JSON validates the data and gives the
        # receipt its own copy, with tuples stored the way they will be read back.
        parameters = json.loads(canonical_json(self.parameters))
        leaked = absolute_path_locations(parameters)
        if leaked:
            raise ValueError(
                f"{label}: parameters hold an absolute path at {', '.join(leaked)}; "
                "store a workspace-relative path or a resource reference instead"
            )
        object.__setattr__(self, "parameters", parameters)
        _plain_text(self.policy, label=f"{label}: policy", allow_empty=True)
        limitations = _sequence(self.limitations, label=f"{label}: limitations")
        for item in limitations:
            _plain_text(item, label=f"{label}: limitation", allow_empty=False)
        object.__setattr__(self, "limitations", limitations)
        object.__setattr__(self, "created_at", _timestamp(self.created_at))
        if self.evidence in {"recorded", "replayed"} and not (self.inputs or self.outputs):
            raise ValueError(f"{label}: a {self.evidence} receipt must bind at least one input or output digest")
        if self.evidence in {"unknown", "unavailable"} and self.status == "pass":
            raise ValueError(f"{label}: evidence {self.evidence!r} cannot have status 'pass'")

    @classmethod
    def for_unavailable(
        cls, subject: ResourceRef | str, kind: str, reason: str, *, actor: Actor | None = None,
    ) -> "Receipt":
        """Record honestly that evidence for *subject* could not be obtained.

        The receipt has evidence ``unavailable``, status ``not_applicable``,
        no bindings, and *reason* as its only limitation.  It never satisfies
        a requirement for a passing receipt.
        """

        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("an unavailable-evidence receipt needs a reason")
        return cls(
            kind=kind, subject=str(parse_ref(subject)),
            actor=actor or Actor("tool", "docforge.contracts"),
            evidence="unavailable", status="not_applicable", limitations=(reason,),
        )

    def _content(self) -> dict[str, Any]:
        return {
            "schema": RECEIPT_SCHEMA,
            "kind": self.kind,
            "subject": self.subject,
            "inputs": [item.to_dict() for item in self.inputs],
            "outputs": [item.to_dict() for item in self.outputs],
            "actor": self.actor.to_dict(),
            "parameters": self.parameters,
            "evidence": self.evidence,
            "status": self.status,
            "policy": self.policy,
            "limitations": list(self.limitations),
        }

    @property
    def digest(self) -> Digest:
        """Digest of the receipt content, without ``created_at``."""

        return digest_json(self._content())

    def to_dict(self) -> dict[str, Any]:
        payload = self._content()
        payload["digest"] = digest_json(payload)
        payload["parameters"] = copy.deepcopy(self.parameters)
        if self.created_at:
            payload["created_at"] = self.created_at
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Receipt":
        """Rebuild a receipt and refuse one that does not match its own digest.

        Unknown schemas, unknown or missing fields, malformed references and
        digests, absolute paths in ``parameters`` and a stored ``digest`` that
        differs from the recomputed one all raise ``ValueError``.
        """

        value = _mapping(value, label="receipt", allowed=_RECEIPT_FIELDS)
        if value.get("schema") != RECEIPT_SCHEMA:
            raise ValueError(f"unsupported receipt schema: {value.get('schema')!r} (expected {RECEIPT_SCHEMA})")
        missing = [name for name in _REQUIRED_FIELDS if name not in value]
        if missing:
            raise ValueError(f"receipt is missing field(s): {', '.join(missing)}")
        stored = parse_digest(value["digest"], label="receipt digest")
        receipt = cls(
            kind=value["kind"],
            subject=value["subject"],
            actor=Actor.from_dict(value["actor"]),
            evidence=value["evidence"],
            status=value["status"],
            inputs=tuple(Binding.from_dict(item) for item in _sequence(value.get("inputs", ()), label="receipt inputs")),
            outputs=tuple(Binding.from_dict(item) for item in _sequence(value.get("outputs", ()), label="receipt outputs")),
            parameters=value.get("parameters", {}),
            policy=value.get("policy", ""),
            limitations=_sequence(value.get("limitations", ()), label="receipt limitations"),
            created_at=value.get("created_at", ""),
        )
        if receipt.digest != stored:
            raise ValueError(
                f"receipt {receipt.kind} for {receipt.subject} does not match its digest: "
                f"stored {stored}, content gives {receipt.digest}"
            )
        return receipt


def _encode(receipt: Receipt) -> bytes:
    return (json.dumps(receipt.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _load(path: Path, *, label: str) -> Receipt:
    try:
        payload = json.loads(path.read_bytes().decode("utf-8"))
    except (ValueError, RecursionError) as exc:
        # ValueError covers bad UTF-8, bad JSON and an over-long integer literal;
        # RecursionError is a file nested too deeply to parse.
        raise ValueError(f"receipt file {label} is not UTF-8 JSON: {exc}") from exc
    try:
        return Receipt.from_dict(payload)
    except ValueError as exc:
        raise ValueError(f"receipt file {label}: {exc}") from exc


def write_receipt(
    receipt: Receipt, root: str | os.PathLike[str], relative_path: str | os.PathLike[str], *, overwrite: bool = False,
) -> Path:
    """Write *receipt* as JSON at *relative_path* under *root* and return the file path.

    The path is confined to *root* (no traversal, no links).  The file is
    UTF-8 JSON with sorted keys, two-space indentation and a trailing
    newline, so the same receipt always produces the same bytes.  It is
    staged beside the destination, read back and checked against its digest,
    and only then moved into place.  An existing file is kept and
    ``FileExistsError`` raised unless ``overwrite`` is true.
    """

    if not isinstance(receipt, Receipt):
        raise TypeError(f"write_receipt expects a Receipt, got {type(receipt).__name__}")
    destination = confined_path(Path(root), relative_path)
    label = str(relative_path)
    with staged_output(destination) as staged:
        staged.write_bytes(_encode(receipt))
        publish_file(staged, destination, verify=lambda path: _load(path, label=label), overwrite=overwrite)
    return destination


def read_receipt(root: str | os.PathLike[str], relative_path: str | os.PathLike[str]) -> Receipt:
    """Read and verify the receipt at *relative_path* under *root*.

    A missing file raises ``FileNotFoundError``.  A file that is not a valid
    receipt, or whose content no longer matches its digest, raises
    ``ValueError`` naming the file.
    """

    return _load(confined_path(Path(root), relative_path, allow_missing=False), label=str(relative_path))


__all__ = [
    "ACTOR_TYPES", "EVIDENCE_LEVELS", "RECEIPT_SCHEMA", "RECEIPT_STATUSES", "Actor", "Binding", "Receipt",
    "read_receipt", "utc_timestamp", "write_receipt",
]
