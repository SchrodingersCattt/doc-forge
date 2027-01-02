"""Provider-neutral agent tools over the change, session and review services.

Descriptors are plain JSON Schema.  The caller, not the model, supplies the
actor, the session and the permissions; none of them is a tool argument.
"""

from __future__ import annotations

import copy
import os
import re
from dataclasses import asdict
from typing import Any, Callable, Iterable, Mapping

from ..contracts import digest_bytes
from ..data import read_registry
from ._state import ChangeError, resolve_source, source_path
from .reviews import ANCHOR_KINDS, Anchor, ReviewStore
from .sessions import MAIN_SESSION, Session, SessionStore
from .store import ChangeConflict, ChangeSet, ChangeStore, SourceEdit


PERMISSIONS = frozenset({"read", "comment", "propose", "accept"})
DEFAULT_PERMISSIONS = frozenset({"read", "comment", "propose"})
AGENT_SOURCE_SUFFIXES = (".bib", ".markdown", ".md", ".tex")
MAX_SOURCE_BYTES = 2_000_000

_STR = {"type": "string"}
_DIGEST = {"type": "string", "pattern": "^sha256:[0-9a-f]{64}$"}


def _tool(name: str, permission: str, description: str, properties: dict[str, Any], required: Iterable[str]) -> dict[str, Any]:
    return {
        "name": name, "description": description, "permission": permission,
        "input_schema": {
            "type": "object", "properties": properties, "required": list(required), "additionalProperties": False,
        },
    }


_TOOLS = (
    _tool("docforge_list", "read", "List change sets, review threads or accepted project context.",
          {"kind": {"type": "string", "enum": ["changes", "threads", "context"]}}, ["kind"]),
    _tool("docforge_inspect", "read",
          "Read one source with its digest, a change set with its current conflicts, a review thread, "
          "or the caller's own session. Session notes are provisional, not accepted context.",
          {"kind": {"type": "string", "enum": ["source", "change", "thread", "session"]},
           "target": {"type": "string", "description": "Path or id. Ignored for kind 'session'."}}, ["kind"]),
    _tool("docforge_propose", "propose",
          "Propose complete new text for one or more sources. Nothing is changed until a person accepts.",
          {"edits": {"type": "array", "minItems": 1, "items": {
              "type": "object", "additionalProperties": False, "required": ["path", "base_digest", "text"],
              "properties": {
                  "path": _STR,
                  "base_digest": {"type": ["string", "null"], "description": "Digest the text was made from; null for a new file."},
                  "text": {"type": ["string", "null"], "description": "Complete new text; null deletes the file."}}}},
           "note": _STR}, ["edits"]),
    _tool("docforge_comment", "comment", "Open a review thread on an exact source version, or reply to one.",
          {"text": _STR, "thread": {"type": "string", "description": "Reply to this thread instead of opening one."},
           "path": _STR, "source_digest": _DIGEST,
           "anchor_kind": {"type": "string", "enum": list(ANCHOR_KINDS)}, "anchor_id": _STR, "quote": _STR}, ["text"]),
    _tool("docforge_note", "propose", "Add a provisional note to the caller's session.", {"text": _STR}, ["text"]),
    _tool("docforge_accept", "accept", "Apply a proposed change set to the sources.", {"change": _STR}, ["change"]),
)


def _permissions(value: Iterable[str]) -> frozenset[str]:
    if isinstance(value, str):
        raise ChangeError("tool.permission", "permissions must be a collection of names")
    granted = frozenset(value)
    if not granted <= PERMISSIONS:
        raise ChangeError("tool.permission", f"unknown permissions: {', '.join(sorted(granted - PERMISSIONS))}")
    return granted


def tool_descriptors(permissions: Iterable[str] = DEFAULT_PERMISSIONS) -> list[dict[str, Any]]:
    """Descriptors of the tools these permissions allow; ``accept`` is not in the default."""

    granted = _permissions(permissions)
    return [copy.deepcopy(item) for item in _TOOLS if item["permission"] in granted]


def dispatch(
    root: str | os.PathLike[str], name: str, arguments: Mapping[str, Any], *, actor: str,
    session: str = MAIN_SESSION, permissions: Iterable[str] = DEFAULT_PERMISSIONS,
) -> dict[str, Any]:
    """Run one tool call and return ``{"ok": true, "result": ...}`` or ``{"ok": false, "error": ...}``.

    The permission is checked here as well, so a model that guesses the name
    of a tool it was not offered is refused.
    """

    granted = _permissions(permissions)
    tool = next((item for item in _TOOLS if item["name"] == name), None)
    try:
        if tool is None:
            raise ChangeError("tool.unknown", f"unknown tool: {name!r}")
        if tool["permission"] not in granted:
            raise ChangeError("tool.forbidden", f"{name} needs the '{tool['permission']}' permission")
        _validate(arguments, tool["input_schema"], "arguments")
        return {"ok": True, "result": _HANDLERS[name](root, dict(arguments), actor, session)}
    except ChangeConflict as exc:
        return {"ok": False, "error": {"code": exc.code, "message": exc.message,
                                       "conflicts": [item.to_dict() for item in exc.conflicts]}}
    except ChangeError as exc:
        return {"ok": False, "error": {"code": exc.code, "message": exc.message}}
    except ValueError as exc:
        return {"ok": False, "error": {"code": "tool.invalid", "message": str(exc)}}
    except OSError as exc:
        # The operating system's message holds absolute paths.
        return {"ok": False, "error": {"code": "tool.io", "message": exc.strerror or "file access failed"}}


_TYPES: dict[str, type] = {"string": str, "array": list, "object": Mapping, "null": type(None)}  # type: ignore[dict-item]


def _validate(value: Any, schema: Mapping[str, Any], where: str) -> None:
    """Check *value* against the small JSON Schema subset used by ``_TOOLS``."""

    types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    if not any(isinstance(value, _TYPES[item]) for item in types):
        raise ChangeError("tool.invalid", f"{where} must be {' or '.join(types)}")
    if "enum" in schema and value not in schema["enum"]:
        raise ChangeError("tool.invalid", f"{where} must be one of {', '.join(schema['enum'])}")
    if "pattern" in schema and not re.search(schema["pattern"], value):
        raise ChangeError("tool.invalid", f"{where} has the wrong form")
    if isinstance(value, Mapping):
        unknown = sorted(str(key) for key in value if key not in schema["properties"])
        missing = [key for key in schema["required"] if key not in value]
        if unknown or missing:
            raise ChangeError("tool.invalid", f"{where}: unknown {unknown}, missing {missing}")
        for key, item in value.items():
            _validate(item, schema["properties"][key], f"{where}.{key}")
    elif isinstance(value, list):
        if len(value) < schema.get("minItems", 0):
            raise ChangeError("tool.invalid", f"{where} must not be empty")
        for index, item in enumerate(value):
            _validate(item, schema["items"], f"{where}[{index}]")


def _agent_path(root: str | os.PathLike[str], value: str) -> str:
    """Only document sources are visible: no data payloads, hidden files or configuration."""

    path = source_path(value)
    if not path.casefold().endswith(AGENT_SOURCE_SUFFIXES) or any(part.startswith(".") for part in path.split("/")):
        raise ChangeError("tool.forbidden", f"{path} is not a document source that agent tools may read or edit")
    try:
        registry = read_registry(root)
    except FileNotFoundError:
        return path
    except ValueError as exc:
        raise ChangeError("tool.forbidden", "the data registry is unreadable, so protected paths are unknown") from exc
    declared = {item.casefold() for artifact in registry.artifacts for item in (artifact.path, artifact.receipt) if item}
    if path.casefold() in declared:
        raise ChangeError("tool.forbidden", f"{path} is a registered data artifact; use the data service")
    return path


def _visible(root: str | os.PathLike[str], path: str) -> bool:
    try:
        _agent_path(root, path)
    except ChangeError:
        return False
    return True


def _change(root: str | os.PathLike[str], change: ChangeSet, *, full: bool) -> dict[str, Any]:
    value = change.to_dict()
    value.pop("origin")
    for item, edit in zip(value["edits"], change.edits):
        item["operation"] = edit.operation
        if not full or not _visible(root, edit.path):
            item.pop("text")
    return value


def _working_session(root: Any, name: str) -> Session:
    """The caller's session, created on first use; a tool call never reopens a closed one."""

    sessions = SessionStore(root)
    current = next((item for item in sessions.list() if item.name == name), None) or sessions.open(name)
    if current.status != "open":
        raise ChangeError("session.closed", f"session {name} is closed")
    return current


def _list(root: Any, arguments: dict[str, Any], actor: str, session: str) -> Any:
    if arguments["kind"] == "changes":
        return [_change(root, item, full=False) for item in ChangeStore(root).list()]
    if arguments["kind"] == "threads":
        return [item.to_dict() for item in ReviewStore(root).list() if _visible(root, item.path)]
    return [asdict(item) for item in SessionStore(root).context()]


def _inspect(root: Any, arguments: dict[str, Any], actor: str, session: str) -> Any:
    kind, target = arguments["kind"], arguments.get("target", "")
    if kind == "session":
        sessions = SessionStore(root)
        current = _working_session(root, session)
        return {"session": {"name": current.name, "kind": current.kind, "status": current.status, "title": current.title},
                "provisional_notes": [asdict(item) for item in sessions.provisional(session)],
                "accepted_context": [asdict(item) for item in sessions.context()]}
    if kind == "change":
        store = ChangeStore(root)
        return {**_change(root, store.read(target), full=True),
                "conflicts": [item.to_dict() for item in store.check(target)]}
    if kind == "thread":
        thread = ReviewStore(root).read(target)
        _agent_path(root, thread.path)
        return thread.to_dict()
    path = _agent_path(root, target)
    source = resolve_source(ChangeStore(root).root, path)
    if not source.is_file():
        raise ChangeError("change.unknown", f"{path} does not exist")
    if source.stat().st_size > MAX_SOURCE_BYTES:
        raise ChangeError("tool.too_large", f"{path} is larger than {MAX_SOURCE_BYTES} bytes")
    data = source.read_bytes()
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ChangeError("tool.invalid", f"{path} is not UTF-8 text") from exc
    return {"path": path, "digest": digest_bytes(data), "text": text}


def _propose(root: Any, arguments: dict[str, Any], actor: str, session: str) -> Any:
    edits = [SourceEdit(_agent_path(root, item["path"]), item["base_digest"], item["text"]) for item in arguments["edits"]]
    _working_session(root, session)
    store = ChangeStore(root)
    change = store.propose(edits, author=actor, note=arguments.get("note", ""), session=session)
    return {**_change(root, change, full=False), "conflicts": [item.to_dict() for item in store.check(change.id)]}


def _comment(root: Any, arguments: dict[str, Any], actor: str, session: str) -> Any:
    store = ReviewStore(root)
    place = {"path", "source_digest", "anchor_kind", "anchor_id"}
    if "thread" in arguments:
        if (place | {"quote"}) & set(arguments):
            raise ChangeError("tool.invalid", "a reply takes only 'thread' and 'text'")
        _agent_path(root, store.read(arguments["thread"]).path)
        return store.reply(arguments["thread"], author=actor, text=arguments["text"]).to_dict()
    if not place <= set(arguments):
        raise ChangeError("tool.invalid", f"a new thread needs {', '.join(sorted(place))}")
    anchor = Anchor(arguments["anchor_kind"], arguments["anchor_id"], arguments.get("quote", ""))
    return store.open(
        _agent_path(root, arguments["path"]), arguments["source_digest"], anchor,
        author=actor, text=arguments["text"], session=session,
    ).to_dict()


def _note(root: Any, arguments: dict[str, Any], actor: str, session: str) -> Any:
    _working_session(root, session)
    return {**asdict(SessionStore(root).add_note(session, arguments["text"], author=actor)), "status": "provisional"}


def _accept(root: Any, arguments: dict[str, Any], actor: str, session: str) -> Any:
    return _change(root, ChangeStore(root).accept(arguments["change"], actor=actor), full=False)


_HANDLERS: dict[str, Callable[[Any, dict[str, Any], str, str], Any]] = {
    "docforge_list": _list, "docforge_inspect": _inspect, "docforge_propose": _propose,
    "docforge_comment": _comment, "docforge_note": _note, "docforge_accept": _accept,
}


__all__ = ["AGENT_SOURCE_SUFFIXES", "DEFAULT_PERMISSIONS", "PERMISSIONS", "dispatch", "tool_descriptors"]
