"""Decide, without writing anything, whether stored receipts satisfy an audit policy now.

``evaluate`` reads the current evidence through an ``EvidenceResolver`` and
judges every requirement of every obligation against the receipt stored for
it.  It never writes a file and never calls a consumer-registered validator.
It does re-run the built-in deterministic checks (``coverage``,
``digest-match``, ``non-empty``, ``unique-keys``) on the bound inputs to
confirm that a passing receipt is still true: a receipt is a JSON file whose
digest anyone can recompute, so a hand-written or re-digested ``pass`` for a
built-in check must not count.  A passing receipt of a consumer validator is
accepted on its bindings (target version, input digests, validator kind and
version, parameters and policy digest all current); a forged receipt that is
consistent on all of those cannot be told apart from a real one here.

Statuses (``docforge.obligations.model.STATUSES``):

* ``satisfied``: a receipt binds the current versions and passes.
* ``missing``: no receipt is stored for the requirement.
* ``failed``: the receipt binds the current versions and records a failure
  (a failed check, a rejecting review).
* ``stale``: an input digest, the validator version, the check parameters or
  the policy digest differ from the current ones, or an exception expired.
* ``wrong-version``: the receipt is about another resource or another
  version of the target, or the evidence is not the version the policy pins.
* ``invalid``: the receipt cannot be used: it does not verify against its
  own digest, has the wrong kind, claims another slot, binds other inputs
  than the requirement declares, is given by an actor the policy does not
  permit, or records a pass the built-in check does not reproduce.
* ``unavailable``: the evidence cannot be read or the validator is not
  registered.  Never counted as met.
* ``waived``: the requirement is not met, but a valid exception covers the
  obligation for the current target version.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Iterable, Mapping

from ..contracts import Binding, Digest, Receipt, ResourceRef, digest_json, is_digest, parse_ref
from .checks import DEFAULT_REGISTRY, CheckExecutionError, CheckRegistry, RegisteredCheck, UnknownCheckError
from .model import (
    MET_STATUSES,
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
from .receipts import (
    EXCEPTION_KIND,
    RECEIPT_KIND_BY_REQUIREMENT,
    REVIEW_DECISIONS,
    REVIEW_KIND,
    CurrentBindings,
    ReceiptStore,
    StaleViewInputError,
    StoredReceipt,
    WrongVersionError,
    authorization_problem,
    check_view_evidence,
    current_bindings,
    execute_check,
    parse_expiry,
    resource_name,
    slot_of,
    target_version,
)
from .resolver import EvidenceError, EvidenceResolver


EXCEPTION_STATUSES = ("valid", "invalid", "stale", "wrong-version", "unavailable")


@dataclass(frozen=True)
class RequirementState:
    """The verdict on one requirement of one obligation.

    ``message`` says why, in one line.  ``findings`` repeats what a failed
    or re-run check reported (for coverage: which cases are missing,
    duplicated, unexpected or excluded without a reason).  ``resources`` are
    the resource names (no version, no selector) the requirement depends on.
    ``underlying`` is the status a waiver replaced; empty otherwise.
    """

    obligation: str
    index: int
    kind: str
    status: str
    severity: str
    target: str
    message: str
    resources: tuple[str, ...] = ()
    findings: tuple[str, ...] = ()
    receipt: str = ""
    underlying: str = ""

    @property
    def met(self) -> bool:
        return self.status in MET_STATUSES

    def to_dict(self) -> dict[str, Any]:
        return {
            "obligation": self.obligation,
            "requirement": self.index,
            "kind": self.kind,
            "status": self.status,
            "severity": self.severity,
            "target": self.target,
            "message": self.message,
            "resources": list(self.resources),
            "findings": list(self.findings),
            "receipt": self.receipt,
            "underlying": self.underlying,
        }


@dataclass(frozen=True)
class ExceptionState:
    """The verdict on one exception receipt offered for an obligation.

    ``status`` is one of ``EXCEPTION_STATUSES``.  Only ``valid`` waives.
    """

    obligation: str
    status: str
    message: str
    actor: str = ""
    role: str = ""
    reason: str = ""
    receipt: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "obligation": self.obligation, "status": self.status, "message": self.message,
            "actor": self.actor, "role": self.role, "reason": self.reason, "receipt": self.receipt,
        }


@dataclass(frozen=True)
class ObligationState:
    id: str
    target: str
    severity: str
    requirements: tuple[RequirementState, ...]
    exceptions: tuple[ExceptionState, ...] = ()

    @property
    def met(self) -> bool:
        return all(item.met for item in self.requirements)

    @property
    def waived(self) -> bool:
        return any(item.status == "waived" for item in self.requirements)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "target": self.target,
            "severity": self.severity,
            "met": self.met,
            "waived": self.waived,
            "requirements": [item.to_dict() for item in self.requirements],
            "exceptions": [item.to_dict() for item in self.exceptions],
        }


@dataclass(frozen=True)
class AuditState:
    """What ``evaluate`` found for every obligation it was asked about."""

    policy: str
    policy_digest: Digest
    obligations: tuple[ObligationState, ...]

    def requirements(self) -> tuple[RequirementState, ...]:
        return tuple(item for obligation in self.obligations for item in obligation.requirements)

    def unmet(self) -> tuple[RequirementState, ...]:
        """Every requirement that is neither satisfied nor waived, advisory ones included."""

        return tuple(item for item in self.requirements() if not item.met)

    def blocking(self) -> tuple[RequirementState, ...]:
        """The unmet requirements of ``required`` obligations: what a strict gate refuses on."""

        return tuple(item for item in self.unmet() if item.severity == "required")

    def counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for item in self.requirements():
            counts[item.status] = counts.get(item.status, 0) + 1
        return dict(sorted(counts.items()))

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy": self.policy,
            "policy_digest": self.policy_digest,
            "counts": self.counts(),
            "obligations": [item.to_dict() for item in self.obligations],
        }


class _Verdict(Exception):
    """Internal: stops judging a requirement with a status and a message."""

    def __init__(self, status: str, message: str, findings: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.status = status
        self.message = message
        self.findings = findings


def _candidates(receipts: object, only: set[str]) -> dict[tuple[str, int | None], list[StoredReceipt]]:
    """Group the offered receipts by the slot they were found in."""

    grouped: dict[tuple[str, int | None], list[StoredReceipt]] = {}
    for item in receipts:  # type: ignore[attr-defined]
        if isinstance(item, Receipt):
            slot = slot_of(item)
            if slot is None:
                continue
            item = StoredReceipt(slot[0], slot[1], item)
        if not isinstance(item, StoredReceipt):
            raise TypeError(f"receipts must be StoredReceipt or Receipt objects, got {type(item).__name__}")
        if item.obligation in only:
            grouped.setdefault((item.obligation, item.requirement), []).append(item)
    return grouped


def _where(stored: StoredReceipt) -> str:
    return f"receipt {stored.path}" if stored.path else "the receipt"


def _parameter(receipt: Receipt, name: str) -> Any:
    return receipt.parameters.get(name)


def _subject(receipt: Receipt) -> ResourceRef:
    return parse_ref(receipt.subject)


def _check_envelope(
    policy: AuditPolicy, obligation: Obligation, index: int, requirement: Requirement, stored: StoredReceipt,
) -> Receipt:
    """Everything about the receipt that does not depend on the current evidence.  Raises ``_Verdict``."""

    where = _where(stored)
    if stored.receipt is None:
        raise _Verdict("invalid", f"{where} cannot be used: {stored.problem}")
    receipt = stored.receipt
    expected_kind = RECEIPT_KIND_BY_REQUIREMENT[requirement.kind]
    if receipt.kind != expected_kind:
        raise _Verdict(
            "invalid", f"{where} is an {receipt.kind} receipt; a {requirement.kind} requirement needs {expected_kind}",
        )
    claimed = (_parameter(receipt, "obligation"), _parameter(receipt, "requirement"), _parameter(receipt, "requirement_kind"))
    if type(claimed[1]) is not int or claimed != (obligation.id, index, requirement.kind):
        raise _Verdict(
            "invalid",
            f"{where} claims obligation {claimed[0]!r} requirement {claimed[1]!r} ({claimed[2]!r}), "
            f"not obligation {obligation.id!r} requirement {index} ({requirement.kind})",
        )
    if _parameter(receipt, "policy_id") != policy.id:
        raise _Verdict("invalid", f"{where} was made under policy {_parameter(receipt, 'policy_id')!r}, not {policy.id!r}")
    if receipt.evidence in ("unknown", "unavailable"):
        raise _Verdict("invalid", f"{where} has evidence {receipt.evidence!r}, which never satisfies a requirement")
    if receipt.status not in ("pass", "fail"):
        raise _Verdict("invalid", f"{where} has status {receipt.status!r}; only pass or fail is meaningful here")
    subject = _subject(receipt)
    if subject.unpinned() != obligation.target.unpinned():
        raise _Verdict(
            "wrong-version", f"{where} is about {resource_name(subject)}, not the target {resource_name(obligation.target)}",
        )
    if not subject.version:
        raise _Verdict("invalid", f"{where} does not pin the version of its subject")
    if isinstance(requirement, (CoverageRequirement, CheckRequirement)):
        if receipt.actor.type != "tool" or receipt.actor.id != requirement.check or _parameter(receipt, "check") != requirement.check:
            raise _Verdict(
                "invalid",
                f"{where} was issued by {actor_text(receipt.actor)} for check {_parameter(receipt, 'check')!r}, "
                f"not by the validator {requirement.check!r}",
            )
        result = _parameter(receipt, "result")
        if not isinstance(result, Mapping) or not isinstance(result.get("metrics"), Mapping):
            raise _Verdict("invalid", f"{where} records no check result")
    if isinstance(requirement, ReviewRequirement):
        problem = authorization_problem(policy, receipt.actor, _parameter(receipt, "role"), requirement.roles)
        if problem:
            raise _Verdict("invalid", f"{where} is a review by {actor_text(receipt.actor)}, which does not count: {problem}")
        decision = _parameter(receipt, "decision")
        if not isinstance(decision, str) or REVIEW_DECISIONS.get(decision) != receipt.status:
            raise _Verdict("invalid", f"{where} has a review decision that disagrees with its status")
        if receipt.evidence != "imported" or not isinstance(_parameter(receipt, "statement"), str):
            raise _Verdict("invalid", f"{where} needs imported review evidence and a text statement")
    return receipt


def _compare_bindings(label: str, recorded: Iterable[Any], current: Iterable[Any], where: str) -> None:
    recorded_map = {(item.role, item.ref): item.digest for item in recorded}
    current_map = {(item.role, item.ref): item.digest for item in current}
    if set(recorded_map) != set(current_map):
        def names(keys: Iterable[tuple[str, str]]) -> str:
            return ", ".join(f"{role}={resource_name(parse_ref(ref))}" for role, ref in sorted(keys)) or "nothing"

        raise _Verdict(
            "invalid", f"{where} binds {label} {names(recorded_map)}, but the requirement declares {names(current_map)}",
        )
    changed = [
        f"{role} {resource_name(parse_ref(ref))}"
        for (role, ref), digest in sorted(current_map.items()) if recorded_map[(role, ref)] != digest
    ]
    if changed:
        raise _Verdict("stale", f"{where} was made for other versions of: {', '.join(changed)}")


def _check_current(
    policy: AuditPolicy, requirement: Requirement, stored: StoredReceipt, receipt: Receipt, current: CurrentBindings,
    resolver: EvidenceResolver, registered: RegisteredCheck | None,
) -> None:
    """Compare the receipt's bindings with the current versions.  Raises ``_Verdict``."""

    where = _where(stored)
    if _parameter(receipt, "policy_digest") != policy.digest:
        raise _Verdict("stale", f"{where} was made under another version of policy {policy.id!r} (its digest changed)")
    recorded_target = _subject(receipt).version
    if recorded_target != current.target_digest:
        raise _Verdict(
            "wrong-version",
            f"{where} is for target version {recorded_target}; the target is now at {current.target_digest}",
        )
    if receipt.policy != policy.label or _parameter(receipt, "policy_version") != policy.version:
        raise _Verdict("invalid", f"{where} records inconsistent policy versions")
    _compare_bindings("inputs", receipt.inputs, current.inputs, where)
    _compare_bindings("outputs", receipt.outputs, current.outputs, where)
    if registered is not None:
        if receipt.actor.version != registered.version:
            raise _Verdict(
                "stale",
                f"{where} was made by validator {registered.kind} version {receipt.actor.version!r}; "
                f"the registered version is {registered.version!r}",
            )
        assert isinstance(requirement, (CoverageRequirement, CheckRequirement))
        if _parameter(receipt, "parameters_digest") != digest_json(requirement.check_parameters()):
            raise _Verdict("stale", f"{where} was made with other check parameters")
    if isinstance(requirement, ViewRequirement):
        try:
            evidence = Receipt.from_dict(_parameter(receipt, "view_evidence"))
            check_view_evidence(evidence, requirement, current, resolver)
        except StaleViewInputError as exc:
            raise _Verdict("stale", f"{where}: {exc}") from exc
        except EvidenceError as exc:
            raise _Verdict("unavailable", f"{where} cannot verify all view inputs: {exc}") from exc
        except ValueError as exc:
            raise _Verdict("invalid", f"{where} lacks matching producer or inspection evidence: {exc}") from exc
        if (
            _parameter(receipt, "grain") != requirement.grain or receipt.actor != evidence.actor
            or receipt.evidence != evidence.evidence or receipt.status != evidence.status
        ):
            raise _Verdict("invalid", f"{where} disagrees with its producer or inspection evidence")


def _recorded_findings(receipt: Receipt) -> tuple[str, ...]:
    result = receipt.parameters.get("result")
    if isinstance(result, Mapping) and isinstance(result.get("diagnostics"), list):
        return tuple(str(item) for item in result["diagnostics"])
    statement = receipt.parameters.get("statement")
    return (str(statement),) if isinstance(statement, str) and statement else ()


def _rerun(
    requirement: CoverageRequirement | CheckRequirement, current: CurrentBindings, resolver: EvidenceResolver,
    registered: RegisteredCheck, receipt: Receipt, where: str,
) -> None:
    """Re-run a built-in check and insist that it reproduces the recorded pass.  Raises ``_Verdict``."""

    try:
        result = execute_check(requirement, current, resolver, registered)
    except EvidenceError as exc:
        raise _Verdict("unavailable", f"built-in check {registered.kind} could not read its inputs: {exc}") from exc
    except (CheckExecutionError, ValueError) as exc:
        raise _Verdict("unavailable", f"built-in check {registered.kind} could not be re-run: {exc}") from exc
    if not result.passed:
        raise _Verdict(
            "invalid",
            f"{where} records a pass, but the built-in check {registered.kind} fails on the bound inputs",
            result.diagnostics,
        )
    if dict(result.metrics) != dict(receipt.parameters["result"]["metrics"]):
        raise _Verdict(
            "invalid", f"{where} records metrics that re-running the built-in check {registered.kind} does not reproduce",
        )


def _resources(obligation: Obligation, requirement: Requirement) -> tuple[str, ...]:
    names = [resource_name(obligation.target)]
    names.extend(resource_name(ref) for _role, ref in requirement.inputs())
    if isinstance(requirement, ViewRequirement):
        names.append(resource_name(requirement.artifact))
    return tuple(dict.fromkeys(names))


def _judge(
    policy: AuditPolicy, obligation: Obligation, index: int, requirement: Requirement, offered: list[StoredReceipt],
    resolver: EvidenceResolver, registry: CheckRegistry,
) -> RequirementState:
    receipt_digest = ""
    findings: tuple[str, ...] = ()
    try:
        try:
            current = current_bindings(obligation, requirement, resolver)
        except WrongVersionError as exc:
            raise _Verdict("wrong-version", str(exc)) from exc
        except EvidenceError as exc:
            raise _Verdict("unavailable", f"evidence cannot be read: {exc}") from exc
        registered: RegisteredCheck | None = None
        if isinstance(requirement, (CoverageRequirement, CheckRequirement)):
            try:
                registered = registry.get(requirement.check)
            except UnknownCheckError as exc:
                raise _Verdict("unavailable", f"{exc}; it cannot be counted as passed") from exc
        if not offered:
            raise _Verdict("missing", "no receipt is stored for this requirement")
        if len(offered) > 1:
            raise _Verdict("invalid", f"{len(offered)} receipts claim this requirement; exactly one may")
        stored = offered[0]
        receipt = _check_envelope(policy, obligation, index, requirement, stored)
        receipt_digest = receipt.digest
        _check_current(policy, requirement, stored, receipt, current, resolver, registered)
        if receipt.status == "fail":
            what = "the review rejected the current versions" if receipt.kind == REVIEW_KIND else "the check failed"
            raise _Verdict("failed", f"{what} ({_where(stored)})", _recorded_findings(receipt))
        if registered is not None and registered.builtin:
            assert isinstance(requirement, (CoverageRequirement, CheckRequirement))
            _rerun(requirement, current, resolver, registered, receipt, _where(stored))
        status, message = "satisfied", f"{_where(stored)} binds the current versions and passes"
    except _Verdict as verdict:
        status, message, findings = verdict.status, verdict.message, verdict.findings
    return RequirementState(
        obligation=obligation.id, index=index, kind=requirement.kind, status=status, severity=obligation.severity,
        target=resource_name(obligation.target), message=message, resources=_resources(obligation, requirement),
        findings=findings, receipt=receipt_digest,
    )


def _judge_exception(
    policy: AuditPolicy, obligation: Obligation, stored: StoredReceipt, resolver: EvidenceResolver, now: datetime,
) -> ExceptionState:
    where = _where(stored)
    receipt = stored.receipt

    def verdict(status: str, message: str) -> ExceptionState:
        if receipt is None:
            return ExceptionState(obligation.id, status, message)
        role = receipt.parameters.get("role")
        reason = receipt.parameters.get("reason")
        return ExceptionState(
            obligation.id, status, message, actor=actor_text(receipt.actor),
            role=role if isinstance(role, str) else "", reason=reason if isinstance(reason, str) else "",
            receipt=receipt.digest,
        )

    if receipt is None:
        return verdict("invalid", f"exception {where} cannot be used: {stored.problem}")
    if receipt.kind != EXCEPTION_KIND:
        return verdict("invalid", f"exception {where} is an {receipt.kind} receipt, not {EXCEPTION_KIND}")
    if receipt.parameters.get("obligation") != obligation.id:
        return verdict("invalid", f"exception {where} names obligation {receipt.parameters.get('obligation')!r}")
    if not obligation.exceptions.allowed:
        return verdict("invalid", f"policy {policy.id!r} does not permit exceptions for obligation {obligation.id!r}")
    if receipt.status != "not_applicable" or receipt.evidence != "imported":
        return verdict("invalid", f"exception {where} has status {receipt.status!r} and evidence {receipt.evidence!r}")
    if receipt.parameters.get("policy_id") != policy.id:
        return verdict("invalid", f"exception {where} was given under policy {receipt.parameters.get('policy_id')!r}")
    problem = authorization_problem(policy, receipt.actor, receipt.parameters.get("role"), obligation.exceptions.roles)
    if problem:
        return verdict("invalid", f"exception {where} by {actor_text(receipt.actor)} is not authorized: {problem}")
    reason = receipt.parameters.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        return verdict("invalid", f"exception {where} gives no reason")
    scope = receipt.parameters.get("scope")
    target = str(obligation.target.unpinned())
    versions = scope.get("versions") if isinstance(scope, Mapping) else None
    if (
        not isinstance(scope, Mapping) or scope.get("target") != target or not isinstance(versions, list)
        or not versions or not all(is_digest(item) for item in versions) or len(versions) != len(set(versions))
    ):
        return verdict("invalid", f"exception {where} does not scope itself to target {resource_name(obligation.target)} and listed versions")
    subject = _subject(receipt)
    if subject.unpinned() != obligation.target.unpinned() or subject.version not in versions:
        return verdict("invalid", f"exception {where} has a subject that does not match its scope")
    expected = {(TARGET_ROLE, str(subject.unpinned().with_version(version)), version) for version in versions}
    bindings = {(binding.role, binding.ref, binding.digest) for binding in receipt.inputs}
    single = len(versions) == 1 and receipt.inputs == (Binding(TARGET_ROLE, target, subject.version),)
    if receipt.outputs or (bindings != expected and not single):
        return verdict("invalid", f"exception {where} does not bind the target and versions named in its scope")
    if receipt.parameters.get("policy_digest") != policy.digest:
        return verdict("stale", f"exception {where} was given under another version of policy {policy.id!r}")
    if receipt.policy != policy.label or receipt.parameters.get("policy_version") != policy.version:
        return verdict("invalid", f"exception {where} records inconsistent policy versions")
    expires = receipt.parameters.get("expires", "")
    if expires != "":
        try:
            expiry = parse_expiry(expires)
        except ValueError as exc:
            return verdict("invalid", f"exception {where}: {exc}")
        if now >= expiry:
            return verdict("stale", f"exception {where} expired ({expires})")
    try:
        current = target_version(obligation, resolver)
    except WrongVersionError as exc:
        return verdict("wrong-version", f"exception {where} cannot apply: {exc}")
    except EvidenceError as exc:
        return verdict("unavailable", f"exception {where} cannot be checked against the target: {exc}")
    if current not in versions:
        return verdict(
            "wrong-version",
            f"exception {where} covers target version(s) {', '.join(versions)}; the target is now at {current}",
        )
    return verdict("valid", f"exception by {actor_text(receipt.actor)} as {receipt.parameters.get('role')} covers the current target version")


def evaluate(
    policy: AuditPolicy,
    resolver: EvidenceResolver,
    receipts: ReceiptStore | Iterable[StoredReceipt | Receipt],
    *,
    exceptions: Iterable[Receipt] = (),
    registry: CheckRegistry | None = None,
    only: Iterable[str] | None = None,
    now: datetime | None = None,
) -> AuditState:
    """Judge every requirement of the policy (or of the obligations in *only*) against the offered receipts.

    *receipts* is a ``ReceiptStore`` (its slots are read) or the receipts
    themselves.  *exceptions* are further ``audit.exception`` receipts, for
    example ones kept outside the store.  *registry* defaults to the
    process-wide registry; it is consulted for validator identities and the
    built-in checks, never to call a consumer validator.  *now* fixes the
    time exception expiry is judged at.  Writes nothing.
    """

    if not isinstance(policy, AuditPolicy):
        raise TypeError(f"evaluate needs an AuditPolicy, got {type(policy).__name__}")
    registry = registry or DEFAULT_REGISTRY
    moment = now or datetime.now(timezone.utc)
    if moment.tzinfo is None:
        raise ValueError("evaluate needs a timezone-aware 'now'")
    selected = [item.id for item in policy.obligations] if only is None else list(dict.fromkeys(only))
    for identity in selected:
        policy.obligation(identity)  # raises for an unknown id
    wanted = set(selected)
    offered = receipts.load(policy, only=selected) if isinstance(receipts, ReceiptStore) else receipts
    grouped = _candidates(offered, wanted)
    for receipt in exceptions:
        if not isinstance(receipt, Receipt):
            raise TypeError(f"exceptions must be Receipt objects, got {type(receipt).__name__}")
        named = receipt.parameters.get("obligation")
        if isinstance(named, str) and named in wanted:
            grouped.setdefault((named, None), []).append(StoredReceipt(named, None, receipt))

    states: list[ObligationState] = []
    for obligation in policy.obligations:
        if obligation.id not in wanted:
            continue
        requirements = [
            _judge(policy, obligation, index, requirement, grouped.get((obligation.id, index), []), resolver, registry)
            for index, requirement in enumerate(obligation.requires)
        ]
        verdicts = tuple(
            _judge_exception(policy, obligation, stored, resolver, moment) for stored in grouped.get((obligation.id, None), [])
        )
        if any(item.status == "valid" for item in verdicts) and not all(item.met for item in requirements):
            waiver = next(item for item in verdicts if item.status == "valid")
            requirements = [
                item if item.met else RequirementState(
                    obligation=item.obligation, index=item.index, kind=item.kind, status="waived",
                    severity=item.severity, target=item.target,
                    message=f"{item.status}: {item.message}; waived by {waiver.actor} as {waiver.role}: {waiver.reason}",
                    resources=item.resources, findings=item.findings, receipt=item.receipt, underlying=item.status,
                )
                for item in requirements
            ]
        states.append(ObligationState(
            id=obligation.id, target=resource_name(obligation.target), severity=obligation.severity,
            requirements=tuple(requirements), exceptions=verdicts,
        ))
    return AuditState(policy=policy.label, policy_digest=policy.digest, obligations=tuple(states))


__all__ = ["EXCEPTION_STATUSES", "AuditState", "ExceptionState", "ObligationState", "RequirementState", "evaluate"]
