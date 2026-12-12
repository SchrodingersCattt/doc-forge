"""Discover local legacy-reader dependencies and materialize pinned inputs."""

from __future__ import annotations

import os
import re
import shutil
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path

from ..contracts import InputPin, digest_file
from ..pipeline.models import confined_path
from .config import MarkdownDocxConfig, TexDocxConfig
from .source import DocumentSource, PlanningError


_TEX_INCLUDE = re.compile(r"\\(?:input|include)\{([^}]+)\}")
_TEX_GRAPHIC = re.compile(r"\\includegraphics(?:\[[^\]]*\])?\{([^}]+)\}")
_TEX_LISTING = re.compile(r"\\lstinputlisting(?:\[.*?\])?\s*\{([^}]+)\}", re.DOTALL)


def _confined_resource(root: Path, path: Path) -> Path:
    try:
        relative = path.relative_to(root).as_posix()
    except ValueError:
        raise PlanningError("a source resource is outside the workspace") from None
    return confined_path(root, relative)


def _local(root: Path, base: Path, name: str) -> Path:
    # A relative reference must work both in the authoring workspace and in
    # the independent render tree, even when it uses ".." within that tree.
    path = Path(name)
    if path.anchor:
        raise PlanningError("source resource references must use workspace-relative files")
    return _confined_resource(root, Path(os.path.abspath(base / path)))


def _markdown_files(root: Path, source: DocumentSource, config: MarkdownDocxConfig) -> set[Path]:
    from ..markdown.launcher import parse_markdown

    images: set[Path] = set()
    if config.skip_images:
        return images
    for name in source.inputs:
        path = confined_path(root, name, allow_missing=False)
        blocks = parse_markdown(
            path, strip_comments=not config.keep_comments, table_notes=config.table_notes,
            table_note_diagnostics=config.table_note_diagnostics,
        )
        images.update(_confined_resource(root, Path(block.path)) for block in blocks if block.kind == "image")
    return images


def _tex_files(root: Path, source: DocumentSource, config: TexDocxConfig) -> set[Path]:
    from ..tex.converter import _FIGURE_SUFFIXES, _strip_latex_comments

    found: set[Path] = set()
    main = confined_path(root, str(source.main), allow_missing=False)
    si = confined_path(root, config.si, allow_missing=False) if config.si is not None else None

    def expand(path: Path, seen: set[Path]) -> str:
        def include(match: re.Match[str]) -> str:
            name = match[1].strip()
            fragment = _local(root, path.parent, name if name.endswith(".tex") else f"{name}.tex")
            if fragment in seen or not fragment.is_file():
                return match[0]
            seen.add(fragment)
            found.add(fragment)
            return expand(fragment, seen)

        return _TEX_INCLUDE.sub(include, path.read_text(encoding="utf-8"))

    primary = si if config.target == "si" else main
    for path in (main, si):
        if path is None:
            continue
        expanded = expand(path, set())
        if path != primary:
            continue
        text = _strip_latex_comments(expanded)
        for match in _TEX_LISTING.finditer(text):
            found.add(_local(root, path.parent, match[1].strip()))
        for match in _TEX_GRAPHIC.finditer(text):
            name = match[1]
            base = name.split(".")[0]
            for prefix in ("figures/", "figures\\"):
                if base.startswith(prefix):
                    base = base[len(prefix):]
            for extension in _FIGURE_SUFFIXES:
                candidate = _local(root, main.parent / "figures", f"{base}{extension}")
                if candidate.is_file():
                    found.add(candidate)
                    break
            else:
                if "." in name:
                    candidate = _local(root, path.parent, name)
                    if candidate.suffix.lower() in _FIGURE_SUFFIXES:
                        found.add(candidate)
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
