"""The data registry: the one listing of a workspace's data artifacts.

The registry file (``docforge.data.json`` by default, schema
``docforge.data.v1``) holds the artifact declarations and the declared unit
conversions.  Nothing else in the data layer keeps a second listing: the
lock, the lineage graph and the resolver all start from this file, and the
producer helpers in ``docforge.data.emit`` write its entries.
"""

from __future__ import annotations

import errno
import json
import os
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Mapping

from ..contracts import Digest, digest_json
from ..pipeline.models import confined_path
from ..publish import publish_file, staged_output
from .errors import DataError, loads_strict
from .model import DATA_SCHEMA, DataArtifact
from .quantity import Conversion


DEFAULT_REGISTRY = "docforge.data.json"
_WRITER_LOCK = ".docforge-data-writer.lock"
_YAML_SUFFIXES = (".yaml", ".yml")
_FIELDS = frozenset({"schema", "artifacts", "conversions"})


@dataclass(frozen=True)
class DataRegistry:
    """The declared artifacts and unit conversions of one workspace.

    Artifacts are stored sorted by id.  An id, a payload path and a
    conversion's unit pair may each appear once; a receipt path may not
    also be a payload path.
    """

    artifacts: tuple[DataArtifact, ...] = ()
    conversions: tuple[Conversion, ...] = ()

    def __post_init__(self) -> None:
        artifacts = tuple(sorted(self.artifacts, key=lambda item: item.id))
        conversions = tuple(self.conversions)
        for item in artifacts:
            if not isinstance(item, DataArtifact):
                raise DataError("data.registry_invalid", f"registry artifacts must be DataArtifact, got {type(item).__name__}")
        for item in conversions:
            if not isinstance(item, Conversion):
                raise DataError("data.registry_invalid", f"registry conversions must be Conversion, got {type(item).__name__}")
        ids: set[str] = set()
        paths: dict[str, str] = {}
        for item in artifacts:
            if item.id in ids:
                raise DataError("data.registry_invalid", f"data artifact id is registered twice: {item.id}", artifact=item.id)
            ids.add(item.id)
            if item.path in paths:
                raise DataError(
                    "data.registry_invalid",
                    f"payload path {item.path} is registered for both {paths[item.path]} and {item.id}",
                    artifact=item.id,
                )
            paths[item.path] = item.id
        for item in artifacts:
            if item.receipt and item.receipt in paths:
                raise DataError(
                    "data.registry_invalid",
                    f"receipt path {item.receipt} of {item.id} is the payload of {paths[item.receipt]}", artifact=item.id,
                )
        pairs: set[tuple[str, str]] = set()
        for item in conversions:
            if (item.source, item.target) in pairs:
                raise DataError(
                    "data.registry_invalid", f"conversion {item.source} -> {item.target} is declared twice",
                )
            pairs.add((item.source, item.target))
        object.__setattr__(self, "artifacts", artifacts)
        object.__setattr__(self, "conversions", conversions)

    @property
    def ids(self) -> tuple[str, ...]:
        return tuple(item.id for item in self.artifacts)

    def find(self, artifact_id: str) -> DataArtifact | None:
        """The artifact with *artifact_id*, or ``None``."""

        for item in self.artifacts:
            if item.id == artifact_id:
                return item
        return None

    def get(self, artifact_id: str) -> DataArtifact:
        """The artifact with *artifact_id*; ``DataError`` (``data.unknown_artifact``) when it is not registered."""

        found = self.find(artifact_id)
        if found is None:
            raise DataError(
                "data.unknown_artifact", f"data:{artifact_id} is not in the data registry", artifact=str(artifact_id),
            )
        return found

    def find_path(self, path: str) -> DataArtifact | None:
        """The artifact whose payload is at workspace-relative *path*, or ``None``."""

        for item in self.artifacts:
            if item.path == path:
                return item
        return None

    def with_artifact(self, artifact: DataArtifact) -> "DataRegistry":
        """A registry in which *artifact* is added, or replaces the entry with the same id."""

        kept = tuple(item for item in self.artifacts if item.id != artifact.id)
        return DataRegistry(kept + (artifact,), self.conversions)

    @property
    def conversions_digest(self) -> Digest:
        """Digest of the declared conversions, in an order-independent form; stored in the lock."""

        return digest_json(sorted((item.to_dict() for item in self.conversions), key=lambda item: (item["from"], item["to"])))

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"schema": DATA_SCHEMA, "artifacts": [item.to_dict() for item in self.artifacts]}
        if self.conversions:
            payload["conversions"] = [item.to_dict() for item in self.conversions]
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "DataRegistry":
        if not isinstance(value, Mapping):
            raise DataError("data.registry_invalid", f"a data registry must be a mapping, got {type(value).__name__}")
        if value.get("schema") != DATA_SCHEMA:
            raise DataError(
                "data.registry_invalid", f"unsupported data registry schema: {value.get('schema')!r} (expected {DATA_SCHEMA})",
            )
        unknown = sorted(str(name) for name in value if name not in _FIELDS)
        if unknown:
            raise DataError("data.registry_invalid", f"data registry has unknown field(s): {', '.join(unknown)}")
        artifacts = value.get("artifacts", ())
        conversions = value.get("conversions", ())
        for name, items in (("artifacts", artifacts), ("conversions", conversions)):
            if isinstance(items, (str, bytes)) or not isinstance(items, (list, tuple)):
                raise DataError("data.registry_invalid", f"data registry {name} must be a list, got {type(items).__name__}")
        return cls(
            tuple(DataArtifact.from_dict(item) for item in artifacts),
            tuple(Conversion.from_dict(item) for item in conversions),
        )


def _is_yaml(path: str | os.PathLike[str]) -> bool:
    return str(path).lower().endswith(_YAML_SUFFIXES)


def _yaml():
    try:
        import yaml  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "a YAML data registry needs the optional PyYAML dependency (pip install 'docforge[pipeline]'); "
            "the JSON form needs nothing"
        ) from exc
    return yaml


def _load_yaml(text: str) -> Any:
    yaml = _yaml()

    class UniqueKeyLoader(yaml.SafeLoader):
        """``SafeLoader`` that refuses a repeated mapping key instead of keeping the last one."""

        def construct_mapping(self, node, deep=False):  # type: ignore[no-untyped-def]
            seen = set()
            for key_node, _value_node in node.value:
                key = self.construct_object(key_node, deep=True)
                if key in seen:
                    raise ValueError(f"duplicate mapping key {key!r} at line {key_node.start_mark.line + 1}")
                seen.add(key)
            return super().construct_mapping(node, deep=deep)

    try:
        return yaml.load(text, Loader=UniqueKeyLoader)  # noqa: S506 - a SafeLoader subclass
    except yaml.YAMLError as exc:
        raise ValueError(f"not valid YAML: {exc}") from exc


def _parse(payload: bytes, relative_path: str) -> DataRegistry:
    try:
        if _is_yaml(relative_path):
            value = _load_yaml(payload.decode("utf-8-sig"))
        else:
            value = loads_strict(payload, exact=True)
    except (ValueError, TypeError) as exc:
        raise DataError("data.registry_invalid", f"data registry {relative_path} cannot be read: {exc}") from exc
    try:
        return DataRegistry.from_dict(value)
    except DataError as exc:
        raise DataError(exc.code, f"data registry {relative_path}: {exc}", artifact=exc.artifact) from exc


def read_registry(workspace: str | os.PathLike[str], path: str | os.PathLike[str] = DEFAULT_REGISTRY) -> DataRegistry:
    """Read the registry at workspace-relative *path*.

    A ``.yaml``/``.yml`` file is read with PyYAML's safe loader when PyYAML
    is installed; anything else is JSON.  A missing file raises
    ``FileNotFoundError``; a path that leaves the workspace, a repeated key,
    an unknown field or an invalid declaration raises ``DataError``.
    """

    relative = str(path)
    try:
        location = confined_path(Path(workspace), relative, allow_missing=False)
    except FileNotFoundError:
        raise FileNotFoundError(f"data registry not found in the workspace: {relative}") from None
    except ValueError as exc:
        raise DataError("data.path", f"data registry path is not usable: {exc}") from exc
    return _parse(location.read_bytes(), relative)


def load_registry(workspace: str | os.PathLike[str], path: str | os.PathLike[str] = DEFAULT_REGISTRY) -> DataRegistry:
    """``read_registry``, or an empty registry when the file does not exist yet."""

    try:
        return read_registry(workspace, path)
    except FileNotFoundError:
        return DataRegistry()


def encode_registry(registry: DataRegistry, path: str | os.PathLike[str] = DEFAULT_REGISTRY) -> bytes:
    """The bytes ``write_registry`` writes: deterministic JSON, or YAML for a YAML path."""

    if _is_yaml(path):
        text = _yaml().safe_dump(registry.to_dict(), allow_unicode=True, sort_keys=False, default_flow_style=False)
        return text.encode("utf-8")
    return (json.dumps(registry.to_dict(), ensure_ascii=False, indent=2) + "\n").encode("utf-8")


@contextmanager
def _registry_writer(workspace: Path, path: str | os.PathLike[str]) -> Iterator[Path]:
    """Hold the workspace's interprocess writer lock and yield the registry destination."""
    try:
        destination = confined_path(workspace, path)
        guard = confined_path(workspace, _WRITER_LOCK)
    except ValueError as exc:
        raise DataError("data.path", f"data registry path is not usable: {exc}") from exc
    if destination == guard:
        raise DataError("data.path", f"{_WRITER_LOCK} is reserved for coordinating data writers")
    guard.parent.mkdir(parents=True, exist_ok=True)
    # Use a stable inode across registry replacements. Closing the descriptor
    # releases the OS lock even if a writer exits unexpectedly.
    with guard.open("a+b") as stream:
        try:
            if os.name == "nt":
                import msvcrt

                stream.seek(0)
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                raise
            raise DataError("data.registry_busy", "another data writer is publishing; retry the operation") from exc
        yield destination


@contextmanager
def _staged_registry(registry: DataRegistry, destination: Path) -> Iterator[Path]:
    """Stage and verify the registry using the destination's declared format."""
    with staged_output(destination) as staged:
        staged.write_bytes(encode_registry(registry, destination))
        if _parse(staged.read_bytes(), destination.name) != registry:
            raise DataError("data.registry_invalid", f"data registry {destination.name} did not read back as written")
        yield staged


def write_registry(
    workspace: str | os.PathLike[str], registry: DataRegistry, path: str | os.PathLike[str] = DEFAULT_REGISTRY,
) -> Path:
    """Atomically replace the registry after verifying its staged JSON or YAML.

    Concurrent publication raises data.registry_busy. Rewriting YAML drops its comments.
    """
    with _registry_writer(Path(workspace), path) as destination, _staged_registry(registry, destination) as staged:
        publish_file(staged, destination, overwrite=True)
    return destination


__all__ = [
    "DEFAULT_REGISTRY", "DataRegistry", "encode_registry", "load_registry", "read_registry", "write_registry",
]
