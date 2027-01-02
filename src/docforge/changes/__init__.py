"""Change sets, sessions, review threads and agent tools for one local workspace.

State lives in ``.docforge/changes`` below the workspace.  Sources are read
freely and written only by :meth:`ChangeStore.accept` and
:meth:`ChangeStore.recover`.  See ``docs/changes.md``.
"""

from __future__ import annotations

from ._state import ChangeError
from .reviews import Anchor, Comment, ReviewStore, Thread
from .sessions import ContextEntry, Note, Session, SessionStore
from .store import ChangeConflict, ChangeSet, ChangeStore, Conflict, Recovery, SourceEdit
from .tools import DEFAULT_PERMISSIONS, PERMISSIONS, dispatch, tool_descriptors
from .word_import import ReviewBaseline, ReviewImportError, import_word_review, record_baseline

__all__ = [
    "Anchor", "ChangeConflict", "ChangeError", "ChangeSet", "ChangeStore", "Comment", "Conflict", "ContextEntry",
    "DEFAULT_PERMISSIONS", "Note", "PERMISSIONS", "Recovery", "ReviewBaseline", "ReviewImportError", "ReviewStore",
    "Session", "SessionStore", "SourceEdit", "Thread", "dispatch", "import_word_review", "record_baseline",
    "tool_descriptors",
]
