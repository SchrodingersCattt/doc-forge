"""Logical ids, resource references and document occurrence identities.

Ids are chosen by the author (or by an adapter from an explicit author
anchor) and stay the same when the content around them changes.  A display
number such as "Figure 3", a parser character offset and a file path all
change for reasons unrelated to the resource, so none of them is ever an
identity.

The six models of the scientific compiler (document tree, data provenance,
figures, arguments, pipeline, audit) stay separate.  They point at each other
with ``ResourceRef`` text, not with shared objects.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, replace

from .digest import Digest, parse_digest


ID_PATTERN = r"[a-z][a-z0-9]*(?:[._-][a-z0-9]+)*"
MAX_ID_LENGTH = 128
_ID_RE = re.compile(ID_PATTERN)

# Adding a kind is a deliberate, reviewed change to this set.  ``parse``
# rejects anything else so a typo cannot create a new resource namespace.
RESOURCE_KINDS = frozenset({
    "data", "figure", "claim", "relation", "obligation", "document", "occurrence", "receipt",
})


def validate_id(value: object, *, label: str = "id") -> str:
    """Return *value* when it is a valid logical id; raise ``ValueError`` naming it otherwise.

    Grammar: lowercase ASCII, starts with a letter, alphanumeric runs joined
    by single ``.``, ``_`` or ``-``; at most 128 characters.  The same grammar
    is used for receipt kinds, binding and pin roles and capability names
    (for example ``data.transform``), so there is one rule to learn.
    """

    if not isinstance(value, str):
        raise ValueError(f"{label} must be a string, got {type(value).__name__}: {value!r}")
    if len(value) > MAX_ID_LENGTH:
        raise ValueError(f"{label} is longer than {MAX_ID_LENGTH} characters: {value!r}")
    if _ID_RE.fullmatch(value) is None:
        raise ValueError(
            f"{label} is not a valid id: {value!r} (lowercase letters and digits, starting with a letter, "
            "joined by single '.', '_' or '-')"
        )
    return value


def is_known_kind(kind: object) -> bool:
    """Return True when *kind* is one of ``RESOURCE_KINDS``."""

    return isinstance(kind, str) and kind in RESOURCE_KINDS


def _validate_kind(kind: object) -> str:
    if not is_known_kind(kind):
        raise ValueError(f"unknown resource kind: {kind!r} (known: {', '.join(sorted(RESOURCE_KINDS))})")
    return str(kind)


def _validate_part(part: str, *, label: str) -> str:
    for segment in part.split("/"):
        validate_id(segment, label=label)
    return part


def _text_problem(text: str) -> str:
    """Say why *text* cannot be stored as one line of UTF-8 text, or return ``""``.

    An unpaired surrogate cannot be encoded, so text containing one has no
    digest and cannot be written to a file or an HTML attribute.
    """

    for char in text:
        category = unicodedata.category(char)
        if category == "Cc":
            return f"a control character (U+{ord(char):04X})"
        if category == "Cs":
            return f"an unpaired surrogate (U+{ord(char):04X}), which cannot be encoded as UTF-8"
        if category in ("Zl", "Zp"):
            return f"a line or paragraph separator (U+{ord(char):04X})"
    return ""


def _validate_selector(selector: str, *, label: str) -> str:
    problem = _text_problem(selector)
    if problem:
        raise ValueError(f"{label} contains {problem}: {selector!r}")
    return selector


@dataclass(frozen=True)
class ResourceRef:
    """A reference to a resource, optionally to a part, a pinned version and a location inside it.

    Text form: ``kind:id[/part][@sha256:<hex>][#selector]``.

    * ``kind`` is one of ``RESOURCE_KINDS``; ``id`` is a logical id.
    * ``part`` names a sub-resource such as a figure panel or a series:
      ``/``-separated segments, each a logical id.
    * ``version`` pins one artifact version (see ``version_id``).  Without it
      the reference means "whatever version the resolver pins".
    * ``selector`` locates something inside the resource.  It is opaque here:
      everything after the first ``#`` is kept verbatim and its grammar
      belongs to the model that owns the kind.  It must be one line of
      encodable text: control characters, line and paragraph separators and
      unpaired surrogates are refused.

    Empty strings mean "absent".  ``str(ref)`` is the only serialized form and
    ``ResourceRef.parse(str(ref)) == ref`` holds for every valid reference.
    """

    kind: str
    id: str
    part: str = ""
    version: Digest = ""
    selector: str = ""

    def __post_init__(self) -> None:
        for name in ("part", "version", "selector"):
            value = getattr(self, name)
            if value is None:
                object.__setattr__(self, name, "")
            elif not isinstance(value, str):
                raise ValueError(f"resource reference {name} must be a string, got {type(value).__name__}")
        _validate_kind(self.kind)
        validate_id(self.id, label=f"{self.kind} id")
        if self.part:
            _validate_part(self.part, label=f"part of {self.kind}:{self.id}")
        if self.version:
            parse_digest(self.version, label=f"version of {self.kind}:{self.id}")
        if self.selector:
            _validate_selector(self.selector, label=f"selector of {self.kind}:{self.id}")

    def __str__(self) -> str:
        text = f"{self.kind}:{self.id}"
        if self.part:
            text += f"/{self.part}"
        if self.version:
            text += f"@{self.version}"
        if self.selector:
            text += f"#{self.selector}"
        return text

    @classmethod
    def parse(cls, text: object) -> "ResourceRef":
        """Parse the canonical text form; raise ``ValueError`` on anything else.

        Nothing is trimmed or normalized, so ``str(ResourceRef.parse(text)) == text``.
        """

        if not isinstance(text, str):
            raise ValueError(f"resource reference must be a string, got {type(text).__name__}: {text!r}")
        head, hash_mark, selector = text.partition("#")
        if hash_mark and not selector:
            raise ValueError(f"resource reference has an empty selector after '#': {text!r}")
        locator, at_sign, version = head.partition("@")
        if at_sign and not version:
            raise ValueError(f"resource reference has an empty version after '@': {text!r}")
        kind, colon, path = locator.partition(":")
        if not colon:
            raise ValueError(f"resource reference must look like 'kind:id': {text!r}")
        identifier, slash, part = path.partition("/")
        if slash and not part:
            raise ValueError(f"resource reference has an empty part after '/': {text!r}")
        try:
            return cls(kind=kind, id=identifier, part=part, version=version, selector=selector)
        except ValueError as exc:
            raise ValueError(f"invalid resource reference {text!r}: {exc}") from exc

    def with_version(self, version: Digest) -> "ResourceRef":
        """Return the same reference pinned to *version*."""

        return replace(self, version=parse_digest(version, label=f"version of {self.kind}:{self.id}"))

    def unpinned(self) -> "ResourceRef":
        """Return the same reference without its version; the selector is kept."""

        return replace(self, version="")

    def without_selector(self) -> "ResourceRef":
        """Return the reference to the whole resource or part: the selector is dropped, the version kept."""

        return replace(self, selector="")


def parse_ref(value: "ResourceRef | str") -> ResourceRef:
    """Accept a ``ResourceRef`` or its text form and return the ``ResourceRef``."""

    return value if isinstance(value, ResourceRef) else ResourceRef.parse(value)


@dataclass(frozen=True)
class OccurrenceId:
    """Identity of one use of a resource inside a document.

    The same datum, figure or claim can be used in many places; each place is
    its own occurrence and must not be confused with the resource it shows.
    ``document_id`` is the logical id of the document.  ``anchor`` is supplied
    by the adapter from a stable, explicit source anchor: one or more
    ``/``-separated logical-id segments, never a character offset, a display
    number or a body-child index.

    Text form: ``occurrence:<document_id>/<anchor>``.
    """

    document_id: str
    anchor: str

    def __post_init__(self) -> None:
        validate_id(self.document_id, label="occurrence document id")
        if not isinstance(self.anchor, str) or not self.anchor:
            raise ValueError(f"occurrence in document {self.document_id!r} needs a non-empty anchor")
        _validate_part(self.anchor, label=f"anchor of occurrence in document {self.document_id!r}")

    def __str__(self) -> str:
        return f"occurrence:{self.document_id}/{self.anchor}"

    @classmethod
    def parse(cls, text: object) -> "OccurrenceId":
        """Parse ``occurrence:<document_id>/<anchor>``; raise ``ValueError`` otherwise."""

        if not isinstance(text, str):
            raise ValueError(f"occurrence id must be a string, got {type(text).__name__}: {text!r}")
        prefix, colon, path = text.partition(":")
        if prefix != "occurrence" or not colon:
            raise ValueError(f"occurrence id must start with 'occurrence:': {text!r}")
        document_id, slash, anchor = path.partition("/")
        if not slash or not anchor:
            raise ValueError(f"occurrence id must look like 'occurrence:<document_id>/<anchor>': {text!r}")
        try:
            return cls(document_id, anchor)
        except ValueError as exc:
            raise ValueError(f"invalid occurrence id {text!r}: {exc}") from exc

    def to_ref(self) -> ResourceRef:
        """The same identity as a ``ResourceRef`` of kind ``occurrence``."""

        return ResourceRef("occurrence", self.document_id, part=self.anchor)

    @classmethod
    def from_ref(cls, ref: "ResourceRef | str") -> "OccurrenceId":
        """Convert an ``occurrence`` reference; refuse other kinds and anything that would be dropped."""

        ref = parse_ref(ref)
        if ref.kind != "occurrence":
            raise ValueError(f"not an occurrence reference: {ref}")
        if not ref.part:
            raise ValueError(f"occurrence reference has no anchor: {ref}")
        if ref.version or ref.selector:
            raise ValueError(f"an occurrence identity has no version or selector: {ref}")
        return cls(ref.id, ref.part)


def parse_occurrence(value: "OccurrenceId | str") -> OccurrenceId:
    """Accept an ``OccurrenceId`` or its text form and return the ``OccurrenceId``."""

    return value if isinstance(value, OccurrenceId) else OccurrenceId.parse(value)


__all__ = [
    "ID_PATTERN", "MAX_ID_LENGTH", "RESOURCE_KINDS", "OccurrenceId", "ResourceRef", "is_known_kind",
    "parse_occurrence", "parse_ref", "validate_id",
]
