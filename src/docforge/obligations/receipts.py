"""Audit receipts: what they bind, how they are built, where they are stored.

Every audit receipt is a ``docforge.contracts.Receipt``.  Its ``subject`` is
the obligation target pinned to the version that was audited.  Its ``inputs``
bind the target and every declared input to the digest read at that moment.
Its ``parameters`` name the obligation, the requirement, the policy id and the
policy digest.  A receipt is therefore evidence for one requirement of one
policy at one set of versions, and for nothing else.

A receipt records; it does not prove.  ``docforge.obligations.evaluate`` decides
whether a stored receipt still satisfies its requirement.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable

from ..contracts import (
    Actor,
    Binding,
    Digest,
    Receipt,
    ResourceRef,
    digest_json,
    parse_digest,
    parse_ref,
    portable_path,
    read_receipt,
    utc_timestamp,
    validate_id,
    write_receipt,
)
from .checks import CheckResult, RegisteredCheck, ResolvedInput, run_check
from .model import (
    REVIEWER_TYPES,
    TARGET_ROLE,
    AuditPolicy,
    CheckRequirement,
    CoverageRequirement,
    Obligation,
    Requirement,
    ReviewRequirement,
    ViewRequirement,
    actor_text,
)
from .resolver import EvidenceError, EvidenceResolver


DEFAULT_RECEIPTS_DIR = "audit/receipts"
CHECK_KIND = "audit.check"
VIEW_KIND = "audit.view"
REVIEW_KIND = "audit.review"
EXCEPTION_KIND = "audit.exception"
# The receipt kind each requirement kind is satisfied by.  A view receipt can
# never fill a check requirement, whatever else it says.
RECEIPT_KIND_BY_REQUIREMENT = {"coverage": CHECK_KIND, "check": CHECK_KIND, "view": VIEW_KIND, "review": REVIEW_KIND}
VIEW_ROLE = "view"
REVIEW_DECISIONS = {"approve": "pass", "reject": "fail"}

_DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})", re.ASCII)
_TIME_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:Z|([+-])(\d{2}):(\d{2}))", re.ASCII)


class WrongVersionError(ValueError):
    """The evidence that exists is not the version the policy pins."""


class StaleViewInputError(ValueError):
    """An additional source input of a recorded view changed."""


@dataclass(frozen=True)
class CurrentBindings:
    """The versions of a requirement's target, inputs and view artifact right now."""

    target_digest: Digest
    inputs: tuple[Binding, ...]
    outputs: tuple[Binding, ...] = ()

    def digest_of(self, role: str, ref: str) -> Digest:
        for item in (*self.inputs, *self.outputs):
            if (item.role, item.ref) == (role, ref):
                return item.digest
        raise KeyError((role, ref))


def resource_name(ref: ResourceRef) -> str:
    """Reference text without version or selector, safe to print in a diagnostic message."""

    return str(ref.unpinned().without_selector())


def _digest(resolver: EvidenceResolver, role: str, ref: ResourceRef) -> Digest:
    name = resource_name(ref)
    try:
        current = parse_digest(resolver.digest(ref), label=f"digest of {name}")
    except EvidenceError:
        raise
    except (ValueError, OSError, LookupError) as exc:
        raise EvidenceError(f"{name} cannot be read: {exc}") from exc
    if ref.version and current != ref.version:
        raise WrongVersionError(
            f"{role} {name} is at version {current}, but the policy requires version {ref.version}"
        )
    return current


def target_version(obligation: Obligation, resolver: EvidenceResolver) -> Digest:
    """The current version of an obligation's target; same errors as ``current_bindings``."""

    return _digest(resolver, TARGET_ROLE, obligation.target)


def current_bindings(obligation: Obligation, requirement: Requirement, resolver: EvidenceResolver) -> CurrentBindings:
    """Read the current version of the target, of every declared input and of a view's artifact.

    Raises ``EvidenceError`` when something cannot be read and
    ``WrongVersionError`` when a reference pinned in the policy is at another
    version.
    """

    target_digest = _digest(resolver, TARGET_ROLE, obligation.target)
    inputs = [Binding(TARGET_ROLE, str(obligation.target.unpinned()), target_digest)]
    for role, ref in requirement.inputs():
        inputs.append(Binding(role, str(ref.unpinned()), _digest(resolver, role, ref)))
    outputs: tuple[Binding, ...] = ()
    if isinstance(requirement, ViewRequirement):
        artifact = requirement.artifact
        outputs = (Binding(VIEW_ROLE, str(artifact.unpinned()), _digest(resolver, VIEW_ROLE, artifact)),)
    return CurrentBindings(target_digest, tuple(inputs), outputs)


def execute_check(
    requirement: CoverageRequirement | CheckRequirement, current: CurrentBindings, resolver: EvidenceResolver,
    registered: RegisteredCheck,
) -> CheckResult:
    """Run the validator of a coverage or check requirement on the bound inputs.  Writes nothing.

    Raises ``EvidenceError`` when an input cannot be read and
    ``CheckExecutionError`` when the validator itself fails to give a result.
    """

    inputs = {
        role: ResolvedInput(role, ref, current.digest_of(role, str(ref.unpinned())), resolver)
        for role, ref in requirement.inputs()
    }
    return run_check(registered, inputs, requirement.check_parameters())


def _slot(policy: AuditPolicy, obligation: Obligation, index: int, requirement: Requirement) -> dict[str, Any]:
    return {
        "obligation": obligation.id,
        "requirement": index,
        "requirement_kind": requirement.kind,
        "policy_id": policy.id,
        "policy_version": policy.version,
        "policy_digest": policy.digest,
    }


def _subject(obligation: Obligation, current: CurrentBindings) -> str:
    return str(obligation.target.with_version(current.target_digest))


def check_receipt(
    policy: AuditPolicy, obligation_id: str, index: int, current: CurrentBindings, registered: RegisteredCheck,
    result: CheckResult,
) -> Receipt:
    """Build the receipt of one executed coverage or check requirement, pass or fail.

    The caller passes the bindings it read before running the validator and
    the validator's result.  A failed check gets a receipt too: it is
    diagnostic evidence and never satisfies the requirement.
    """

    obligation = policy.obligation(obligation_id)
    requirement = obligation.requirement(index)
    if not isinstance(requirement, (CoverageRequirement, CheckRequirement)):
        raise ValueError(f"obligation {obligation.id!r} requirement {index} is a {requirement.kind}, not a check")
    if registered.kind != requirement.check:
        raise ValueError(
            f"obligation {obligation.id!r} requirement {index} needs check {requirement.check!r}, got {registered.kind!r}"
        )
    return Receipt(
        kind=CHECK_KIND,
        subject=_subject(obligation, current),
        actor=Actor("tool", registered.kind, registered.version),
        evidence="recorded",
        status="pass" if result.passed else "fail",
        inputs=current.inputs,
        parameters={
            **_slot(policy, obligation, index, requirement),
            "check": registered.kind,
            "parameters_digest": digest_json(requirement.check_parameters()),
            "result": result.recorded(),
        },
        policy=policy.label,
        limitations=(
            "the validator is identified by its registered kind and version text, not by a digest of its code",
        ),
        created_at=utc_timestamp(),
    )


def check_view_evidence(
    evidence: Receipt, requirement: ViewRequirement, current: CurrentBindings, resolver: EvidenceResolver,
) -> None:
    """Check an independent view receipt against the required grain and bindings."""

    if evidence.status != "pass" or evidence.kind in RECEIPT_KIND_BY_REQUIREMENT.values() or evidence.kind == EXCEPTION_KIND:
        raise ValueError("view evidence must come from a successful producer or inspection")
    if evidence.evidence in ("recorded", "replayed"):
        if evidence.actor.type != "tool" or not evidence.actor.version:
            raise ValueError("produced view evidence needs a versioned tool actor")
    else:
        statement = evidence.parameters.get("statement")
        if (
            evidence.evidence != "imported" or evidence.kind != "view.inspect"
            or evidence.actor.type not in REVIEWER_TYPES or not isinstance(statement, str) or not statement.strip()
        ):
            raise ValueError("inspected view evidence needs an attributable view.inspect receipt with a statement")
    if evidence.parameters.get("grain") != requirement.grain:
        raise ValueError(f"view evidence must attest to the required grain {requirement.grain!r}")

    def binding_key(binding: Binding) -> tuple[str, Digest]:
        ref = parse_ref(binding.ref)
        if ref.version and ref.version != binding.digest:
            raise ValueError("view evidence pins a reference to a version different from its binding")
        return str(ref.unpinned()), binding.digest

    output_ref, output_digest = binding_key(current.outputs[0])
    subject = parse_ref(evidence.subject)
    if str(subject.unpinned()) != output_ref or (subject.version and subject.version != output_digest):
        raise ValueError("view evidence must name the view artifact at the bound version")
    if (output_ref, output_digest) not in {binding_key(binding) for binding in evidence.outputs}:
        raise ValueError("view evidence must bind the current view output")
    required = {binding_key(binding) for binding in current.inputs if binding.role != TARGET_ROLE}
    recorded = {binding_key(binding) for binding in evidence.inputs}
    if not required.issubset(recorded):
        raise ValueError("view evidence must bind every declared input at its current version")
    for text, digest in sorted(recorded - required):
        ref = parse_ref(text)
        if _digest(resolver, "view input", ref) != digest:
            raise StaleViewInputError(f"view evidence was made for another version of input {resource_name(ref)}")


def record_view(
    policy: AuditPolicy, obligation_id: str, index: int, resolver: EvidenceResolver, *, evidence: Receipt,
) -> Receipt:
    """Bind an existing producer or attributable inspection receipt to a view requirement.

    The caller supplies evidence captured when producing or inspecting the view.
    The evidence must identify the view output, its inputs and its grain.
    This function compares the evidence with the resolver's current versions.
    """

    obligation = policy.obligation(obligation_id)
    requirement = obligation.requirement(index)
    if not isinstance(requirement, ViewRequirement):
        raise ValueError(f"obligation {obligation.id!r} requirement {index} is a {requirement.kind}, not a view")
    if not isinstance(evidence, Receipt):
        raise ValueError("view evidence must be a producer or inspection Receipt")
    current = current_bindings(obligation, requirement, resolver)
    check_view_evidence(evidence, requirement, current, resolver)
    return Receipt(
        kind=VIEW_KIND,
        subject=_subject(obligation, current),
        actor=evidence.actor,
        evidence=evidence.evidence,
        status="pass",
        inputs=current.inputs,
        outputs=current.outputs,
        parameters={**_slot(policy, obligation, index, requirement), "grain": requirement.grain,
                    "view_evidence": evidence.to_dict()},
        policy=policy.label,
        limitations=(
            "the declared grain and production or inspection are attributed to the actor in the supplied evidence",
        ),
        created_at=utc_timestamp(),
    )


def record_review(
    policy: AuditPolicy, obligation_id: str, index: int, resolver: EvidenceResolver, *, reviewer: Actor, role: str,
    decision: str = "approve", statement: str = "",
) -> Receipt:
    """Record a review of the current versions by *reviewer* acting in *role*.

    ``decision`` is ``approve`` (status ``pass``) or ``reject`` (status
    ``fail``).  The reviewer must be a ``human`` or ``agent`` actor listed in
    the policy under a role the requirement permits; anything else raises
    ``ValueError``.  The identity is recorded as stated.  Nothing here
    authenticates it.
    """

    obligation = policy.obligation(obligation_id)
    requirement = obligation.requirement(index)
    if not isinstance(requirement, ReviewRequirement):
        raise ValueError(f"obligation {obligation.id!r} requirement {index} is a {requirement.kind}, not a review")
    if not isinstance(decision, str) or decision not in REVIEW_DECISIONS:
        raise ValueError(f"review decision must be one of {', '.join(REVIEW_DECISIONS)}: {decision!r}")
    if not isinstance(statement, str):
        raise ValueError("review statement must be text")
    _authorize(policy, reviewer, role, requirement.roles, what=f"review obligation {obligation.id!r}")
    current = current_bindings(obligation, requirement, resolver)
    return Receipt(
        kind=REVIEW_KIND,
        subject=_subject(obligation, current),
        actor=reviewer,
        evidence="imported",
        status=REVIEW_DECISIONS[decision],
        inputs=current.inputs,
        parameters={
            **_slot(policy, obligation, index, requirement),
            "role": role, "decision": decision, "statement": statement,
        },
        policy=policy.label,
        limitations=("the reviewer identity is recorded as stated and is not authenticated",),
        created_at=utc_timestamp(),
    )


def record_exception(
    policy: AuditPolicy, obligation_id: str, resolver: EvidenceResolver, *, approver: Actor, role: str, reason: str,
    expires: str = "",
) -> Receipt:
    """Record an exception that waives an obligation for the current version of its target.

    The policy must permit exceptions for the obligation and list *approver*
    under a role it names.  ``reason`` is required.  ``expires`` is optional:
    a date ``YYYY-MM-DD`` (valid through that UTC day) or a time such as
    ``2026-06-30T12:00:00+00:00``.  The receipt has status ``not_applicable``:
    a waived obligation is not a passed one.
    """

    obligation = policy.obligation(obligation_id)
    if not obligation.exceptions.allowed:
        raise ValueError(f"policy {policy.id!r} does not permit exceptions for obligation {obligation.id!r}")
    _authorize(policy, approver, role, obligation.exceptions.roles, what=f"waive obligation {obligation.id!r}")
    if not isinstance(reason, str) or not reason.strip():
        raise ValueError(f"an exception for obligation {obligation.id!r} needs a reason")
    if expires != "":
        parse_expiry(expires)
    target_digest = target_version(obligation, resolver)
    target = str(obligation.target.unpinned())
    return Receipt(
        kind=EXCEPTION_KIND,
        subject=str(obligation.target.with_version(target_digest)),
        actor=approver,
        evidence="imported",
        status="not_applicable",
        inputs=(Binding(TARGET_ROLE, target, target_digest),),
        parameters={
            "obligation": obligation.id,
            "policy_id": policy.id,
            "policy_version": policy.version,
            "policy_digest": policy.digest,
            "role": role,
            "reason": reason,
            "expires": expires,
            "scope": {"target": target, "versions": [target_digest]},
        },
        policy=policy.label,
        limitations=(
            "the approver identity is recorded as stated and is not authenticated",
            "waives the obligation for the listed target versions only",
        ),
        created_at=utc_timestamp(),
    )


def _authorize(policy: AuditPolicy, actor: Actor, role: str, permitted: tuple[str, ...], *, what: str) -> None:
    problem = authorization_problem(policy, actor, role, permitted)
    if problem:
        raise ValueError(f"{actor_text(actor)} may not {what}: {problem}")


def authorization_problem(policy: AuditPolicy, actor: Actor, role: object, permitted: tuple[str, ...]) -> str:
    """Say why *actor* may not act in *role*, or return ``""`` when the policy allows it."""

    if actor.type not in REVIEWER_TYPES:
        return f"a {actor.type} actor cannot give a review or an exception"
    if not isinstance(role, str) or role not in permitted:
        return f"role {role!r} is not one of the permitted roles ({', '.join(permitted)})"
    if actor_text(actor) not in policy.holders(role):
        return f"the policy does not list {actor_text(actor)} under role {role!r}"
    return ""


def parse_expiry(text: object) -> datetime:
    """Return the first moment at which an exception with this ``expires`` text is no longer valid.

    A date is valid through the end of that UTC day.  Anything that is not a
    real date or an ISO-8601 time with ``Z`` or a UTC offset raises
    ``ValueError``.
    """

    if isinstance(text, str):
        try:
            date = _DATE_RE.fullmatch(text)
            if date is not None:
                year, month, day = (int(part) for part in date.groups())
                return datetime(year, month, day, tzinfo=timezone.utc) + timedelta(days=1)
            moment = _TIME_RE.fullmatch(text)
            if moment is not None:
                year, month, day, hour, minute, second = (int(part) for part in moment.groups()[:6])
                sign, hours, minutes = moment.groups()[6:]
                offset = timedelta(hours=int(hours or 0), minutes=int(minutes or 0))
                if offset >= timedelta(hours=24):
                    raise ValueError("UTC offset out of range")
                zone = timezone(-offset if sign == "-" else offset)
                return datetime(year, month, day, hour, minute, second, tzinfo=zone).astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    raise ValueError(
        f"exception expiry must be a date (2026-06-30) or a time with a UTC offset (2026-06-30T12:00:00+00:00): {text!r}"
    )


@dataclass(frozen=True)
class StoredReceipt:
    """A receipt together with the slot it was found in.

    ``requirement`` is the requirement index, or ``None`` for the
    obligation's exception slot.  ``receipt`` is ``None`` when the file could
    not be read or did not verify; ``problem`` then says why.
    """

    obligation: str
    requirement: int | None
    receipt: Receipt | None
    problem: str = ""
    path: str = ""


def slot_of(receipt: Receipt) -> tuple[str, int | None] | None:
    """The ``(obligation id, requirement index or None)`` slot a receipt claims, or ``None`` if it claims none."""

    obligation = receipt.parameters.get("obligation")
    if not isinstance(obligation, str):
        return None
    if receipt.kind == EXCEPTION_KIND:
        return obligation, None
    index = receipt.parameters.get("requirement")
    if type(index) is not int or index < 0:
        return None
    return obligation, index


class ReceiptStore:
    """Audit receipts in one workspace-relative directory, one file per slot.

    The file of requirement ``i`` of obligation ``<id>`` is
    ``o.<id>.r<i>.json``; the obligation's exception is
    ``o.<id>.exception.json``.  A new receipt for a slot replaces the old
    one.  Files are written through ``docforge.contracts.write_receipt``:
    staged, read back, digest-checked and moved into place.
    """

    def __init__(self, workspace: str | os.PathLike[str], directory: str | os.PathLike[str] = DEFAULT_RECEIPTS_DIR) -> None:
        self.workspace = Path(workspace).resolve()
        self.directory = portable_path(directory, label="audit receipts directory")

    def requirement_path(self, obligation_id: str, index: int) -> str:
        validate_id(obligation_id, label="obligation id")
        if type(index) is not int or index < 0:
            raise ValueError(f"requirement index must be a non-negative integer: {index!r}")
        return f"{self.directory}/o.{obligation_id}.r{index}.json"

    def exception_path(self, obligation_id: str) -> str:
        validate_id(obligation_id, label="obligation id")
        return f"{self.directory}/o.{obligation_id}.exception.json"

    def write(self, receipt: Receipt) -> str:
        """Write *receipt* into the slot its parameters name; return the workspace-relative path."""

        if receipt.kind not in (CHECK_KIND, VIEW_KIND, REVIEW_KIND, EXCEPTION_KIND):
            raise ValueError(f"not an audit receipt: kind {receipt.kind!r}")
        slot = slot_of(receipt)
        if slot is None:
            raise ValueError(f"audit receipt {receipt.kind} for {receipt.subject} names no obligation and requirement")
        obligation, index = slot
        relative = self.exception_path(obligation) if index is None else self.requirement_path(obligation, index)
        write_receipt(receipt, self.workspace, relative, overwrite=True)
        return relative

    def _read(self, obligation: str, index: int | None, relative: str) -> StoredReceipt | None:
        try:
            return StoredReceipt(obligation, index, read_receipt(self.workspace, relative), path=relative)
        except FileNotFoundError:
            return None
        except (ValueError, OSError) as exc:
            # Kept, not dropped: an unreadable or edited receipt is reported as invalid.
            return StoredReceipt(obligation, index, None, problem=str(exc), path=relative)

    def load(self, policy: AuditPolicy, *, only: Iterable[str] | None = None) -> tuple[StoredReceipt, ...]:
        """Read the receipt of every slot the policy defines; missing files are simply absent.

        Only the expected file names are opened.  Other files in the
        directory are not evidence for anything and are ignored.
        """

        wanted = None if only is None else set(only)
        found: list[StoredReceipt] = []
        for obligation in policy.obligations:
            if wanted is not None and obligation.id not in wanted:
                continue
            slots: list[tuple[int | None, str]] = [
                (index, self.requirement_path(obligation.id, index)) for index in range(len(obligation.requires))
            ]
            slots.append((None, self.exception_path(obligation.id)))
            for index, relative in slots:
                stored = self._read(obligation.id, index, relative)
                if stored is not None:
                    found.append(stored)
        return tuple(found)


__all__ = [
    "CHECK_KIND", "DEFAULT_RECEIPTS_DIR", "EXCEPTION_KIND", "RECEIPT_KIND_BY_REQUIREMENT", "REVIEW_DECISIONS",
    "REVIEW_KIND", "VIEW_KIND", "VIEW_ROLE", "CurrentBindings", "ReceiptStore", "StoredReceipt",
    "WrongVersionError", "authorization_problem", "check_receipt", "current_bindings", "execute_check",
    "parse_expiry", "record_exception", "record_review", "record_view", "resource_name", "slot_of", "target_version",
]
