"""``docforge protected``: isolation, signed releases, users, filtered export and shares.

Arguments are turned into calls to ``docforge.protected``.  Tokens are read
from ``DOCFORGE_TOKEN`` or a file, never from the command line, where other
local users could see them.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def _token(args: argparse.Namespace) -> str:
    if args.token_file is not None:
        return args.token_file.read_text(encoding="utf-8").strip()
    token = os.environ.get("DOCFORGE_TOKEN", "")
    if not token:
        raise ValueError("set DOCFORGE_TOKEN or pass --token-file")
    return token


def _principal(args: argparse.Namespace):
    from ...protected import authenticate

    if args.access_root is None:
        raise ValueError("this action needs --access-root")
    return authenticate(args.access_root, _token(args))


def _print(value: object) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _grants(items: list[str]) -> list[tuple[str, str]]:
    return [(role, resource or "*") for role, _, resource in (item.partition("=") for item in items)]


def _access(args: argparse.Namespace) -> int:
    from ... import protected

    action = args.protected_action
    if action == "init":
        _print({"user": args.admin, "token": protected.init_access(args.access_root, args.admin)})
    elif action == "log-verify":
        report = protected.verify_log(args.access_root, expected_head=args.expected_head)
        _print({"ok": report.ok, "entries": report.entries, "head": report.head, "problem": report.problem})
        return 0 if report.ok else 1
    elif action == "check":
        decision = protected.authorize(_principal(args), args.permission, args.resource)
        _print({"allowed": decision.allowed, "reason": decision.reason})
        return 0 if decision else 1
    elif args.user_action == "add":
        _print({"user": args.name, "token": protected.add_user(_principal(args), args.name, _grants(args.role), ttl=args.ttl)})
    elif args.user_action == "rotate":
        _print({"user": args.name, "token": protected.rotate_token(_principal(args), args.name, ttl=args.ttl)})
    elif args.user_action == "roles":
        protected.set_roles(_principal(args), args.name, _grants(args.role))
    else:
        protected.disable_user(_principal(args), args.name)
    return 0


def _executor(name: str):
    from ... import protected

    return protected.select_executor() if name == "auto" else {
        "staged": protected.StagedExecutor, "bubblewrap": protected.BubblewrapExecutor, "unshare": protected.UnshareExecutor,
    }[name]()


def _execution(args: argparse.Namespace) -> int:
    from ...protected import execute, execution_request, probe

    executor = _executor(args.executor)
    if args.protected_action == "probe":
        _print({"executor": executor.name, **probe(executor).to_dict()})
        return 0
    command = args.command_line[1:] if args.command_line[:1] == ["--"] else args.command_line
    principal = _principal(args) if args.access_root is not None else None
    request = execution_request(args.workspace, args.id, command, args.input, args.output, require=args.require,
                                timeout=args.timeout)
    result = execute(executor, args.workspace, request, receipt_path=args.receipt, principal=principal, overwrite=args.force)
    _print({"status": result.status, "reason": result.reason, "executor": executor.name,
            "enforced": result.receipt.parameters["enforced"], "stderr": result.stderr})
    return 0 if result.status == "pass" else 1


def _release(args: argparse.Namespace) -> int:
    from ...compile import BuildRequest, load_spec, plan_build, run_plan
    from ...protected import ReleaseGuard, approve_release, load_release_policy, request_release

    workspace = args.workspace
    request = BuildRequest(targets=tuple(args.target), formats=tuple(args.formats) or None, strict=args.strict,
                           publish=True)
    plan = plan_build(load_spec(workspace, args.spec), request, workspace=workspace)
    output = args.output_dir or workspace / "dist"
    if args.release_action == "publish":
        guard = ReleaseGuard(args.policy, args.policy_digest, args.store,
                             _principal(args) if args.access_root is not None else None, args.name)
        result = run_plan(plan, workspace, output_dir=output, release_guard=guard)
        _print({"success": result.success, "publication_status": result.pipeline.publication_status,
                "snapshot": plan.snapshot.digest,
                "diagnostics": [item.to_dict() for item in result.pipeline.diagnostics if item.code.startswith("release.")]})
        return 0 if result.success else 1
    policy = load_release_policy(args.policy, args.policy_digest, outside=(workspace, output))
    if args.release_action == "request":
        path = request_release(plan, workspace, policy, args.identity, args.key, args.store)
    else:
        path = approve_release(plan, workspace, policy, args.request, args.identity, args.key, args.store)
    _print({"written": path.name, "snapshot": plan.snapshot.digest, "policy": policy.digest})
    return 0


def _export(args: argparse.Namespace) -> int:
    from ... import protected
    from ...compile import load_spec

    action = args.protected_action
    if action == "share-revoke":
        protected.revoke_share(_principal(args), args.share)
        return 0
    if action == "share-create":
        key, token = protected.create_share(_principal(args), args.release, name=args.name, ttl=args.ttl)
        _print({"share": key, "token": token})
        return 0
    spec = load_spec(args.workspace, args.spec) if args.spec is not None or any(
        (args.workspace / f"docforge.pipeline.{suffix}").is_file() for suffix in ("json", "yaml", "yml")) else None
    if action == "share-export":
        result = protected.export_share(args.access_root, _token(args), args.release, args.workspace, args.destination, spec=spec)
    elif args.release is not None:
        result = protected.export_release(_principal(args), args.release, args.workspace, args.destination, name=args.name,
                                          spec=spec)
    else:
        result = protected.export_workspace(_principal(args), args.workspace, args.destination, name=args.name, spec=spec)
    _print({"files": len(result.files), "withheld": dict(result.withheld)})
    return 0


def _run(args: argparse.Namespace) -> int:
    try:
        return args.protected_handler(args)
    except PermissionError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1


def register(subparsers: argparse._SubParsersAction) -> None:
    parser = subparsers.add_parser("protected", help="Isolated execution, signed releases, users and filtered export")
    parser.set_defaults(handler=_run)
    actions = parser.add_subparsers(dest="protected_action", required=True)

    def common(action: argparse.ArgumentParser, handler, *, needs_root: bool = True) -> None:
        action.add_argument("--access-root", type=Path, required=needs_root, help="Access store directory, outside the workspace")
        action.add_argument("--token-file", type=Path, default=None, help="File with the token (default: DOCFORGE_TOKEN)")
        action.set_defaults(protected_handler=handler)

    init = actions.add_parser("init", help="Create an access store and print the administrator token once")
    init.add_argument("--admin", required=True)
    common(init, _access)
    user = actions.add_parser("user", help="Add, disable or change a user; prints a new token once")
    user.add_argument("user_action", choices=("add", "roles", "rotate", "disable"))
    user.add_argument("name")
    user.add_argument("--role", action="append", default=[], metavar="ROLE[=RESOURCE]")
    user.add_argument("--ttl", type=int, default=None, metavar="SECONDS")
    common(user, _access)
    check = actions.add_parser("check", help="Decide and log one request; exit 1 when refused")
    check.add_argument("permission")
    check.add_argument("resource", nargs="?", default="*")
    common(check, _access)
    log = actions.add_parser("log-verify", help="Check the access log hash chain; exit 1 when broken")
    log.add_argument("--expected-head", default=None)
    common(log, _access)

    names = ("auto", "staged", "bubblewrap", "unshare")
    probe = actions.add_parser("probe", help="Report which restrictions an executor enforces on this machine")
    probe.add_argument("--executor", choices=names, default="auto")
    probe.set_defaults(protected_handler=_execution)
    run = actions.add_parser("exec", help="Run a command on declared inputs and collect declared outputs")
    run.add_argument("--workspace", type=Path, default=Path("."))
    run.add_argument("--executor", choices=names, default="auto")
    run.add_argument("--id", required=True)
    run.add_argument("--input", action="append", default=[])
    run.add_argument("--output", action="append", required=True)
    run.add_argument("--require", action="append", default=[], choices=("filesystem", "network", "processes"))
    run.add_argument("--receipt", required=True, help="Workspace-relative receipt path")
    run.add_argument("--timeout", type=float, default=600)
    run.add_argument("--force", action="store_true", help="Replace existing outputs and receipt")
    common(run, _execution, needs_root=False)
    run.add_argument("command_line", nargs=argparse.REMAINDER, metavar="-- COMMAND")

    release = actions.add_parser("release", help="Request, approve or publish an authorized release")
    release.add_argument("release_action", choices=("request", "approve", "publish"))
    release.add_argument("target", nargs="*")
    release.add_argument("--workspace", type=Path, default=Path("."))
    release.add_argument("--spec", type=Path, default=None)
    release.add_argument("--format", dest="formats", action="append", default=[])
    release.add_argument("--strict", action="store_true")
    release.add_argument("--output-dir", type=Path, default=None)
    release.add_argument("--policy", type=Path, required=True, help="Release policy file outside the workspace")
    release.add_argument("--policy-digest", required=True, help="Pinned sha256 digest of the policy file")
    release.add_argument("--store", type=Path, required=True, help="Directory of signed requests and approvals")
    release.add_argument("--identity", help="Your identity in the policy (request, approve)")
    release.add_argument("--key", type=Path, help="Your OpenSSH private key (request, approve)")
    release.add_argument("--request", type=Path, help="Request file to approve")
    release.add_argument("--name", default="release", help="Release name for the 'release' permission")
    common(release, _checked_release, needs_root=False)

    for name, text in (("export", "Export a workspace or release without data you may not inspect"),
                       ("share-export", "Export a shared release with a share token"),
                       ("share-create", "Create an expiring share of a published release; prints its token once"),
                       ("share-revoke", "Revoke a share")):
        action = actions.add_parser(name, help=text)
        common(action, _export)
        if name == "share-revoke":
            action.add_argument("share")
            continue
        action.add_argument("--release", type=Path, required=name != "export", help="Published release directory")
        if name != "share-export":
            action.add_argument("--name", required=True, help="Name used in permissions, such as study or v1")
        if name == "share-create":
            action.add_argument("--ttl", type=int, required=True, metavar="SECONDS")
            continue
        action.add_argument("destination", type=Path)
        action.add_argument("--workspace", type=Path, default=Path("."))
        action.add_argument("--spec", type=Path, default=None)


def _checked_release(args: argparse.Namespace) -> int:
    needed = {"request": ("identity", "key"), "approve": ("identity", "key", "request"), "publish": ()}[args.release_action]
    if missing := [f"--{name}" for name in needed if getattr(args, name) is None]:
        raise ValueError(f"release {args.release_action} needs {', '.join(missing)}")
    return _release(args)
