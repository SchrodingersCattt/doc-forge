"""The actionable audit plan, and the explicit step that runs checks and writes receipts.

``plan`` turns an ``AuditState`` into a list of tasks: for every unmet
requirement, what is missing and what to do about it.  It reads nothing and
writes nothing.

``run_checks`` is the only function here that writes.  It runs the
validators of ``coverage`` and ``check`` requirements, records ``view``
requirements whose artifact exists, and stores one receipt per requirement.
It is never called by ``evaluate``, by the gate or by rendering; a caller
runs it on purpose.  The only code it calls on behalf of a policy is the
validator callables registered in the registry it is given.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from ..contracts import Digest
from .checks import DEFAULT_REGISTRY, CheckExecutionError, CheckRegistry, UnknownCheckError
from .evaluate import AuditState, RequirementState
from .model import AuditPolicy, CheckRequirement, CoverageRequirement, Obligation, Requirement, ReviewRequirement, ViewRequirement
from .receipts import (
    ReceiptStore,
    WrongVersionError,
    check_receipt,
    current_bindings,
    execute_check,
    record_view,
    resource_name,
)
from .resolver import EvidenceError, EvidenceResolver


def describe(policy: AuditPolicy, obligation: Obligation, requirement: Requirement) -> str:
    """One line saying what the requirement asks for."""

    if isinstance(requirement, CoverageRequirement):
        population = (
            f"the {len(requirement.population_ids)} listed case id(s)" if requirement.population is None
            else f"the cases in {resource_name(requirement.population)}"
        )
        text = (
            f"coverage: every one of {population} has a record in {resource_name(requirement.observations)} "
            f"keyed by {requirement.key!r}"
        )
        if requirement.exclusions is not None:
            text += f", or is listed with a reason in {resource_name(requirement.exclusions)}"
        return text + f" (at least {requirement.min_count} included)"
    if isinstance(requirement, CheckRequirement):
        inputs = ", ".join(f"{role}={resource_name(ref)}" for role, ref in requirement.inputs())
        return f"check {requirement.check!r} must pass on {inputs}"
    if isinstance(requirement, ViewRequirement):
        inputs = ", ".join(resource_name(ref) for ref in requirement.refs)
        return f"view {resource_name(requirement.artifact)} at grain {requirement.grain!r}, bound to {inputs}"
    assert isinstance(requirement, ReviewRequirement)
    holders = sorted({holder for role in requirement.roles for holder in policy.holders(role)})
    return f"review by role {' or '.join(requirement.roles)} ({', '.join(holders)}) of the current versions"


def action(policy: AuditPolicy, obligation: Obligation, requirement: Requirement, status: str) -> str:
    """What to do about a requirement in *status*, in one line."""

    kind = requirement.kind
    if status in ("satisfied", "waived"):
        return "nothing"
    if status == "unavailable":
        if isinstance(requirement, (CoverageRequirement, CheckRequirement)):
            return (
                f"make every bound resource readable, and register the validator {requirement.check!r} "
                "(register_check) in the process that evaluates if it is not registered there"
            )
        return "make every bound resource readable: list it in the artifact map and check that its file exists"
    if status == "invalid":
        return "remove the unusable receipt and produce the evidence again with docforge (run_checks, record_view, record_review)"
    if status == "wrong-version":
        return "produce the evidence and receipt again for the current target version, or correct the version the policy pins"
    if kind == "review":
        return (
            "a holder of role " + " or ".join(requirement.roles)  # type: ignore[union-attr]
            + " reviews the current versions and records it (record_review)"
        )
    if kind == "view":
        return "write the view artifact from the current inputs, then record it (docforge obligations run)"
    if status == "failed":
        if kind == "coverage":
            return "give every expected case an observation, or an exclusion with a reason; remove duplicates and unrelated cases; then run the check again"
        return "correct the evidence or the analysis so the check passes, then run the check again"
    if status == "stale":
        return "the data, validator version, parameters or policy changed since the receipt: run the check again"
    return "run the check (docforge obligations run, or run_checks with the validator registered)"


@dataclass(frozen=True)
class AuditTask:
    """One unmet requirement and what to do about it."""

    obligation: str
    requirement: int
    kind: str
    status: str
    severity: str
    target: str
    needs: str
    reason: str
    action: str
    findings: tuple[str, ...] = ()
    resources: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "obligation": self.obligation, "requirement": self.requirement, "kind": self.kind, "status": self.status,
            "severity": self.severity, "target": self.target, "needs": self.needs, "reason": self.reason,
            "action": self.action, "findings": list(self.findings), "resources": list(self.resources),
        }

    def lines(self) -> list[str]:
        lines = [
            f"[{self.severity}] {self.obligation} #{self.requirement} {self.kind} on {self.target}: {self.status}",
            f"  needs:  {self.needs}",
            f"  why:    {self.reason}",
            f"  do:     {self.action}",
        ]
        lines.extend(f"  found:  {item}" for item in self.findings)
        if self.resources:
            lines.append(f"  affects: {', '.join(self.resources)}")
        return lines


@dataclass(frozen=True)
class AuditPlan:
    policy: str
    policy_digest: Digest
    tasks: tuple[AuditTask, ...]

    def to_dict(self) -> dict[str, Any]:
        return {"policy": self.policy, "policy_digest": self.policy_digest, "tasks": [item.to_dict() for item in self.tasks]}

    def to_text(self) -> str:
        if not self.tasks:
            return f"audit plan for {self.policy}: nothing to do\n"
        lines = [f"audit plan for {self.policy}: {len(self.tasks)} task(s)"]
        for task in self.tasks:
            lines.extend(task.lines())
        return "\n".join(lines) + "\n"


def task_for(policy: AuditPolicy, item: RequirementState) -> AuditTask:
    obligation = policy.obligation(item.obligation)
    requirement = obligation.requirement(item.index)
    return AuditTask(
        obligation=item.obligation, requirement=item.index, kind=item.kind, status=item.status,
        severity=item.severity, target=item.target, needs=describe(policy, obligation, requirement),
        reason=item.message, action=action(policy, obligation, requirement, item.status),
        findings=item.findings, resources=item.resources,
    )


def plan(policy: AuditPolicy, state: AuditState) -> AuditPlan:
    """The actionable list of every unmet requirement in *state*: required ones first, then advisory."""

    if state.policy_digest != policy.digest:
        raise ValueError(f"the audit state was evaluated against another version of policy {policy.id!r}")
    unmet = sorted(state.unmet(), key=lambda item: item.severity != "required")
    return AuditPlan(state.policy, state.policy_digest, tuple(task_for(policy, item) for item in unmet))


@dataclass(frozen=True)
class RunOutcome:
    """What ``run_checks`` did for one requirement.

    ``outcome`` is ``pass`` or ``fail`` (a receipt was written to ``path``),
    or ``unavailable``, ``wrong-version`` or ``error`` (nothing was written).
    """

    obligation: str
    requirement: int
    kind: str
    outcome: str
    message: str
    path: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "obligation": self.obligation, "requirement": self.requirement, "kind": self.kind,
            "outcome": self.outcome, "message": self.message, "path": self.path,
        }


def run_checks(
    policy: AuditPolicy,
    resolver: EvidenceResolver,
    *,
    store: ReceiptStore,
    only: Iterable[str] | None = None,
    registry: CheckRegistry | None = None,
    views: bool = True,
) -> tuple[RunOutcome, ...]:
    """Run the ``coverage`` and ``check`` requirements and, with *views*, record existing views.

    *only* limits the run to those obligation ids.  A check whose validator
    is not in *registry* (default: the process-wide registry) is reported
    ``unavailable`` and nothing is written for it.  A passing and a failing
    check both write a receipt; a failing one never satisfies its
    requirement.  An input that cannot be read, or is not the version the
    policy pins, writes nothing.  Review requirements are not touched: a
    review is given by a person or an agent with ``record_review``.
    """

    registry = registry or DEFAULT_REGISTRY
    selected = [item.id for item in policy.obligations] if only is None else list(dict.fromkeys(only))
    for identity in selected:
        policy.obligation(identity)
    outcomes: list[RunOutcome] = []
    for obligation in policy.obligations:
        if obligation.id not in selected:
            continue
        for index, requirement in enumerate(obligation.requires):
            def outcome(result: str, message: str, path: str = "") -> RunOutcome:
                return RunOutcome(obligation.id, index, requirement.kind, result, message, path)

            if isinstance(requirement, ReviewRequirement) or (isinstance(requirement, ViewRequirement) and not views):
                continue
            try:
                if isinstance(requirement, ViewRequirement):
                    path = store.write(record_view(policy, obligation.id, index, resolver))
                    outcomes.append(outcome("pass", "view recorded", path))
                    continue
                assert isinstance(requirement, (CoverageRequirement, CheckRequirement))
                registered = registry.get(requirement.check)
                current = current_bindings(obligation, requirement, resolver)
                result = execute_check(requirement, current, resolver, registered)
                receipt = check_receipt(policy, obligation.id, index, current, registered, result)
                path = store.write(receipt)
                summary = "; ".join(result.diagnostics[:3]) or ("passed" if result.passed else "failed")
                outcomes.append(outcome(receipt.status, summary, path))
            except UnknownCheckError as exc:
                outcomes.append(outcome("unavailable", str(exc)))
            except WrongVersionError as exc:
                outcomes.append(outcome("wrong-version", str(exc)))
            except EvidenceError as exc:
                outcomes.append(outcome("unavailable", str(exc)))
            except (CheckExecutionError, ValueError) as exc:
                outcomes.append(outcome("error", str(exc)))
    return tuple(outcomes)


__all__ = ["AuditPlan", "AuditTask", "RunOutcome", "action", "describe", "plan", "run_checks", "task_for"]
