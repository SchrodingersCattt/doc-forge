"""Persistent main/task sessions and the accepted project context.

A session keeps provisional notes.  They become project context only through
:meth:`SessionStore.accept_note`, which records who accepted them.
"""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from typing import Any

from ..contracts import utc_timestamp, validate_id
from ._state import ChangeError, State, encodable, new_id, require_text


SESSION_SCHEMA = "docforge.session.v1"
CONTEXT_SCHEMA = "docforge.accepted-context.v1"
MAIN_SESSION = "main"


@dataclass(frozen=True)
class Note:
    id: str
    text: str
    author: str
    created_at: str


@dataclass(frozen=True)
class Session:
    """``kind`` is ``main`` or ``task``; ``status`` is ``open`` or ``closed``."""

    name: str
    kind: str
    status: str
    title: str
    created_at: str
    notes: tuple[Note, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {"schema": SESSION_SCHEMA, **asdict(self), "notes": [asdict(item) for item in self.notes]}


@dataclass(frozen=True)
class ContextEntry:
    """One accepted statement, with its source note, author and acceptor."""

    id: str
    text: str
    author: str
    session: str
    note_id: str
    accepted_by: str
    accepted_at: str
    retraction: dict[str, str] | None = None


class SessionStore:
    """Sessions and accepted context of one workspace."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._state = State(root)
        self.root = self._state.root

    def open(self, name: str = MAIN_SESSION, *, title: str = "") -> Session:
        """Create the session, or resume it with everything it had.

        There is one ``main`` session; every other name is a task session.
        Opening a closed session reopens it.
        """

        with self._state.lock():
            path = self._path(name)
            if path.exists():
                session = self.read(name)
                if session.status == "open":
                    return session
                session = self._replace(session, status="open")
            else:
                kind = "main" if name == MAIN_SESSION else "task"
                session = Session(name, kind, "open", encodable(title, label="title"), utc_timestamp())
            self._state.write(path, session.to_dict())
            return session

    def read(self, name: str) -> Session:
        record = self._state.load(self._path(name), schema=SESSION_SCHEMA)
        try:
            record.pop("schema")
            notes = tuple(Note(**item) for item in record.pop("notes"))
            session = Session(**record, notes=notes)
        except (KeyError, TypeError) as exc:
            raise ChangeError("change.tampered", f"session {name} is not valid") from exc
        if session.name != name:
            raise ChangeError("change.tampered", f"session {name} holds another session's record")
        return session

    def list(self) -> tuple[Session, ...]:
        return tuple(self.read(path.stem) for path in self._state.records("sessions"))

    def close(self, name: str) -> Session:
        with self._state.lock():
            session = self._replace(self.read(name), status="closed")
            self._state.write(self._path(name), session.to_dict())
            return session

    def add_note(self, name: str, text: str, *, author: str) -> Note:
        """Store a provisional note in an open session."""

        note = Note(new_id("nt"), require_text(text, label="note"), require_text(author, label="author"), utc_timestamp())
        with self._state.lock():
            session = self.read(name)
            if session.status != "open":
                raise ChangeError("session.closed", f"session {name} is closed; open it to resume")
            self._state.write(self._path(name), self._replace(session, notes=session.notes + (note,)).to_dict())
        return note

    def accept_note(self, name: str, note_id: str, *, actor: str) -> ContextEntry:
        """Move one note into accepted project context on *actor*'s authority."""

        require_text(actor, label="actor")
        with self._state.lock():
            note = next((item for item in self.read(name).notes if item.id == note_id), None)
            if note is None:
                raise ChangeError("change.unknown", f"session {name} has no note {note_id}")
            entries = self.context(include_retracted=True)
            if any(item.note_id == note_id for item in entries):
                raise ChangeError("change.decided", f"note {note_id} was already accepted")
            entry = ContextEntry(new_id("cx"), note.text, note.author, name, note.id, actor, utc_timestamp())
            self._write_context(entries + (entry,))
            return entry

    def retract(self, entry_id: str, *, actor: str, reason: str) -> ContextEntry:
        """Withdraw accepted context; the entry and the reason stay on record."""

        require_text(actor, label="actor")
        require_text(reason, label="reason")
        with self._state.lock():
            entries = list(self.context(include_retracted=True))
            for index, item in enumerate(entries):
                if item.id == entry_id:
                    if item.retraction:
                        raise ChangeError("change.decided", f"{entry_id} was already retracted")
                    entries[index] = ContextEntry(**{
                        **asdict(item), "retraction": {"actor": actor, "reason": reason, "at": utc_timestamp()},
                    })
                    self._write_context(tuple(entries))
                    return entries[index]
        raise ChangeError("change.unknown", f"no accepted context entry {entry_id}")

    def context(self, *, include_retracted: bool = False) -> tuple[ContextEntry, ...]:
        """Accepted project context only; session notes are never included."""

        path = self._state.path("context.json")
        if not path.exists():
            return ()
        try:
            entries = tuple(ContextEntry(**item) for item in self._state.load(path, schema=CONTEXT_SCHEMA)["entries"])
        except (KeyError, TypeError) as exc:
            raise ChangeError("change.tampered", "the accepted context is not valid") from exc
        return tuple(item for item in entries if include_retracted or not item.retraction)

    def provisional(self, name: str) -> tuple[Note, ...]:
        """Notes of a session that nobody has accepted."""

        accepted = {item.note_id for item in self.context(include_retracted=True)}
        return tuple(item for item in self.read(name).notes if item.id not in accepted)

    def _path(self, name: str):
        try:
            validate_id(name, label="session")
        except ValueError as exc:
            raise ChangeError("change.invalid", str(exc)) from exc
        return self._state.path("sessions", f"{name}.json")

    def _write_context(self, entries: tuple[ContextEntry, ...]) -> None:
        self._state.write(
            self._state.path("context.json"), {"schema": CONTEXT_SCHEMA, "entries": [asdict(item) for item in entries]},
        )

    @staticmethod
    def _replace(session: Session, **values: Any) -> Session:
        fields = {name: getattr(session, name) for name in Session.__dataclass_fields__}
        return Session(**{**fields, **values})


__all__ = ["CONTEXT_SCHEMA", "MAIN_SESSION", "SESSION_SCHEMA", "ContextEntry", "Note", "Session", "SessionStore"]
