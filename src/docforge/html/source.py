"""Project a Markdown or LaTeX file to a page: read it with ``docforge.api.read`` and render it."""

from __future__ import annotations

import os
import re
from dataclasses import replace
from pathlib import Path
from typing import Any, Mapping

from ..contracts import validate_id
from .render import HtmlResult, render_document

SOURCE_FORMATS = ("markdown", "latex")


def document_id_from_name(path: str | os.PathLike[str]) -> str:
    """A document id from a file name: the stem in lower case, other characters runs replaced by ``-``.

    ``Main Text.md`` gives ``main-text``.  ``ValueError`` when nothing usable
    is left (for example a stem that starts with a digit); pass an explicit
    id then.
    """

    stem = Path(path).stem.lower()
    candidate = re.sub(r"[^a-z0-9]+", "-", stem).strip("-")
    try:
        return validate_id(candidate, label="document id")
    except ValueError as error:
        raise ValueError(f"cannot derive a document id from {Path(path).name!r}; pass one explicitly ({error})") from error


def render_source(
    source: str | os.PathLike[str],
    *,
    document_id: str | None = None,
    inspection: Mapping[str, Any] | None = None,
    title: str | None = None,
) -> HtmlResult:
    """Read *source* (Markdown or LaTeX) and render it with ``render_document``.

    The reader's diagnostics come first in the result's diagnostics, so a
    reader error (for example a missing image) makes ``result.ok`` false and
    ``write_html`` refuses the page.  A DOCX or other format raises
    ``ValueError``.  Without *document_id* the id is derived from the file
    name with ``document_id_from_name``.  No data is bound: handles appear
    only where the semantic tree already carries ``df-ref`` attributes.
    """

    from ..api import read, sniff_source

    path = Path(source)
    if not path.is_file():
        raise FileNotFoundError(f"source not found: {path}")
    fmt = sniff_source(path)
    if fmt not in SOURCE_FORMATS:
        raise ValueError(f"HTML projection reads Markdown or LaTeX sources, not {fmt}: {path.name}")
    resolved_id = document_id if document_id is not None else document_id_from_name(path)
    loaded = read(path)
    result = render_document(
        loaded.document, document_id=resolved_id, inspection=inspection, title=title,
        source_revision=f"sha256:{loaded.source.sha256}" if loaded.source else None,
        asset_root=path.parent,
    )
    return replace(result, diagnostics=tuple(loaded.diagnostics) + result.diagnostics)


__all__ = ["SOURCE_FORMATS", "document_id_from_name", "render_source"]
