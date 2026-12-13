"""Typeset a fixed TeX subset to MathML without loading a math script.

The supported forms are numbers and signs, letters, subscripts and
superscripts, fractions, ``\\pm`` and the symbols listed in ``_SYMBOLS``.
Anything else is refused so the caller can show the original source and a
diagnostic. The original TeX is not rewritten.
"""

from __future__ import annotations

from dataclasses import dataclass

from .markup import Element, el


_SYMBOLS = {
    "pm": "±", "times": "×", "cdot": "·", "mu": "μ", "sigma": "σ", "alpha": "α", "beta": "β",
    "gamma": "γ", "delta": "δ", "Delta": "Δ", "int": "∫", "infty": "∞", "leq": "≤", "geq": "≥",
    "neq": "≠", "approx": "≈", "to": "→", "rightarrow": "→", "left": "", "right": "",
}
_SPACES = {",": "0.17em", ";": "0.28em", "quad": "1em", "qquad": "2em"}
_OPERATORS = set("=+-*/|,;:!()[]<>")


@dataclass
class _Token:
    start: int
    end: int
    node: Element


class _Unsupported(Exception):
    pass


class _Parser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def peek(self) -> str:
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def _node(self, tag: str, start: int, end: int, *children: Element | str) -> _Token:
        node = el(tag, {"data-src": self.text[start:end]}, *children)
        return _Token(start, end, node)

    def _space(self) -> None:
        while self.pos < len(self.text) and self.text[self.pos] in " \t\n":
            self.pos += 1

    def atom(self) -> _Token:
        self._space()
        start = self.pos
        char = self.peek()
        if not char:
            raise _Unsupported
        if char == "\\":
            return self.command()
        if char == "{":
            self.pos += 1
            inner = self.expression()
            self._space()
            if self.peek() != "}":
                raise _Unsupported
            self.pos += 1
            return self._node("mrow", start, self.pos, *(token.node for token in inner))
        if char == "-" and (self.text[self.pos + 1:self.pos + 2].isdigit() or self.text[self.pos + 1:self.pos + 2] == "."):
            self.pos += 1
            while self.peek().isdigit() or self.peek() == ".":
                self.pos += 1
            return self._node("mn", start, self.pos, self.text[start:self.pos])
        if char in _OPERATORS:
            self.pos += 1
            return self._node("mo", start, self.pos, char)
        if char.isdigit() or (char == "." and self.text[self.pos + 1:self.pos + 2].isdigit()):
            self.pos += 1
            while self.peek().isdigit() or self.peek() == ".":
                self.pos += 1
            return self._node("mn", start, self.pos, self.text[start:self.pos])
        if char.isalpha():
            self.pos += 1
            while self.peek().isalpha():
                self.pos += 1
            return self._node("mi", start, self.pos, self.text[start:self.pos])
        raise _Unsupported

    def command(self) -> _Token:
        start = self.pos
        self.pos += 1
        if self.peek() in _SPACES:
            space = _SPACES[self.peek()]
            self.pos += 1
            return self._node("mspace", start, self.pos) if False else _Token(
                start, self.pos, el("mspace", {"width": space, "data-src": self.text[start:self.pos]}),
            )
        name = []
        while self.peek().isalpha():
            name.append(self.peek())
            self.pos += 1
        command = "".join(name)
        if not command:
            raise _Unsupported
        if command == "frac":
            numerator = self.group()
            denominator = self.group()
            return self._node("mfrac", start, self.pos, numerator.node, denominator.node)
        if command in {"mathrm", "text", "textrm", "mathbf"}:
            body = self.group()
            body.node.tag = "mtext" if body.node.tag == "mrow" else body.node.tag
            return self._node("mrow", start, self.pos, body.node)
        if command not in _SYMBOLS:
            raise _Unsupported
        symbol = _SYMBOLS[command]
        if not symbol:
            return self._node("mrow", start, self.pos)
        return self._node("mo", start, self.pos, symbol)

    def group(self) -> _Token:
        self._space()
        if self.peek() != "{":
            return self.atom()
        return self.atom()

    def scripted(self) -> _Token:
        base = self.atom()
        sub = sup = None
        while True:
            self._space()
            if self.peek() == "_":
                if sub is not None:
                    raise _Unsupported
                self.pos += 1
                sub = self.atom()
            elif self.peek() == "^":
                if sup is not None:
                    raise _Unsupported
                self.pos += 1
                sup = self.atom()
            else:
                break
        if sub is None and sup is None:
            return base
        start, end = base.start, (sup or sub).end
        if sub is not None and sup is not None:
            tag, children = "msubsup", (base.node, sub.node, sup.node)
        elif sub is not None:
            tag, children = "msub", (base.node, sub.node)
        else:
            assert sup is not None
            tag, children = "msup", (base.node, sup.node)
        return self._node(tag, start, end, *children)

    def expression(self) -> list[_Token]:
        tokens = []
        while True:
            self._space()
            if not self.peek() or self.peek() == "}":
                break
            if self.peek() == "&":
                raise _Unsupported
            tokens.append(self.scripted())
        if not tokens:
            raise _Unsupported
        return tokens


def typeset_math(tex: str, *, display: bool = False) -> Element | None:
    """Return a ``<math>`` element, or ``None`` when ``tex`` is outside the subset."""

    parser = _Parser(tex.strip())
    try:
        tokens = parser.expression()
        parser._space()
        if parser.pos != len(parser.text):
            return None
    except _Unsupported:
        return None
    children = [token.node for token in tokens]
    attrs = {"display": "block", "xmlns": "http://www.w3.org/1998/Math/MathML"} if display else {
        "xmlns": "http://www.w3.org/1998/Math/MathML",
    }
    return el("math", attrs, *children)


def bind_math_spans(math: Element, tex: str, spans: list[dict[str, str]]) -> list[dict[str, str]]:
    """Mark the unique source slice of each span. Return spans that were not found."""

    missing = []
    for span in spans:
        literal = span.get("span", "")
        if not literal or tex.count(literal) != 1:
            missing.append(span)
            continue
        start = tex.find(literal)
        target = _deepest(math, tex[start:start + len(literal)] if False else literal, start, start + len(literal))
        if target is None:
            missing.append(span)
            continue
        target.attrs["data-bind"] = str(spans.index(span))
    return missing


def _source_range(node: Element) -> tuple[int, int] | None:
    raw = node.attrs.get("data-src", "")
    if not raw:
        return None
    return None


def _deepest(node: Element, literal: str, start: int, end: int) -> Element | None:
    found = None
    src = node.attrs.get("data-src", "")
    if src == literal:
        found = node
    for child in node.children:
        if isinstance(child, Element):
            deeper = _deepest(child, literal, start, end)
            if deeper is not None:
                return deeper
    return found


def clear_typeset_markers(node: Element) -> None:
    node.attrs.pop("data-src", None)
    node.attrs.pop("data-bind", None)
    for child in node.children:
        if isinstance(child, Element):
            clear_typeset_markers(child)
