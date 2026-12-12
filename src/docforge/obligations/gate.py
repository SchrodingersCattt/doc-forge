"""The audit gate: strict refuses unmet required obligations, draft warns and passes.

``AuditGate`` implements the pipeline ``Gate`` protocol (``name`` and
``validate(context) -> ValidationReport``).  It evaluates the policy
read-only and turns every unmet requirement into one diagnostic with a
stable code (``audit.missing``, ``audit.failed``, ``audit.stale``,
``audit.wrong_version``, ``audit.invalid``, ``audit.unavailable``), the
obligation id, the target and what to do.

* ``strict``: an unmet requirement of a ``required`` obligation is an error
  and the gate fails.  Unmet ``advisory`` obligations are warnings.
* ``draft``: the same findings are warnings and the gate passes with status
  ``warn``, so a draft preview stays available with explicit warnings.

A waived requirement is reported as ``audit.waived`` (info).  An exception
receipt that does not count is reported as ``audit.exception_<status>``,
an error in strict mode when the obligation it was meant to waive blocks.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable

from ..contracts import Receipt, ResourceRef
from ..pipeline.models import Diagnostic, StageContext, ValidationReport
from .checks import CheckRegistry
from .evaluate import AuditState, evaluate
from .model import AuditPolicy
from .plan import task_for
from .receipts import ReceiptStore
from .resolver import EvidenceResolver


MODES = ("strict", "draft")


def _code(status: str) -> str:
    return "audit." + status.replace("-", "_")


def gate_report(policy: AuditPolicy, state: AuditState, *, mode: str = "strict") -> ValidationReport:
    """Turn an evaluated state into the gate's ``ValidationReport``.

    Status ``fail`` (strict, a required obligation is unmet), ``warn``
    (something is unmet but the gate passes) or ``pass``.
    """

    if mode not in MODES:
        raise ValueError(f"audit gate mode must be one of {', '.join(MODES)}: {mode!r}")
    if state.policy_digest != policy.digest:
        raise ValueError(f"the audit state was evaluated against another version of policy {policy.id!r}")
    diagnostics: list[Diagnostic] = []
    blocking = False
    for obligation in state.obligations:
        obligation_blocks = False
        for item in obligation.requirements:
            details: dict[str, Any] = {
                "obligation": item.obligation, "requirement": item.index, "kind": item.kind,
                "status": item.status, "target": item.target,
            }
            if item.status == "waived":
                diagnostics.append(Diagnostic(
                    "info", "audit.waived",
                    f"obligation {item.obligation} requirement {item.index} ({item.kind}) on {item.target} is waived: {item.message}",
                    details={**details, "underlying": item.underlying},
                ))
                continue
            if item.met:
                continue
            task = task_for(policy, item)
            severe = mode == "strict" and item.severity == "required"
            obligation_blocks = obligation_blocks or severe
            message = (
                f"obligation {item.obligation} requirement {item.index} ({item.kind}) on {item.target} is {item.status}: "
                f"{item.message}. To do: {task.action}"
            )
            diagnostics.append(Diagnostic(
                "error" if severe else "warning", _code(item.status), message,
                details={**details, "severity": item.severity, "needs": task.needs, "action": task.action,
                         "findings": list(item.findings), "resources": list(item.resources)},
            ))
        blocking = blocking or obligation_blocks
        for verdict in obligation.exceptions:
            if verdict.status == "valid":
                continue
            diagnostics.append(Diagnostic(
                "error" if obligation_blocks else "warning", "audit.exception_" + verdict.status.replace("-", "_"),
                f"exception for obligation {verdict.obligation} does not apply: {verdict.message}",
                details={"obligation": verdict.obligation, "status": verdict.status, "actor": verdict.actor, "role": verdict.role},
            ))
    unmet = bool(state.unmet())
    status = "fail" if blocking else ("warn" if unmet or any(d.severity == "warning" for d in diagnostics) else "pass")
    metrics = {"mode": mode, "policy": state.policy, "policy_digest": state.policy_digest, "counts": state.counts()}
    return ValidationReport(status, tuple(diagnostics), metrics)


Factory = Callable[[StageContext], Any]


class AuditGate:
    """Pipeline gate over one audit policy.

    *resolver* is an ``EvidenceResolver`` or a callable that builds one
    from the pipeline ``StageContext`` (for example from
    ``context.source_root``); *receipts* is a ``ReceiptStore``, the receipts
    themselves, or such a callable.  A callable is called on every
    ``validate``, and a resolver with a ``fresh()`` method (such as
    ``FileEvidenceResolver``) is replaced by ``resolver.fresh()``, so
    evidence changed between validations is read again.  *scope*
    (reference text, see ``AuditPolicy.select``) limits the gate to some
    obligations; a scope that selects nothing is an error, not a pass.
    *registry* supplies validator identities and the built-in checks; no
    consumer validator is called.  Register an instance with
    ``Registry.register_gate(kind, gate)``.
    """

    def __init__(
        self,
        policy: AuditPolicy,
        resolver: EvidenceResolver | Factory,
        receipts: ReceiptStore | Iterable[Any] | Factory,
        *,
        mode: str = "strict",
        scope: ResourceRef | str | None = None,
        exceptions: Iterable[Receipt] = (),
        registry: CheckRegistry | None = None,
        name: str = "audit",
    ) -> None:
        if not isinstance(policy, AuditPolicy):
            raise TypeError(f"AuditGate needs an AuditPolicy, got {type(policy).__name__}")
        if mode not in MODES:
            raise ValueError(f"audit gate mode must be one of {', '.join(MODES)}: {mode!r}")
        self.policy = policy
        self.mode = mode
        self.name = name
        self.only = policy.select(scope) if scope is not None else None
        self._resolver = resolver
        self._receipts = receipts
        self._exceptions = tuple(exceptions)
        self._registry = registry

    @staticmethod
    def _built(value: Any, context: StageContext | None, *, protocol: str) -> Any:
        if callable(value) and not hasattr(value, protocol):
            if context is None:
                raise ValueError("this audit gate builds its evidence from a pipeline context; pass one")
            return value(context)
        return value

    def evaluate(self, context: StageContext | None = None) -> AuditState:
        resolver = self._built(self._resolver, context, protocol="digest")
        if callable(getattr(resolver, "fresh", None)):
            # A caching resolver (FileEvidenceResolver) would otherwise serve
            # the bytes it read during an earlier validation.
            resolver = resolver.fresh()
        receipts = self._built(self._receipts, context, protocol="load")
        if not isinstance(receipts, ReceiptStore):
            receipts = tuple(receipts)
        return evaluate(
            self.policy, resolver, receipts, exceptions=self._exceptions, registry=self._registry, only=self.only,
        )

    def validate(self, context: StageContext | None = None) -> ValidationReport:
        return gate_report(self.policy, self.evaluate(context), mode=self.mode)


__all__ = ["MODES", "AuditGate", "gate_report"]
