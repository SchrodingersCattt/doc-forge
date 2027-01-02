"""Anchored blocks of an authored text file, and conflict-checked source patches.

A block here is a run of nonblank source lines (a fenced code block stays in
one piece).  It is a way to address bytes of the authoritative file, not a
parsed document: reading and rendering remain with ``docforge.api``.
"""

from __future__ import annotations

import os
import re
import shutil
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from ..contracts import digest_bytes
from ..publish import publish_file, staging_path

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})")
_MARKDOWN_LABEL = re.compile(r"(?:<!--\s*|\{)#([A-Za-z][\w:.-]*)(?:\s*-->|[^{}\n]*\})")
_TEX_LABEL = re.compile(r"\\label\s*\{([^{}]+)\}")
_BINDING = re.compile(r"\{\{df\s+([^\s{}]+)|\\df\w+\s*(?:\[[^\]]*\])?\{([^{}]+)\}")


class WorkbenchError(Exception):
    """A request the workbench refuses, with a stable code and an HTTP-compatible status."""

    def __init__(self, code: str, message: str, *, status: int = 400, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code, self.status, self.details = code, status, details or {}


class Conflict(WorkbenchError):
    """The authoritative source is not the version the edit was based on."""

    def __init__(self, code: str, message: str, **details: Any) -> None:
        super().__init__(code, message, status=409, details=details)


@dataclass(frozen=True)
class SourceBlock:
    start: int
    end: int
    text: str
    digest: str
    labels: tuple[str, ...]

    def to_dict(self, *, unique: bool) -> dict[str, Any]:
        anchor = f"#{self.labels[0]}" if self.labels else self.digest
        return {"anchor": anchor, "digest": self.digest, "labels": list(self.labels), "text": self.text,
                "unique": unique}


def decode(payload: bytes, name: str) -> str:
    try:
        return payload.decode("utf-8")
    except UnicodeDecodeError:
        raise WorkbenchError("source.encoding", f"{name} is not UTF-8 text", status=422) from None


def source_blocks(text: str) -> tuple[SourceBlock, ...]:
    blocks: list[SourceBlock] = []
    start: int | None = None
    offset = end = 0
    fence = ""

    def close() -> None:
        nonlocal start
        if start is not None:
            body = text[start:end]
            normal = body.replace("\r\n", "\n")
            labels = [*_MARKDOWN_LABEL.findall(body), *(item.strip() for item in _TEX_LABEL.findall(body))]
            blocks.append(SourceBlock(start, end, normal, digest_bytes(normal.encode("utf-8")), tuple(dict.fromkeys(labels))))
        start = None

    for line in re.findall(r"[^\n]*\n|[^\n]+", text):
        stripped = line.rstrip("\r\n")
        marker = _FENCE.match(stripped)
        if stripped.strip() or fence:
            if start is None:
                start = offset
            if marker and not fence:
                fence = marker[1]
            elif marker and marker[1].startswith(fence) and not stripped[marker.end():].strip():
                fence = ""
            end = offset + len(stripped)
        else:
            close()
        offset += len(line)
    close()
    return tuple(blocks)


def describe_blocks(text: str) -> list[dict[str, Any]]:
    blocks = source_blocks(text)
    digests = Counter(item.digest for item in blocks)
    labels = Counter(label for item in blocks for label in item.labels)
    return [item.to_dict(unique=labels[item.labels[0]] == 1 if item.labels else digests[item.digest] == 1)
            for item in blocks]


def find_block(text: str, anchor: str) -> SourceBlock:
    """Return the single block *anchor* names; never fall back to a nearby one."""

    if not isinstance(anchor, str) or not (anchor.startswith("#") or anchor.startswith("sha256:")):
        raise WorkbenchError("anchor.invalid", "a block anchor is #label or the sha256 digest of the block text")
    found = [item for item in source_blocks(text)
             if (anchor[1:] in item.labels if anchor.startswith("#") else item.digest == anchor)]
    if not found:
        raise Conflict("anchor.missing", "the anchored block was deleted or changed", anchor=anchor)
    if len(found) > 1:
        raise Conflict("anchor.ambiguous", f"the anchor matches {len(found)} blocks", anchor=anchor, matches=len(found))
    return found[0]


def anchors_lost(before: str, after: str) -> list[str]:
    """Labels and data bindings present in *before* and absent from *after*."""

    def names(text: str) -> Counter[str]:
        found = [f"#{item}" for item in (*_MARKDOWN_LABEL.findall(text), *_TEX_LABEL.findall(text))]
        found += [f"binding {first or second}" for first, second in _BINDING.findall(text)]
        return Counter(found)

    return sorted((names(before) - names(after)).keys())


def match_newlines(text: str, base: str) -> str:
    """Browsers submit LF; keep the convention of a file that uses CRLF throughout."""

    if "\r" not in text and "\r\n" in base and base.count("\n") == base.count("\r\n"):
        return text.replace("\n", "\r\n")
    return text


def replace_bytes(path: Path, payload: bytes, *, base_digest: str) -> None:
    """Atomically replace *path* if it still holds the bytes with *base_digest*."""

    staged = staging_path(path)
    try:
        with staged.open("wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copymode(path, staged)

        def unchanged(_staged: Path) -> None:
            if digest_bytes(path.read_bytes()) != base_digest:
                raise Conflict("source.stale", "the file changed while the edit was being saved",
                               base_digest=base_digest, current_digest=digest_bytes(path.read_bytes()))

        publish_file(staged, path, verify=unchanged, overwrite=True)
    finally:
        staged.unlink(missing_ok=True)
