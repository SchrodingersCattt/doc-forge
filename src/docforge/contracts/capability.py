"""One vocabulary for what a backend or provider can and cannot do.

A backend states each capability explicitly instead of silently producing a
weaker result.  The statuses are:

``supported``    done as specified.
``degraded``     done with a stated loss (for example vector art rasterized).
``unsupported``  this backend can never do it.
``unavailable``  the backend could do it, but a tool or input is missing now.

Nothing here turns a missing capability into a pass: only ``supported`` is
silent, every other status becomes a warning diagnostic.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..pipeline.models import Diagnostic
from .ids import ResourceRef, validate_id


CAPABILITY_STATUSES = ("supported", "degraded", "unsupported", "unavailable")

_CAPABILITY_FIELDS = frozenset({"name", "status", "detail"})
_REPORT_FIELDS = frozenset({"subject", "capabilities"})


@dataclass(frozen=True)
class Capability:
    """One capability statement.

    ``name`` uses the logical-id grammar (``export.svg``, ``mark-selection``);
    the vocabulary of names belongs to the model that reports them.
    ``detail`` says what was lost or what is missing.
    """

    name: str
    status: str
    detail: str = ""

    def __post_init__(self) -> None:
        validate_id(self.name, label="capability name")
        if self.status not in CAPABILITY_STATUSES:
            raise ValueError(
                f"capability {self.name!r} status must be one of {', '.join(CAPABILITY_STATUSES)}: {self.status!r}"
            )
        if not isinstance(self.detail, str):
            raise ValueError(f"capability {self.name!r} detail must be a string, got {type(self.detail).__name__}")

    def to_dict(self) -> dict[str, str]:
        payload = {"name": self.name, "status": self.status}
        if self.detail:
            payload["detail"] = self.detail
        return payload

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "Capability":
        if not isinstance(value, Mapping):
            raise ValueError(f"capability must be a mapping, got {type(value).__name__}")
        unknown = sorted(str(key) for key in value if key not in _CAPABILITY_FIELDS)
        if unknown:
            raise ValueError(f"capability has unknown field(s): {', '.join(unknown)}")
        missing = [name for name in ("name", "status") if name not in value]
        if missing:
            raise ValueError(f"capability is missing field(s): {', '.join(missing)}")
        return cls(name=value["name"], status=value["status"], detail=value.get("detail", ""))


def _subject(value: object) -> str:
    if not isinstance(value, ResourceRef) and not (isinstance(value, str) and ":" in value):
        return validate_id(value, label="capability report subject")
    ref = value if isinstance(value, ResourceRef) else ResourceRef.parse(value)
    if ref.selector:
        # A statement is about a resource or one of its parts.  Selector text is
        # also not safe in a Diagnostic message, which redacts path-like text.
        raise ValueError(f"capability report subject must not carry a selector: {ref}")
    return str(ref)


@dataclass(frozen=True)
class CapabilityReport:
    """The capability statements of one subject.

    ``subject`` is either a logical id naming a backend or provider
    (``html``, ``docx``) or ``ResourceRef`` text naming the resource or part
    the statements are about (``figure:response_curve/panel_a``), without a
    selector.  Capability names are unique within a report.
    """

    subject: str
    capabilities: tuple[Capability, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "subject", _subject(self.subject))
        if isinstance(self.capabilities, (str, bytes)) or not isinstance(self.capabilities, (list, tuple)):
            raise ValueError(f"capabilities of {self.subject} must be a list of Capability")
        seen: set[str] = set()
        for item in self.capabilities:
            if not isinstance(item, Capability):
                raise ValueError(f"capabilities of {self.subject} must be Capability objects, got {type(item).__name__}")
            if item.name in seen:
                raise ValueError(f"capability {item.name!r} is reported twice for {self.subject}")
            seen.add(item.name)
        object.__setattr__(self, "capabilities", tuple(self.capabilities))

    def get(self, name: str) -> Capability | None:
        """Return the statement for *name*, or ``None`` when the subject made none.

        ``None`` means "not stated".  It must not be read as supported.
        """

        for item in self.capabilities:
            if item.name == name:
                return item
        return None

    def to_dict(self) -> dict[str, Any]:
        return {"subject": self.subject, "capabilities": [item.to_dict() for item in self.capabilities]}

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CapabilityReport":
        if not isinstance(value, Mapping):
            raise ValueError(f"capability report must be a mapping, got {type(value).__name__}")
        unknown = sorted(str(key) for key in value if key not in _REPORT_FIELDS)
        if unknown:
            raise ValueError(f"capability report has unknown field(s): {', '.join(unknown)}")
        if "subject" not in value:
            raise ValueError("capability report is missing field(s): subject")
        items = value.get("capabilities", ())
        if isinstance(items, (str, bytes)) or not isinstance(items, (list, tuple)):
            raise ValueError(f"capability report capabilities must be a list, got {type(items).__name__}")
        return cls(subject=value["subject"], capabilities=tuple(Capability.from_dict(item) for item in items))

    def to_diagnostics(self, *, category: str = "capability") -> tuple[Diagnostic, ...]:
        """Return one warning ``Diagnostic`` per capability that is not ``supported``.

        Codes are ``capability.degraded``, ``capability.unsupported`` and
        ``capability.unavailable``.  ``supported`` produces nothing, so there
        is never an info-level "pass" entry to mistake for evidence.

        ``category`` is stored in the diagnostic details.  Pass ``"loss"`` to
        have the statements treated as losses by the existing fidelity
        contract (ADR 0001), where ``loss_policy=error`` refuses to publish.
        """

        diagnostics: list[Diagnostic] = []
        for item in self.capabilities:
            if item.status == "supported":
                continue
            message = f"{self.subject}: capability {item.name} is {item.status}"
            if item.detail.strip():
                message += f": {item.detail.strip()}"
            diagnostics.append(Diagnostic(
                "warning", f"capability.{item.status}", message,
                details={"category": category, "subject": self.subject, "capability": item.name, "status": item.status},
            ))
        return tuple(diagnostics)


__all__ = ["CAPABILITY_STATUSES", "Capability", "CapabilityReport"]
