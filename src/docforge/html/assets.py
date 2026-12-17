"""Pinned offline assets shared with standalone hosts."""
from __future__ import annotations

from importlib.resources import files


def static(name: str) -> str:
    return files(__package__).joinpath("static", name).read_text(encoding="utf-8")


BASE_CSS = static("base.css") + static("provenance.css")
THEME_CSS = static("reader.css")
INSPECTOR_JS = static("provenance.js") + static("runtime.js")
