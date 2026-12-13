"""Join an ordered Markdown source set without giving it a second identity.

Scientific compilation still has one resolved projection per target. The
projection may be assembled from several author files, but the snapshot binds
those files in order: their paths and byte digests, not only the joined text.
Image paths are resolved from the file that contains them. A binding is
reported at the line of that file.
"""

from __future__ import annotations

import re
from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..contracts import Digest, digest_bytes, digest_json, portable_path
from ..pipeline.models import confined_path


_FENCE = re.compile(r"^(```+|~~~+)")
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)]+)\)")
_LABEL = re.compile(r"\\label\{([^{}\n]+)\}")


@dataclass(frozen=True)
class JoinedMarkdown:
    """The temporary projection and the identity of the files it came from."""

    text: str
    revision: Digest
    identity: tuple[tuple[str, str], ...]
    locate: object

    def source_at(self, start: int, end: int) -> tuple[str, Digest, int] | None:
        return self.locate(start, end)  # type: ignore[operator]


def _posix_relative(origin: str, target: str) -> str:
    origin_parts = [part for part in PurePosixPath(origin).parts if part not in {"", "."}]
    target_parts = [part for part in PurePosixPath(target).parts if part not in {"", "."}]
    common = 0
    while common < len(origin_parts) and common < len(target_parts) and origin_parts[common] == target_parts[common]:
        common += 1
    return "/".join(("..",) * (len(origin_parts) - common) + tuple(target_parts[common:])) or "."


def _image_token(raw: str) -> str:
    value = raw.strip()
    if value.startswith("<") and ">" in value:
        return value[1:value.index(">")].strip()
    if value.startswith('"'):
        end = value.find('"', 1)
        return value[1:end] if end > 1 else value
    return value.split()[0]


def _workspace_image(root: Path, fragment: str, token: str, target: str) -> str:
    if token.startswith(("/", "\\")) or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", token) or token.startswith(("..\\", ".\\")):
        raise ValueError(
            f"scientific target {target!r}: image {token!r} in {fragment} must be a workspace-relative path"
        )
    parent = PurePosixPath(fragment).parent.as_posix()
    joined = token if parent in {"", "."} else f"{parent}/{token}"
    try:
        return portable_path(PurePosixPath(joined).as_posix(), label=f"scientific target {target!r} image in {fragment}")
    except ValueError as exc:
        raise ValueError(f"scientific target {target!r}: image {token!r} in {fragment} leaves the workspace") from exc


def _rewrite_line(line: str, fragment: str, stage_parent: str, root: Path, target: str) -> str:
    parts: list[str] = []
    cursor = 0
    while cursor < len(line):
        code = line.find("`", cursor)
        image = _IMAGE.search(line, cursor)
        if image is not None and (code < 0 or image.start() < code):
            token = _image_token(image.group(2))
            resolved = _workspace_image(root, fragment, token, target)
            relative = _posix_relative(stage_parent, resolved)
            parts.append(line[cursor:image.start()])
            parts.append(f"![{image.group(1)}]({relative})")
            cursor = image.end()
            continue
        if code < 0:
            parts.append(line[cursor:])
            break
        end = line.find("`", code + 1)
        if end < 0:
            parts.append(line[cursor:])
            break
        parts.append(line[cursor:end + 1])
        cursor = end + 1
    return "".join(parts)


def _rewrite_images(text: str, fragment: str, stage_parent: str, root: Path, target: str) -> str:
    lines = []
    fence = ""
    display = False
    for line in text.splitlines(keepends=True):
        body = line[:-1] if line.endswith("\n") else line
        ending = "\n" if line.endswith("\n") else ""
        stripped = body.strip()
        opener = _FENCE.match(stripped)
        if fence:
            lines.append(line)
            if stripped.startswith(fence):
                fence = ""
            continue
        if opener and len(set(opener.group(1))) == 1:
            fence = opener.group(1)[0] * 3
            lines.append(line)
            continue
        if stripped == "$$":
            display = not display
            lines.append(line)
            continue
        if display or body.startswith(("    ", "\t")):
            lines.append(line)
            continue
        lines.append(_rewrite_line(body, fragment, stage_parent, root, target) + ending)
    return "".join(lines)


def _labels(text: str, fragment: str) -> list[tuple[str, str, int]]:
    found = []
    fence = ""
    display = False
    for number, line in enumerate(text.splitlines(), start=1):
        stripped = line.strip()
        opener = _FENCE.match(stripped)
        if fence:
            if stripped.startswith(fence):
                fence = ""
            continue
        if opener and len(set(opener.group(1))) == 1:
            fence = opener.group(1)[0] * 3
            continue
        if stripped == "$$":
            display = not display
            continue
        if display or line.startswith(("    ", "\t")):
            continue
        visible = []
        cursor = 0
        while cursor < len(line):
            code = line.find("`", cursor)
            if code < 0:
                visible.append(line[cursor:])
                break
            visible.append(line[cursor:code])
            end = line.find("`", code + 1)
            if end < 0:
                break
            cursor = end + 1
        for match in _LABEL.finditer("".join(visible)):
            found.append((match.group(1).strip(), fragment, number))
    return found


def join_markdown_sources(root: Path, target: str, inputs: tuple[str, ...]) -> JoinedMarkdown:
    """Read ``inputs`` in order and return one temporary Markdown document.

    The returned revision changes when the order or the byte boundary of the
    files changes, including when the joined characters do not.
    """

    if len(inputs) < 2:
        raise ValueError(f"scientific target {target!r}: joining Markdown requires at least two sources")
    stage_parent = PurePosixPath(inputs[0]).parent.as_posix()
    pieces: list[str] = []
    identity: list[tuple[str, str]] = []
    spans: list[tuple[int, int, str, str, tuple[int, ...]]] = []
    labels: list[tuple[str, str, int]] = []
    offset = 0
    for index, relative in enumerate(inputs):
        try:
            location = confined_path(root, relative, allow_missing=False)
        except FileNotFoundError:
            raise ValueError(f"scientific target {target!r}: Markdown source does not exist: {relative}") from None
        except ValueError as exc:
            raise ValueError(f"scientific target {target!r}: Markdown source {relative} leaves the workspace") from exc
        if not location.is_file():
            raise ValueError(f"scientific target {target!r}: Markdown source is not a file: {relative}")
        try:
            raw = location.read_bytes()
            text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeError as exc:
            raise ValueError(f"scientific target {target!r}: Markdown source {relative} is not UTF-8") from exc
        digest = digest_bytes(raw)
        rewritten = _rewrite_images(text, relative, stage_parent, root, target)
        labels.extend(_labels(text, relative))
        if index:
            pieces.append("\n\n")
            offset += 2
        start = offset
        pieces.append(rewritten)
        offset += len(rewritten)
        newlines = tuple(index for index, char in enumerate(rewritten) if char == "\n")
        spans.append((start, offset, relative, digest, newlines))
        identity.append((relative, digest))
    defined: dict[str, list[str]] = {}
    for label, path, line in labels:
        defined.setdefault(label, []).append(f"{path}:{line}")
    conflicts = {label: places for label, places in defined.items() if len(places) > 1}
    if conflicts:
        label = sorted(conflicts)[0]
        raise ValueError(
            f"scientific target {target!r}: anchor {label!r} is defined more than once ({', '.join(conflicts[label])})"
        )

    def locate(start: int, end: int) -> tuple[str, Digest, int] | None:
        for frag_start, frag_end, path, digest, newlines in spans:
            if frag_start <= start and end <= frag_end:
                return path, digest, bisect_right(newlines, start - frag_start) + 1
        return None

    ordered = tuple(identity)
    return JoinedMarkdown(
        "".join(pieces),
        digest_json({"sources": [{"path": path, "sha256": digest} for path, digest in ordered]}),
        ordered,
        locate,
    )
