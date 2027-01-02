"""Release authorization: a pinned policy, a signed request and independent signed approvals.

The release policy lives outside the workspace and is accepted only when its
bytes have the digest the operator supplies.  The author signs a request that
binds the exact build snapshot and the policy digest.  Each approver signs
that request.  The check runs as a gate of the ordinary pipeline, so a
refused release leaves the last published one in place.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from ..compile.planner import STAGE_KIND
from ..contracts import Digest, canonical_json, digest_bytes, digest_file, digest_json, parse_digest, validate_id
from ..pipeline.models import RELEASE_GATE_KIND, RELEASE_POLICY_KEY, Diagnostic, ValidationReport, confined_path
from ._store import load_json, write_json
from .access import Principal, authorize
from .signing import SigningUnavailable, distinct_keys, identity, public_key, sign, verify

if TYPE_CHECKING:
    from ..compile.planner import BuildPlan

POLICY_SCHEMA = "docforge.release.policy.v1"
REQUEST_SCHEMA = "docforge.release.request.v1"
APPROVAL_SCHEMA = "docforge.release.approval.v1"
REQUEST_NAMESPACE = "docforge-release-request"
APPROVAL_NAMESPACE = "docforge-release-approval"
_MAX_RECORD = 64 * 1024


@dataclass(frozen=True)
class ReleasePolicy:
    """Who may author and approve, how many approvals are needed and which audit policy must pass."""

    id: str
    digest: Digest
    threshold: int
    authors: tuple[str, ...]
    approvers: tuple[str, ...]
    identities: Mapping[str, tuple[str, ...]]
    audit_policy: Digest | None = None
    max_age_seconds: int | None = None

    @classmethod
    def parse(cls, payload: bytes) -> "ReleasePolicy":
        value = load_json(payload, "release policy")
        known = {"schema", "id", "threshold", "authors", "approvers", "identities", "audit_policy", "max_age_seconds"}
        if value.get("schema") != POLICY_SCHEMA or value.keys() - known:
            raise ValueError("release policy has an unsupported schema or unknown keys")
        raw = value.get("identities")
        if not isinstance(raw, dict) or not all(isinstance(keys, list) and keys for keys in raw.values()):
            raise ValueError("release policy identities must map each identity to a non-empty list of public keys")
        identities = {identity(name): tuple(public_key(key) for key in keys) for name, keys in raw.items()}
        distinct_keys(identities)
        groups = {}
        for name in ("authors", "approvers"):
            items = value.get(name)
            if not isinstance(items, list) or not items or len(set(items)) != len(items):
                raise ValueError(f"release policy {name} must be a non-empty list without repeats")
            if missing := [item for item in items if item not in identities]:
                raise ValueError(f"release policy {name} have no key: {', '.join(map(str, missing))}")
            groups[name] = tuple(items)
        threshold, age = value.get("threshold"), value.get("max_age_seconds")
        if type(threshold) is not int or not 1 <= threshold <= len(groups["approvers"]):
            raise ValueError("release policy threshold must be between 1 and the number of approvers")
        if age is not None and (type(age) is not int or age <= 0):
            raise ValueError("release policy max_age_seconds must be a positive integer")
        audit = value.get("audit_policy")
        return cls(
            validate_id(value.get("id"), label="release policy id"), digest_bytes(payload), threshold, groups["authors"],
            groups["approvers"], identities, None if audit is None else parse_digest(audit, label="audit_policy"), age,
        )


def load_release_policy(path: Path | str, digest: Digest, *, outside: tuple[Path | str, ...] = ()) -> ReleasePolicy:
    """Read the policy once, require the pinned *digest* and refuse a location inside any of *outside*."""

    parse_digest(digest, label="pinned release policy digest")
    location = Path(path).resolve()
    if any(location.is_relative_to(Path(folder).resolve()) for folder in outside):
        raise ValueError("the release policy must be stored outside the workspace and the publication directory")
    payload = location.read_bytes()
    if digest_bytes(payload) != digest:
        raise ValueError("the release policy does not match its pinned digest")
    return ReleasePolicy.parse(payload)


def release_scope(plan: BuildPlan, workspace: Path | str) -> dict[str, Any]:
    """What an approval binds: input snapshot, pipeline declaration, strictness, outputs and copied files.

    Files of ``copy-artifact`` stages are not part of the build snapshot, so
    they are bound here.  A consumer stage of another kind runs code that
    nothing here identifies, so such a plan cannot be authorized.
    """

    copied = {}
    for stage in plan.pipeline.stages:
        if stage.kind == STAGE_KIND:
            continue
        if stage.kind != "copy-artifact":
            raise ValueError(f"stage {stage.id!r} of kind {stage.kind!r} is not covered by the build snapshot")
        copied[stage.id] = digest_file(confined_path(Path(workspace), str(stage.parameters["source"]), allow_missing=False))
    return {
        "snapshot": plan.snapshot.digest,
        "pipeline": digest_json(plan.pipeline.to_dict()),
        "strict": plan.request.strict,
        "outputs": sorted(build.output for build in plan.builds),
        "copied": copied,
    }


def _write_signed(store: Path | str, name: str, statement: Mapping[str, Any], key_file: Path | str, namespace: str) -> Path:
    signature = sign(canonical_json(statement).encode("utf-8"), key_file, namespace)
    path = Path(store) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json(path, {"statement": dict(statement), "signature": signature})
    return path


def _read_signed(path: Path) -> tuple[dict[str, Any], str]:
    if path.is_symlink() or not path.is_file() or path.stat().st_size > _MAX_RECORD:
        raise ValueError("record is not a small regular file")
    value = load_json(path.read_bytes(), "signed record")
    if value.keys() != {"statement", "signature"} or not isinstance(value["statement"], dict) \
            or not isinstance(value["signature"], str):
        raise ValueError("record must hold a statement and a signature")
    return value["statement"], value["signature"]


def request_release(
    plan: BuildPlan, workspace: Path | str, policy: ReleasePolicy, author: str, key_file: Path | str, store: Path | str,
) -> Path:
    """Write the author's signed release request for *plan* into *store*."""

    if author not in policy.authors:
        raise ValueError(f"{author!r} is not an author in the release policy")
    statement = {"schema": REQUEST_SCHEMA, "author": author, "policy": policy.digest, **release_scope(plan, workspace),
                 "signed_at": int(time.time())}
    name = f"request-{digest_json(statement)[7:23]}.json"
    return _write_signed(store, name, statement, key_file, REQUEST_NAMESPACE)


def approve_release(
    plan: BuildPlan, workspace: Path | str, policy: ReleasePolicy, request: Path | str, approver: str,
    key_file: Path | str, store: Path | str,
) -> Path:
    """Sign an approval of *request* after checking it against the approver's own *plan*."""

    statement, signature = _read_signed(Path(request))
    problem = _request_problem(statement, signature, release_scope(plan, workspace), policy)
    if problem:
        raise ValueError(f"release request cannot be approved: {problem[1]}")
    if approver not in policy.approvers:
        raise ValueError(f"{approver!r} is not an approver in the release policy")
    if approver == statement["author"]:
        raise ValueError("the author cannot approve their own release")
    target = digest_json(statement)
    approval = {"schema": APPROVAL_SCHEMA, "approver": approver, "request": target, "policy": policy.digest,
                "snapshot": statement["snapshot"], "signed_at": int(time.time())}
    name = f"approval-{target[7:23]}-{digest_json(approver)[7:15]}.json"
    return _write_signed(store, name, approval, key_file, APPROVAL_NAMESPACE)


def _request_problem(
    statement: Mapping[str, Any], signature: str, scope: Mapping[str, Any], policy: ReleasePolicy,
) -> tuple[str, str] | None:
    if statement.get("schema") != REQUEST_SCHEMA or statement.keys() != {"schema", "author", "policy", "signed_at", *scope}:
        return "invalid", "the request is malformed"
    author = statement["author"]
    if author not in policy.authors:
        return "unauthorized", "the request names an author the policy does not list"
    if statement["policy"] != policy.digest:
        return "stale", "the request was signed under another release policy"
    if any(statement[key] != value for key, value in scope.items()):
        return "stale", "the request was signed for another snapshot, pipeline or output set"
    if not _fresh(statement["signed_at"], policy):
        return "stale", "the request is older than the policy allows"
    if not verify(canonical_json(dict(statement)).encode("utf-8"), signature, author, policy.identities[author],
                  REQUEST_NAMESPACE):
        return "invalid", "the request signature does not verify"
    return None


def _fresh(signed_at: object, policy: ReleasePolicy) -> bool:
    if type(signed_at) is not int or signed_at > time.time() + 300:
        return False
    return policy.max_age_seconds is None or time.time() - signed_at <= policy.max_age_seconds


@dataclass(frozen=True)
class ReleaseGuard:
    """The operator's trust anchor for one publication attempt."""

    policy_path: Path
    policy_digest: Digest
    store: Path
    principal: Principal | None = None
    release_name: str = "release"

    def check(self, plan: BuildPlan, workspace: Path, output_dir: Path) -> ValidationReport:
        try:
            policy = load_release_policy(self.policy_path, self.policy_digest, outside=(workspace, output_dir))
        except (OSError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, ValueError) else "the release policy cannot be read"
            return _refuse("policy", reason)
        declared = plan.pipeline.policy.get(RELEASE_POLICY_KEY)
        if declared is not None and declared != {"policy_digest": policy.digest}:
            return _refuse("policy", "the pipeline specification names another release policy")
        if self.principal is not None and not authorize(self.principal, "release", f"release:{self.release_name}"):
            return _refuse("unauthorized", "the signed-in user may not publish this release")
        try:
            return evaluate_release(plan, workspace, policy, self.store)
        except SigningUnavailable as exc:
            return ValidationReport("unavailable", (Diagnostic("error", "release.unavailable", str(exc)),))


def _refuse(code: str, message: str, details: Mapping[str, Any] | None = None) -> ValidationReport:
    return ValidationReport("fail", (Diagnostic("error", f"release.{code}", message, details=dict(details or {})),))


def _audit_problem(plan: BuildPlan, policy: ReleasePolicy) -> str | None:
    if policy.audit_policy is None:
        return None
    audit = plan.scientific.audit if plan.scientific is not None else {}
    if audit.get("policy_digest") != policy.audit_policy:
        return "the workspace does not use the audit policy that the release policy pins"
    if audit.get("status") != "pass":
        return f"the pinned audit policy reports {audit.get('status')}"
    return None


def evaluate_release(plan: BuildPlan, workspace: Path | str, policy: ReleasePolicy, store: Path | str) -> ValidationReport:
    """Count verified, current, distinct approvals for *plan*."""

    if problem := _audit_problem(plan, policy):
        return _refuse("audit", problem)
    try:
        scope = release_scope(plan, workspace)
    except (OSError, ValueError) as exc:
        return _refuse("uncovered", str(exc) if isinstance(exc, ValueError) else "a copied file cannot be read")
    folder = Path(store)
    findings: list[Diagnostic] = []
    requests: dict[str, Mapping[str, Any]] = {}
    approvals: list[tuple[Mapping[str, Any], str]] = []
    for path in sorted(folder.glob("*.json")) if folder.is_dir() else ():
        try:
            statement, signature = _read_signed(path)
            if path.name.startswith("request-"):
                problem = _request_problem(statement, signature, scope, policy)
                if problem:
                    findings.append(Diagnostic("warning", f"release.request_{problem[0]}", problem[1]))
                else:
                    requests[digest_json(statement)] = statement
            elif path.name.startswith("approval-"):
                approvals.append((statement, signature))
        except (OSError, ValueError, TypeError) as exc:
            findings.append(Diagnostic("warning", "release.record_invalid", f"a signed record was ignored: {type(exc).__name__}"))
    counted: dict[str, set[str]] = {key: set() for key in requests}
    for statement, signature in approvals:
        code, message = _approval_problem(statement, signature, requests, plan, policy)
        if code:
            findings.append(Diagnostic("warning", f"release.approval_{code}", message))
        else:
            counted[statement["request"]].add(statement["approver"])
    for key, names in counted.items():
        if len(names) >= policy.threshold:
            return ValidationReport("pass", (Diagnostic(
                "info", "release.authorized", f"release authorized by {len(names)} independent approvals",
                details={"request": key, "policy": policy.digest, "snapshot": plan.snapshot.digest,
                         "author": requests[key]["author"], "approvers": sorted(names)},
            ),))
    found = max((len(names) for names in counted.values()), default=0)
    message = "no current release request is signed by an author" if not requests else \
        f"{found} of {policy.threshold} required independent approvals are present"
    return ValidationReport("fail", (Diagnostic("error", "release.unauthorized", message), *findings))


def _approval_problem(
    statement: Mapping[str, Any], signature: str, requests: Mapping[str, Mapping[str, Any]], plan: BuildPlan,
    policy: ReleasePolicy,
) -> tuple[str, str]:
    if statement.get("schema") != APPROVAL_SCHEMA \
            or statement.keys() != {"schema", "approver", "request", "policy", "snapshot", "signed_at"}:
        return "invalid", "an approval is malformed"
    approver = statement["approver"]
    if statement["policy"] != policy.digest or statement["snapshot"] != plan.snapshot.digest \
            or not _fresh(statement["signed_at"], policy):
        return "stale", "an approval was signed for another snapshot or policy, or has expired"
    request = requests.get(statement["request"]) if isinstance(statement["request"], str) else None
    if request is None:
        return "stale", "an approval refers to a request that is not current"
    if approver not in policy.approvers:
        return "unauthorized", "an approval names an approver the policy does not list"
    if approver == request["author"]:
        return "self", "the author cannot approve their own release"
    if not verify(canonical_json(dict(statement)).encode("utf-8"), signature, approver, policy.identities[approver],
                  APPROVAL_NAMESPACE):
        return "invalid", "an approval signature does not verify"
    return "", ""


__all__ = [
    "APPROVAL_NAMESPACE", "RELEASE_GATE_KIND", "RELEASE_POLICY_KEY", "REQUEST_NAMESPACE", "ReleaseGuard", "ReleasePolicy",
    "approve_release", "evaluate_release", "load_release_policy", "release_scope", "request_release",
]
