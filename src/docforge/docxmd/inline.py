"""Inline Markdown syntax for the runs of one Word paragraph.

A paragraph is a sequence of :class:`Text` and :class:`Atom` items, each
carrying ``marks`` (formatting relative to the paragraph's base run).
:func:`write` renders items as one Markdown line and :func:`parse` reads it
back; ``parse(write(items)) == normalize(items)`` is checked on export.

Marks, outermost first::

    {++ins++}{author=.. date=..}  {--del--}{...}   tracked insertion/deletion
    [text](url)                                    hyperlink
    [text]{color=C00000 -b}                        any other run properties
    ==text==                                       yellow highlight
    <u>text</u>  ~~text~~  **text**  *text*        underline, strike, bold, italic
    <sup>text</sup>  <sub>text</sub>               vertical alignment

Atoms: ``<tab/>``, ``<br/>``, ``<br type="page"/>``, ``<cr/>``,
``<sym font=".." char=".."/>``, ``<nbhyphen/>``, ``<shy/>``,
``![alt](media/x.png){cx=.. cy=..}``, ``\\citep{key1,key2}``, field
characters ``<fld-begin/>`` ``<instr code=".."/>`` ``<fld-sep/>``
``<fld-end/>``, comment milestones ``<comment-start id=".."/>``
``<comment-end id=".."/>``, bookmarks ``<bookmark-start name=".."/>``
``<bookmark-end name=".."/>``, ``<annotation-ref/>`` and the raw fallback
``<ooxml level="run|node" rels="..">..</ooxml>``.
"""

from __future__ import annotations

import re
import unicodedata
import warnings
from dataclasses import dataclass, replace

from docx.enum.text import WD_BREAK
from docx.enum.text import WD_COLOR_INDEX
from docx.opc.constants import RELATIONSHIP_TYPE as RT
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor

from ..latex_syntax import CITATION_RE, unsupported_citation_commands
from .ooxml import format_tokens, format_value, parse_tokens, split_words

PRECEDENCE = {
    "rev": 0, "link": 1, "span": 2, "code": 3, "hl": 4, "u": 5, "strike": 6, "b": 7, "i": 8,
    "sup": 9, "sub": 9,
}
MILESTONES = {"comment-start", "comment-end", "comment-ref", "bookmark-start", "bookmark-end", "node"}
_ESCAPABLE = set("\\*_[]{}<>|#=~:!&`+-().$")
_TAG = re.compile(r"<(/?)([a-z][a-z0-9-]*)((?:\s+[a-zA-Z_:][\w:.-]*=\"(?:[^\"\\]|\\.)*\")*)\s*(/?)>")
_ATTR = re.compile(r"([a-zA-Z_:][\w:.-]*)=\"((?:[^\"\\]|\\.)*)\"")
_ENTITY = re.compile(r"&#(x[0-9A-Fa-f]+|\d+);")
_TOKEN_WORD = re.compile(r"^-?\.?[A-Za-z_][\w:.#@-]*(=.*)?$")
_PAIRED = {"sup", "sub", "u"}
_VOID = {
    "tab", "br", "cr", "sym", "nbhyphen", "shy", "fld-begin", "fld-sep", "fld-end",
    "instr", "annotation-ref", "comment-start", "comment-end", "comment-ref", "footnote-ref",
    "endnote-ref", "bookmark-start", "bookmark-end",
}


@dataclass(frozen=True)
class Text:
    text: str
    marks: tuple = ()


@dataclass(frozen=True)
class DisplayRun:
    """One visible run returned by :func:`display`.

    Markdown delimiters and Pandoc backslash escapes are removed from ``text``;
    formatting is represented by the four boolean flags.  Keeping this small
    view separate from the lossless :class:`Text`/ :class:`Atom` model lets
    matching and caption detection use exactly the same inline rules as the
    DOCX writer.
    """

    text: str
    bold: bool = False
    italic: bool = False
    subscript: bool = False
    superscript: bool = False
    code: bool = False
    atom: "Atom | None" = None

    @property
    def style(self) -> str:
        if self.code:
            return "code"
        if self.subscript:
            return "sub"
        if self.superscript:
            return "sup"
        if self.bold and self.italic:
            return "bold-italic"
        if self.bold:
            return "bold"
        if self.italic:
            return "italic"
        return "plain"

    @property
    def marks(self) -> tuple[str, ...]:
        marks: list[str] = []
        if self.bold:
            marks.append("b")
        if self.italic:
            marks.append("i")
        if self.subscript:
            marks.append("sub")
        if self.superscript:
            marks.append("sup")
        if self.code:
            marks.append("code")
        return tuple(marks)


# ``Run`` is a convenient public name for callers that do not need to know
# this view is derived from the lossless inline parser.
Run = DisplayRun


@dataclass(frozen=True)
class Atom:
    kind: str
    attrs: tuple = ()
    marks: tuple = ()
    body: str | None = None

    def get(self, name: str, default: str | None = None) -> str | None:
        for key, value in self.attrs:
            if key == name:
                return value
        return default


def sort_marks(marks) -> tuple:
    return tuple(sorted(set(marks), key=lambda mark: (PRECEDENCE[mark[0]], repr(mark))))


def normalize(items) -> list:
    result: list = []
    for item in items:
        if isinstance(item, Text):
            if not item.text:
                continue
            item = Text(item.text, sort_marks(item.marks))
            if result and isinstance(result[-1], Text) and result[-1].marks == item.marks:
                result[-1] = Text(result[-1].text + item.text, item.marks)
                continue
        else:
            marks = () if item.kind in MILESTONES or (item.kind == "ooxml" and item.get("level") == "node") else sort_marks(item.marks)
            item = replace(item, marks=marks)
        result.append(item)
    return result


# ----------------------------------------------------------------------------
# Writing


def _quote_attr(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _escape(text: str, strict: bool) -> str:
    out: list[str] = []
    for index, char in enumerate(text):
        nxt = text[index + 1] if index + 1 < len(text) else ""
        prev = text[index - 1] if index else ""
        if char in "\\*<{}|":
            out.append("\\" + char)
        elif char in "[]" and strict:
            out.append("\\" + char)
        elif char in "=~" and (strict or nxt == char or prev == char):
            out.append("\\" + char)
        elif char == "&" and nxt == "#":
            out.append("\\&")
        elif char == "!" and (strict or nxt == "["):
            out.append("\\!")
        elif ord(char) < 0x20 or char in "\u2028\u2029":
            out.append(f"&#x{ord(char):X};")
        else:
            out.append(char)
    return "".join(out)


_OPENERS = {
    "link": "[", "span": "[", "code": "`", "hl": "==", "u": "<u>", "strike": "~~", "b": "**", "i": "*",
    "sup": "<sup>", "sub": "<sub>",
}


def _open(mark) -> str:
    if mark[0] == "rev":
        return "{++" if mark[1] == "ins" else "{--"
    return _OPENERS[mark[0]]


def _close(mark) -> str:
    kind = mark[0]
    if kind == "rev":
        closer = "++}" if mark[1] == "ins" else "--}"
        attrs = " ".join(f"{key}={_quote_attr(value)}" for key, value in mark[2])
        return closer + ("{" + attrs + "}" if attrs else "")
    if kind == "link":
        return "](" + mark[1].replace(")", "%29").replace(" ", "%20") + ")"
    if kind == "span":
        return "]{" + mark[1] + "}"
    return {
        "code": "`", "hl": "==", "u": "</u>", "strike": "~~", "b": "**", "i": "*", "sup": "</sup>",
        "sub": "</sub>",
    }[kind]


def _atom_text(atom: Atom, strict: bool) -> str:
    if atom.kind == "image":
        alt = _escape(atom.get("alt", "") or "", True)
        src = (atom.get("src") or "").replace(" ", "%20")
        rest = [(key, value) for key, value in atom.attrs if key not in {"alt", "src"}]
        attrs = " ".join(f"{key}={format_value(value)}" for key, value in rest)
        return f"![{alt}]({src})" + ("{" + attrs + "}" if attrs else "")
    if atom.kind == "cite":
        return "\\citep{" + (atom.get("keys") or "") + "}"
    attrs = "".join(f" {key}={_quote_attr(value)}" for key, value in atom.attrs)
    if atom.kind == "ooxml":
        return f"<ooxml{attrs}>{atom.body or ''}</ooxml>"
    return f"<{atom.kind}{attrs}/>"


def _render(items, strict: bool) -> str:
    out: list[str] = []
    stack: list = []
    for item in items:
        if isinstance(item, Atom) and (item.kind in MILESTONES or (item.kind == "ooxml" and item.get("level") == "node")):
            out.append(_atom_text(item, strict))
            continue
        target = list(item.marks)
        common = 0
        while common < len(stack) and common < len(target) and stack[common] == target[common]:
            common += 1
        for mark in reversed(stack[common:]):
            out.append(_close(mark))
        for mark in target[common:]:
            out.append(_open(mark))
        stack = target
        if isinstance(item, Text):
            out.append(_escape(item.text, strict))
        else:
            out.append(_atom_text(item, strict))
    for mark in reversed(stack):
        out.append(_close(mark))
    text = "".join(out)
    leading = len(text) - len(text.lstrip(" "))
    trailing = len(text) - len(text.rstrip(" "))
    if leading == len(text):
        return "&#32;" * len(text)
    return "&#32;" * leading + text[leading:len(text) - trailing] + "&#32;" * trailing


def write(items, *, block_start: bool = True) -> str:
    """Render ``items`` as one line; falls back to strict escaping if needed."""
    items = normalize(items)
    for strict in (False, True):
        text = _render(items, strict)
        if block_start and text[:1] in {"#", ":"}:
            text = "\\" + text
        try:
            if normalize(parse(text)) == items:
                return text
        except ValueError:
            pass
    raise ValueError(f"Inline content does not round-trip: {items!r}")


# ----------------------------------------------------------------------------
# Parsing


def _find_closing_bracket(text: str, start: int) -> int:
    depth = 0
    index = start
    while index < len(text):
        char = text[index]
        if char == "\\":
            index += 2
            continue
        if char == "<":
            if text.startswith("<ooxml", index):
                end = text.find("</ooxml>", index)
                if end < 0:
                    return -1
                index = end + len("</ooxml>")
                continue
            match = _TAG.match(text, index)
            if match:
                index = match.end()
                continue
        if char == "[":
            depth += 1
        elif char == "]":
            depth -= 1
            if depth == 0:
                return index
        index += 1
    return -1


def _find_brace_block(text: str, start: int) -> int:
    """Index of the ``}`` closing an attribute block opened at ``start``."""
    quoted = False
    index = start + 1
    while index < len(text):
        char = text[index]
        if quoted:
            if char == "\\":
                index += 1
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
        elif char == "}":
            return index
        elif char == "{":
            return -1
        index += 1
    return -1


def _valid_token_block(body: str) -> bool:
    try:
        words = list(split_words(body))
    except ValueError:
        return False
    return all(_TOKEN_WORD.match(word) for word in words)


def parse_attr_words(body: str) -> list[tuple[str, str]]:
    result = []
    for word in split_words(body):
        if "=" in word:
            key, value = word.split("=", 1)
            if len(value) >= 2 and value[0] == value[-1] == '"':
                value = re.sub(r"\\(.)", r"\1", value[1:-1])
            result.append((key, value))
        else:
            result.append((word, ""))
    return result


def _unescape_attr(value: str) -> str:
    return re.sub(r"\\(.)", r"\1", value)


def _find_unescaped(text: str, needle: str, start: int) -> int:
    index = start
    while index < len(text):
        if text[index] == "\\":
            index += 2
            continue
        if text.startswith(needle, index):
            return index
        index += 1
    return -1


def parse(text: str) -> list:
    items: list = []
    _parse_into(text, (), items)
    return normalize(items)


def _underscore_emphasis(text: str) -> str:
    """Map ordinary underscore emphasis to the parser's asterisk form.

    The reversible bundle writer emits asterisks, while Pandoc accepts both
    forms.  Converting only delimiters that are outside words keeps variable
    names such as ``x_y`` unchanged and leaves escaped underscores literal.
    """
    text = re.sub(r"(?<![\\\w])__([^_\n]+?)__(?!\w)", r"**\1**", text)
    return re.sub(r"(?<![\\\w])_([^_\n]+?)_(?!\w)", r"*\1*", text)


def display(markdown: str) -> list[DisplayRun]:
    """Decode inline Markdown into visible text runs.

    The lossless parser remains the source of truth for escapes and nesting;
    atoms such as images, links' structural wrappers, and citations have no
    visible text in this view.  Adjacent runs with the same formatting are
    merged so callers can write one ``w:t`` per visible run.
    """
    if not markdown:
        return []
    items = parse(_underscore_emphasis(markdown))
    result: list[DisplayRun] = []

    def atom_text(atom: Atom) -> str:
        if atom.kind == "sym":
            value = (atom.get("char") or "").strip()
            if not value:
                return ""
            try:
                return chr(int(value, 16))
            except (TypeError, ValueError, OverflowError):
                return ""
        return {
            "tab": "\t",
            "br": "\n",
            "cr": "\n",
            "nbhyphen": "\u2011",
            "shy": "\u00ad",
            "cite": "\\citep{" + (atom.get("keys") or "") + "}",
            "image": atom.get("alt", "") or "",
            "instr": atom.get("code", "") or "",
        }.get(atom.kind, "")

    for item in items:
        if isinstance(item, Atom):
            result.append(DisplayRun(atom_text(item), atom=item))
            continue
        if not item.text:
            continue
        marks = {mark[0] for mark in item.marks if mark}
        run = DisplayRun(
            item.text,
            bold="b" in marks,
            italic="i" in marks,
            subscript="sub" in marks,
            superscript="sup" in marks,
            code="code" in marks,
        )
        if result and result[-1].atom is None and result[-1].bold == run.bold and result[-1].italic == run.italic \
                and result[-1].subscript == run.subscript and result[-1].superscript == run.superscript \
                and result[-1].code == run.code:
            previous = result[-1]
            result[-1] = replace(previous, text=previous.text + run.text)
        else:
            result.append(run)
    return result


_INLINE_MATH_RE = re.compile(r"(?<!\\)(?<!\$)\$(?!\$)[^$\n]+?\$(?!\$)")
_COMMENT_RE = re.compile(r"<!--(.*?)-->", re.DOTALL)


def _apply_marks(run, marks, *, bold_default: bool, size: float) -> None:
    run.bold = bold_default
    run.font.size = Pt(size)
    for mark in marks:
        kind = mark[0]
        if kind == "b":
            run.bold = True
        elif kind == "i":
            run.italic = True
        elif kind == "u":
            run.underline = True
        elif kind == "strike":
            run.font.strike = True
        elif kind == "code":
            run.font.name = "Consolas"
            rpr = run._r.get_or_add_rPr()
            fonts = rpr.find(qn("w:rFonts"))
            if fonts is None:
                fonts = OxmlElement("w:rFonts")
                rpr.append(fonts)
            for attribute in ("ascii", "hAnsi", "cs"):
                fonts.set(qn("w:" + attribute), "Consolas")
        elif kind == "sub":
            run.font.subscript = True
        elif kind == "sup":
            run.font.superscript = True
        elif kind == "hl":
            run.font.highlight_color = WD_COLOR_INDEX.YELLOW
        elif kind == "span":
            for token in str(mark[1]).split():
                if token == "-b":
                    run.bold = True
                elif token == "-i":
                    run.italic = True
                elif token == "-u":
                    run.underline = True
                elif token.startswith("color="):
                    try:
                        run.font.color.rgb = RGBColor.from_string(token.split("=", 1)[1])
                    except ValueError:
                        pass


def _link_target(marks) -> str | None:
    """Return the URL carried by a hyperlink mark, if the run has one."""
    for mark in marks:
        if mark and mark[0] == "link":
            return str(mark[1])
    return None


def _previous_run_text(paragraph) -> str:
    """Visible text of the last run written into ``paragraph``.

    ``Paragraph.runs`` only exposes direct ``w:r`` children, so a run that now
    sits inside ``w:hyperlink`` would be invisible and its trailing space lost.
    """
    for element in reversed(list(paragraph._p)):
        if element.tag in {qn("w:r"), qn("w:hyperlink")}:
            text = "".join(node.text or "" for node in element.iter(qn("w:t")))
            if text:
                return text
    return ""


def _wrap_in_hyperlink(paragraph, run, target: str) -> None:
    """Move ``run`` into a ``w:hyperlink`` that points at ``target``.

    Runs that continue the same URL extend the current element, so one link
    becomes one hyperlink instead of one per run.
    """
    rid = paragraph.part.relate_to(target, RT.HYPERLINK, is_external=True)
    previous = run._r.getprevious()
    if previous is not None and previous.tag == qn("w:hyperlink") and previous.get(qn("r:id")) == rid:
        previous.append(run._r)
        return
    link = OxmlElement("w:hyperlink")
    link.set(qn("r:id"), rid)
    run._r.addprevious(link)
    link.append(run._r)


def _append_text_run(paragraph, text: str, marks, *, bold_default: bool, size: float):
    """Add one formatted run, wrapping it in an external hyperlink when marked."""
    run = paragraph.add_run(text)
    _apply_marks(run, marks, bold_default=bold_default, size=size)
    target = _link_target(marks)
    if target:
        _wrap_in_hyperlink(paragraph, run, target)
    return run


def _append_atom(paragraph, atom: Atom, *, bold_default: bool, size: float) -> None:
    if atom.kind in {"image", "ooxml"}:
        raise ValueError(f"inline atom {atom.kind!r} requires a block-aware writer")
    run = paragraph.add_run()
    _apply_marks(run, atom.marks, bold_default=bold_default, size=size)
    if atom.kind == "tab":
        run.add_tab()
    elif atom.kind in {"br", "cr"}:
        run.add_break(WD_BREAK.PAGE if atom.kind == "br" and atom.get("type") == "page" else WD_BREAK.LINE)
    elif atom.kind in {"nbhyphen", "shy", "sym", "fld-begin", "fld-sep", "fld-end", "instr"}:
        node = OxmlElement("w:" + {"nbhyphen": "noBreakHyphen", "shy": "softHyphen", "instr": "instrText"}.get(atom.kind, atom.kind))
        if atom.kind == "sym":
            node.set(qn("w:font"), atom.get("font", "") or "")
            node.set(qn("w:char"), atom.get("char", "") or "")
        elif atom.kind in {"fld-begin", "fld-sep", "fld-end"}:
            node.set(qn("w:fldCharType"), {"fld-begin": "begin", "fld-sep": "separate", "fld-end": "end"}[atom.kind])
        elif atom.kind == "instr":
            node.text = atom.get("code", "") or ""
        run._r.append(node)
    elif atom.kind == "cite":
        run.text = "\\citep{" + (atom.get("keys") or "") + "}"
    elif atom.kind in MILESTONES:
        # Milestones have no visible run content but are intentionally kept in
        # the lossless parser and rejected by source-edit before this point.
        paragraph._p.remove(run._r)
    else:
        raise ValueError(f"unsupported inline atom {atom.kind!r}")


def _warn_literal_citations(items) -> None:
    """Warn when a citation is about to be written as literal text.

    :func:`render` has no bibliography. A caller that numbers citations (the
    template path) replaces supported citation tokens before it calls
    :func:`render`, so a token that reaches this point is printed verbatim.
    That happens on the legacy no-template ``md2docx`` path, and for
    citation-like commands no path supports (``\\citet``). Code spans are
    literal by intent and are not checked.
    """

    unresolved: dict[str, None] = {}
    unsupported: dict[str, None] = {}
    for item in items:
        if isinstance(item, Atom):
            if item.kind == "cite":
                unresolved.setdefault("\\citep{" + (item.get("keys") or "") + "}", None)
            continue
        if any(mark and mark[0] == "code" for mark in item.marks):
            continue
        for match in CITATION_RE.finditer(item.text):
            unresolved.setdefault(match.group(0), None)
        for command in unsupported_citation_commands(item.text):
            unsupported.setdefault(command, None)
    for token in unresolved:
        warnings.warn(
            f"citation.unresolved: {token} is written as literal text because this "
            "Markdown path applies no bibliography",
            UserWarning,
            stacklevel=4,
        )
    for command in unsupported:
        warnings.warn(
            f"citation.unsupported_command: \\{command} is not a supported citation command "
            "and is written as literal text; use \\cite, \\citep, or \\mainref with a braced key list",
            UserWarning,
            stacklevel=4,
        )


def render(paragraph, markdown: str, *, bold_default: bool = False, size: float = 11.0, math_renderer=None) -> None:
    """Write canonical inline Markdown to a python-docx paragraph.

    All formatting and non-text atoms come from :func:`parse`; a caller may
    supply ``math_renderer`` for the separate native-OMML representation.
    A citation token that is still present is written verbatim and reported
    with a ``UserWarning`` (``citation.unresolved`` or
    ``citation.unsupported_command``).
    """
    position = 0

    def segment(value: str) -> None:
        cursor = 0
        for match in _COMMENT_RE.finditer(value):
            segment(value[cursor:match.start()])
            body = match.group(1).strip()
            if body.upper().startswith("TODO:"):
                body = body[5:].strip()
            run = paragraph.add_run(f"[TODO: {body}]")
            _apply_marks(run, (), bold_default=bold_default, size=size)
            cursor = match.end()
        tail = value[cursor:]
        if not tail:
            return
        try:
            items = parse(tail)
        except ValueError as exc:
            raise ValueError(f"invalid inline Markdown: {exc}") from exc
        _warn_literal_citations(items)
        for item in items:
            if isinstance(item, Text):
                text = item.text
                if text.startswith(" ") and _previous_run_text(paragraph).endswith(" "):
                    text = text.lstrip(" ")
                if not text:
                    continue
                _append_text_run(paragraph, text, item.marks, bold_default=bold_default, size=size)
            else:
                _append_atom(paragraph, item, bold_default=bold_default, size=size)

    for match in _INLINE_MATH_RE.finditer(markdown):
        segment(markdown[position:match.start()])
        if math_renderer is None:
            segment(match.group(0))
        else:
            before = paragraph.runs[-1] if paragraph.runs else None
            first_math_run = len(paragraph.runs)
            math_renderer(paragraph, match.group(0)[1:-1], bold_default=bold_default, size=size)
            if (
                before is not None
                and before.text.endswith(" ")
                and len(paragraph.runs) > first_math_run
                and paragraph.runs[first_math_run].text.startswith(" ")
            ):
                before.text = before.text.rstrip(" ")
        position = match.end()
    segment(markdown[position:])


_DASHES = {
    "\u2010", "\u2011", "\u2012", "\u2013", "\u2014", "\u2015", "\u2212", "\u2e3a", "\u2e3b",
}
_LEADING_LIST_NUMBER = re.compile(r"^\s*(?:\[\s*\d+\s*\]|\d+[.)])\s+")


def key(markdown: str, strip_list_number: bool = True) -> str:
    """Return a stable matching key for inline Markdown text.

    Visibility is decoded first, then Unicode compatibility forms, dash
    variants, and whitespace are normalized.  Numbered-list prefixes are
    ignored by default because Word and Pandoc represent them differently.
    """
    value = "".join(run.text for run in display(markdown))
    value = unicodedata.normalize("NFKC", value)
    value = "".join("-" if char in _DASHES or unicodedata.category(char) == "Pd" else char for char in value)
    value = re.sub(r"\s+", " ", value).strip()
    if strip_list_number:
        value = _LEADING_LIST_NUMBER.sub("", value)
    return value


_CAPTION_LABEL = re.compile(
    r"^(?:supplementary\s+)?(?:figure|fig\.|table|scheme|chart)\s+[A-Za-z0-9]+\b",
    re.IGNORECASE,
)
_CAPTION_SLOT = re.compile(r"^\[(?:figure|fig\.|table|scheme|chart)\s+caption\]$", re.IGNORECASE)


def is_caption(markdown: str) -> bool:
    """Return whether visible inline text starts with a figure/table label."""
    visible = key(markdown)
    return bool(_CAPTION_LABEL.match(visible) or _CAPTION_SLOT.match(visible))


def is_filename_alt(markdown: str) -> bool:
    """Return whether image alt text is only a media filename."""
    value = key(markdown)
    return bool(value and re.fullmatch(
        r"(?:[A-Za-z]:[\\/]|/)?(?:[^/\\\s]+/)*[^/\\\s]+\.(?:avif|bmp|gif|jpe?g|png|svg|tiff?|webp)",
        value,
        re.IGNORECASE,
    ))


def _toggle(stack: list, mark) -> None:
    if mark in stack:
        stack.remove(mark)
    else:
        stack.append(mark)


def _parse_into(text: str, outer: tuple, items: list) -> None:
    stack: list = []
    buffer: list[str] = []

    def marks() -> tuple:
        return sort_marks(tuple(outer) + tuple(stack))

    def flush() -> None:
        if buffer:
            items.append(Text("".join(buffer), marks()))
            buffer.clear()

    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\":
            if text.startswith("\\citep{", index):
                end = text.find("}", index)
                if end < 0:
                    raise ValueError(f"Unclosed citation in: {text!r}")
                flush()
                items.append(Atom("cite", (("keys", text[index + 7:end].replace(" ", "")),), marks()))
                index = end + 1
                continue
            if index + 1 < len(text) and text[index + 1] in _ESCAPABLE:
                buffer.append(text[index + 1])
                index += 2
                continue
            buffer.append(char)
            index += 1
            continue
        if char == "&":
            match = _ENTITY.match(text, index)
            if match:
                code = match.group(1)
                buffer.append(chr(int(code[1:], 16) if code.startswith("x") else int(code)))
                index = match.end()
                continue
        if char == "*":
            run = 0
            while index + run < len(text) and text[index + run] == "*":
                run += 1
            flush()
            remaining = run
            while remaining:
                if stack and stack[-1] == ("i",):
                    stack.pop()
                    remaining -= 1
                elif stack and stack[-1] == ("b",) and remaining >= 2:
                    stack.pop()
                    remaining -= 2
                else:
                    break
            if remaining >= 2 and ("b",) not in stack:
                stack.append(("b",))
                remaining -= 2
            if remaining >= 1 and ("i",) not in stack:
                stack.append(("i",))
                remaining -= 1
            while remaining >= 2 and ("b",) in stack:
                stack.remove(("b",))
                remaining -= 2
            if remaining and ("i",) in stack:
                stack.remove(("i",))
                remaining -= 1
            if remaining:
                raise ValueError(f"Unbalanced emphasis in: {text!r}")
            index += run
            continue
        if char == "`":
            run = 1
            while index + run < len(text) and text[index + run] == "`":
                run += 1
            delimiter = "`" * run
            end = text.find(delimiter, index + run)
            if end >= 0:
                flush()
                items.append(Text(text[index + run:end], marks() + (("code",),)))
                index = end + run
                continue
        if text.startswith("==", index) or text.startswith("~~", index):
            flush()
            _toggle(stack, ("hl",) if char == "=" else ("strike",))
            index += 2
            continue
        if text.startswith("{++", index) or text.startswith("{--", index):
            closer = "++}" if text[index + 1] == "+" else "--}"
            end = _find_unescaped(text, closer, index + 3)
            if end < 0:
                raise ValueError(f"Unclosed revision in: {text!r}")
            after = end + 3
            attrs: tuple = ()
            if after < len(text) and text[after] == "{":
                close = _find_brace_block(text, after)
                if close > 0:
                    attrs = tuple(parse_attr_words(text[after + 1:close]))
                    after = close + 1
            flush()
            mark = ("rev", "ins" if closer == "++}" else "del", attrs)
            _parse_into(text[index + 3:end], marks() + (mark,), items)
            index = after
            continue
        if char == "!" and text.startswith("![", index):
            close = _find_closing_bracket(text, index + 1)
            if close > 0 and close + 1 < len(text) and text[close + 1] == "(":
                end = text.find(")", close + 2)
                if end > 0:
                    alt = re.sub(r"\\(.)", r"\1", text[index + 2:close])
                    src = text[close + 2:end].replace("%20", " ")
                    attrs = [("alt", alt), ("src", src)]
                    after = end + 1
                    if after < len(text) and text[after] == "{":
                        brace = _find_brace_block(text, after)
                        if brace > 0:
                            attrs += parse_attr_words(text[after + 1:brace])
                            after = brace + 1
                    flush()
                    items.append(Atom("image", tuple(attrs), marks()))
                    index = after
                    continue
        if char == "[":
            close = _find_closing_bracket(text, index)
            if close > 0 and close + 1 < len(text):
                if text[close + 1] == "{":
                    brace = _find_brace_block(text, close + 1)
                    body = text[close + 2:brace] if brace > 0 else ""
                    if brace > 0 and _valid_token_block(body):
                        flush()
                        tokens = format_tokens(parse_tokens(body))
                        _parse_into(text[index + 1:close], marks() + (("span", tokens),), items)
                        index = brace + 1
                        continue
                elif text[close + 1] == "(":
                    end = text.find(")", close + 2)
                    if end > 0:
                        flush()
                        href = text[close + 2:end].replace("%29", ")").replace("%20", " ")
                        _parse_into(text[index + 1:close], marks() + (("link", href),), items)
                        index = end + 1
                        continue
        if char == "<":
            if text.startswith("<ooxml", index):
                head = _TAG.match(text, index)
                end = text.find("</ooxml>", index)
                if head is None or end < 0:
                    raise ValueError(f"Malformed <ooxml> in: {text!r}")
                flush()
                attrs = tuple((key, _unescape_attr(value)) for key, value in _ATTR.findall(head.group(3)))
                atom = Atom("ooxml", attrs, marks(), text[head.end():end])
                items.append(atom)
                index = end + len("</ooxml>")
                continue
            match = _TAG.match(text, index)
            if match:
                closing, name, raw_attrs, void = match.groups()
                if name in _PAIRED:
                    flush()
                    mark = (name,)
                    if closing:
                        if mark in stack:
                            stack.remove(mark)
                    else:
                        stack.append(mark)
                    index = match.end()
                    continue
                if name in _VOID and not closing:
                    flush()
                    attrs = tuple((key, _unescape_attr(value)) for key, value in _ATTR.findall(raw_attrs))
                    items.append(Atom(name, attrs, marks()))
                    index = match.end()
                    continue
        buffer.append(char)
        index += 1
    flush()


__all__ = [
    "Atom", "DisplayRun", "MILESTONES", "Run", "Text", "display", "is_caption",
    "is_filename_alt", "key", "normalize", "parse", "parse_attr_words", "render", "sort_marks", "write",
]
