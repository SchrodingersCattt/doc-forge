"""Audit obligations: policy, evidence access, coverage, validators and receipts.

A consumer policy (``docforge.audit.policy.v1``) declares obligations on
audited targets.  This package holds the policy model, the
``EvidenceResolver`` protocol with a file-based implementation, the coverage
computation, the validator registry with the generic built-in checks, and the
construction and storage of audit receipts.

Not in this package yet: deciding whether stored receipts satisfy a policy
(evaluation), the strict/draft gate, the audit plan and the command line.
Until those exist nothing here reports an obligation as satisfied.

Limits: receipts record what their caller states.  Reviewer and approver
identities are not authenticated, and a validator is identified by a
registered name and version text, not by its code.  If one actor controls the
policy, the validators and the receipts, nothing local can defend against
that actor.

``docforge.audit`` was already the name of the function that audits a DOCX
package (``docforge.api.audit``, re-exported by ``docforge``).  Importing
this package rebinds that attribute to the package, so the package is made
callable and forwards the call; ``docforge.audit(path)`` keeps working.
"""

from __future__ import annotations

import sys
import types
from typing import Any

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
from .model import (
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


class _CallablePackage(types.ModuleType):
    """Keeps ``docforge.audit(path)`` working after this package took over the attribute name."""

    def __call__(self, path: Any) -> Any:
        from ..api import audit as audit_docx

        return audit_docx(path)


sys.modules[__name__].__class__ = _CallablePackage

__all__ = [
    "ARTIFACTS_SCHEMA", "BUILTIN_CHECKS", "DEFAULT_RECEIPTS_DIR", "DEFAULT_REGISTRY", "MAX_LISTED", "POLICY_SCHEMA",
    "REQUIREMENT_KINDS", "SEVERITIES", "STATUSES",
    "AuditPolicy", "CheckExecutionError", "CheckRegistry", "CheckRequirement", "CheckResult", "CoverageReport",
    "CoverageRequirement", "CurrentBindings", "EvidenceError", "EvidenceResolver", "ExceptionRule",
    "FileEvidenceResolver", "Obligation", "ReceiptStore", "RegisteredCheck", "ResolvedInput", "ReviewRequirement",
    "StoredReceipt", "UnknownCheckError", "ViewRequirement", "WrongVersionError",
    "case_id", "check_receipt", "compute_coverage", "current_bindings", "execute_check", "get_check", "load_policy",
    "record_exception", "record_review", "record_view", "register_check", "run_check",
]
