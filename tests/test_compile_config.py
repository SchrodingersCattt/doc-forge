"""Typed backend configs of ``docforge.compile`` against the legacy command lines."""

from __future__ import annotations

import argparse
import dataclasses
import typing
from pathlib import Path

import pytest

from docforge.cli import build_parser
from docforge.compile import (
    MARKDOWN_DOCX_INVOCATION_ARGUMENTS,
    TEX_DOCX_INVOCATION_ARGUMENTS,
    MarkdownDocxConfig,
    TexDocxConfig,
)


def _command(name: str) -> argparse.ArgumentParser:
    parser = build_parser()
    subparsers = next(action for action in parser._actions if isinstance(action, argparse._SubParsersAction))
    return subparsers.choices[name]


def _options(name: str) -> dict[str, argparse.Action]:
    return {
        action.dest: action
        for action in _command(name)._actions
        if not isinstance(action, argparse._HelpAction)
    }


def _choices(hint: typing.Any) -> tuple[str, ...] | None:
    if typing.get_origin(hint) is typing.Literal:
        return typing.get_args(hint)
    return None


@pytest.mark.parametrize(
    ("command", "schema", "excluded"),
    [
        ("md2docx", MarkdownDocxConfig, MARKDOWN_DOCX_INVOCATION_ARGUMENTS),
        ("tex2docx", TexDocxConfig, TEX_DOCX_INVOCATION_ARGUMENTS),
    ],
)
def test_config_fields_match_the_command_line(command: str, schema: type, excluded: tuple[str, ...]) -> None:
    """A command-line option added without a config field (or the reverse) fails here."""

    options = _options(command)
    fields = {item.name: item for item in dataclasses.fields(schema)}
    hints = typing.get_type_hints(schema)
    assert set(excluded) <= set(options), "an excluded argument no longer exists on the command"
    assert not set(excluded) & set(fields), "an invocation argument must not be a config field"
    assert set(options) - set(excluded) == set(fields)
    for name, item in fields.items():
        action = options[name]
        assert item.default == action.default, name
        choices = _choices(hints[name])
        if choices is not None:
            assert tuple(action.choices) == choices, name
        elif action.choices is not None:
            pytest.fail(f"{name} has command-line choices but no Literal annotation")
        if isinstance(action, argparse._StoreTrueAction):
            assert hints[name] is bool, name
        if action.type is Path:
            assert hints[name] == (Path | None), name
        if action.type is float:
            assert hints[name] == (float | None), name


def test_markdown_namespace_has_exactly_the_command_attributes(tmp_path: Path) -> None:
    (tmp_path / "a.md").write_text("Text.\n", encoding="utf-8")
    namespace = MarkdownDocxConfig(title="T").to_namespace(["a.md"], tmp_path / "out.docx", root=tmp_path)
    parsed = _command("md2docx").parse_args(["a.md", "-o", "out.docx"])
    assert set(vars(namespace)) - {"_command_argv"} == set(vars(parsed))
    assert namespace.inputs == [(tmp_path / "a.md").resolve()]
    assert namespace.title == "T"


def test_tex_namespace_has_exactly_the_command_attributes(tmp_path: Path) -> None:
    (tmp_path / "main.tex").write_text("x", encoding="utf-8")
    namespace = TexDocxConfig().to_namespace("main.tex", tmp_path / "out.docx", root=tmp_path)
    parsed = _command("tex2docx").parse_args(["main.tex", "-o", "out.docx"])
    assert set(vars(namespace)) == set(vars(parsed))


def test_round_trip_through_dict() -> None:
    config = MarkdownDocxConfig(
        template=Path("t/template.docx"), metadata=Path("meta.md"), body_font_size=10, line_numbers="on",
    )
    data = config.to_dict()
    assert data["template"] == "t/template.docx"
    assert data["body_font_size"] == 10.0
    assert MarkdownDocxConfig.from_mapping(data) == config
    assert TexDocxConfig.from_mapping(TexDocxConfig(si=Path("si.tex"), target="si").to_dict()).target == "si"


@pytest.mark.parametrize(
    ("values", "message"),
    [
        ({"line_numbers": "on"}, "line_numbers.*require --template"),
        ({"metadata": "meta.md"}, "metadata.*require --template"),
        ({"body_font_size": 11}, "body_font_size.*require --template"),
        ({"template": "t.docx"}, "Template assembly requires --metadata"),
        ({"template": "t.docx", "metadata": "m.md", "standalone_style": "manuscript"}, "standalone-style"),
        ({"sidecar_dir": "side"}, "requires --template"),
        ({"checksum_path": "x.sha256"}, "requires --template"),
        ({"template": "t.docx", "metadata": "m.md", "body_font_size": 0}, "must be positive"),
        ({"template": "t.docx", "metadata": "m.md", "heading_before": -1}, "must be nonnegative"),
        ({"template": "t.docx", "metadata": "m.md", "numbering_prefix": "S1"}, "ASCII letters"),
        ({"template": "/abs/template.docx", "metadata": "m.md"}, "workspace-relative"),
        ({"template": "C:/abs/template.docx", "metadata": "m.md"}, "workspace-relative"),
        ({"template": "../outside.docx", "metadata": "m.md"}, "workspace-relative"),
        ({"style_profile": "/abs/style.json", "template": "t.docx", "metadata": "m.md"}, "workspace-relative"),
        ({"line_numbers": "sometimes"}, "line_numbers"),
        ({"native_toc": "yes"}, "native_toc"),
        ({"no_such_option": 1}, "no_such_option"),
    ],
)
def test_markdown_config_refusals(values: dict, message: str) -> None:
    with pytest.raises(ValueError, match=message):
        MarkdownDocxConfig.from_mapping(values)


def test_tex_config_refuses_si_target_without_si() -> None:
    with pytest.raises(ValueError, match="--target si requires --si"):
        TexDocxConfig(target="si")


def test_to_namespace_confines_paths_and_requires_inputs(tmp_path: Path) -> None:
    config = MarkdownDocxConfig()
    with pytest.raises(FileNotFoundError, match="Markdown input does not exist"):
        config.to_namespace(["missing.md"], tmp_path / "out.docx", root=tmp_path)
    with pytest.raises(ValueError, match="list of Markdown paths"):
        config.to_namespace("a.md", tmp_path / "out.docx", root=tmp_path)  # type: ignore[arg-type]
