"""Quantities, the unit-string grammar, declared conversions and deterministic number formatting.

The package knows no physics.  A unit is a string that fits a small grammar;
two spellings of the same unit are two different strings.  Display in
another unit happens only through a conversion the consumer declared, and
only in the declared direction.

All arithmetic is decimal.  A value read from a data file keeps exactly the
digits written there, and rounding is round-half-to-even on those digits
(``0.125`` at two decimals is ``0.12``, ``0.135`` is ``0.14``), which is what
Python's ``round`` and NumPy do for values that are exact in decimal.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from decimal import ROUND_HALF_EVEN, Context, Decimal, InvalidOperation
from typing import Any, Iterable, Mapping

from .errors import DataError


UNCERTAINTY_NOTATIONS = ("plus-minus", "parenthesis", "none")

# Numbers whose leading digit sits more than this many places from the
# decimal point are not written in fixed notation: the text would be a long
# run of zeros, and a hostile exponent could ask for gigabytes of them.
MAX_FIXED_EXPONENT = 30
MAX_DIGITS = 30

_CONTEXT = Context(prec=4 * (MAX_FIXED_EXPONENT + MAX_DIGITS), rounding=ROUND_HALF_EVEN)
_DECIMAL_RE = re.compile(r"[+-]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?")
_SUPERSCRIPT_DIGITS = "⁰¹²³⁴⁵⁶⁷⁸⁹"
_SUPERSCRIPT_MINUS = "⁻"
_LONE_SYMBOLS = ("%", "‰", "′", "″")
_SEPARATORS = ("·", " ")


def _unit_error(unit: object, reason: str) -> DataError:
    return DataError(
        "data.unit_invalid",
        f"invalid unit {unit!r}: {reason} (grammar: symbols joined by '·' or one space, at most one '/', "
        "a multi-symbol denominator in parentheses, integer exponents as '^-1' or superscripts)",
        details={"unit": str(unit)},
    )


class _UnitScanner:
    """Recursive-descent check of one unit string."""

    def __init__(self, text: str) -> None:
        self.text = text
        self.pos = 0

    def peek(self) -> str:
        return self.text[self.pos] if self.pos < len(self.text) else ""

    def fail(self, reason: str) -> DataError:
        return _unit_error(self.text, f"{reason} at character {self.pos + 1}")

    def symbol(self) -> None:
        start = self.pos
        if self.peek() in _LONE_SYMBOLS:
            self.pos += 1
            return
        if self.peek() == "°":
            self.pos += 1
        while self.peek().isalpha():
            self.pos += 1
        if self.pos == start:
            raise self.fail("expected a unit symbol")

    def exponent(self) -> None:
        if self.peek() == "^":
            self.pos += 1
            if self.peek() == "-":
                self.pos += 1
            start = self.pos
            while self.peek() and self.peek() in "0123456789":
                self.pos += 1
            digits = self.text[start:self.pos]
            if not digits or digits[0] == "0":
                raise self.fail("an exponent is a non-zero integer without leading zeros")
            return
        start = self.pos
        if self.peek() == _SUPERSCRIPT_MINUS:
            self.pos += 1
        first = self.pos
        while self.peek() and self.peek() in _SUPERSCRIPT_DIGITS:
            self.pos += 1
        digits = self.text[first:self.pos]
        if self.pos != start and (not digits or digits[0] == _SUPERSCRIPT_DIGITS[0]):
            raise self.fail("an exponent is a non-zero integer without leading zeros")

    def factor(self) -> None:
        self.symbol()
        self.exponent()

    def product(self) -> None:
        self.factor()
        while self.peek() in _SEPARATORS and self.peek():
            self.pos += 1
            self.factor()

    def unit(self) -> None:
        if self.text.startswith("1/"):
            self.pos = 1
        else:
            self.product()
        if self.peek() == "/":
            self.pos += 1
            if self.peek() == "(":
                self.pos += 1
                self.product()
                if self.peek() != ")":
                    raise self.fail("expected ')'")
                self.pos += 1
            else:
                self.factor()
                if self.peek() in _SEPARATORS and self.peek():
                    raise self.fail("a denominator with more than one symbol must be in parentheses")
        if self.pos != len(self.text):
            raise self.fail(f"unexpected {self.peek()!r}")


def validate_unit(unit: object) -> str:
    """Return *unit* when it fits the unit grammar; raise ``DataError`` (``data.unit_invalid``) otherwise.

    Grammar::

        unit        := numerator [ "/" denominator ]
        numerator   := "1" | product          ("1" only before "/")
        denominator := factor | "(" product ")"
        product     := factor { ("·" | " ") factor }
        factor      := symbol [ exponent ]
        symbol      := ["°"] letter+ | "°" | "%" | "‰" | "′" | "″"
        exponent    := "^" ["-"] integer | superscript integer (⁻¹, ², ...)

    Letters are any Unicode letters (``µ``, ``Å``, ``Ω``).  Exponents are
    non-zero integers.  ``J/mol·K`` and ``J/mol/K`` are refused as ambiguous;
    write ``J/(mol·K)``.  The string is checked, not normalized or
    interpreted: ``kJ/mol`` and ``kJ·mol^-1`` are different units here.
    """

    if not isinstance(unit, str):
        raise _unit_error(unit, f"a unit is a string, got {type(unit).__name__}")
    if not unit:
        raise _unit_error(unit, "a unit must not be empty")
    _UnitScanner(unit).unit()
    return unit


def to_decimal(value: object, *, label: str) -> Decimal:
    """Convert a number from a data file or a declaration to an exact ``Decimal``.

    ``int`` and ``Decimal`` are exact.  A ``str`` must be a decimal literal.
    A ``float`` is converted through its shortest round-trip text
    (``repr``), so ``0.1`` becomes ``0.1`` and not its binary expansion.
    ``bool``, NaN and the infinities are refused.
    """

    if isinstance(value, bool) or not isinstance(value, (int, float, str, Decimal)):
        raise DataError("data.quantity_invalid", f"{label} must be a number, got {type(value).__name__}")
    if isinstance(value, str) and _DECIMAL_RE.fullmatch(value) is None:
        # Decimal() itself also takes "NaN", "1_000" and surrounding spaces.
        raise DataError("data.quantity_invalid", f"{label} is not a decimal number: {value!r}")
    try:
        number = value if isinstance(value, Decimal) else Decimal(repr(value) if isinstance(value, float) else value)
    except (InvalidOperation, ValueError) as exc:
        raise DataError("data.quantity_invalid", f"{label} is not a decimal number: {value!r}") from exc
    if not number.is_finite():
        raise DataError("data.quantity_invalid", f"{label} must be finite: {value!r}")
    return number


@dataclass(frozen=True)
class Quantity:
    """A number with an optional unit and an optional standard uncertainty.

    ``value`` and ``uncertainty`` are exact decimals.  ``unit`` is ``""``
    for a bare number.  The uncertainty is in the same unit as the value and
    is never negative.
    """

    value: Decimal
    unit: str = ""
    uncertainty: Decimal | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "value", to_decimal(self.value, label="quantity value"))
        if self.unit:
            validate_unit(self.unit)
        elif not isinstance(self.unit, str):
            raise _unit_error(self.unit, "a unit is a string")
        if self.uncertainty is not None:
            uncertainty = to_decimal(self.uncertainty, label="quantity uncertainty")
            if uncertainty < 0:
                raise DataError("data.quantity_invalid", f"quantity uncertainty must not be negative: {uncertainty}")
            object.__setattr__(self, "uncertainty", uncertainty)

    def to_dict(self) -> dict[str, Any]:
        """JSON data with the exact digits as strings."""

        return {
            "value": decimal_text(self.value),
            "unit": self.unit,
            "uncertainty": None if self.uncertainty is None else decimal_text(self.uncertainty),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Quantity":
        if not isinstance(value, Mapping) or "value" not in value:
            raise DataError("data.quantity_invalid", "a quantity mapping needs a 'value'")
        unknown = sorted(str(key) for key in value if key not in {"value", "unit", "uncertainty"})
        if unknown:
            raise DataError("data.quantity_invalid", f"quantity mapping has unknown field(s): {', '.join(unknown)}")
        return cls(value["value"], value.get("unit") or "", value.get("uncertainty"))


@dataclass(frozen=True)
class Conversion:
    """A declared display conversion: ``target = source * factor + offset``.

    Declared in the registry by the consumer.  Only this direction is
    applied; the inverse must be declared separately.  The uncertainty is
    multiplied by ``abs(factor)``; the offset does not apply to it.
    """

    source: str
    target: str
    factor: Decimal
    offset: Decimal = Decimal(0)

    def __post_init__(self) -> None:
        validate_unit(self.source)
        validate_unit(self.target)
        label = f"conversion {self.source} -> {self.target}"
        if self.source == self.target:
            raise DataError("data.registry_invalid", f"{label} converts a unit to itself")
        object.__setattr__(self, "factor", to_decimal(self.factor, label=f"{label} factor"))
        object.__setattr__(self, "offset", to_decimal(self.offset, label=f"{label} offset"))
        if self.factor == 0:
            raise DataError("data.registry_invalid", f"{label} has factor 0")

    def to_dict(self) -> dict[str, str]:
        payload = {"from": self.source, "to": self.target, "factor": str(self.factor)}
        if self.offset != 0:
            payload["offset"] = str(self.offset)
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Conversion":
        if not isinstance(value, Mapping):
            raise DataError("data.registry_invalid", f"a conversion must be a mapping, got {type(value).__name__}")
        unknown = sorted(str(key) for key in value if key not in {"from", "to", "factor", "offset"})
        missing = [name for name in ("from", "to", "factor") if name not in value]
        if unknown or missing:
            problem = f"unknown field(s) {', '.join(unknown)}" if unknown else f"missing field(s) {', '.join(missing)}"
            raise DataError("data.registry_invalid", f"conversion has {problem}")
        return cls(value["from"], value["to"], value["factor"], value.get("offset", Decimal(0)))


def convert(quantity: Quantity, unit: str, conversions: Iterable[Conversion]) -> Quantity:
    """Return *quantity* expressed in *unit* using one declared conversion.

    The same unit returns the quantity unchanged.  A unit pair with no
    declared conversion raises ``DataError`` (``data.conversion_undeclared``);
    conversions are not chained or inverted.
    """

    validate_unit(unit)
    if unit == quantity.unit:
        return quantity
    for item in conversions:
        if item.source == quantity.unit and item.target == unit:
            value = _CONTEXT.add(_CONTEXT.multiply(quantity.value, item.factor), item.offset)
            uncertainty = None
            if quantity.uncertainty is not None:
                uncertainty = _CONTEXT.multiply(quantity.uncertainty, abs(item.factor))
            return Quantity(value, unit, uncertainty)
    raise DataError(
        "data.conversion_undeclared",
        f"no conversion from {quantity.unit or '(no unit)'!r} to {unit!r} is declared in the registry",
        details={"from": quantity.unit, "to": unit},
    )


def _magnitude_ok(number: Decimal) -> bool:
    if number == 0:
        return abs(number.as_tuple().exponent) <= MAX_FIXED_EXPONENT
    return abs(number.adjusted()) <= MAX_FIXED_EXPONENT and -number.as_tuple().exponent <= 2 * MAX_FIXED_EXPONENT


def decimal_text(number: Decimal) -> str:
    """Exact text of *number*: fixed notation, or exponent notation when it would be a long run of zeros."""

    return format(number, "f") if _magnitude_ok(number) else str(number)


def _round(number: Decimal, places: int) -> Decimal:
    return number.quantize(Decimal(1).scaleb(-places), context=_CONTEXT)


def _fixed(number: Decimal) -> str:
    return format(number, "f")


@dataclass(frozen=True)
class FormattedQuantity:
    """The pieces of a formatted quantity, for adapters that typeset them themselves.

    ``value`` is the rounded value.  ``uncertainty`` is the rounded
    uncertainty in the same unit and to the same decimal place, or ``""``.
    ``unit`` is the displayed unit or ``""``.  ``text`` is the plain-text
    form ``format_quantity`` returns.
    """

    value: str
    uncertainty: str
    unit: str
    notation: str
    text: str


def _option_int(value: object, *, name: str, minimum: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not minimum <= value <= MAX_DIGITS:
        raise DataError("data.format_options", f"{name} must be an integer from {minimum} to {MAX_DIGITS}: {value!r}")
    return value


def quantity_parts(
    quantity: Quantity,
    *,
    decimals: int | None = None,
    sig_figs: int | None = None,
    uncertainty: str = "plus-minus",
    unit: bool | str = True,
    conversions: Iterable[Conversion] = (),
) -> FormattedQuantity:
    """Format *quantity* and return the pieces; see ``format_quantity`` for the rules."""

    if not isinstance(quantity, Quantity):
        raise DataError("data.format_options", f"expected a Quantity, got {type(quantity).__name__}")
    if uncertainty not in UNCERTAINTY_NOTATIONS:
        raise DataError(
            "data.format_options",
            f"uncertainty must be one of {', '.join(UNCERTAINTY_NOTATIONS)}: {uncertainty!r}",
        )
    if decimals is not None and sig_figs is not None:
        raise DataError("data.format_options", "give decimals or sig_figs, not both")
    if decimals is not None:
        _option_int(decimals, name="decimals", minimum=0)
    if sig_figs is not None:
        _option_int(sig_figs, name="sig_figs", minimum=1)
    if not isinstance(unit, (bool, str)):
        raise DataError("data.format_options", f"unit must be True, False or a unit string: {unit!r}")

    if isinstance(unit, str) and unit != quantity.unit:
        quantity = convert(quantity, unit, conversions)
        if decimals is None and sig_figs is None:
            raise DataError(
                "data.format_options",
                f"a value converted to {unit!r} needs decimals or sig_figs: a conversion changes how many digits "
                "are meaningful, so the rounding must be stated",
            )
    shown_unit = quantity.unit if unit is not False else ""

    value = quantity.value
    spread = quantity.uncertainty if uncertainty != "none" else None
    for label, number in (("value", value), ("uncertainty", spread)):
        if number is not None and not _magnitude_ok(number):
            raise DataError(
                "data.format_options",
                f"{label} {number} is outside the range of fixed notation (10^±{MAX_FIXED_EXPONENT}); "
                "declare a conversion to a unit with a prefix",
            )

    if decimals is not None:
        places = decimals
    elif sig_figs is not None:
        places = sig_figs - 1 - (value.adjusted() if value != 0 else 0)
    else:
        # No rounding requested: keep every digit the data file has.
        places = max(0, -value.as_tuple().exponent)
        if spread is not None:
            places = max(places, -spread.as_tuple().exponent)

    rounded = _round(value, places)
    if sig_figs is not None and rounded != 0 and rounded.adjusted() != value.adjusted():
        # 9.96 at two significant figures rounds up to 10.0; drop the extra digit.
        places -= 1
        rounded = _round(value, places)
    value_text = _fixed(rounded)

    if spread is None:
        text = value_text if not shown_unit else f"{value_text} {shown_unit}"
        return FormattedQuantity(value_text, "", shown_unit, "none", text)

    rounded_spread = _round(spread, places)
    if rounded_spread == 0 and spread != 0:
        raise DataError(
            "data.format_options",
            f"uncertainty {decimal_text(spread)} rounds to zero at this precision; show more digits or use "
            "uncertainty='none'",
        )
    spread_text = _fixed(rounded_spread)
    if uncertainty == "plus-minus":
        body = f"{value_text} ± {spread_text}"
        text = body if not shown_unit else f"({body}) {shown_unit}"
    else:
        if places > 0 and rounded_spread < 1:
            # Digits of the uncertainty counted in units of the last shown digit: 1.234(5).
            inner = str(int(rounded_spread.scaleb(places)))
        else:
            inner = spread_text
        body = f"{value_text}({inner})"
        text = body if not shown_unit else f"{body} {shown_unit}"
    return FormattedQuantity(value_text, spread_text, shown_unit, uncertainty, text)


def format_quantity(
    quantity: Quantity,
    *,
    decimals: int | None = None,
    sig_figs: int | None = None,
    uncertainty: str = "plus-minus",
    unit: bool | str = True,
    conversions: Iterable[Conversion] = (),
) -> str:
    """Return deterministic plain text for *quantity*.

    * ``decimals`` rounds value and uncertainty to that many decimal places.
      ``sig_figs`` rounds the value to that many significant figures and the
      uncertainty to the same decimal place.  With neither, every digit in
      the data is kept and the value and the uncertainty are padded to a
      common decimal place.  Giving both is an error.
    * Rounding is round-half-to-even on the exact decimal digits.
    * ``uncertainty="plus-minus"`` gives ``1.234 ± 0.005``;
      ``"parenthesis"`` gives ``1.234(5)`` (``12.3(1.5)`` when the
      uncertainty is 1 or more, ``12300(120)`` when no decimals are shown);
      ``"none"`` leaves it out.  A quantity without an uncertainty is
      written without one.  A non-zero uncertainty that would round to zero
      is refused.
    * ``unit=True`` appends the stored unit after one space, with the
      plus-minus form parenthesized: ``(1.234 ± 0.005) eV``.  ``unit=False``
      leaves it out.  A unit string converts through *conversions* (see
      ``convert``) and then requires ``decimals`` or ``sig_figs``.
    * Output is fixed notation with ASCII ``-``.  A negative value that
      rounds to zero keeps its sign (``-0.00``).  Values beyond
      10^±30 are refused; there is no exponent notation.
    """

    return quantity_parts(
        quantity, decimals=decimals, sig_figs=sig_figs, uncertainty=uncertainty, unit=unit, conversions=conversions,
    ).text


__all__ = [
    "MAX_DIGITS", "MAX_FIXED_EXPONENT", "UNCERTAINTY_NOTATIONS", "Conversion", "FormattedQuantity", "Quantity",
    "convert", "decimal_text", "format_quantity", "quantity_parts", "to_decimal", "validate_unit",
]
