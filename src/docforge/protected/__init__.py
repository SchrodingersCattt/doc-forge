"""Optional protection around the compiler: isolation, signed releases, users and filtered export.

A service calls two functions per request::

    principal = authenticate(access_root, token)
    if not authorize(principal, "read", "workspace:study"): refuse()

Nothing here is used by an ordinary build unless a guard is passed or the
pipeline specification declares ``policy.protected_release``.  The trust
model and limits are in ``docs/protected.md``.
"""

from __future__ import annotations

from .access import (
    PERMISSIONS, AccessLogError, AuthenticationError, AuthorizationError, Decision, LogReport, Principal, add_user,
    authenticate, authorize, define_role, disable_user, init_access, require, rotate_token, set_roles, verify_log,
)
from .execution import (
    GUARANTEES, BubblewrapExecutor, CIExecutor, ExecutionRequest, ExecutionResult, Executor, StagedExecutor, UnshareExecutor,
    execute, execution_request, import_ci_receipt, probe, select_executor, write_ci_bundle,
)
from .export import (
    ExportResult, Share, create_share, export_release, export_share, export_workspace, open_share, protected_data, revoke_share,
)
from .release import (
    ReleaseGuard, ReleasePolicy, approve_release, evaluate_release, load_release_policy, request_release,
)
from .signing import SigningUnavailable

__all__ = [
    "GUARANTEES", "PERMISSIONS", "AccessLogError", "AuthenticationError", "AuthorizationError", "BubblewrapExecutor",
    "CIExecutor", "Decision", "ExecutionRequest", "ExecutionResult", "Executor", "ExportResult", "LogReport", "Principal",
    "ReleaseGuard", "ReleasePolicy", "Share", "SigningUnavailable", "StagedExecutor", "UnshareExecutor", "add_user",
    "approve_release", "authenticate", "authorize", "create_share", "define_role", "disable_user", "evaluate_release",
    "execute", "execution_request", "export_release", "export_share", "export_workspace", "import_ci_receipt", "init_access",
    "load_release_policy", "open_share", "probe", "protected_data", "request_release", "require", "revoke_share",
    "rotate_token", "select_executor", "set_roles", "verify_log", "write_ci_bundle",
]
