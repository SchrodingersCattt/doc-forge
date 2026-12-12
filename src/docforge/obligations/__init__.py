"""Audit obligations: policy, evidence access, coverage, validators, receipts, evaluation and the gate.

A consumer policy (schema ``docforge.audit.policy.v1``) declares obligations
on audited targets: observation coverage, checks by registered validators,
diagnostic views and reviews.  ``run_checks`` runs the checks on purpose and
stores receipts; ``evaluate`` judges the stored receipts against the current
evidence without writing anything; ``plan`` lists what is still to do;
``AuditGate`` is the strict/draft pipeline gate.  See
``docs/audit-obligations.md``.

Limits: receipts record what their caller states.  Reviewer and approver
identities are not authenticated, and a consumer validator is identified by
its registered kind and version text, not by its code.  If one actor controls
the policy, the validators, the receipts and the approvals, this local gate
cannot defend against that actor.

The package is named ``obligations`` because ``docforge.audit`` is the
existing function that audits a DOCX package.
"""

from __future__ import annotations

from .checks import (
    BUILTIN_CHECKS,
    DEFAULT_REGISTRY,
    CheckExecutionError,
    CheckRegistry,
    CheckResult,
    RegisteredCheck,
    ResolvedInput,
    UnknownCheckError,
    get_check,
    register_check,
    run_check,
)
from .coverage import MAX_LISTED, CoverageReport, case_id, compute_coverage
from .evaluate import AuditState, ExceptionState, ObligationState, RequirementState, evaluate
from .gate import AuditGate, gate_report
from .model import (
    MET_STATUSES,
    POLICY_SCHEMA,
    REQUIREMENT_KINDS,
    SEVERITIES,
    STATUSES,
    AuditPolicy,
    CheckRequirement,
    CoverageRequirement,
    ExceptionRule,
    Obligation,
    ReviewRequirement,
    ViewRequirement,
)
from .plan import AuditPlan, AuditTask, RunOutcome, plan, run_checks
from .policy import load_policy
from .receipts import (
    DEFAULT_RECEIPTS_DIR,
    CurrentBindings,
    ReceiptStore,
    StoredReceipt,
    WrongVersionError,
    check_receipt,
    current_bindings,
    execute_check,
    record_exception,
    record_review,
    record_view,
)
from .resolver import ARTIFACTS_SCHEMA, EvidenceError, EvidenceResolver, FileEvidenceResolver

__all__ = [
    "ARTIFACTS_SCHEMA", "BUILTIN_CHECKS", "DEFAULT_RECEIPTS_DIR", "DEFAULT_REGISTRY", "MAX_LISTED", "MET_STATUSES",
    "POLICY_SCHEMA", "REQUIREMENT_KINDS", "SEVERITIES", "STATUSES",
    "AuditGate", "AuditPlan", "AuditPolicy", "AuditState", "AuditTask", "CheckExecutionError", "CheckRegistry",
    "CheckRequirement", "CheckResult", "CoverageReport", "CoverageRequirement", "CurrentBindings", "EvidenceError",
    "EvidenceResolver", "ExceptionRule", "ExceptionState", "FileEvidenceResolver", "Obligation", "ObligationState",
    "ReceiptStore", "RegisteredCheck", "RequirementState", "ResolvedInput", "ReviewRequirement", "RunOutcome",
    "StoredReceipt", "UnknownCheckError", "ViewRequirement", "WrongVersionError",
    "case_id", "check_receipt", "compute_coverage", "current_bindings", "evaluate", "execute_check", "gate_report",
    "get_check", "load_policy", "plan", "record_exception", "record_review", "record_view", "register_check",
    "run_check", "run_checks",
]
