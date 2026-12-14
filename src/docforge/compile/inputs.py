"""Discover local legacy-reader dependencies and materialize pinned inputs."""

from __future__ import annotations

import re
import shutil
import tempfile
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path, PurePath, PureWindowsPath
from typing import Any, cast

from ..contracts import InputPin, digest_file, portable_path
from ..latex_syntax import tex_input_commands
from ..pipeline.models import confined_path
from .config import MarkdownDocxConfig, TexDocxConfig
from .source import DocumentSource, PlanningError


_TEX_GRAPHIC = re.compile(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}")
_TEX_LISTING = re.compile(r"\\lstinputlisting(?:\[.*?\])?\s*\{([^}]+)\}", re.DOTALL)
# These are the raw options exposed by the built-in configs' input_files().
# The preflight only reads their paths, even when a profile is incomplete.
_BACKEND_INPUT_OPTIONS = {
    "markdown": ("template", "metadata", "bibliography", "citation_base", "style_profile"),
    "latex": ("si", "bib"),
}


def _confined_resource(root: Path, path: Path) -> Path:
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        raise PlanningError("a source resource is outside the workspace") from None
    return confined_path(root, relative)


def _local(root: Path, base: Path, name: str) -> Path:
    path = Path(name)
    if path.anchor or PureWindowsPath(name).anchor:
        raise PlanningError("source resource references must use workspace-relative files")
    candidate = base
    for part in path.parts:
        if part == "..":
            parent = candidate.parent
            if not parent.is_relative_to(root):
                raise PlanningError("a source resource is outside the workspace")
            # Check this prefix before cancelling it so linked directories
            # cannot disappear from the path we will materialize.
            _confined_resource(root, candidate)
            candidate = parent
        else:
            candidate = candidate / part
    return _confined_resource(root, candidate)


@dataclass(frozen=True)
class _MarkdownPath:
    """Read a Markdown source and validate each image path before the parser resolves it."""

    root: Path
    path: Path

    @property
    def parent(self) -> _MarkdownPath:
        return _MarkdownPath(self.root, self.path.parent)

    def read_text(self, *, encoding: str) -> str:
        return self.path.read_text(encoding=encoding)

    def __str__(self) -> str:
        return str(self.path)

    def __truediv__(self, name: str) -> Path:
        return _local(self.root, self.path, name)


def _markdown_files(root: Path, source: DocumentSource, config: MarkdownDocxConfig) -> set[Path]:
    from ..markdown.launcher import parse_markdown

    images: set[Path] = set()
    if config.skip_images:
        return images
    for name in source.inputs:
        path = confined_path(root, name, allow_missing=False)
        blocks = parse_markdown(
            cast(Path, _MarkdownPath(root, path)), strip_comments=not config.keep_comments,
            table_notes=config.table_notes,
            table_note_diagnostics=config.table_note_diagnostics,
        )
        images.update(_confined_resource(root, Path(block.path)) for block in blocks if block.kind == "image")
    return images


def _existing_resource(root: Path, base: Path, name: str) -> Path | None:
    try:
        path = _local(root, base, name)
        return path if path.is_file() else None
    except (OSError, ValueError, RuntimeError):
        return None


def _declared_markdown_images(root: Path, source: DocumentSource) -> set[Path]:
    """Read image declarations without validating unrelated Markdown structure."""
    from ..markdown.launcher import IMAGE_RE, clean_markdown

    images = set()
    for name in source.inputs:
        path = _existing_resource(root, root, name)
        if path is None:
            continue
        try:
            text = clean_markdown(path.read_text(encoding="utf-8-sig"), strip_comments=True)
        except (OSError, UnicodeError):
            continue
        delimiter = ""
        for line in text.splitlines():
            line = line.strip()
            if delimiter:
                if (delimiter == "```" and line.startswith(delimiter)) or line == delimiter:
                    delimiter = ""
            elif line.startswith("```"):
                delimiter = "```"
            elif line == "$$":
                delimiter = "$$"
            elif (image := IMAGE_RE.fullmatch(line)) and (
                resource := _existing_resource(root, path.parent, image["path"].strip())
            ):
                images.add(resource)
    return images


def tex_graphic_paths(
    root: Path, figure_root: Path, source_root: Path, name: str, *, declared_only: bool = False,
) -> tuple[Path, ...]:
    """Resolve a graphic with the native TeX converter's search order inside the workspace."""
    from ..tex.converter import _FIGURE_SUFFIXES

    resolve = _existing_resource if declared_only else _local
    base = name.split(".")[0]
    for prefix in ("figures/", "figures\\"):
        if base.startswith(prefix):
            base = base[len(prefix):]

    def lookup(directory: Path) -> Path | None:
        for extension in _FIGURE_SUFFIXES:
            candidate = resolve(root, directory / "figures", f"{base}{extension}")
            if candidate is not None and candidate.is_file():
                return candidate
        return None

    if primary := lookup(figure_root):
        return (primary,)
    paths = []
    if "." in name:
        candidate = resolve(root, source_root, name)
        if candidate is not None and candidate.suffix.lower() in _FIGURE_SUFFIXES and candidate.is_file():
            paths.append(candidate)
    # Inventory also protects the location used when the supplement is primary.
    if declared_only and source_root != figure_root and (companion := lookup(source_root)):
        paths.append(companion)
    return tuple(paths)


def expand_confined_tex(
    root: Path, source: Path, read: Callable[[Path], str], *, declared_only: bool = False,
    report: Callable[[str], None] | None = None,
    record_span: Callable[[Path, int, int, int], None] | None = None,
) -> str:
    """Expand literal includes and optionally record source and expanded character offsets."""
    resolve = _existing_resource if declared_only else _local
    seen: set[Path] = set()
    parts: list[str] = []
    offset = 0

    def append(text: str) -> None:
        nonlocal offset
        parts.append(text)
        offset += len(text)

    def expand(path: Path, active: frozenset[Path]) -> None:
        def authored(start: int, end: int) -> None:
            if start < end:
                if record_span is not None:
                    record_span(path, start, offset, offset + end - start)
                append(text[start:end])

        def problem(code: str, start: int, end: int) -> None:
            if report is None:
                authored(start, end)
            else:
                report(code)
                append(" ")

        def include(start: int, end: int, name: str) -> None:
            if not name or (report is not None and any(char in name for char in "\\%#{}$~^")):
                problem("unsupported", start, end)
            else:
                fragment = resolve(root, path.parent, name)
                if fragment is None or not fragment.is_file():
                    problem("missing", start, end)
                elif fragment in active:
                    problem("cycle", start, end)
                elif report is None and fragment in seen:
                    authored(start, end)
                else:
                    seen.add(fragment)
                    expand(fragment, active | {fragment})

        try:
            text = read(path)
        except (OSError, UnicodeError):
            if not declared_only:
                raise
            return
        cursor = 0
        for start, end, name in tex_input_commands(text):
            authored(cursor, start)
            include(start, end, name)
            cursor = end
        authored(cursor, len(text))

    expand(source, frozenset({source}) if report is not None else frozenset())
    return "".join(parts)


def _tex_files(root: Path, source: DocumentSource, config: TexDocxConfig, *, declared_only: bool = False) -> set[Path]:
    from ..tex.converter import _strip_latex_comments

    found: set[Path] = set()
    if declared_only:
        main = _existing_resource(root, root, str(source.main))
        si = _existing_resource(root, root, str(config.si)) if config.si is not None else None
        figure_root = (root / str(source.main)).parent
        resolve = _existing_resource
    else:
        main = confined_path(root, str(source.main), allow_missing=False)
        si = confined_path(root, config.si, allow_missing=False) if config.si is not None else None
        figure_root = main.parent
        resolve = _local

    primary = si if config.target == "si" else main
    for path in (main, si):
        if path is None:
            continue
        def read_fragment(fragment: Path) -> str:
            if fragment != path:
                found.add(fragment)
            return fragment.read_text(encoding="utf-8")

        expanded = expand_confined_tex(root, path, read_fragment, declared_only=declared_only)
        if not declared_only and path != primary:
            continue
        text = _strip_latex_comments(expanded)
        for match in _TEX_LISTING.finditer(text):
            if listing := resolve(root, path.parent, match[1].strip()):
                found.add(listing)
        for match in _TEX_GRAPHIC.finditer(text):
            found.update(tex_graphic_paths(root, figure_root, path.parent, match[1], declared_only=declared_only))
    return found


def implicit_files(root: Path, backend: str, source: DocumentSource, config: object) -> tuple[str, ...]:
    """List existing images, TeX fragments, graphics and listings used by the built-in readers."""
    if backend == "markdown-docx" and isinstance(config, MarkdownDocxConfig):
        candidates = _markdown_files(root, source, config)
    elif backend == "tex-docx" and isinstance(config, TexDocxConfig):
        candidates = _tex_files(root, source, config)
    else:
        return ()
    return tuple(sorted(path.relative_to(root).as_posix() for path in candidates if path.is_file()))


def declared_input_files(root: Path, source: DocumentSource, options: Sequence[Mapping[str, Any]]) -> set[str]:
    """Find inputs that could be consumed on a later build of this document."""
    aliased: dict[str, set[str]] = {name: set() for name in _BACKEND_INPUT_OPTIONS[source.format]}
    for layer in options:
        for name in aliased:
            value = layer.get(name)
            if not isinstance(value, (str, PurePath)) or (name == "style_profile" and value == "template"):
                continue
            try:
                aliased[name].add(portable_path(value))
            except ValueError:
                continue  # Invalid unused backend options are checked when selected.

    if source.format == "markdown":
        files = _declared_markdown_images(root, source)
    else:
        companions = {source.si, *aliased["si"]}
        files = set()
        for si in companions:
            config = TexDocxConfig(si=Path(si) if si else None)
            files.update(_tex_files(root, source, config, declared_only=True))
    return {path.relative_to(root).as_posix() for path in files} | set().union(*aliased.values())


@contextmanager
def materialized_inputs(root: Path, pins: Sequence[InputPin]) -> Iterator[Path]:
    """Give a renderer a private workspace containing precisely its pinned input bytes."""
    with tempfile.TemporaryDirectory(prefix="docforge-compile-inputs-") as temporary:
        inputs = Path(temporary).resolve()
        copied: dict[str, str] = {}
        for pin in pins:
            if not pin.path:
                continue
            if pin.path not in copied:
                destination = confined_path(inputs, pin.path)
                destination.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(confined_path(root, pin.path, allow_missing=False), destination)
                copied[pin.path] = digest_file(destination)
            if copied[pin.path] != pin.digest:
                raise ValueError(f"input {pin.path} changed while its snapshot was materialized")
        yield inputs
