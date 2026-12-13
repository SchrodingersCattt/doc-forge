"""Discover explicit bindings while leaving native literal contexts untouched."""

from __future__ import annotations

import re
import shlex
from dataclasses import dataclass, field
from typing import Iterator


@dataclass(frozen=True)
class Marker:
    start: int
    end: int
    anchor: str = ""
    ref: str = ""
    options: dict[str, int | bool | str] = field(default_factory=dict)
    problem: str = ""


_TICK = chr(96)
_FENCE = re.compile(r" {0,3}(?P<fence>[" + _TICK + r"~]{3,})")
_TEX_WORD = re.compile(r"\\[A-Za-z@]+")
_TEX_ENV = re.compile(r"\\begin\s*\{([A-Za-z*]+)\}")
_TEX_DOCUMENT = re.compile(r"(?m)^[^%\n]*?\\begin\s*\{document\}")
_TEX_LITERAL_ENVS = {
    "verbatim", "verbatim*", "Verbatim", "lstlisting", "minted", "alltt", "comment",
    "math", "displaymath", "equation", "equation*", "align", "align*", "alignat", "alignat*",
    "gather", "gather*", "multline", "multline*", "flalign", "flalign*", "eqnarray", "eqnarray*",
}
_TEX_DEFINITIONS = {
    r"\newcommand", r"\renewcommand", r"\providecommand", r"\DeclareRobustCommand",
    r"\newenvironment", r"\renewenvironment", r"\def", r"\gdef", r"\edef", r"\xdef",
}
_HTML_LITERAL = re.compile(r"<(pre|code|script|style)(?:\s[^>]*|\s*)>", re.IGNORECASE)
_WS = re.compile(r"[ \t]*")


def _endline(text: str, start: int) -> int:
    end = text.find("\n", start)
    return len(text) if end < 0 else end


def _space(text: str, start: int) -> int:
    return _WS.match(text, start).end()


def _options(tokens: list[str]) -> dict[str, int | str | bool]:
    result: dict[str, int | str | bool] = {}
    for token in tokens:
        key, sep, value = token.partition("=")
        if not sep or not value or key not in ("decimals", "sig_figs", "unit", "uncertainty", "span"):
            raise ValueError("expected decimals, sig_figs, unit, uncertainty or span as name=value")
        if key in result:
            raise ValueError(f"formatting option {key!r} was specified twice")
        if key in ("decimals", "sig_figs"):
            if not re.fullmatch(r"[0-9]{1,2}", value) or (key == "sig_figs" and int(value) < 1):
                raise ValueError(f"{key} must be an integer in the supported range")
            result[key] = int(value)
        elif key == "uncertainty":
            if value not in ("plus-minus", "parenthesis", "none"):
                raise ValueError("uncertainty must be plus-minus, parenthesis or none")
            result[key] = value
        elif key == "span":
            if any(char in value for char in "\r\n") or "{{" in value:
                raise ValueError("span must be one line of formula source")
            result[key] = value
        else:
            result[key] = False if value == "false" else True if value == "true" else value
    if "decimals" in result and "sig_figs" in result:
        raise ValueError("choose either decimals or sig_figs")
    return result


def _group(text: str, start: int, opening: str, closing: str) -> tuple[str, int]:
    start = _space(text, start)
    if start >= len(text) or text[start] != opening:
        raise ValueError(f"expected a {opening}{closing} argument")
    depth = 1
    pos = start + 1
    while pos < len(text) and text[pos] not in "\r\n":
        char = text[pos]
        if char == "\\" and pos + 1 < len(text) and text[pos + 1] in (opening, closing):
            pos += 2
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return text[start + 1:pos], pos + 1
        pos += 1
    raise ValueError(f"unclosed {opening}{closing} argument")


def _markdown_marker(text: str, start: int) -> Marker:
    end = text.find("}}", start + 4, _endline(text, start))
    if end < 0:
        return Marker(start, _endline(text, start), problem="missing closing '}}'")
    try:
        tokens = shlex.split(text[start + 4:end])
        if len(tokens) < 2:
            raise ValueError("expected an occurrence id and a data reference")
        return Marker(start, end + 2, tokens[0], tokens[1], _options(tokens[2:]))
    except ValueError as exc:
        return Marker(start, end + 2, problem=str(exc))


def _tex_marker(text: str, start: int, arguments: int) -> Marker:
    pos = _space(text, arguments)
    option_source = ""
    try:
        if pos < len(text) and text[pos] == "[":
            option_source, pos = _group(text, pos, "[", "]")
        anchor, pos = _group(text, pos, "{", "}")
        ref, end = _group(text, pos, "{", "}")
    except ValueError as exc:
        return Marker(start, _endline(text, start), problem=str(exc))
    try:
        return Marker(start, end, anchor, ref, _options(shlex.split(option_source.replace(",", " "))))
    except ValueError as exc:
        return Marker(start, end, anchor, ref, problem=str(exc))


def _closing_math(text: str, pos: int, marker: str, *, markdown: bool = False) -> int:
    cursor = pos + len(marker)
    while True:
        end = text.find(marker, cursor)
        if end < 0:
            return pos + len(marker) if markdown else len(text)
        slash_at = end
        while slash_at and text[slash_at - 1] == "\\":
            slash_at -= 1
        slash_count = end - slash_at
        if slash_count % 2 == 0:
            if marker != "$" or text[end:end + 2] != "$$":
                return end + len(marker)
        cursor = end + len(marker)


def _fenced_end(text: str, start: int, fence: str) -> int:
    char = re.escape(fence[0])
    close = re.compile(r"(?m)^(?: {0,3}> ?)* {0,3}" + char + r"{" + str(len(fence)) + r",}[ \t]*\r?$")
    match = close.search(text, _endline(text, start) + 1)
    return _endline(text, match.end()) if match else len(text)


def markdown_markers(text: str) -> Iterator[Marker]:
    pos = 0
    while pos < len(text):
        if pos == 0 or text[pos - 1] == "\n":
            line_end = _endline(text, pos)
            line = text[pos:line_end]
            inner = re.sub(r"^(?: {0,3}> ?)+", "", line)
            fence = _FENCE.match(inner)
            if fence and len(set(fence["fence"])) == 1:
                pos = _fenced_end(text, pos, fence["fence"])
                continue
            if re.match(r"^[!！](?:\s+|$)", line.strip()):
                pos = line_end + 1
                continue
            if inner.startswith(("    ", "\t")):
                pos = line_end
                if pos == len(text):
                    return
        if text.startswith("<!--", pos):
            end = text.find("-->", pos + 4)
            pos = end + 3 if end >= 0 else len(text)
            continue
        if text[pos] == "<":
            literal = _HTML_LITERAL.match(text, pos)
            if literal:
                close = re.compile(r"</" + literal[1] + r"\s*>", re.IGNORECASE).search(text, literal.end())
                pos = close.end() if close else len(text)
                continue
        if text[pos] == "\\":
            if text[pos:pos + 2] in (r"\(", r"\["):
                barrier = r"\)" if text[pos + 1] == "(" else r"\]"
                close = text.find(barrier, pos + 2)
                if close != -1:
                    pos = close + 2
                    continue
            pos += 2
            continue
        if text[pos] == _TICK:
            end = pos + 1
            while end < len(text) and text[end] == _TICK:
                end += 1
            token = _TICK * (end - pos)
            close = re.compile("(?<!" + _TICK + ")" + token + "(?!" + _TICK + ")").search(text, end)
            pos = close.end() if close else end
            continue
        if text[pos] == "$" and pos + 1 < len(text):
            pos = _closing_math(text, pos, "$$" if text.startswith("$$", pos) else "$", markdown=True)
            continue
        if text.startswith("{{df", pos) and (pos + 4 == len(text) or text[pos + 4] in " \t}\r\n"):
            marker = _markdown_marker(text, pos)
            yield marker
            pos = marker.end
            continue
        pos += 1


def _tex_group_end(text: str, start: int, opening: str, closing: str) -> int:
    depth = 1
    pos = start + 1
    while pos < len(text):
        char = text[pos]
        if char == "\\":
            pos += 2
            continue
        if char == "%":
            pos = _endline(text, pos)
            continue
        if char == opening:
            depth += 1
        elif char == closing:
            depth -= 1
            if depth == 0:
                return pos + 1
        pos += 1
    return len(text)


def _tex_definition_end(text: str, command: str, start: int) -> int:
    """Skip the bodies of ordinary TeX and LaTeX macro definitions."""
    if command not in _TEX_DEFINITIONS:
        return start
    pos = start
    while pos < len(text) and (text[pos].isspace() or text[pos] == "*"):
        pos += 1
    if command in (r"\def", r"\gdef", r"\edef", r"\xdef"):
        opening = text.find("{", pos)
        return _tex_group_end(text, opening, "{", "}") if opening >= 0 else len(text)
    if pos < len(text) and text[pos] == "{":
        pos = _tex_group_end(text, pos, "{", "}")
    else:
        name = _TEX_WORD.match(text, pos)
        if name:
            pos = name.end()
    for _ in range(2 if command.endswith("environment") else 1):
        while pos < len(text) and text[pos].isspace():
            pos += 1
        while pos < len(text) and text[pos] == "[":
            pos = _tex_group_end(text, pos, "[", "]")
            while pos < len(text) and text[pos].isspace():
                pos += 1
        if pos < len(text) and text[pos] == "{":
            pos = _tex_group_end(text, pos, "{", "}")
    return pos


def _tex_inline_literal_end(text: str, command: str, start: int) -> int:
    if start < len(text) and text[start] == "*":
        start += 1
    if command != r"\verb":
        start = _space(text, start)
        if start < len(text) and text[start] == "[":
            start = _space(text, _tex_group_end(text, start, "[", "]"))
        if command == r"\mintinline" and start < len(text) and text[start] == "{":
            start = _space(text, _tex_group_end(text, start, "{", "}"))
        if start < len(text) and text[start] == "{":
            return _tex_group_end(text, start, "{", "}")
    line_end = _endline(text, start)
    if start >= line_end:
        return line_end
    end = text.find(text[start], start + 1, line_end)
    return end + 1 if end >= 0 else line_end


def tex_markers(text: str) -> Iterator[Marker]:
    body = _TEX_DOCUMENT.search(text)
    pos = body.end() if body else 0
    while pos < len(text):
        char = text[pos]
        if char == "%":
            pos = _endline(text, pos)
            continue
        if char == "$":
            pos = _closing_math(text, pos, "$$" if text.startswith("$$", pos) else "$")
            continue
        if char != "\\":
            pos += 1
            continue
        if text[pos:pos + 2] in (r"\(", r"\["):
            token = r"\)" if text[pos + 1] == "(" else r"\]"
            close = text.find(token, pos + 2)
            pos = close + 2 if close != -1 else len(text)
            continue
        env = _TEX_ENV.match(text, pos)
        if env and env[1] in _TEX_LITERAL_ENVS:
            close = re.compile(r"\\end\s*\{" + re.escape(env[1]) + r"\}").search(text, env.end())
            pos = close.end() if close else len(text)
            continue
        word = _TEX_WORD.match(text, pos)
        if word is None:
            pos += 2
            continue
        command = word[0]
        if command == r"\end" and re.match(r"\s*\{document\}", text[word.end():]):
            return
        if command in (r"\verb", r"\lstinline", r"\mintinline"):
            pos = _tex_inline_literal_end(text, command, word.end())
            continue
        if command == r"\dfbind":
            marker = _tex_marker(text, pos, word.end())
            yield marker
            pos = marker.end
            continue
        pos = _tex_definition_end(text, command, word.end())
