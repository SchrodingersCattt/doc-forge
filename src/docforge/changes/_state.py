"""Private state directory, OS lock and strict JSON records for ``docforge.changes``."""

from __future__ import annotations

import errno
import json
import os
import re
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from ..contracts import digest_json, portable_path
from ..pipeline.models import confined_path
from ..publish import publish_file, staged_output


STATE_DIR = ".docforge/changes"
_RECORD_ID = re.compile(r"[a-z]{2}-[0-9a-f]{16}")
_RESERVED_PARTS = frozenset({".docforge", ".git", "git~1"})


class ChangeError(ValueError):
    """A change, session or review request was refused; ``code`` is stable."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def require_text(value: object, *, label: str) -> str:
    """A non-blank string that can be stored as UTF-8."""

    if not isinstance(value, str) or not value.strip():
        raise ChangeError("change.invalid", f"{label} must be a non-empty string")
    return encodable(value, label=label)


def encodable(value: object, *, label: str) -> str:
    if not isinstance(value, str):
        raise ChangeError("change.invalid", f"{label} must be a string")
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ChangeError("change.invalid", f"{label} is not valid Unicode text") from exc
    return value


def source_path(value: object) -> str:
    """Normalize a workspace-relative source path; refuse traversal and state directories."""

    if not isinstance(value, (str, os.PathLike)):
        raise ChangeError("change.path", "path must be a string")
    raw = encodable(str(value), label="path").replace("\\", "/")
    parts = raw.split("/")
    if ".." in parts or ":" in raw or any(ord(char) < 32 for char in raw):
        raise ChangeError("change.path", f"path must stay inside the workspace: {value!r}")
    if any(part not in {"", "."} and part != part.rstrip(" .") for part in parts):
        raise ChangeError("change.path", f"path segments must not end in a space or dot: {value!r}")
    try:
        path = portable_path(raw)
    except ValueError as exc:
        raise ChangeError("change.path", str(exc)) from exc
    if any(part.casefold() in _RESERVED_PARTS for part in path.split("/")):
        raise ChangeError("change.path", f"path is reserved: {path}")
    return path


def resolve_source(root: Path, path: str) -> Path:
    """Absolute path of a source, refusing links and escapes."""

    try:
        return confined_path(root, source_path(path))
    except ChangeError:
        raise
    except (OSError, RuntimeError, ValueError) as exc:
        raise ChangeError("change.path", f"path must stay inside the workspace: {path}") from exc


def new_id(prefix: str) -> str:
    return f"{prefix}-{uuid.uuid4().hex[:16]}"


class State:
    """The ``.docforge/changes`` directory of one workspace."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).resolve()
        if not self.root.is_dir():
            raise FileNotFoundError(f"workspace is not a directory: {root}")

    def path(self, *parts: str) -> Path:
        try:
            return confined_path(self.root, "/".join((STATE_DIR, *parts)))
        except ValueError as exc:
            raise ChangeError("change.path", f"the change state directory is not usable: {exc}") from exc

    def record_path(self, folder: str, record_id: object, *, prefix: str) -> Path:
        if not isinstance(record_id, str) or not _RECORD_ID.fullmatch(record_id) or not record_id.startswith(f"{prefix}-"):
            raise ChangeError("change.unknown", f"not a valid id: {record_id!r}")
        return self.path(folder, f"{record_id}.json")

    @contextmanager
    def lock(self, *, timeout: float = 10.0) -> Iterator[None]:
        """Hold the workspace's interprocess lock; the OS releases it when a process dies."""

        guard = self.path(".lock")
        guard.parent.mkdir(parents=True, exist_ok=True)
        deadline = time.monotonic() + timeout
        with guard.open("a+b") as stream:
            while True:
                try:
                    if os.name == "nt":
                        import msvcrt

                        stream.seek(0)
                        msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                        raise
                    if time.monotonic() >= deadline:
                        raise ChangeError("change.busy", "another process holds the change store; retry") from exc
                    time.sleep(0.02)
            try:
                yield
            finally:
                if os.name == "nt":
                    import msvcrt

                    stream.seek(0)
                    msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)

    def write(self, path: Path, payload: dict[str, Any]) -> None:
        """Atomically store *payload* together with its own digest."""

        record = {**payload, "record_digest": digest_json(payload)}
        data = (json.dumps(record, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode("utf-8")
        with staged_output(path) as staged:
            with staged.open("wb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            publish_file(staged, path, overwrite=True)

    def load(self, path: Path, *, schema: str) -> dict[str, Any]:
        """Read a record; an edited or truncated one is refused."""

        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise ChangeError("change.unknown", f"no such record: {path.stem}") from exc
        except (OSError, ValueError, RecursionError) as exc:
            raise ChangeError("change.tampered", f"record {path.stem} is not readable") from exc
        if not isinstance(record, dict):
            raise ChangeError("change.tampered", f"record {path.stem} is not an object")
        stored = record.pop("record_digest", None)
        try:
            actual = digest_json(record)
        except (TypeError, ValueError, RecursionError):
            actual = None
        if stored is None or stored != actual:
            raise ChangeError("change.tampered", f"record {path.stem} does not match its digest")
        if record.get("schema") != schema:
            raise ChangeError("change.schema", f"record {path.stem} has an unsupported schema")
        return record

    def records(self, folder: str) -> list[Path]:
        directory = self.path(folder)
        if not directory.is_dir():
            return []
        return sorted(item for item in directory.glob("*.json") if not item.name.startswith("."))
