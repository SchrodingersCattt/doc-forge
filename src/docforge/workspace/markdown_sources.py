"""Join an ordered Markdown source set without giving it a second identity.

Scientific compilation still has one resolved projection per target. The
projection may be assembled from several author files, but the snapshot binds
those files in order: their paths and byte digests, not only the joined text.
Image destinations and anchors come from the existing Markdown parser. A
binding is reported at the line of the file that contains it.
"""

from __future__ import annotations

from bisect import bisect_right
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from ..adapters.inlines import parse_markdown_inlines
from ..contracts import Digest, digest_bytes, digest_json, portable_path
from ..pipeline.models import confined_path


_PROSE = {"heading", "paragraph", "quote", "bullet", "ordered", "table", "table_caption", "table_foot", "keywords"}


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


def _walk_inlines(nodes):
    for node in nodes:
        yield node
        yield from _walk_inlines(node.children)


def _labels(text: str, fragment: str, blocks) -> list[tuple[str, str, int]]:
    """Anchors the prose parser accepted, with the source line of each ``\\label``."""

    names: list[str] = []

    def collect(value: str) -> None:
        for node in _walk_inlines(parse_markdown_inlines(value)):
            if node.kind == "span" and node.attr("label"):
                names.append(node.attr("label"))

    for block in blocks:
        if block.kind not in _PROSE:
            continue
        if block.text:
            collect(block.text)
        for row in block.rows:
            for cell in row:
                collect(cell)
    lines = text.splitlines()
    found = []
    for name in names:
        token = "\\label{" + name + "}"
        line_no = next((index for index, line in enumerate(lines, start=1) if token in line), 1)
        found.append((name, fragment, line_no))
    return found


def _rewrite_images(text: str, blocks, fragment: str, stage_parent: str, root: Path, target: str) -> str:
    """Rewrite destinations at the parser's original-source spans.

    The span is a character range in ``text`` before HTML comments are
    removed. A cleaned line number is not used: a multiline comment would
    point that number at a different line.
    """

    edits: list[tuple[int, int, str]] = []
    for block in blocks:
        if block.kind != "image":
            continue
        span = block.source_span
        if span is None:
            raise ValueError(
                f"scientific target {target!r}: image in {fragment} has no source span"
            )
        start, end = span
        if not 0 <= start < end <= len(text) or not text[start:end].startswith("]("):
            raise ValueError(
                f"scientific target {target!r}: image in {fragment} does not match its source span"
            )
        try:
            resolved = Path(block.path).resolve().relative_to(root.resolve()).as_posix()
            resolved = portable_path(resolved, label=f"scientific target {target!r} image in {fragment}")
        except ValueError as exc:
            raw = text[start:end]
            raise ValueError(
                f"scientific target {target!r}: image {raw!r} in {fragment} leaves the workspace"
            ) from exc
        edits.append((start, end, "](" + _posix_relative(stage_parent, resolved) + ")"))
    rewritten = text
    for start, end, replacement in sorted(edits, reverse=True):
        rewritten = rewritten[:start] + replacement + rewritten[end:]
    return rewritten


def join_markdown_sources(root: Path, target: str, inputs: tuple[str, ...]) -> JoinedMarkdown:
    """Read ``inputs`` in order from ``root`` and return one temporary Markdown document.

    ``root`` is the materialized snapshot, not a later view of the workspace.
    The returned revision changes when the order or the byte boundary of the
    files changes, including when the joined characters do not.
    """

    from ..markdown.launcher import parse_markdown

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
            # parse_markdown reads with universal newlines. Its character
            # offsets refer to that text. Keep the original bytes for pins.
            text = raw.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeError as exc:
            raise ValueError(f"scientific target {target!r}: Markdown source {relative} is not UTF-8") from exc
        blocks = parse_markdown(location)
        labels.extend(_labels(text, relative, blocks))
        rewritten = _rewrite_images(text, blocks, relative, stage_parent, root, target)
        if index:
            pieces.append("\n\n")
            offset += 2
        pieces.append(rewritten)
        offset += len(rewritten)
        newlines = tuple(index for index, char in enumerate(rewritten) if char == "\n")
        spans.append((offset - len(rewritten), offset, relative, digest_bytes(raw), newlines))
        identity.append((relative, digest_bytes(raw)))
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
