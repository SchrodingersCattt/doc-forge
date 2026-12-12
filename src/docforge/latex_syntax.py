"""LaTeX syntax tables shared by the semantic readers and the legacy renderers.

The semantic hub (``docforge.adapters``), the legacy ``tex2docx`` renderer, and
template-backed Markdown each parse the same source text. Each of them used
to keep its own list of citation commands and its own tabular column-spec
parser, so one command could be a numbered citation on one path and plain
text on another. This module holds the one definition they all import.

It depends only on the standard library, so every parser can import it
without pulling in python-docx.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from types import MappingProxyType


_TEX_INPUT_TOKEN = re.compile(
    r"(?P<literal>(?<!\\)%[^\r\n]*"
    r"|(?<!\\)\\begin\{(?P<env>verbatim\*?|lstlisting)\}[\s\S]*?(?:\\end\{(?P=env)\}|\Z)"
    r"|(?<!\\)\\verb\*?(?P<delimiter>[^A-Za-z0-9\s])(?:(?!(?P=delimiter))[^\r\n])*(?P=delimiter))"
    r"|(?<!\\)\\(?:input|include)(?![A-Za-z])(?:\{(?P<name>[^{}]+)\})?"
)


def tex_input_commands(text: str) -> Iterator[tuple[int, int, str]]:
    """Yield source intervals of include commands, with empty names for unsupported spellings."""
    for match in _TEX_INPUT_TOKEN.finditer(text):
        if match["literal"] is not None:
            continue
        name = (match["name"] or "").strip()
        if name and not name.endswith(".tex"):
            name += ".tex"
        yield match.start(), match.end(), name


def substitute_tex_inputs(text: str, include: Callable[[str, str], str]) -> str:
    """Replace native include commands while preserving surrounding text."""
    parts = []
    cursor = 0
    for start, end, name in tex_input_commands(text):
        parts.extend((text[cursor:start], include(name, text[start:end])))
        cursor = end
    parts.append(text[cursor:])
    return "".join(parts)


@dataclass(frozen=True)
class CitationCommand:
    """One supported citation command.

    ``inherited`` is ``True`` when the command first looks the key up in the
    numbers inherited from a companion document (for example, a supplement
    citing the main text's reference list). Otherwise the key gets a local
    number in order of first citation.
    """

    name: str
    inherited: bool
    description: str


CITATION_COMMANDS = MappingProxyType({
    "cite": CitationCommand("cite", inherited=False, description="numbered citation"),
    # Under a numeric natbib style ``\citep`` prints the same bracketed
    # number as ``\cite``.
    "citep": CitationCommand("citep", inherited=False, description="numbered citation (natbib parenthetical)"),
    "mainref": CitationCommand("mainref", inherited=True, description="citation numbered by the inherited main-text list"),
})
"""Citation commands every path renders as a numbered citation.

Textual and author-year forms such as ``\\citet``, ``\\citeauthor``, or
``\\parencite`` need author names in running text. No renderer produces that,
so they are not in this table and are reported as unsupported commands.
Starred forms and optional arguments (``\\citep[p.~5]{key}``) are not
supported either.
"""

_NAMES = "|".join(sorted(CITATION_COMMANDS, key=len, reverse=True))


def citation_pattern(*, keys_group: str | None = None, command_group: str | None = None) -> str:
    """Return the regular expression source for one supported citation.

    ``keys_group`` and ``command_group`` name capture groups for the comma
    separated key list and the command name. Pass ``None`` (the default) for
    a non-capturing form that can be repeated inside a larger pattern. The
    command must not continue with a letter (``\\citet``) or a star.
    """

    command = f"(?P<{command_group}>{_NAMES})" if command_group else f"(?:{_NAMES})"
    keys = f"(?P<{keys_group}>[^{{}}]+)" if keys_group else "[^{}]+"
    return rf"\\{command}(?![A-Za-z*])\s*\{{{keys}\}}"


CITATION_RE = re.compile(citation_pattern(keys_group="keys", command_group="command"))
"""One supported citation with named groups ``command`` and ``keys``."""

_CITATION_LIKE_RE = re.compile(r"\\([A-Za-z]*[Cc]ite[A-Za-z]*\*?|mainref\*?)")


def split_citation_keys(raw: str) -> tuple[str, ...]:
    """Split a citation argument into stripped, non-empty keys."""

    return tuple(part.strip() for part in raw.split(",") if part.strip())


def unsupported_citation_commands(text: str) -> tuple[str, ...]:
    """Return citation-like commands in ``text`` that no renderer supports.

    This covers commands outside :data:`CITATION_COMMANDS` (``\\citet``,
    ``\\parencite``) and supported names in a form :data:`CITATION_RE` does
    not accept (a star, an optional argument, or no braced key list). Names
    are returned without the backslash, in order of first appearance.
    """

    found: dict[str, None] = {}
    for match in _CITATION_LIKE_RE.finditer(text):
        if CITATION_RE.match(text, match.start()):
            continue
        found.setdefault(match.group(1), None)
    return tuple(found)


COLUMN_ALIGNMENTS = MappingProxyType({"l": "left", "c": "center", "r": "right"})


def parse_column_alignments(spec: str) -> tuple[str, ...]:
    """Extract ``l`` / ``c`` / ``r`` alignments from a tabular preamble.

    Vertical rules and other non-alignment preamble tokens (``|``, ``p{}``,
    ``m{}``, ``b{}``, ``@{}``, ``!{}``, ``*{}``, ``>{}``, ``<{}``) are ignored.
    """

    alignments: list[str] = []
    index = 0
    while index < len(spec):
        char = spec[index]
        if char in COLUMN_ALIGNMENTS:
            alignments.append(COLUMN_ALIGNMENTS[char])
            index += 1
            continue
        if char == "|" or char.isspace():
            index += 1
            continue
        if char in "pmb@!*><":
            index += 1
            while index < len(spec) and spec[index].isspace():
                index += 1
            if index < len(spec) and spec[index] in "{[":
                opener = spec[index]
                closer = "}" if opener == "{" else "]"
                depth = 1
                index += 1
                while index < len(spec) and depth:
                    if spec[index] == opener:
                        depth += 1
                    elif spec[index] == closer:
                        depth -= 1
                    index += 1
            continue
        index += 1
    return tuple(alignments)


__all__ = [
    "CITATION_COMMANDS",
    "CITATION_RE",
    "COLUMN_ALIGNMENTS",
    "CitationCommand",
    "citation_pattern",
    "parse_column_alignments",
    "split_citation_keys",
    "substitute_tex_inputs",
    "tex_input_commands",
    "unsupported_citation_commands",
]
