"""What a compile target is built from: the ``DocumentSpec.source`` mapping.

A target is a ``DocumentSpec`` of the pipeline spec.  Its ``source`` mapping
names the files the document is written in.  The keys are fixed here and an
unknown key is refused, so a misspelled key cannot be ignored.

Markdown::

    {"format": "markdown", "inputs": ["manuscript/abstract.md", "manuscript/body.md"]}

LaTeX::

    {"format": "latex", "main": "tex/main.tex", "si": "tex/si.tex", "bib": "tex/refs.bib"}

Both accept ``resources`` (extra files or directories to pin, such as images
and included fragments) and ``citations_from`` (the dependency whose citation
numbers the target reuses).  All paths are workspace-relative.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..contracts import portable_path, validate_id


SOURCE_FORMATS = ("markdown", "latex")

_COMMON_KEYS = ("format", "resources", "citations_from")
_FORMAT_KEYS = {"markdown": ("inputs",), "latex": ("main", "si", "bib")}


class PlanningError(ValueError):
    """A build request cannot be planned: the spec, profile, request or an input is not usable."""


def _path(target: str, key: str, value: Any) -> str:
    if not isinstance(value, str):
        raise PlanningError(f"target {target!r}: source {key!r} must be a path string, got {type(value).__name__} {value!r}")
    try:
        return portable_path(value, label=f"target {target!r} source {key!r}")
    except ValueError as exc:
        raise PlanningError(str(exc)) from None


def _paths(target: str, key: str, value: Any) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise PlanningError(f"target {target!r}: source {key!r} must be a list of paths, got {type(value).__name__}")
    paths = tuple(_path(target, key, item) for item in value)
    repeated = sorted({item for item in paths if paths.count(item) > 1})
    if repeated:
        raise PlanningError(f"target {target!r}: source {key!r} lists {', '.join(repeated)} more than once")
    return paths


@dataclass(frozen=True)
class DocumentSource:
    """The validated ``source`` mapping of one target.

    ``inputs`` are the Markdown files, merged in order.  ``main`` is the main
    TeX file; ``si`` and ``bib`` are its supplement and bibliography, which
    become the ``si`` and ``bib`` options of the ``tex-docx`` backend.
    """

    format: str
    inputs: tuple[str, ...] = ()
    main: str | None = None
    si: str | None = None
    bib: str | None = None
    resources: tuple[str, ...] = ()
    citations_from: str | None = None

    @classmethod
    def from_mapping(cls, target: str, value: Any) -> "DocumentSource":
        """Validate the ``source`` mapping of *target*; every error names the target and the key."""

        if not isinstance(value, Mapping):
            raise PlanningError(f"target {target!r}: source must be a mapping, got {type(value).__name__}")
        source_format = value.get("format")
        if source_format not in SOURCE_FORMATS:
            raise PlanningError(
                f"target {target!r}: source 'format' must be one of {', '.join(SOURCE_FORMATS)}; got {source_format!r}"
            )
        allowed = (*_COMMON_KEYS, *_FORMAT_KEYS[source_format])
        unknown = sorted(str(key) for key in value if key not in allowed)
        if unknown:
            raise PlanningError(
                f"target {target!r}: unknown source key(s) for {source_format}: {', '.join(unknown)} "
                f"(allowed: {', '.join(allowed)})"
            )
        resources = _paths(target, "resources", value.get("resources", ()))
        citations_from = value.get("citations_from")
        if citations_from is not None:
            try:
                validate_id(citations_from, label=f"target {target!r} source 'citations_from'")
            except ValueError as exc:
                raise PlanningError(str(exc)) from None
        if source_format == "markdown":
            inputs = _paths(target, "inputs", value.get("inputs", ()))
            if not inputs:
                raise PlanningError(f"target {target!r}: a markdown source needs a non-empty 'inputs' list")
            return cls("markdown", inputs=inputs, resources=resources, citations_from=citations_from)
        if value.get("main") is None:
            raise PlanningError(f"target {target!r}: a latex source needs 'main'")
        return cls(
            "latex",
            main=_path(target, "main", value["main"]),
            si=None if value.get("si") is None else _path(target, "si", value["si"]),
            bib=None if value.get("bib") is None else _path(target, "bib", value["bib"]),
            resources=resources,
            citations_from=citations_from,
        )

    def files(self) -> tuple[tuple[str, str], ...]:
        """``(name, path)`` of the files the document text is read from, in order.

        The supplement and bibliography of a LaTeX source are options of its
        backend and are listed there, not here.
        """

        if self.format == "markdown":
            return tuple((f"input-{index}", path) for index, path in enumerate(self.inputs, start=1))
        return (("main", str(self.main)),)

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"format": self.format}
        if self.format == "markdown":
            payload["inputs"] = list(self.inputs)
        else:
            payload["main"] = self.main
            for key in ("si", "bib"):
                if getattr(self, key) is not None:
                    payload[key] = getattr(self, key)
        if self.resources:
            payload["resources"] = list(self.resources)
        if self.citations_from is not None:
            payload["citations_from"] = self.citations_from
        return payload


__all__ = ["SOURCE_FORMATS", "DocumentSource", "PlanningError"]
