"""Data versions and the data lock.

The lock (``docforge.data.lock.json``, schema ``docforge.datalock.v1``)
records, for every accepted artifact, the version that documents built from
this workspace are allowed to use.  A version is
``version_id(payload digest, receipt digest, declared facts)``, so new bytes,
a new receipt or a changed declaration (format, key, units) each give a new
version, even when every rounded number a document shows stays the same.

Nothing in this package advances a lock on its own.  ``candidate_lock``
computes what the lock would be for the current files, ``diff_lock`` shows
the difference, and only ``write_lock`` (``docforge data lock --accept``)
writes it.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from ..contracts import Digest, digest_json, parse_digest, portable_path, validate_id, version_id
from ..pipeline.models import confined_path
from ..publish import publish_file, staged_output
from .errors import DataError, loads_strict
from .model import version_schema
from .observe import Observation, Observations
from .registry import DataRegistry


LOCK_SCHEMA = "docforge.datalock.v1"
DEFAULT_LOCK = "docforge.data.lock.json"

# Per-artifact states reported by ``verify_lock``.
#   current   the bytes, receipt and declaration match the lock
#   stale     something the version depends on changed since the lock was accepted
#   missing   the payload file does not exist
#   unlocked  registered, but not in the lock
#   corrupt   the payload or its receipt cannot be read or does not verify
#   removed   in the lock, but no longer registered
LOCK_STATES = ("current", "stale", "missing", "unlocked", "corrupt", "removed")

_ENTRY_FIELDS = frozenset({"path", "format", "key", "units", "payload", "receipt", "version", "size"})
_LOCK_FIELDS = frozenset({"schema", "conversions", "artifacts"})


@dataclass(frozen=True)
class LockEntry:
    """The accepted version of one artifact.

    ``payload`` and ``receipt`` are the digests the version was computed
    from (``receipt`` is ``None`` when the artifact has no receipt), ``path``
    is the workspace-relative payload location, ``format`` / ``key`` /
    ``units`` are the declared facts the version depends on, and ``size`` is
    the payload size in bytes.  The entry refuses a ``version`` that does not
    follow from the other fields, so a hand-edited digest is caught.
    """

    id: str
    path: str
    format: str
    payload: Digest
    version: Digest
    size: int
    receipt: Digest | None = None
    key: tuple[str, ...] = ()
    units: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        try:
            validate_id(self.id, label="locked artifact id")
            label = f"lock entry {self.id}"
            object.__setattr__(self, "path", portable_path(self.path, label=f"{label}: path"))
            validate_id(self.format, label=f"{label}: format")
            parse_digest(self.payload, label=f"{label}: payload digest")
            if self.receipt is not None:
                parse_digest(self.receipt, label=f"{label}: receipt digest")
            parse_digest(self.version, label=f"{label}: version")
            if isinstance(self.size, bool) or not isinstance(self.size, int) or self.size < 0:
                raise ValueError(f"{label}: size must be a non-negative integer: {self.size!r}")
            if isinstance(self.key, str) or not isinstance(self.key, (list, tuple)) or not all(
                isinstance(name, str) for name in self.key
            ):
                raise ValueError(f"{label}: key must be a list of column names")
            object.__setattr__(self, "key", tuple(self.key))
            if not isinstance(self.units, Mapping) or not all(
                isinstance(name, str) and isinstance(unit, str) for name, unit in self.units.items()
            ):
                raise ValueError(f"{label}: units must map text to text")
            object.__setattr__(self, "units", dict(sorted(self.units.items())))
            expected = version_id(self.payload, provenance_digest=self.receipt, schema=version_schema(self.facts()))
            if expected != self.version:
                raise ValueError(f"{label}: version {self.version} does not follow from its payload, receipt and facts")
        except ValueError as exc:
            if isinstance(exc, DataError):
                raise
            raise DataError("data.lock_invalid", str(exc), artifact=self.id if isinstance(self.id, str) else "") from exc

    def facts(self) -> dict[str, Any]:
        return {"format": self.format, "key": list(self.key), "units": dict(self.units)}

    @classmethod
    def from_observation(cls, observation: Observation) -> "LockEntry":
        """The entry that accepts what *observation* saw; refused for a missing or corrupt artifact."""

        if observation.error is not None:
            raise observation.error
        artifact = observation.artifact
        return cls(
            id=artifact.id, path=artifact.path, format=artifact.format, payload=observation.payload_digest,
            version=observation.version, size=observation.size, receipt=observation.receipt_digest,
            key=artifact.key, units=artifact.units,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path, "format": self.format, "key": list(self.key), "units": dict(self.units),
            "payload": self.payload, "receipt": self.receipt, "version": self.version, "size": self.size,
        }

    @classmethod
    def from_dict(cls, artifact_id: str, value: Mapping[str, Any]) -> "LockEntry":
        if not isinstance(value, Mapping):
            raise DataError("data.lock_invalid", f"lock entry {artifact_id} must be a mapping", artifact=artifact_id)
        unknown = sorted(str(name) for name in value if name not in _ENTRY_FIELDS)
        missing = sorted(name for name in _ENTRY_FIELDS if name not in value)
        if unknown or missing:
            problem = f"unknown field(s) {', '.join(unknown)}" if unknown else f"missing field(s) {', '.join(missing)}"
            raise DataError("data.lock_invalid", f"lock entry {artifact_id} has {problem}", artifact=artifact_id)
        return cls(
            id=artifact_id, path=value["path"], format=value["format"], payload=value["payload"],
            version=value["version"], size=value["size"], receipt=value["receipt"], key=value["key"],
            units=value["units"],
        )


@dataclass(frozen=True)
class DataLock:
    """The accepted versions of a workspace's artifacts and the digest of its declared conversions."""

    entries: tuple[LockEntry, ...] = ()
    conversions: Digest = field(default_factory=lambda: DataRegistry().conversions_digest)

    def __post_init__(self) -> None:
        entries = tuple(sorted(self.entries, key=lambda item: item.id))
        seen: set[str] = set()
        for item in entries:
            if not isinstance(item, LockEntry):
                raise DataError("data.lock_invalid", f"lock entries must be LockEntry, got {type(item).__name__}")
            if item.id in seen:
                raise DataError("data.lock_invalid", f"artifact {item.id} is locked twice", artifact=item.id)
            seen.add(item.id)
        parse_digest(self.conversions, label="lock conversions digest")
        object.__setattr__(self, "entries", entries)

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.entries)

    def get(self, artifact_id: str) -> LockEntry | None:
        for item in self.entries:
            if item.id == artifact_id:
                return item
        return None

    @property
    def digest(self) -> Digest:
        """Digest of the lock content; a build can pin the lock with it."""

        return digest_json(self.to_dict())

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": LOCK_SCHEMA,
            "conversions": self.conversions,
            "artifacts": {item.id: item.to_dict() for item in self.entries},
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DataLock":
        if not isinstance(value, Mapping):
            raise DataError("data.lock_invalid", f"a data lock must be a mapping, got {type(value).__name__}")
        if value.get("schema") != LOCK_SCHEMA:
            raise DataError(
                "data.lock_invalid", f"unsupported data lock schema: {value.get('schema')!r} (expected {LOCK_SCHEMA})",
            )
        unknown = sorted(str(name) for name in value if name not in _LOCK_FIELDS)
        if unknown:
            raise DataError("data.lock_invalid", f"data lock has unknown field(s): {', '.join(unknown)}")
        artifacts = value.get("artifacts")
        if not isinstance(artifacts, Mapping):
            raise DataError("data.lock_invalid", "data lock 'artifacts' must be a mapping of id to entry")
        if "conversions" not in value:
            raise DataError("data.lock_invalid", "data lock is missing field: conversions")
        return cls(
            tuple(LockEntry.from_dict(str(key), item) for key, item in artifacts.items()), value["conversions"],
        )


def candidate_lock(workspace: str | os.PathLike[str], registry: DataRegistry) -> DataLock:
    """The lock the current files would have: actual bytes, committed or not.

    Every registered artifact is read and parsed.  A missing or corrupt
    artifact cannot be accepted, so ``DataError`` (``data.lock_blocked``) is
    raised naming every such artifact; nothing is skipped silently.
    """

    entries: list[LockEntry] = []
    problems: list[DataError] = []
    observations = Observations(workspace, registry)
    for artifact in registry.artifacts:
        observation = observations.get(artifact.id)
        if observation.error is not None:
            problems.append(observation.error)
            continue
        dependency = observations.stale_dependency(artifact.id)
        if dependency:
            problems.append(DataError("data.stale", f"data:{artifact.id} requires {dependency}", artifact=artifact.id))
        else:
            entries.append(LockEntry.from_observation(observation))
    if problems:
        raise DataError(
            "data.lock_blocked",
            "the current data cannot be locked: " + "; ".join(f"[{item.code}] {item}" for item in problems),
            details={"problems": [{"artifact": item.artifact, "code": item.code} for item in problems]},
        )
    return DataLock(tuple(entries), registry.conversions_digest)


@dataclass(frozen=True)
class LockChange:
    """One artifact whose locked entry differs; ``fields`` names what changed."""

    id: str
    fields: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "fields": list(self.fields)}


@dataclass(frozen=True)
class LockDiff:
    """What accepting a candidate lock would change."""

    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    changed: tuple[LockChange, ...] = ()
    conversions_changed: bool = False

    @property
    def empty(self) -> bool:
        return not (self.added or self.removed or self.changed or self.conversions_changed)

    def to_dict(self) -> dict[str, Any]:
        return {
            "added": list(self.added), "removed": list(self.removed),
            "changed": [item.to_dict() for item in self.changed], "conversions_changed": self.conversions_changed,
        }


_COMPARED = ("payload", "receipt", "path", "format", "key", "units")


def _changed_fields(old: LockEntry, new: LockEntry) -> tuple[str, ...]:
    return tuple(name for name in _COMPARED if getattr(old, name) != getattr(new, name))


def diff_lock(accepted: DataLock | None, candidate: DataLock) -> LockDiff:
    """Compare an accepted lock (``None`` when there is none yet) with *candidate*."""

    accepted = accepted or DataLock()
    old_ids, new_ids = set(accepted.ids), set(candidate.ids)
    changed = []
    for artifact_id in sorted(old_ids & new_ids):
        old, new = accepted.get(artifact_id), candidate.get(artifact_id)
        assert old is not None and new is not None
        if old.to_dict() != new.to_dict():
            changed.append(LockChange(artifact_id, _changed_fields(old, new) or ("version",)))
    return LockDiff(
        added=tuple(sorted(new_ids - old_ids)), removed=tuple(sorted(old_ids - new_ids)), changed=tuple(changed),
        conversions_changed=accepted.conversions != candidate.conversions,
    )


def encode_lock(lock: DataLock) -> bytes:
    """The bytes ``write_lock`` writes: sorted-key JSON, two-space indent, trailing newline."""

    return (json.dumps(lock.to_dict(), ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _parse_lock(payload: bytes, relative: str) -> DataLock:
    try:
        value = loads_strict(payload)
    except ValueError as exc:
        raise DataError("data.lock_invalid", f"data lock {relative} is not valid JSON: {exc}") from exc
    try:
        return DataLock.from_dict(value)
    except DataError as exc:
        raise DataError(exc.code, f"data lock {relative}: {exc}", artifact=exc.artifact) from exc


def _lock_location(workspace: str | os.PathLike[str], path: str | os.PathLike[str], *, allow_missing: bool) -> Path:
    try:
        return confined_path(Path(workspace), path, allow_missing=allow_missing)
    except FileNotFoundError:
        raise FileNotFoundError(f"data lock not found in the workspace: {path}") from None
    except ValueError as exc:
        raise DataError("data.path", f"data lock path is not usable: {exc}") from exc


def read_lock(workspace: str | os.PathLike[str], path: str | os.PathLike[str] = DEFAULT_LOCK) -> DataLock:
    """Read and check the lock at workspace-relative *path*; ``FileNotFoundError`` when it does not exist."""

    location = _lock_location(workspace, path, allow_missing=False)
    return _parse_lock(location.read_bytes(), str(path))


def load_lock(workspace: str | os.PathLike[str], path: str | os.PathLike[str] = DEFAULT_LOCK) -> DataLock | None:
    """``read_lock``, or ``None`` when no lock has been accepted yet."""

    try:
        return read_lock(workspace, path)
    except FileNotFoundError:
        return None


def write_lock(
    workspace: str | os.PathLike[str], lock: DataLock, path: str | os.PathLike[str] = DEFAULT_LOCK,
) -> Path:
    """Accept *lock*: write it at workspace-relative *path*, replacing the file atomically.

    This is the only function that writes a lock.  The staged file is read
    back and compared with *lock* before it replaces the old one.
    """

    if not isinstance(lock, DataLock):
        raise TypeError(f"write_lock expects a DataLock, got {type(lock).__name__}")
    destination = _lock_location(workspace, path, allow_missing=True)
    relative = str(path)

    def verify(staged: Path) -> None:
        if _parse_lock(staged.read_bytes(), relative) != lock:
            raise DataError("data.lock_invalid", f"data lock {relative} did not read back as written")

    with staged_output(destination) as staged:
        staged.write_bytes(encode_lock(lock))
        publish_file(staged, destination, verify=verify, overwrite=True)
    return destination


@dataclass(frozen=True)
class ArtifactStatus:
    """The lock state of one artifact.

    ``locked_version`` is the accepted version (``None`` when unlocked);
    ``current_version`` the version of the current files (``None`` when
    missing or corrupt).  For ``stale``, ``changed`` names what differs
    (``payload``, ``receipt``, ``path``, ``format``, ``key``, ``units``).
    ``code`` and ``message`` explain every state other than ``current``.
    """

    id: str
    state: str
    path: str
    locked_version: Digest | None = None
    current_version: Digest | None = None
    changed: tuple[str, ...] = ()
    code: str = ""
    message: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "state": self.state, "path": self.path, "locked_version": self.locked_version,
            "current_version": self.current_version, "changed": list(self.changed), "code": self.code,
            "message": self.message,
        }


def artifact_status(observation: Observation, entry: LockEntry | None, dependency: str = "") -> ArtifactStatus:
    """Compare what is on disk (*observation*) with the accepted *entry* of the same artifact."""

    artifact = observation.artifact
    locked = entry.version if entry is not None else None
    if observation.error is not None:
        return ArtifactStatus(
            artifact.id, observation.state, artifact.path, locked, None, (), observation.error.code,
            str(observation.error),
        )
    if dependency:
        return ArtifactStatus(
            artifact.id, "stale", artifact.path, locked, observation.version, ("dependency",), "data.stale",
            f"data:{artifact.id} was produced from a different or unavailable input: {dependency}",
        )
    if entry is None:
        return ArtifactStatus(
            artifact.id, "unlocked", artifact.path, None, observation.version, (), "data.unlocked",
            f"data:{artifact.id} is registered but not in the data lock",
        )
    current = LockEntry.from_observation(observation)
    if current.to_dict() == entry.to_dict():
        return ArtifactStatus(artifact.id, "current", artifact.path, locked, observation.version)
    changed = _changed_fields(entry, current) or ("version",)
    return ArtifactStatus(
        artifact.id, "stale", artifact.path, locked, observation.version, changed, "data.stale",
        f"data:{artifact.id} changed since the lock was accepted ({', '.join(changed)})",
    )


@dataclass(frozen=True)
class LockReport:
    """``verify_lock`` result: one status per registered or locked artifact."""

    statuses: tuple[ArtifactStatus, ...]
    conversions_current: bool

    @property
    def ok(self) -> bool:
        """True when every artifact is ``current`` and the declared conversions are the locked ones."""

        return self.conversions_current and all(item.state == "current" for item in self.statuses)

    def get(self, artifact_id: str) -> ArtifactStatus | None:
        for item in self.statuses:
            if item.id == artifact_id:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok, "conversions_current": self.conversions_current,
            "artifacts": [item.to_dict() for item in self.statuses],
        }


def verify_lock(workspace: str | os.PathLike[str], registry: DataRegistry, lock: DataLock | None) -> LockReport:
    """Report, per artifact, whether the current files are the accepted versions.

    Reads every registered payload and receipt; writes nothing.  A missing
    payload is reported ``missing`` and is never reconstructed from the
    lock.  With ``lock=None`` every present artifact is ``unlocked``.
    """

    lock = lock or DataLock(conversions=registry.conversions_digest)
    observations = Observations(workspace, registry)
    statuses = [
        artifact_status(observations.get(artifact.id), lock.get(artifact.id), observations.stale_dependency(artifact.id))
        for artifact in registry.artifacts
    ]
    for entry in lock.entries:
        if registry.find(entry.id) is None:
            statuses.append(ArtifactStatus(
                entry.id, "removed", entry.path, entry.version, None, (), "data.removed",
                f"data:{entry.id} is in the data lock but no longer registered",
            ))
    statuses.sort(key=lambda item: item.id)
    return LockReport(tuple(statuses), lock.conversions == registry.conversions_digest)


__all__ = [
    "DEFAULT_LOCK", "LOCK_SCHEMA", "LOCK_STATES", "ArtifactStatus", "DataLock", "LockChange", "LockDiff", "LockEntry",
    "LockReport", "artifact_status", "candidate_lock", "diff_lock", "encode_lock", "load_lock", "read_lock",
    "verify_lock", "write_lock",
]
