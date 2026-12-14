"""The error type of the data layer and the small text and JSON checks it shares.

Every refusal in ``docforge.data`` raises ``DataError``.  It is a
``ValueError``, so the CLI prints it and exits 2 like any other usage error,
and it carries a ``Diagnostic`` with a stable code for callers that collect
findings instead of stopping.
"""

from __future__ import annotations

import json
import unicodedata
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from ..pipeline.models import Diagnostic


class DataError(ValueError):
    """A refused data operation.

    ``code`` is stable (``data.stale``, ``data.selector_ambiguous``, ...) and
    is what callers should test.  ``str(error)`` is the full message and names
    the reference, id, key or workspace-relative path at fault.
    ``diagnostic`` is the same finding as a ``Diagnostic``; its message passes
    through the pipeline's path redaction, which also replaces a selector
    that starts with ``/``, so read the artifact id from
    ``diagnostic.details["artifact"]`` and not from the diagnostic message.
    """

    def __init__(
        self, code: str, message: str, *, artifact: str = "", details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.artifact = artifact
        payload = dict(details or {})
        if artifact:
            payload["artifact"] = artifact
        self.diagnostic = Diagnostic("error", code, message, details=payload)


def text_problem(text: str) -> str:
    """Say why *text* is not one line of storable text, or return ``""``."""

    for char in text:
        category = unicodedata.category(char)
        if category == "Cc":
            return f"a control character (U+{ord(char):04X})"
        if category == "Cs":
            return f"an unpaired surrogate (U+{ord(char):04X})"
        if category in ("Zl", "Zp"):
            return f"a line or paragraph separator (U+{ord(char):04X})"
    return ""


def single_line(value: object, *, label: str, allow_empty: bool = True) -> str:
    """Return *value* when it is one trimmed line of text; raise ``ValueError`` naming *label* otherwise."""

    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string, got {type(value).__name__}")
    if not value and not allow_empty:
        raise ValueError(f"{label} must not be empty")
    if value != value.strip():
        raise ValueError(f"{label} must not start or end with whitespace: {value!r}")
    problem = text_problem(value)
    if problem:
        raise ValueError(f"{label} contains {problem}: {value!r}")
    return value


def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    result: dict[str, Any] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate object key {key!r}")
        result[key] = value
    return result


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not a JSON number")


def _exact_number(text: str) -> Decimal:
    try:
        number = Decimal(text)
    except InvalidOperation as exc:
        raise ValueError(f"number {text!r} is outside the supported range") from exc
    if not number.is_finite():
        raise ValueError(f"number {text!r} is not finite")
    return number


def loads_strict(payload: bytes | str, *, exact: bool = False) -> Any:
    """Parse JSON and refuse what ``json.loads`` would silently accept.

    A repeated object key (the later value would win), ``NaN`` and the
    infinities raise ``ValueError``.  Bytes must be UTF-8; a byte order mark
    is accepted.  With ``exact`` a number with a fraction or an exponent is
    returned as a ``Decimal`` holding exactly the digits in the file, so a
    value is never altered by binary floating point before it is rounded for
    display.  Integers are ``int`` either way.
    """

    if isinstance(payload, (bytes, bytearray)):
        try:
            text = bytes(payload).decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            raise ValueError(f"not UTF-8 text: {exc.reason} at byte {exc.start}") from exc
    else:
        text = payload
    options: dict[str, Any] = {"object_pairs_hook": _reject_duplicates, "parse_constant": _reject_constant}
    if exact:
        options["parse_float"] = _exact_number
    try:
        return json.loads(text, **options)
    except RecursionError as exc:
        raise ValueError("JSON is nested too deeply to parse") from exc


__all__ = ["DataError", "loads_strict", "single_line", "text_problem"]
