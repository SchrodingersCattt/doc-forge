"""Typed configuration of the legacy Markdown and LaTeX DOCX renderers.

``docforge md2docx`` and ``docforge tex2docx`` describe their options only as
``argparse`` arguments.  The two frozen dataclasses here carry the same
options with the same defaults, so a build can be declared as data, layered
with ``docforge.contracts.resolve_config`` and recorded in a manifest.

The renderers themselves are unchanged.  ``to_namespace`` turns a config back
into the ``argparse.Namespace`` that ``run_md2docx`` / ``run_tex2docx`` read.
``tests/test_compile_config.py`` compares the fields and defaults with the
command-line definitions, so an option added to a command without a config
field fails that test.

Path options are workspace-relative.  An absolute path or one that climbs
above its root is refused when the config is constructed.
"""

from __future__ import annotations

import argparse
import dataclasses
import math
import types
import typing
from dataclasses import dataclass
from pathlib import Path, PurePath
from typing import Any, Literal, Mapping, Sequence

from ..contracts import ConfigLayer, portable_path, resolve_config
from ..pipeline.models import confined_path


# Arguments of the commands that describe one invocation, not a configuration.
# ``roundtrip_manifest`` selects the exact-reuse shortcut of one docx2md
# round trip; it is not an option of a build from sources.
# The structured-caption options are per invocation: compile does not yet track
# the sidecar as an input, so it always builds without one.
_CAPTION_ARGUMENTS = {
    "captions": None, "figure_manifest": (), "companion": (), "companion_prefix": "",
    "companion_end_matter_placement": "source",
}
MARKDOWN_DOCX_INVOCATION_ARGUMENTS = ("inputs", "output", "force", "roundtrip_manifest", *_CAPTION_ARGUMENTS)
TEX_DOCX_INVOCATION_ARGUMENTS = ("main", "output", "force")

_COMMAND = ("docforge", "compile")


def _checked(name: str, value: Any, hint: Any) -> Any:
    """Return *value* fitted to the field annotation *hint*, or raise ``ValueError`` naming *name*.

    The config dataclasses use six annotation shapes: ``bool``, ``str``,
    ``str | None``, ``float | None``, ``Path | None`` and ``Literal[...]``.
    An integer is accepted for a float option and stored as a float, so the
    same number always gives the same config digest.
    """

    if typing.get_origin(hint) in (typing.Union, types.UnionType):
        members = [item for item in typing.get_args(hint) if item is not type(None)]
        if value is None:
            return None
        hint = members[0]
    elif value is None:
        raise ValueError(f"{name} must not be None")
    if typing.get_origin(hint) is Literal:
        choices = typing.get_args(hint)
        if not isinstance(value, str) or value not in choices:
            raise ValueError(f"{name} must be one of: {', '.join(choices)}; got {value!r}")
        return value
    if hint is bool:
        if not isinstance(value, bool):
            raise ValueError(f"{name} must be true or false, got {value!r}")
        return value
    if hint is str:
        if not isinstance(value, str):
            raise ValueError(f"{name} must be a string, got {type(value).__name__} {value!r}")
        return value
    if hint is float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"{name} must be a finite number, got {value!r}")
        return float(value)
    if hint is Path:
        if not isinstance(value, (str, PurePath)):
            raise ValueError(f"{name} must be a path, got {type(value).__name__} {value!r}")
        return Path(portable_path(value, label=name))
    raise TypeError(f"{name} has an annotation this config cannot check: {hint!r}")


def _normalize_fields(config: Any) -> None:
    hints = typing.get_type_hints(type(config))
    for item in dataclasses.fields(config):
        object.__setattr__(config, item.name, _checked(item.name, getattr(config, item.name), hints[item.name]))


def _to_dict(config: Any) -> dict[str, Any]:
    values: dict[str, Any] = {}
    for item in dataclasses.fields(config):
        value = getattr(config, item.name)
        values[item.name] = value.as_posix() if isinstance(value, PurePath) else value
    return values


def _resolve(root: Path | None, value: Path | str | None, name: str, *, must_exist: bool) -> Path | None:
    """Return *value* confined under *root*; without a root the path is used as given."""

    if value is None:
        return None
    if root is None:
        return Path(value)
    try:
        return confined_path(root, value, allow_missing=not must_exist)
    except FileNotFoundError:
        raise FileNotFoundError(f"{name} does not exist in the workspace: {Path(value).as_posix()}") from None
    except ValueError as exc:
        raise ValueError(f"{name}: {exc}") from None


@dataclass(frozen=True)
class MarkdownDocxConfig:
    """Every option of ``docforge md2docx``, with the command's defaults.

    The conditional rules of the command are checked on construction: options
    that need a template, the metadata file a template needs, and
    ``standalone_style``, which is for a conversion without a template.
    """

    keep_comments: bool = False
    title: str | None = None
    template: Path | None = None
    metadata: Path | None = None
    bibliography: Path | None = None
    manifest_dir: Path | None = None
    sidecar_dir: Path | None = None
    checksum_path: Path | None = None
    citation_base: Path | None = None
    citation_format: Literal["template", "bracketed", "superscript", "superscript-bracketed"] = "template"
    columns: Literal["template", "one", "two"] = "template"
    figure_span: Literal["column", "page"] = "column"
    table_span: Literal["column", "page"] = "column"
    table_grouping: Literal["auto", "off"] = "auto"
    font_family: str | None = None
    east_asia_font: str | None = None
    body_font_size: float | None = None
    abstract_font_size: float | None = None
    caption_font_size: float | None = None
    reference_font_size: float | None = None
    # ``template`` or the workspace-relative path of a style profile file.
    style_profile: str = "template"
    preserve_metadata_prototypes: bool = False
    preserve_caption_prototypes: bool = False
    standalone_style: Literal["legacy", "manuscript"] = "legacy"
    line_numbers: Literal["template", "on", "off"] = "template"
    heading_before: float | None = None
    end_matter_placement: Literal["source", "end"] = "source"
    inline_math: Literal["runs", "omml"] = "runs"
    table_notes: Literal["legacy", "explicit"] = "legacy"
    table_note_diagnostics: Literal["warn", "error", "ignore"] = "warn"
    native_toc: bool = False
    restart_heading_numbering: bool = False
    body_first_line_chars: float | None = None
    page_break_before_h1: bool = False
    numbering_prefix: str = ""
    bibliography_scope: Literal["auto", "all", "new-only"] = "auto"
    citation_numbering: Literal["first-citation", "source-order"] = "first-citation"
    bibliography_profile: Literal["markdown", "plain"] = "markdown"
    omit_metadata_back_matter: bool = False
    no_title: bool = False
    skip_images: bool = False
    require_author_info: bool = False

    def __post_init__(self) -> None:
        _normalize_fields(self)
        if self.style_profile != "template":
            # A style profile is a file.  The option is a string because its
            # default is the word ``template``, so the path rule is applied here.
            object.__setattr__(self, "style_profile", portable_path(self.style_profile, label="style_profile"))
        if self.template is None:
            for name in ("manifest_dir", "sidecar_dir", "checksum_path"):
                if getattr(self, name) is not None:
                    raise ValueError(f"{name}: --{name.replace('_', '-')} requires --template")
            needs_template = self._template_only_options()
            if needs_template:
                raise ValueError(
                    f"{', '.join(needs_template)}: Metadata, bibliography, style, line-number, figure-span, "
                    "table-span, and typography options require --template"
                )
            return
        if self.standalone_style != "legacy":
            raise ValueError("standalone_style: --standalone-style requires a standalone conversion without --template")
        if self.metadata is None:
            raise ValueError("metadata: Template assembly requires --metadata")
        # The value checks template assembly applies before it writes anything.
        for name in ("heading_before", "body_first_line_chars"):
            value = getattr(self, name)
            if value is not None and value < 0:
                raise ValueError(f"{name} must be nonnegative")
        for name in ("body_font_size", "abstract_font_size", "caption_font_size", "reference_font_size"):
            value = getattr(self, name)
            if value is not None and value <= 0:
                raise ValueError(f"{name} must be positive")
        if not (self.numbering_prefix.isascii() and (self.numbering_prefix.isalpha() or not self.numbering_prefix)):
            raise ValueError("numbering_prefix must contain only ASCII letters")

    def _template_only_options(self) -> list[str]:
        """Names of the options set to a value that only template assembly reads."""

        defaults = {item.name: item.default for item in dataclasses.fields(self)}
        names = (
            "metadata", "bibliography", "citation_base", "end_matter_placement", "inline_math", "style_profile",
            "require_author_info", "preserve_metadata_prototypes", "preserve_caption_prototypes", "line_numbers", "figure_span",
            "table_span", "body_font_size", "abstract_font_size", "caption_font_size", "reference_font_size",
        )
        return [name for name in names if getattr(self, name) != defaults[name]]

    def input_files(self) -> dict[str, Path]:
        """The option values that name files the renderer reads, by option name."""

        files = {
            name: getattr(self, name)
            for name in ("template", "metadata", "bibliography", "citation_base")
            if getattr(self, name) is not None
        }
        if self.style_profile != "template":
            files["style_profile"] = Path(self.style_profile)
        return files

    def to_dict(self) -> dict[str, Any]:
        """The options as JSON data; paths are POSIX text."""

        return _to_dict(self)

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> "MarkdownDocxConfig":
        """Build a config from JSON-like data; an unknown key or a wrong type raises ``ValueError``."""

        return resolve_config(cls, [ConfigLayer("project", values, source="from_mapping")]).value

    def to_namespace(
        self,
        inputs: Sequence[Path | str],
        output: Path | str,
        *,
        force: bool = False,
        root: Path | None = None,
    ) -> argparse.Namespace:
        """Return the namespace ``docforge.adapters.legacy.run_md2docx`` reads.

        With *root*, the Markdown inputs and every path option are resolved
        under it; a path that leaves the root or crosses a link is refused,
        and a file the renderer reads must exist.  Without *root* paths are
        passed as given, relative to the current directory as on the command
        line.  *output* is used as given.
        """

        if isinstance(inputs, (str, PurePath)):
            raise ValueError("inputs must be a list of Markdown paths, not one path")
        values = {item.name: getattr(self, item.name) for item in dataclasses.fields(self)}
        for name in ("template", "metadata", "bibliography", "citation_base"):
            values[name] = _resolve(root, values[name], name, must_exist=True)
        for name in ("manifest_dir", "sidecar_dir", "checksum_path"):
            values[name] = _resolve(root, values[name], name, must_exist=False)
        if self.style_profile != "template" and root is not None:
            values["style_profile"] = str(_resolve(root, self.style_profile, "style_profile", must_exist=True))
        return argparse.Namespace(
            inputs=[_resolve(root, item, "Markdown input", must_exist=True) for item in inputs],
            output=Path(output),
            force=force,
            roundtrip_manifest=None,
            _command_argv=list(_COMMAND),
            **_CAPTION_ARGUMENTS,
            **values,
        )


@dataclass(frozen=True)
class TexDocxConfig:
    """The options of ``docforge tex2docx``.

    ``target`` selects which source is rendered: ``main`` renders the main
    file and reads ``si`` only for cross-references, ``si`` renders the
    supplement and reads the main file for them.
    """

    si: Path | None = None
    bib: Path | None = None
    target: Literal["main", "si"] = "main"

    def __post_init__(self) -> None:
        _normalize_fields(self)
        if self.target == "si" and self.si is None:
            raise ValueError("target: --target si requires --si")

    def input_files(self) -> dict[str, Path]:
        """The option values that name files the renderer reads, by option name."""

        return {name: getattr(self, name) for name in ("si", "bib") if getattr(self, name) is not None}

    def to_dict(self) -> dict[str, Any]:
        """The options as JSON data; paths are POSIX text."""

        return _to_dict(self)

    @classmethod
    def from_mapping(cls, values: Mapping[str, Any]) -> "TexDocxConfig":
        """Build a config from JSON-like data; an unknown key or a wrong type raises ``ValueError``."""

        return resolve_config(cls, [ConfigLayer("project", values, source="from_mapping")]).value

    def to_namespace(
        self,
        main: Path | str,
        output: Path | str,
        *,
        force: bool = False,
        root: Path | None = None,
    ) -> argparse.Namespace:
        """Return the namespace ``docforge.adapters.legacy.run_tex2docx`` reads.

        Paths are resolved as in ``MarkdownDocxConfig.to_namespace``.
        """

        return argparse.Namespace(
            main=_resolve(root, main, "main TeX file", must_exist=True),
            si=_resolve(root, self.si, "si", must_exist=True),
            bib=_resolve(root, self.bib, "bib", must_exist=True),
            target=self.target,
            output=Path(output),
            force=force,
        )


__all__ = [
    "MARKDOWN_DOCX_INVOCATION_ARGUMENTS", "TEX_DOCX_INVOCATION_ARGUMENTS", "MarkdownDocxConfig", "TexDocxConfig",
]
