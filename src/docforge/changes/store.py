"""Isolated change sets: propose, check, accept, reject and recover.

A proposal is a record below ``.docforge/changes``.  Nothing in the workspace
changes until ``accept``.  Acceptance copies every file it will touch and
writes a journal first, so a process that dies in the middle leaves enough to
put all files back.
"""

from __future__ import annotations

import os
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

from ..contracts import digest_bytes, digest_file, is_digest, utc_timestamp, validate_id
from ._state import ChangeError, State, encodable, new_id, require_text, resolve_source, source_path


CHANGE_SCHEMA = "docforge.changeset.v1"
JOURNAL_SCHEMA = "docforge.change-journal.v1"
CHANGE_STATUSES = ("proposed", "accepted", "rejected")


@dataclass(frozen=True)
class SourceEdit:
    """The complete new text of one source.

    ``base_digest`` is the digest of the bytes the edit was made from; ``None``
    means the file must not exist yet.  ``text=None`` deletes the file.
    """

    path: str
    base_digest: str | None
    text: str | None

    def __post_init__(self) -> None:
        object.__setattr__(self, "path", source_path(self.path))
        if self.base_digest is not None and not is_digest(self.base_digest):
            raise ChangeError("change.invalid", f"base_digest of {self.path} must be a sha256 digest or None")
        if self.text is not None:
            encodable(self.text, label=f"text of {self.path}")
        elif self.base_digest is None:
            raise ChangeError("change.invalid", f"deleting {self.path} needs its base digest")

    @property
    def operation(self) -> str:
        if self.text is None:
            return "delete"
        return "create" if self.base_digest is None else "modify"

    @property
    def new_digest(self) -> str | None:
        return None if self.text is None else digest_bytes(self.text.encode("utf-8"))

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "base_digest": self.base_digest, "text": self.text}


@dataclass(frozen=True)
class Conflict:
    """Why one edit cannot be applied to the workspace as it is now."""

    path: str
    code: str
    message: str
    expected: str | None = None
    actual: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"path": self.path, "code": self.code, "message": self.message,
                "expected": self.expected, "actual": self.actual}


class ChangeConflict(ChangeError):
    """Acceptance was refused; ``conflicts`` lists every reason."""

    def __init__(self, conflicts: Iterable[Conflict]) -> None:
        self.conflicts = tuple(conflicts)
        super().__init__("change.conflict", "; ".join(f"{item.path}: {item.message}" for item in self.conflicts))


@dataclass(frozen=True)
class ChangeSet:
    id: str
    status: str
    edits: tuple[SourceEdit, ...]
    author: str
    note: str = ""
    session: str | None = None
    created_at: str = ""
    origin: dict[str, Any] = field(default_factory=dict)
    decision: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": CHANGE_SCHEMA, "id": self.id, "status": self.status,
            "edits": [item.to_dict() for item in self.edits], "author": self.author, "note": self.note,
            "session": self.session, "created_at": self.created_at, "origin": self.origin, "decision": self.decision,
        }


@dataclass(frozen=True)
class Recovery:
    """Result for one interrupted acceptance.

    ``rolled_back``: all files are as before the acceptance.  ``completed``:
    the acceptance had finished, only its journal remained.  ``discarded``:
    it stopped before touching a source.  ``blocked``: a file was edited by
    someone else after the interruption, so nothing was touched.
    """

    id: str
    action: str
    detail: str = ""


class ChangeStore:
    """The change sets of one workspace."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._state = State(root)
        self.root = self._state.root

    def propose(
        self, edits: Iterable[SourceEdit], *, author: str, note: str = "", session: str | None = None,
        origin: dict[str, Any] | None = None,
    ) -> ChangeSet:
        """Store a proposal without touching any source.

        A hostile path is refused here.  A stale base is stored and reported
        by :meth:`check`.  ``origin`` is optional JSON describing where the
        proposal came from, such as an imported review.
        """

        items = tuple(edits)
        if not items:
            raise ChangeError("change.invalid", "a change set needs at least one edit")
        seen: set[str] = set()
        for item in items:
            if not isinstance(item, SourceEdit):
                raise ChangeError("change.invalid", f"edits must be SourceEdit, got {type(item).__name__}")
            resolve_source(self.root, item.path)
            if item.path.casefold() in seen:
                raise ChangeError("change.invalid", f"{item.path} is edited twice")
            seen.add(item.path.casefold())
        if session is not None:
            validate_id(session, label="session")
        change = ChangeSet(
            new_id("cs"), "proposed", items, require_text(author, label="author"), encodable(note, label="note"),
            session, utc_timestamp(), dict(origin or {}),
        )
        with self._state.lock():
            self._write(change)
        return change

    def read(self, change_id: str) -> ChangeSet:
        record = self._state.load(self._path(change_id), schema=CHANGE_SCHEMA)
        try:
            if record["id"] != change_id or record["status"] not in CHANGE_STATUSES:
                raise ValueError("id or status")
            edits = tuple(SourceEdit(**item) for item in record["edits"])
            return ChangeSet(
                record["id"], record["status"], edits, record["author"], record["note"], record["session"],
                record["created_at"], record["origin"], record["decision"],
            )
        except (KeyError, TypeError, ValueError) as exc:
            raise ChangeError("change.tampered", f"record {change_id} is not a valid change set") from exc

    def list(self, *, status: str | None = None) -> tuple[ChangeSet, ...]:
        """Every change set, oldest first."""

        items = [self.read(path.stem) for path in self._state.records("sets")]
        return tuple(sorted(
            (item for item in items if status is None or item.status == status),
            key=lambda item: (item.created_at, item.id),
        ))

    def check(self, change_id: str) -> tuple[Conflict, ...]:
        """Every reason the change set cannot be applied now; empty when it can."""

        return self._conflicts(self.read(change_id))

    def accept(self, change_id: str, *, actor: str) -> ChangeSet:
        """Apply all edits of a proposal, or none of them.

        An earlier interrupted acceptance is recovered first.
        """

        require_text(actor, label="actor")
        with self._state.lock():
            blocked = [item for item in self._recover() if item.action == "blocked"]
            if blocked:
                raise ChangeError("change.recovery_blocked", "; ".join(f"{item.id}: {item.detail}" for item in blocked))
            change = self._pending(change_id)
            conflicts = self._conflicts(change)
            if conflicts:
                raise ChangeConflict(conflicts)
            journal = self._prepare(change)
            try:
                for index, entry in enumerate(journal["entries"]):
                    self._install(change_id, index, entry)
                accepted = self._decided(change, "accepted", actor)
                self._write(accepted)
            except Exception as error:
                result = self._roll_back(change_id, journal)
                if result.action == "blocked":
                    raise ChangeError("change.recovery_blocked", f"acceptance failed and {result.detail}") from error
                if isinstance(error, ChangeError):
                    raise
                raise ChangeError("change.apply_failed", f"acceptance failed, all sources were restored: {error}") from error
            self._drop_journal(change_id)
            return accepted

    def reject(self, change_id: str, *, actor: str, reason: str) -> ChangeSet:
        require_text(actor, label="actor")
        require_text(reason, label="reason")
        with self._state.lock():
            rejected = self._decided(self._pending(change_id), "rejected", actor, reason)
            self._write(rejected)
        return rejected

    def recover(self) -> tuple[Recovery, ...]:
        """Finish or undo every acceptance that did not complete."""

        with self._state.lock():
            return self._recover()

    # Records -------------------------------------------------------------

    def _path(self, change_id: str) -> Path:
        return self._state.record_path("sets", change_id, prefix="cs")

    def _write(self, change: ChangeSet) -> None:
        self._state.write(self._path(change.id), change.to_dict())

    def _pending(self, change_id: str) -> ChangeSet:
        change = self.read(change_id)
        if change.status != "proposed":
            raise ChangeError("change.decided", f"{change_id} is already {change.status}")
        return change

    @staticmethod
    def _decided(change: ChangeSet, status: str, actor: str, reason: str = "") -> ChangeSet:
        decision = {"actor": actor, "at": utc_timestamp(), "reason": reason}
        return ChangeSet(change.id, status, change.edits, change.author, change.note, change.session,
                         change.created_at, change.origin, decision)

    def _conflicts(self, change: ChangeSet) -> tuple[Conflict, ...]:
        found = []
        for edit in change.edits:
            expected, conflict = edit.base_digest, None
            try:
                path = resolve_source(self.root, edit.path)
                actual = _digest_or_none(path)
            except (ChangeError, OSError) as exc:
                message = exc.message if isinstance(exc, ChangeError) else "the path cannot be read"
                found.append(Conflict(edit.path, "path_escape" if isinstance(exc, ChangeError) else "unreadable",
                                      message, expected))
                continue
            if path.exists() and not path.is_file():
                conflict = ("not_a_file", "the path is not a regular file")
            elif expected is None and actual is not None:
                conflict = ("created", "the file was created after the proposal")
            elif expected is not None and actual is None:
                conflict = ("deleted", "the file no longer exists")
            elif expected != actual:
                conflict = ("base_moved", "the file changed after the proposal")
            elif expected is None and not _parent_usable(self.root, path):
                conflict = ("not_a_directory", "a parent of the path is a file")
            if conflict:
                found.append(Conflict(edit.path, *conflict, expected, actual))
        return tuple(found)

    # Journalled acceptance -----------------------------------------------

    def _journal(self, change_id: str) -> Path:
        self._path(change_id)  # validates the id
        return self._state.path("journal", change_id)

    def _prepare(self, change: ChangeSet) -> dict[str, Any]:
        folder = self._journal(change.id)
        if folder.exists():
            shutil.rmtree(folder)
        folder.mkdir(parents=True)
        entries = []
        for index, edit in enumerate(change.edits):
            path = resolve_source(self.root, edit.path)
            if edit.base_digest is not None:
                _copy_synced(path, folder / f"old-{index}")
                if digest_file(folder / f"old-{index}") != edit.base_digest:
                    raise ChangeConflict([Conflict(edit.path, "base_moved", "the file changed during acceptance", edit.base_digest)])
            if edit.text is not None:
                (folder / f"new-{index}").write_bytes(edit.text.encode("utf-8"))
                _sync(folder / f"new-{index}")
            missing = []
            parent = path.parent
            while not parent.exists():
                missing.append(parent.relative_to(self.root).as_posix())
                parent = parent.parent
            entries.append({"path": edit.path, "old": edit.base_digest, "new": edit.new_digest, "created_dirs": missing})
        journal = {"schema": JOURNAL_SCHEMA, "id": change.id, "entries": entries}
        # The journal exists from here on: everything it needs is on disk.
        self._state.write(folder / "journal.json", journal)
        return journal

    def _partial(self, change_id: str, path: Path) -> Path:
        return path.with_name(f".{change_id}.partial")

    def _install(self, change_id: str, index: int, entry: dict[str, Any]) -> None:
        path = resolve_source(self.root, entry["path"])
        folder = self._journal(change_id)
        partial = self._partial(change_id, path)
        if entry["new"] is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            _copy_synced(folder / f"new-{index}", partial, stat=False)
            if entry["old"] is not None:
                shutil.copymode(folder / f"old-{index}", partial)
        actual = _digest_or_none(path)
        if actual != entry["old"]:
            raise ChangeConflict([Conflict(entry["path"], "base_moved", "the file changed during acceptance", entry["old"], actual)])
        if entry["new"] is None:
            path.unlink()
        else:
            os.replace(partial, path)

    def _roll_back(self, change_id: str, journal: dict[str, Any]) -> Recovery:
        folder = self._journal(change_id)
        todo = []
        for index, entry in enumerate(journal["entries"]):
            try:
                path = resolve_source(self.root, entry["path"])
                actual = _digest_or_none(path)
            except (ChangeError, OSError):
                return Recovery(change_id, "blocked", f"{entry['path']} can no longer be reached safely")
            if actual not in (entry["old"], entry["new"]) or (path.exists() and actual is None):
                return Recovery(change_id, "blocked", f"{entry['path']} was edited after the interruption")
            if entry["old"] is not None and _digest_or_none(folder / f"old-{index}") != entry["old"]:
                return Recovery(change_id, "blocked", f"the backup of {entry['path']} is missing or altered")
            todo.append((index, entry, path, actual))
        for index, entry, path, actual in todo:
            partial = self._partial(change_id, path)
            if actual != entry["old"]:
                if entry["old"] is None:
                    path.unlink()
                else:
                    path.parent.mkdir(parents=True, exist_ok=True)
                    _copy_synced(folder / f"old-{index}", partial)
                    os.replace(partial, path)
            partial.unlink(missing_ok=True)
        for _index, entry, _path, _actual in todo:
            for name in entry["created_dirs"]:
                try:
                    resolve_source(self.root, name).rmdir()
                except OSError:
                    pass
        self._drop_journal(change_id)
        return Recovery(change_id, "rolled_back")

    def _drop_journal(self, change_id: str) -> None:
        folder = self._journal(change_id)
        # Without journal.json the folder is inert, so remove that file first.
        (folder / "journal.json").unlink(missing_ok=True)
        shutil.rmtree(folder, ignore_errors=True)

    def _recover(self) -> tuple[Recovery, ...]:
        base = self._state.path("journal")
        results = []
        for folder in sorted(base.iterdir()) if base.is_dir() else ():
            change_id = folder.name
            if not (folder / "journal.json").is_file():
                shutil.rmtree(folder, ignore_errors=True)
                results.append(Recovery(change_id, "discarded"))
                continue
            try:
                self._path(change_id)
                journal = self._state.load(folder / "journal.json", schema=JOURNAL_SCHEMA)
                status = self.read(change_id).status
            except ChangeError as exc:
                results.append(Recovery(change_id, "blocked", exc.message))
                continue
            if status == "accepted":
                self._drop_journal(change_id)
                results.append(Recovery(change_id, "completed"))
            else:
                results.append(self._roll_back(change_id, journal))
        return tuple(results)


def _digest_or_none(path: Path) -> str | None:
    return digest_file(path) if path.is_file() else None


def _parent_usable(root: Path, path: Path) -> bool:
    parent = path.parent
    while not parent.exists() and parent != root:
        parent = parent.parent
    return parent.is_dir()


def _sync(path: Path) -> None:
    with path.open("r+b") as stream:
        os.fsync(stream.fileno())


def _copy_synced(source: Path, target: Path, *, stat: bool = True) -> None:
    shutil.copyfile(source, target)
    _sync(target)
    if stat:
        shutil.copystat(source, target)


__all__ = [
    "CHANGE_SCHEMA", "CHANGE_STATUSES", "ChangeConflict", "ChangeError", "ChangeSet", "ChangeStore", "Conflict",
    "Recovery", "SourceEdit",
]
