"""Review threads anchored to one exact version of a source."""

from __future__ import annotations

import os
from dataclasses import asdict, dataclass, replace
from typing import Any

from ..contracts import digest_bytes, is_digest, parse_occurrence, utc_timestamp, validate_id
from ._state import ChangeError, State, encodable, new_id, require_text, resolve_source, source_path


THREAD_SCHEMA = "docforge.review-thread.v1"
ANCHOR_KINDS = ("block", "occurrence")


@dataclass(frozen=True)
class Anchor:
    """``kind`` is ``block`` (a block id) or ``occurrence`` (an occurrence id).

    ``quote`` is the exact source text commented on.  It is evidence for the
    reader, and is never used to move the thread to another place.
    """

    kind: str
    id: str
    quote: str = ""

    def __post_init__(self) -> None:
        try:
            if self.kind == "block":
                validate_id(self.id, label="block anchor")
            elif self.kind == "occurrence":
                parse_occurrence(self.id)
            else:
                raise ValueError(f"anchor kind must be one of {', '.join(ANCHOR_KINDS)}")
        except (TypeError, ValueError) as exc:
            raise ChangeError("review.anchor", str(exc)) from exc
        encodable(self.quote, label="quote")


@dataclass(frozen=True)
class Comment:
    author: str
    text: str
    created_at: str


@dataclass(frozen=True)
class Thread:
    """A stored thread plus how its anchor relates to the source right now.

    ``anchor_state`` is ``current`` when the source still has the recorded
    digest, ``outdated`` when it changed, and ``unresolved`` when the source
    is gone or no longer contains the quoted text.
    """

    id: str
    path: str
    source_digest: str
    anchor: Anchor
    comments: tuple[Comment, ...]
    session: str | None = None
    resolution: dict[str, str] | None = None
    history: tuple[dict[str, Any], ...] = ()
    anchor_state: str = "current"

    @property
    def state(self) -> str:
        """``resolved`` after an explicit resolution, else ``open``, ``outdated`` or ``unresolved``."""

        if self.resolution:
            return "resolved"
        return "open" if self.anchor_state == "current" else self.anchor_state

    def to_dict(self) -> dict[str, Any]:
        return {**self._record(), "anchor_state": self.anchor_state, "state": self.state}

    def _record(self) -> dict[str, Any]:
        value = asdict(self)
        value.pop("anchor_state")
        value["comments"] = list(value["comments"])
        value["history"] = list(value["history"])
        return {"schema": THREAD_SCHEMA, **value}


class ReviewStore:
    """Review threads of one workspace."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self._state = State(root)
        self.root = self._state.root

    def open(
        self, path: str, source_digest: str, anchor: Anchor, *, author: str, text: str, session: str | None = None,
    ) -> Thread:
        """Start a thread on the source version the commenter was reading."""

        if session is not None:
            validate_id(session, label="session")
        path = source_path(path)
        self._require_current(path, source_digest, anchor)
        thread = Thread(new_id("rv"), path, source_digest, anchor, (self._comment(author, text),), session)
        with self._state.lock():
            self._write(thread)
        return thread

    def reply(self, thread_id: str, *, author: str, text: str) -> Thread:
        comment = self._comment(author, text)
        with self._state.lock():
            thread = self.read(thread_id)
            return self._write(replace(thread, comments=thread.comments + (comment,)))

    def resolve(self, thread_id: str, *, actor: str, reason: str = "") -> Thread:
        require_text(actor, label="actor")
        with self._state.lock():
            thread = self.read(thread_id)
            if thread.resolution:
                raise ChangeError("change.decided", f"{thread_id} is already resolved")
            return self._write(replace(thread, resolution={
                "actor": actor, "reason": encodable(reason, label="reason"), "at": utc_timestamp(),
            }))

    def reanchor(self, thread_id: str, source_digest: str, anchor: Anchor, *, actor: str) -> Thread:
        """Move a thread to another place because *actor* says so; the old anchor is kept in ``history``."""

        require_text(actor, label="actor")
        with self._state.lock():
            thread = self.read(thread_id)
            self._require_current(thread.path, source_digest, anchor)
            event = {"source_digest": thread.source_digest, "anchor": asdict(thread.anchor),
                     "moved_by": actor, "moved_at": utc_timestamp()}
            return self._write(replace(
                thread, source_digest=source_digest, anchor=anchor, history=thread.history + (event,),
                anchor_state="current",
            ))

    def read(self, thread_id: str) -> Thread:
        record = self._state.load(self._path(thread_id), schema=THREAD_SCHEMA)
        try:
            record.pop("schema")
            thread = Thread(**{
                **record, "anchor": Anchor(**record["anchor"]),
                "comments": tuple(Comment(**item) for item in record["comments"]), "history": tuple(record["history"]),
            })
            if thread.id != thread_id or not is_digest(thread.source_digest):
                raise ValueError("id or digest")
            source_path(thread.path)
        except (KeyError, TypeError, ValueError) as exc:
            raise ChangeError("change.tampered", f"thread {thread_id} is not valid") from exc
        return replace(thread, anchor_state=self._anchor_state(thread))

    def list(self, *, path: str | None = None) -> tuple[Thread, ...]:
        wanted = None if path is None else source_path(path)
        items = [self.read(item.stem) for item in self._state.records("threads")]
        return tuple(sorted(
            (item for item in items if wanted is None or item.path == wanted),
            key=lambda item: (item.comments[0].created_at, item.id),
        ))

    def _path(self, thread_id: str):
        return self._state.record_path("threads", thread_id, prefix="rv")

    def _write(self, thread: Thread) -> Thread:
        self._state.write(self._path(thread.id), thread._record())
        return thread

    @staticmethod
    def _comment(author: str, text: str) -> Comment:
        return Comment(require_text(author, label="author"), require_text(text, label="comment"), utc_timestamp())

    def _bytes(self, path: str) -> bytes | None:
        try:
            target = resolve_source(self.root, path)
            return target.read_bytes() if target.is_file() else None
        except (ChangeError, OSError):
            return None

    def _require_current(self, path: str, source_digest: str, anchor: Anchor) -> None:
        if not isinstance(anchor, Anchor):
            raise ChangeError("review.anchor", "anchor must be an Anchor")
        resolve_source(self.root, path)
        data = self._bytes(path)
        if data is None:
            raise ChangeError("review.missing", f"{path} does not exist")
        if digest_bytes(data) != source_digest:
            raise ChangeError("review.stale", f"{path} is not at the commented version")
        if anchor.quote and anchor.quote.encode("utf-8") not in data:
            raise ChangeError("review.anchor", f"{path} does not contain the quoted text")

    def _anchor_state(self, thread: Thread) -> str:
        data = self._bytes(thread.path)
        if data is None:
            return "unresolved"
        if digest_bytes(data) == thread.source_digest:
            return "current"
        if thread.anchor.quote and thread.anchor.quote.encode("utf-8") not in data:
            return "unresolved"
        return "outdated"


__all__ = ["ANCHOR_KINDS", "Anchor", "Comment", "ReviewStore", "THREAD_SCHEMA", "Thread"]
